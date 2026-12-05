"""The site edge arcs, asserted end to end with the snapl CLI (spec 008 T068, T069).

User Stories 1 to 4 on the live lab: deploy both routers and scan clean
(SC-001); delete the deny by hand, scan, reconcile, scan clean (SC-002, US2);
each weakening in place in turn (SC-003, US3); an extra binding removed with
`snapl remove` (US3 scenario 4); and a permit inserted ahead of the deny,
which reconcile leaves and `snapl remove` deletes alone (SC-004, SC-009, US4).

Every step an operator takes is the real `snapl` command, run against this
module's own worker and task queue (``snapl_cli`` in conftest.py). The hand
changes go over gNMI, as test_demo_arc.py's do (``site_edge.Operator``).

Run it::

    uv run invoke demo.up
    uv run invoke dev.lab-deploy --use-case site_edge   # a fresh lab
    uv run invoke test-e2e --select site_edge

The phases share state through the module-scoped ``arc`` fixture and run in
file order: they are one scenario. Each phase that changes the device ends
with it converged again, so the next starts from intent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from tests.e2e.conftest import can_reach, topology_pins
from tests.e2e.site_edge import (
    CARRIER,
    DEVICES,
    EDGE,
    OFFICE_BINDING,
    OT_BINDING,
    PERMIT_SEQUENCE,
    USE_CASE,
    Operator,
    entry,
    items,
    report_for,
    seeded_rule,
)

if TYPE_CHECKING:
    from snapl_intent.models import DesiredState

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


@dataclass
class Arc:
    """State carried across the arc's phases."""

    task_queue: str = field(default_factory=lambda: f"snapl-e2e-site-edge-{uuid4()}")
    states: list[DesiredState] = field(default_factory=list)


@pytest.fixture(scope="module")
def arc() -> Arc:
    return Arc()


@pytest.fixture
def operator(arc: Arc, srlinux_credentials) -> Operator:
    assert arc.states, "phase 1 did not seed: later phases cannot run"
    [edge] = [s for s in arc.states if s.device.name == EDGE]
    return Operator(edge.device.lab_node_name or edge.device.management_address, srlinux_credentials)


def _ok(run) -> Any:
    assert run.code == 0, str(run)
    return run.doc


async def _scan(snapl_cli, arc: Arc) -> dict[str, Any]:
    """`snapl scan --use-case site_edge`; a drifted scan exits non-zero, so the code is not checked."""
    run = await snapl_cli(arc.task_queue, "scan", "--use-case", USE_CASE)
    assert run.doc is not None, str(run)
    assert run.doc["total"] == len(DEVICES), run.doc
    assert run.doc["errored"] == 0, str(run)
    return dict(run.doc)


def _assert_clean(scan: dict[str, Any]) -> None:
    leftover = {r["device_name"]: [i["path"] for i in r["items"]] for r in scan["reports"].values() if r["items"]}
    assert scan["drifted"] == 0, f"not clean: {leftover}"
    assert scan["clean"] == len(DEVICES)


async def _reconcile_edge(snapl_cli, arc: Arc) -> dict[str, Any]:
    result = _ok(await snapl_cli(arc.task_queue, "reconcile", EDGE, "--use-case", USE_CASE, "--yes"))
    assert (result["total"], result["succeeded"], result["failed"]) == (1, 1, 0), result
    return dict(result)


def _assert_the_rule_is_as_seeded(operator: Operator) -> None:
    view = operator.acl()
    rule = seeded_rule()
    assert view.sequences == [e["sequence"] for e in rule["entries"]], view.sequences
    for item in rule["entries"]:
        assert view.action(item["sequence"]) == item["action"], (item["sequence"], view.entries[item["sequence"]])
    assert view.bindings == ["ethernet-1/3.0"], view.bindings


# ---------------------------------------------------------------------------
# User Story 1: declare and deploy (SC-001)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase1_provision_and_seed_beside_dcfabric(arc: Arc, intent_store, srlinux_credentials) -> None:
    """Additive: the site edge seeds into the Source of Truth dcfabric already uses (C7)."""
    provision = await intent_store.provision_schema(USE_CASE)
    assert provision.schemas_loaded > 0, "no schema files were loaded"
    await intent_store.seed(USE_CASE)

    states = await intent_store.get_desired_state(use_case=USE_CASE)
    assert sorted(s.device.name for s in states) == sorted(DEVICES)
    arc.states = states

    pins = topology_pins("site_edge")
    _, _, port = srlinux_credentials
    for state in states:
        target = state.device.lab_node_name
        assert target == pins[state.device.name], f"{state.device.name}: SoT dials {target!r}, the lab pins {pins}"
        assert can_reach(target, port), (
            f"{state.device.name} unreachable at {target}:{port}: run invoke dev.lab-deploy --use-case site_edge"
        )

    [edge] = [s for s in states if s.device.name == EDGE]
    assert [(e.acl_name, e.sequence, e.action) for e in edge.acl_entries] == [
        ("ot-ingress", 10, "accept"),
        ("ot-ingress", 20, "drop"),
    ]
    assert [(b.interface, b.acl_name) for b in edge.acl_bindings] == [("ethernet-1/3", "ot-ingress")]


@pytest.mark.asyncio
async def test_phase2_deploy_both_routers_and_scan_clean(arc: Arc, activities, worker_factory, snapl_cli) -> None:
    """US1 scenarios 1 and 2, SC-001: each deploy verifies, and the use case scans clean."""
    assert arc.states, "phase 1 did not seed: later phases cannot run"
    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        for device in DEVICES:
            result = _ok(await snapl_cli(arc.task_queue, "deploy", device, "--use-case", USE_CASE))
            assert result["success"], result
            assert result["drift_items"] == [], f"{device} did not verify clean: {result['drift_items']}"
        _assert_clean(await _scan(snapl_cli, arc))


@pytest.mark.asyncio
async def test_phase2b_the_rule_reads_as_declared_and_a_redeploy_changes_nothing(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US1 scenarios 3 and 4: entries in order, bound on OT's ingress; a second deploy is a no-op."""
    _assert_the_rule_is_as_seeded(operator)
    before = operator.acl_config()

    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        assert _ok(await snapl_cli(arc.task_queue, "deploy", EDGE, "--use-case", USE_CASE))["success"]

    assert operator.acl_config() == before


# ---------------------------------------------------------------------------
# User Story 2: the deny deleted by hand (SC-002, SC-006)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_phase3_a_deleted_deny_is_drift_and_the_scan_writes_nothing(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US2 scenarios 1 and 4: the deny's path, each field desired against absent; nothing written."""
    operator.delete_the_deny()
    before = operator.acl_config()

    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        scan = await _scan(snapl_cli, arc)

    assert scan["drifted"] == 1
    assert report_for(scan, CARRIER)["status"] == "clean"
    deny = next(e for e in seeded_rule()["entries"] if e["sequence"] == 20)
    assert items(scan) == [
        (f"{entry(20)}/action", "drop", None, False),
        (f"{entry(20)}/source_prefix", deny["source_prefix"], None, False),
        (f"{entry(20)}/destination_prefix", deny["destination_prefix"], None, False),
        (f"{entry(20)}/description", deny["description"], None, False),
    ]
    assert operator.acl_config() == before, "the scan wrote to the device (SC-006)"


@pytest.mark.asyncio
async def test_phase4_reconcile_restores_the_deny(arc: Arc, activities, worker_factory, snapl_cli, operator) -> None:
    """US2 scenarios 2 and 3, SC-002: one reconcile, then a clean scan."""
    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        await _reconcile_edge(snapl_cli, arc)
        _assert_clean(await _scan(snapl_cli, arc))
    _assert_the_rule_is_as_seeded(operator)


# ---------------------------------------------------------------------------
# User Story 3: the rule weakened in place (SC-003)
# ---------------------------------------------------------------------------

_WEAKENINGS = {
    # US3 scenario 1 (C5).
    "flip_the_deny_to_accept": [(f"{entry(20)}/action", "drop", "accept", False)],
    # US3 scenario 2.
    "widen_the_allowed_destination": [(f"{entry(10)}/destination_prefix", "10.50.10.0/24", "10.50.0.0/16", False)],
    # US3 scenario 3 (C6 binding-removed).
    "unbind_the_ot_port": [(f"{OT_BINDING}/acl_name", "ot-ingress", None, False)],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", list(_WEAKENINGS))
async def test_phase5_each_weakening_is_drift_and_reconcile_heals_it(
    arc: Arc, activities, worker_factory, snapl_cli, operator, change: str
) -> None:
    getattr(operator, change)()

    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        scan = await _scan(snapl_cli, arc)
        assert items(scan) == _WEAKENINGS[change]
        await _reconcile_edge(snapl_cli, arc)
        _assert_clean(await _scan(snapl_cli, arc))
    _assert_the_rule_is_as_seeded(operator)


@pytest.mark.asyncio
async def test_phase6_an_extra_binding_is_undesired_and_snapl_remove_deletes_it(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US3 scenario 4 (C6 binding-moved): the whole binding goes, the OT one stays."""
    operator.bind_the_office_port_too()

    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        scan = await _scan(snapl_cli, arc)
        assert items(scan) == [(f"{OFFICE_BINDING}/acl_name", None, "ot-ingress", True)]

        removal = _ok(await snapl_cli(arc.task_queue, "remove", EDGE, "--use-case", USE_CASE, "--apply", "--yes"))
        assert removal["plan"]["deletes"][0]["path"] == OFFICE_BINDING
        assert removal["result"]["success"], removal["result"]
        assert removal["result"]["deleted"] == [OFFICE_BINDING]
        assert removal["result"]["verification"]["gone"] == [OFFICE_BINDING]

        _assert_clean(await _scan(snapl_cli, arc))
    _assert_the_rule_is_as_seeded(operator)


# ---------------------------------------------------------------------------
# User Story 4: a permit inserted ahead of the deny (SC-004, SC-009)
# ---------------------------------------------------------------------------

_PERMIT_ITEMS = [
    (f"{entry(PERMIT_SEQUENCE)}/action", None, "accept", True),
    (f"{entry(PERMIT_SEQUENCE)}/source_prefix", None, "0.0.0.0/0", True),
    (f"{entry(PERMIT_SEQUENCE)}/destination_prefix", None, "0.0.0.0/0", True),
]


@pytest.mark.asyncio
async def test_phase7_an_inserted_permit_is_undesired(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US4 scenario 1, SC-004: undesired, so a reader tells it from a missing rule."""
    operator.insert_a_permit()

    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        scan = await _scan(snapl_cli, arc)

    assert scan["drifted"] == 1
    assert items(scan) == _PERMIT_ITEMS


@pytest.mark.asyncio
async def test_phase8_reconcile_succeeds_and_leaves_the_permit(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US4 scenario 3 (FR-016): a merge cannot delete, and the result says what it left."""
    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        result = await _reconcile_edge(snapl_cli, arc)
        scan = await _scan(snapl_cli, arc)

    [device_result] = result["device_results"].values()
    assert sorted(device_result["undesired_paths"]) == sorted(p for p, *_ in _PERMIT_ITEMS)
    assert items(scan) == _PERMIT_ITEMS
    assert PERMIT_SEQUENCE in operator.acl().entries


@pytest.mark.asyncio
async def test_phase9_snapl_remove_deletes_the_permit_and_nothing_else(
    arc: Arc, activities, worker_factory, snapl_cli, operator
) -> None:
    """US4 scenario 4, SC-009: the preview writes nothing; one confirmed removal leaves the rule as seeded."""
    _client, worker = await worker_factory(arc.task_queue)
    async with worker:
        preview = await snapl_cli(arc.task_queue, "remove", EDGE, "--use-case", USE_CASE)
        assert preview.doc is not None, str(preview)
        assert [d["path"] for d in preview.doc["plan"]["deletes"]] == [entry(PERMIT_SEQUENCE)]
        assert preview.doc["plan"]["refused"] == []
        assert PERMIT_SEQUENCE in operator.acl().entries, "the preview wrote to the device"

        removal = _ok(await snapl_cli(arc.task_queue, "remove", EDGE, "--use-case", USE_CASE, "--apply", "--yes"))
        assert removal["result"]["success"], removal["result"]
        assert removal["result"]["deleted"] == [entry(PERMIT_SEQUENCE)]
        assert removal["result"]["verification"]["gone"] == [entry(PERMIT_SEQUENCE)]
        assert removal["result"]["verification"]["remaining"] == []

        _assert_clean(await _scan(snapl_cli, arc))
    _assert_the_rule_is_as_seeded(operator)
