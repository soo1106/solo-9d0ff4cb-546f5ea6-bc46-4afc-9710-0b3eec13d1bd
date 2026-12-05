"""Demo: replace an authoritative DNS node through the planner HTTP API.

Drives a live planner (compose stack or a local three-node run) through the
replacement flow and self-checks each step:

    0. reset; register an order; both original nodes serve it.
    1. pre-sync the idle spare (ns3): it gets the TXT records while ns1/ns2 keep
       serving (registration/close/readiness never consult the spare).
    2. register and close orders *during* the pre-sync; the spare mirrors them.
    3. break the spare, register an order it misses, and try to commit: the
       planner refuses, states why, and leaves the ns1/ns2 pair untouched.
    4. recover the spare with /retry and commit: the pair becomes ns1+ns3.
    5. the new pair keeps registering, checking, publishing and retrying;
       the retired ns2 is no longer consulted.

Run:
    python scripts/demo_replace.py --base http://127.0.0.1:8000 \
        --ns2 http://127.0.0.1:8054 --ns3 http://127.0.0.1:8055
"""

from __future__ import annotations

import argparse
import json
import sys
import time

import httpx


def show(label: str, body) -> None:
    print(f"\n=== {label} ===")
    print(json.dumps(body, indent=2, ensure_ascii=False, default=str))


def zone_values(node_url: str, name: str) -> list[str]:
    """Read a node's live zone; node keys are fully qualified (trailing dot)."""
    zones = httpx.get(f"{node_url}/zone", timeout=5).json()["zones"]
    return zones.get(name + ".", zones.get(name, []))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--ns1", default="http://127.0.0.1:8053")
    ap.add_argument("--ns2", default="http://127.0.0.1:8054")
    ap.add_argument("--ns3", default="http://127.0.0.1:8055")
    args = ap.parse_args()
    base = args.base.rstrip("/")
    ns3 = args.ns3.rstrip("/")
    c = httpx.Client(base_url=base, timeout=10)
    failed = False

    def check(cond: bool, msg: str) -> None:
        nonlocal failed
        print(("  OK   " if cond else "  FAIL ") + msg)
        failed = failed or not cond

    name = "_acme-challenge.replace.example.com"
    c.post("/admin/reset")
    # Reset every node too: their per-name generations and zones survive a
    # planner reset, and stale leftovers would make a repeat run fail.
    for node in (args.ns1, args.ns2, args.ns3):
        httpx.post(f"{node.rstrip('/')}/admin/reset", timeout=5)
    show("initial state", c.get("/state").json()["active_nodes"])

    # 0. an order served by the current pair
    for oid, value in (("order-1", "txt-1"), ("order-2", "txt-2")):
        c.post("/orders", json={"order_id": oid, "name": name, "txt_value": value})
    r = c.get("/orders/order-1/readiness").json()
    check(r["ready"], "order-1 ready on the original pair")

    # 1. pre-sync the empty spare
    r = c.post(
        "/replace/presync", json={"spare_node": "ns3", "replace_node": "ns2"}
    ).json()
    show("presync ns3", r)
    check(r["in_sync"], "spare reached the open-order TXT set")
    check(r["active_nodes"] == ["ns1", "ns2"], "serving pair unchanged during pre-sync")
    check(
        zone_values(ns3, name) == ["txt-1", "txt-2"],
        "spare's live zone has both values",
    )

    # 2. churn while the pre-sync is running
    c.post("/orders", json={"order_id": "order-3", "name": name, "txt_value": "txt-3"})
    c.post("/orders/order-2/close")
    r = c.get("/orders/order-3/readiness").json()
    check(r["ready"], "order-3 registered mid-presync is verifiable on the pair")
    check(
        zone_values(ns3, name) == ["txt-1", "txt-3"],
        "spare mirrored the add and dropped the closed order's value",
    )

    # 3. spare breaks; an order it misses; commit must refuse
    httpx.post(f"{ns3}/admin/fail", params={"after": 0}, timeout=5)
    c.post("/orders", json={"order_id": "order-4", "name": name, "txt_value": "txt-4"})
    r = c.get("/orders/order-4/readiness").json()
    check(r["ready"], "order-4 still served by the original pair")
    r = c.post("/replace/commit")
    show("commit while spare lags", r.json())
    check(r.status_code == 409, "commit refused while spare is behind")
    check(r.json()["in_sync"] is False, "response says the spare is not ready")
    check(r.json()["mismatches"], "response names the mismatching name")
    check(r.json()["active_nodes"] == ["ns1", "ns2"], "original pair retained")
    check(c.get("/orders/order-4/readiness").json()["ready"], "order-4 still verifiable")

    # 4. recover and retry, then commit
    httpx.post(f"{ns3}/admin/fail", params={"after": -1}, timeout=5)
    show("retry", c.post("/retry").json()["retried"])
    r = c.post("/replace/commit")
    show("commit after recovery", r.json())
    check(r.status_code == 200, "commit succeeded after recovery")
    check(r.json()["active_nodes"] == ["ns1", "ns3"], "ns3 replaced ns2 in the pair")
    check(r.json()["in_sync"], "new pair serves the open-order TXT set")

    # 5. the new pair carries on
    c.post("/orders", json={"order_id": "order-5", "name": name, "txt_value": "txt-5"})
    r = c.get("/orders/order-5/readiness").json()
    check(r["ready"] and r["missing_nodes"] == [], "order-5 ready on ns1+ns3")
    httpx.post(f"{ns3}/admin/fail", params={"after": 0}, timeout=5)
    c.post("/orders", json={"order_id": "order-6", "name": name, "txt_value": "txt-6"})
    r = c.get("/orders/order-6/readiness").json()
    check(r["missing_nodes"] == ["ns3"], "readiness names failing ns3")
    httpx.post(f"{ns3}/admin/fail", params={"after": -1}, timeout=5)
    show("retry on new pair", c.post("/retry").json()["retried"])
    check(c.get("/orders/order-6/readiness").json()["ready"], "order-6 ready after retry")

    time.sleep(0.2)
    show("final state", {
        "active_nodes": c.get("/state").json()["active_nodes"],
        "spare": c.get("/state").json()["spare"],
    })
    print("\nRESULT:", "FAIL" if failed else "ALL CHECKS PASSED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
