"""Test fixtures: real DNS nodes + real planner, wired over real sockets.

Each test spins up DNS nodes and one planner.  The planner talks to the nodes
over HTTP and DNS exactly as it would in Docker, so the tests exercise the same
code paths as the compose demo.  The default rig has two active nodes and an
idle third node that can be pre-synced and swapped in.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Iterator

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import dns_node
from app.planner import NodeState, Planner, build_app as build_planner_app


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class UvicornInThread:
    def __init__(self, app, port: int) -> None:
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("uvicorn did not start")

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=5)


class NodeRig:
    def __init__(self, node_id: str, address: str = "127.0.0.1") -> None:
        self.node_id = node_id
        self.address = address
        self.dns_port = free_port()
        self.api_port = free_port()
        self.store = dns_node.ZoneStore(node_id)
        self.app = dns_node.build_app(self.store)
        self.dns_servers = [
            dns_node.DNSServer(
                dns_node.ZoneResolver(self.store),
                address=address,
                port=self.dns_port,
                tcp=False,
                logger=dns_node.DNSLogger(log="-request,-reply,-truncated,-error"),
            ),
            dns_node.DNSServer(
                dns_node.ZoneResolver(self.store),
                address=address,
                port=self.dns_port,
                tcp=True,
                logger=dns_node.DNSLogger(log="-request,-reply,-truncated,-error"),
            ),
        ]
        self._uv: UvicornInThread | None = None
        self.stopped = False

    def __enter__(self):
        for s in self.dns_servers:
            s.start_thread()
        self._uv = UvicornInThread(self.app, self.api_port)
        self._uv.__enter__()
        return self

    def __exit__(self, *exc):
        self.stop()

    def stop(self) -> None:
        """Stop this node completely: DNS sockets and control-plane server."""
        if self.stopped:
            return
        self.stopped = True
        if self._uv:
            self._uv.__exit__(None, None, None)
        for s in self.dns_servers:
            try:
                s.stop()
            except Exception:
                pass

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.api_port}"

    def state(self) -> NodeState:
        return NodeState(
            node_id=self.node_id,
            api_url=self.api_url,
            dns_host=self.address,
            dns_port=self.dns_port,
        )

    def inject_fail(self, after: int) -> None:
        httpx.post(f"{self.api_url}/admin/fail", params={"after": after}, timeout=2)

    def inject_delay(self, ms: int) -> None:
        httpx.post(f"{self.api_url}/admin/delay", params={"ms": ms}, timeout=2)


@pytest.fixture()
def rig() -> Iterator[dict]:
    nodes = [NodeRig("ns1"), NodeRig("ns2"), NodeRig("ns3")]
    with nodes[0], nodes[1], nodes[2]:
        ns1, ns2, ns3 = nodes
        states = [ns1.state(), ns2.state(), ns3.state()]
        states[2].active = False
        states[2].role = "idle"
        planner = Planner(
            nodes=states,
            ttl=300,
            mode="immediate",
            coalesce_ms=300,
            push_timeout=2.0,
            dns_timeout=1.0,
        )
        planner_app = build_planner_app(planner)
        with TestClient(planner_app) as client:
            # sanity: planner can reach every node
            for node in nodes:
                assert httpx.get(f"{node.api_url}/health", timeout=2).json()["ok"]
            yield {
                "ns1": ns1,
                "ns2": ns2,
                "ns3": ns3,
                "planner": planner,
                "client": client,
            }
