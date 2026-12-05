"""Authoritative-node replacement: pre-sync an idle spare, commit when ready.

These tests drive the same real DNS sockets and HTTP API as the failover tests.
The third node (ns3) is idle until a pre-sync starts; it is only ever swapped
in after its *live DNS answers* match the TXT set required by open orders.
"""

from __future__ import annotations

import time

from tests.test_failover import _add, _dns_values, _ready, _wait_until


def _presync(client, spare="ns3", replace="ns2"):
    return client.post(
        "/replace/presync", json={"spare_node": spare, "replace_node": replace}
    )


def _commit(client):
    return client.post("/replace/commit")


def _sync(client):
    return client.post("/replace/sync")


def _status(client):
    return client.get("/replace/status")


def _spare_serves(node_rig, name, wanted):
    actual = _dns_values(node_rig, name)
    return actual if actual == wanted else None


def test_presync_copies_txt_to_empty_spare_without_touching_pair(rig):
    ns3, client = rig["ns3"], rig["client"]
    name = "_acme-challenge.presync.example.com"
    _add(client, "p1", name, "p1-value")
    _add(client, "p2", name, "p2-value")

    # The idle spare starts empty.
    assert _dns_values(ns3, name) == []

    r = _presync(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["phase"] == "presyncing"
    assert body["active_nodes"] == ["ns1", "ns2"], body
    assert body["in_sync"] is True, body

    # The spare got exactly the open-order union; both original nodes still
    # serve and readiness was never dependent on the spare.
    assert _dns_values(ns3, name) == ["p1-value", "p2-value"]
    assert _ready(client, "p1")["ready"] is True
    assert _ready(client, "p2")["ready"] is True
    state = client.get("/state").json()
    assert state["active_nodes"] == ["ns1", "ns2"]
    roles = {n["id"]: n["role"] for n in state["nodes"]}
    assert roles == {"ns1": "active", "ns2": "active", "ns3": "spare"}, roles


def test_orders_added_and_closed_during_presync_are_mirrored(rig):
    ns3, client = rig["ns3"], rig["client"]
    name = "_acme-challenge.presync-churn.example.com"
    _add(client, "c1", name, "c1-value")
    assert _presync(client).json()["in_sync"] is True
    assert _dns_values(ns3, name) == ["c1-value"]

    # Register a second order while the pre-sync is running: it must appear
    # on the spare without any explicit sync call.
    _add(client, "c2", name, "c2-value")
    assert _dns_values(ns3, name) == ["c1-value", "c2-value"]
    assert _ready(client, "c2")["ready"] is True  # served by the active pair

    # Close the first order mid-presync: only the closed order's value goes
    # away, and the shared name keeps the other order's value.
    client.post("/orders/c1/close")
    assert _dns_values(ns3, name) == ["c2-value"]
    assert _ready(client, "c2")["ready"] is True

    # The freshly computed readiness check still agrees.
    assert _status(client).json()["in_sync"] is True


def test_commit_refused_while_spare_is_behind_then_retry_after_recovery(rig):
    ns1, ns2, ns3, client = rig["ns1"], rig["ns2"], rig["ns3"], rig["client"]
    name = "_acme-challenge.commit-gate.example.com"
    _add(client, "g1", name, "g1-value")
    assert _presync(client).json()["in_sync"] is True

    # Spare stops accepting pushes, then an order is registered: only the
    # original pair sees it.  Commit must refuse and leave the pair intact.
    ns3.inject_fail(after=0)
    _add(client, "g2", name, "g2-value")
    assert _dns_values(ns1, name) == ["g1-value", "g2-value"]
    assert _dns_values(ns2, name) == ["g1-value", "g2-value"]
    assert _dns_values(ns3, name) == ["g1-value"]

    r = _commit(client)
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["in_sync"] is False, body
    assert body["active_nodes"] == ["ns1", "ns2"], body
    assert body["mismatches"], body
    assert name in body["mismatches"][0], body
    assert "spare is not ready" in body["detail"]

    # State has not been swapped: the original pair still serves both values
    # and every open order remains verifiable.
    state = client.get("/state").json()
    assert state["active_nodes"] == ["ns1", "ns2"], state
    assert _ready(client, "g1")["ready"] is True
    assert _ready(client, "g2")["ready"] is True

    # Recovery: heal the spare and retry via /retry — it refreshes the spare
    # and then commit succeeds.
    ns3.inject_fail(after=-1)
    r = client.post("/retry")
    assert r.status_code == 200, r.text
    assert _dns_values(ns3, name) == ["g1-value", "g2-value"]
    assert _status(client).json()["in_sync"] is True

    r = _commit(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["phase"] == "committed"
    assert body["active_nodes"] == ["ns1", "ns3"], body
    assert body["in_sync"] is True, body
    assert "replacement committed" in body["detail"], body


def test_commit_refuses_when_spare_is_unreachable(rig):
    ns3, client = rig["ns3"], rig["client"]
    name = "_acme-challenge.unreachable.example.com"
    _add(client, "u1", name, "u1-value")

    ns3.stop()  # DNS and control plane both gone
    r = _presync(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["in_sync"] is False
    assert "unreachable" in body["detail"] or "spare is not ready" in body["detail"]

    r = _commit(client)
    assert r.status_code == 409, r.text
    assert r.json()["active_nodes"] == ["ns1", "ns2"]
    assert _ready(client, "u1")["ready"] is True

    r = _status(client)
    assert r.json()["phase"] == "presyncing"
    # Aborting leaves the original pair in place.
    r = client.post("/replace/abort")
    assert r.status_code == 200, r.text
    assert r.json()["phase"] == "idle"
    assert _ready(client, "u1")["ready"] is True


def test_after_commit_new_pair_serves_when_ns2_is_stopped(rig):
    ns1, ns2, ns3, client = rig["ns1"], rig["ns2"], rig["ns3"], rig["client"]
    name = "_acme-challenge.post-swap.example.com"
    _add(client, "x1", name, "x1-value")
    assert _presync(client).json()["in_sync"] is True
    r = _commit(client)
    assert r.status_code == 200, r.text
    assert r.json()["active_nodes"] == ["ns1", "ns3"]

    # The retired node is no longer consulted by readiness...
    status = _status(client).json()
    assert ns2.node_id not in status["active_nodes"]
    # ...and stopping it entirely must not matter.
    ns2.stop()
    assert _ready(client, "x1")["ready"] is True
    assert _ready(client, "x1")["missing_nodes"] == []

    # New orders, readiness, retry and closes all keep working on ns1+ns3.
    _add(client, "x2", name, "x2-value")
    assert _dns_values(ns3, name) == ["x1-value", "x2-value"]
    assert _ready(client, "x2")["ready"] is True

    ns3.inject_fail(after=0)
    _add(client, "x3", name, "x3-value")
    r = _ready(client, "x3")
    assert r["ready"] is False
    assert r["missing_nodes"] == ["ns3"], r
    assert r["nodes"]["ns1"]["seen"] is True

    ns3.inject_fail(after=-1)
    r = client.post("/retry")
    assert r.status_code == 200, r.text
    assert _dns_values(ns3, name) == ["x1-value", "x2-value", "x3-value"]
    assert _ready(client, "x3")["ready"] is True

    client.post("/orders/x1/close")
    assert _dns_values(ns3, name) == ["x2-value", "x3-value"]
    assert _dns_values(ns1, name) == ["x2-value", "x3-value"]
    assert _ready(client, "x2")["ready"] is True
    assert _ready(client, "x1")["ready"] is False

    # A second replacement cannot silently reuse the retired slot.
    r = _presync(client, spare="ns2", replace="ns1")
    assert r.status_code == 409, r.text


def test_late_presync_update_cannot_resurrect_withdrawn_value(rig):
    """A delayed old spare push must lose to the newer withdrawal."""
    ns3, client = rig["ns3"], rig["client"]
    name = "_acme-challenge.presync-late.example.com"
    _add(client, "l1", name, "l1-value")
    _add(client, "l2", name, "l2-value")

    ns3.inject_delay(400)  # spare applies every push 400ms later
    _presync(client)
    # Close l1 while the spare's copy of the two-value set is still in flight.
    client.post("/orders/l1/close")

    # The original pair already withdrew l1's value.
    assert _dns_values(rig["ns1"], name) == ["l2-value"]
    assert _dns_values(rig["ns2"], name) == ["l2-value"]

    # Once the delayed pushes land, the spare must converge to the current
    # open-order set -- the older two-value set must be rejected as stale.
    r = _wait_until(lambda: _spare_serves(ns3, name, ["l2-value"]), timeout=3)
    assert r == ["l2-value"], _dns_values(ns3, name)
    time.sleep(0.2)  # let any remaining delayed timer fire
    assert _dns_values(ns3, name) == ["l2-value"], _dns_values(ns3, name)

    # A commit at this point succeeds because the live check agrees.
    ns3.inject_delay(0)
    r = _commit(client)
    assert r.status_code == 200, r.text
    assert _ready(client, "l2")["ready"] is True
    assert _ready(client, "l1")["ready"] is False


def test_commit_is_idempotent_and_requires_registered_spare(rig):
    client = rig["client"]
    # No pre-sync in progress.
    assert _commit(client).status_code == 409
    assert _status(client).json()["phase"] == "idle"

    name = "_acme-challenge.idem-replace.example.com"
    _add(client, "i1", name, "i1-value")
    assert _presync(client).status_code == 200
    assert _commit(client).status_code == 200
    # Committing again is refused (the spare slot is already occupied).
    assert _commit(client).status_code == 409
    # And the now-active spare cannot be used as a new spare.
    assert _presync(client).status_code == 409

    # Unknown nodes surface as 404 rather than being treated as ready.
    r = client.post(
        "/replace/presync", json={"spare_node": "nope", "replace_node": "ns2"}
    )
    assert r.status_code == 404, r.text


def test_abort_then_presync_again_keeps_spare_generations_monotonic(rig):
    """Reusing a spare after an abort must not be blocked by stale stamps."""
    ns3, client = rig["ns3"], rig["client"]
    name = "_acme-challenge.abort-redo.example.com"
    _add(client, "a1", name, "a1-value")
    assert _presync(client).status_code == 200
    assert client.post("/replace/abort").status_code == 200

    client.post("/orders/a1/close")
    _add(client, "a2", name, "a2-value")
    r = _presync(client)
    assert r.status_code == 200, r.text
    assert r.json()["in_sync"] is True, r.text
    # The second pre-sync must actually have updated the spare.
    assert _dns_values(ns3, name) == ["a2-value"]
    assert _commit(client).status_code == 200


def test_registry_details_are_exposed_in_state(rig):
    client = rig["client"]
    name = "_acme-challenge.state-replace.example.com"
    _add(client, "s1", name, "s1-value")
    _presync(client)
    state = client.get("/state").json()
    assert state["spare"]["phase"] == "presyncing"
    assert state["spare"]["node"] == "ns3"
    assert state["spare"]["replaces"] == "ns2"
    assert state["spare"]["last_sync"]["names"] == [name]

    nodes = {n["id"]: n for n in state["nodes"]}
    assert nodes["ns3"]["active"] is False
    assert nodes["ns3"]["pushes"], "spare push should be visible"
