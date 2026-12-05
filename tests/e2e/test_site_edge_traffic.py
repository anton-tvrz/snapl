"""The rule, judged by traffic (spec 008 T067, contracts C-10, SC-008).

From a converged site edge, OT reaches the historian and not the other WAN
host. Each bypass lets that host through, and each fix blocks it again:

======================================  ==============  ==========
state                                   historian       wan-host
======================================  ==============  ==========
converged                               delivered       blocked
the deny deleted by hand (C3)           delivered       delivered
after `snapl reconcile`                 delivered       blocked
a permit inserted at sequence 5 (C4)    delivered       delivered
after `snapl remove --apply`            delivered       blocked
======================================  ==============  ==========

Each check is ``ping -c 3 -W 1`` from ``ot-host`` over ``docker exec``. Each
result goes into the run's junit.xml as a test property, so `invoke test-e2e`
keeps it under ``.snapl/test-runs/``. Whatever happens, a finalizer puts the
seeded rule back by hand, with no worker needed.

Run it::

    uv run invoke dev.lab-deploy --use-case site_edge
    uv run invoke test-e2e --select site_edge_traffic
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from tests.e2e.site_edge import DEVICES, EDGE, HISTORIAN, OT_HOST, USE_CASE, WAN_HOST, Operator, ping

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytestmark = [pytest.mark.e2e, pytest.mark.slow]

# eBGP must carry the segments before the first check means anything.
_ROUTES_WAIT_S = 90.0


@dataclass
class Traffic:
    task_queue: str = field(default_factory=lambda: f"snapl-e2e-site-edge-traffic-{uuid4()}")
    operator: Operator | None = None


@pytest.fixture(scope="module")
def traffic(srlinux_credentials) -> Iterator[Traffic]:
    state = Traffic()
    yield state
    if state.operator is not None:
        # Converged again, whichever step failed: entry 5 and any extra
        # binding gone, the seeded entries and the OT binding back.
        state.operator.restore_the_rule()


@pytest.fixture
def check(record_property) -> Callable[[str, str, bool], None]:
    """Ping from OT, record the outcome, and assert it."""

    def run(step: str, address: str, delivered: bool) -> None:
        got = ping(OT_HOST, address)
        record_property(f"{step}: {OT_HOST} -> {address}", "delivered" if got else "blocked")
        expected = "delivered" if delivered else "blocked"
        assert got is delivered, f"{step}: {OT_HOST} -> {address} expected {expected}"

    return run


@pytest.mark.asyncio
async def test_step1_converged_ot_reaches_the_historian_only(
    traffic: Traffic, intent_store, activities, worker_factory, snapl_cli, srlinux_credentials, check
) -> None:
    await intent_store.provision_schema(USE_CASE)
    await intent_store.seed(USE_CASE)
    states = {s.device.name: s for s in await intent_store.get_desired_state(use_case=USE_CASE)}
    assert sorted(states) == sorted(DEVICES)
    edge = states[EDGE].device
    traffic.operator = Operator(edge.lab_node_name or edge.management_address, srlinux_credentials)

    _client, worker = await worker_factory(traffic.task_queue)
    async with worker:
        for device in DEVICES:
            run = await snapl_cli(traffic.task_queue, "deploy", device, "--use-case", USE_CASE)
            assert run.code == 0, str(run)

    deadline = time.monotonic() + _ROUTES_WAIT_S
    while not ping(OT_HOST, HISTORIAN):
        assert time.monotonic() < deadline, f"OT never reached the historian in {_ROUTES_WAIT_S}s: eBGP not up?"
        await asyncio.sleep(3)

    check("converged", HISTORIAN, delivered=True)
    check("converged", WAN_HOST, delivered=False)


def test_step2_the_deny_deleted_by_hand_lets_wan_traffic_through(traffic: Traffic, check) -> None:
    assert traffic.operator is not None, "step 1 did not converge the site edge"
    traffic.operator.delete_the_deny()
    check("deny deleted", HISTORIAN, delivered=True)
    check("deny deleted", WAN_HOST, delivered=True)


@pytest.mark.asyncio
async def test_step3_snapl_reconcile_blocks_it_again(
    traffic: Traffic, activities, worker_factory, snapl_cli, check
) -> None:
    _client, worker = await worker_factory(traffic.task_queue)
    async with worker:
        run = await snapl_cli(traffic.task_queue, "reconcile", EDGE, "--use-case", USE_CASE, "--yes")
    assert run.code == 0, str(run)
    check("after reconcile", HISTORIAN, delivered=True)
    check("after reconcile", WAN_HOST, delivered=False)


def test_step4_a_permit_inserted_ahead_of_the_deny_lets_it_through(traffic: Traffic, check) -> None:
    assert traffic.operator is not None, "step 1 did not converge the site edge"
    traffic.operator.insert_a_permit()
    check("permit inserted", HISTORIAN, delivered=True)
    check("permit inserted", WAN_HOST, delivered=True)


@pytest.mark.asyncio
async def test_step5_snapl_remove_blocks_it_again(
    traffic: Traffic, activities, worker_factory, snapl_cli, check
) -> None:
    _client, worker = await worker_factory(traffic.task_queue)
    async with worker:
        run = await snapl_cli(traffic.task_queue, "remove", EDGE, "--use-case", USE_CASE, "--apply", "--yes")
    assert run.code == 0, str(run)
    assert run.doc["result"]["success"], run.doc["result"]
    check("after remove", HISTORIAN, delivered=True)
    check("after remove", WAN_HOST, delivered=False)
