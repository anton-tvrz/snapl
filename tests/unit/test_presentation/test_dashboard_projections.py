"""Projections from audit events to dashboard views (spec 010 T014, research R4).

The projections are pure functions, so every test feeds hand-built events and
asserts the view, without a database. One test reads the live-captured
``audit_demo_arc.sqlite`` (T013), so the projections are also held to what the
workflows actually write (Principle III).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from snapl_intent.models import DesiredState, Device
from snapl_orchestrator.audit.sqlite import SqliteAuditLog
from snapl_orchestrator.models import AuditEvent, AuditEventType, WorkflowReason
from snapl_orchestrator.worker.client import RunningWorkflowInfo
from snapl_presentation.dashboard.models import Bucket, DriftState, RunState, SeriesName, Trigger
from snapl_presentation.dashboard.projections import (
    IntentDevice,
    RunFilters,
    TimelineTooLongError,
    intent_devices,
    latest_pause,
    project_devices,
    project_drift_summary,
    project_repeated_failures,
    project_running,
    project_runs,
    project_series,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 11, 7, 21, 0, tzinfo=UTC)
FIXTURE = Path(__file__).parent / "fixtures" / "audit_demo_arc.sqlite"

SPINE = UUID("00000000-0000-0000-0000-000000000001")
LEAF = UUID("00000000-0000-0000-0000-000000000002")


def _state(device_id: UUID, name: str, role: str) -> DesiredState:
    return DesiredState(
        device=Device(id=device_id, name=name, management_address="10.0.0.1", role=role, use_case="dcfabric")
    )


def _scan(
    device_id: UUID,
    at: datetime,
    *,
    status: str = "clean",
    paths: list[str] | None = None,
    undesired: list[str] | None = None,
    error: str | None = None,
    workflow_id: str = "scan-drift-dcfabric-1",
) -> AuditEvent:
    """A per-device ScanDrift record, shaped like `scan_drift._audit_device`."""
    payload: dict = {"status": status, "drift_items": len(paths or [])}
    if paths:
        payload["paths"] = paths
        if undesired is not None:
            payload["undesired_paths"] = undesired
    if error:
        payload["error"] = error
    return AuditEvent(
        event_id=uuid4(),
        workflow_id=workflow_id,
        workflow_type="ScanDrift",
        target_id=device_id,
        event_type=AuditEventType.ACTIVITY_FAILED if error else AuditEventType.ACTIVITY_COMPLETED,
        activity_name="detect_drift",
        outcome="failure" if error else "success",
        payload=payload,
        timestamp=at,
    )


def _deploy(
    device_id: UUID,
    at: datetime,
    *,
    event_type: AuditEventType = AuditEventType.WORKFLOW_TERMINATED,
    outcome: str | None = "success",
    reason: WorkflowReason | None = WorkflowReason.SUCCEEDED,
    activity_name: str | None = None,
) -> AuditEvent:
    return AuditEvent(
        event_id=uuid4(),
        workflow_id=f"deploy-intent-{device_id}",
        workflow_type="DeployIntent",
        target_id=device_id,
        event_type=event_type,
        activity_name=activity_name,
        outcome=outcome,
        reason=reason,
        timestamp=at,
    )


@pytest.fixture
def states() -> list[DesiredState]:
    return [_state(LEAF, "leaf-01", "leaf"), _state(SPINE, "spine-01", "spine")]


def _by_name(views):
    return {view.name: view for view in views}


# --- drift state ---------------------------------------------------------------


def test_clean_scan_is_in_sync(states):
    views = _by_name(project_devices([_scan(LEAF, T0)], states, {}))

    leaf = views["leaf-01"]
    assert leaf.drift_state is DriftState.IN_SYNC
    assert leaf.last_scanned_at == T0
    assert leaf.last_scan_workflow_id == "scan-drift-dcfabric-1"
    assert leaf.suggested_command is None


def test_forward_only_drift_is_missing(states):
    event = _scan(LEAF, T0, status="drifted", paths=["/a", "/b"], undesired=[])

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.MISSING
    assert leaf.missing_paths == ["/a", "/b"]
    assert leaf.undesired_paths == []
    assert leaf.suggested_command == "snapl reconcile leaf-01"


def test_undesired_only_drift_has_the_remove_command_and_no_reconcile(states):
    event = _scan(LEAF, T0, status="drifted", paths=["/x"], undesired=["/x"])

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.UNDESIRED
    assert leaf.undesired_paths == ["/x"]
    assert leaf.missing_paths == []
    assert leaf.suggested_command is None
    assert leaf.remove_command == "snapl remove leaf-01"
    assert leaf.note is not None


def test_both_directions_is_missing_and_undesired(states):
    event = _scan(LEAF, T0, status="drifted", paths=["/a", "/x", "/b"], undesired=["/x"])

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.MISSING_AND_UNDESIRED
    assert leaf.missing_paths == ["/a", "/b"]
    assert leaf.undesired_paths == ["/x"]
    assert leaf.suggested_command == "snapl reconcile leaf-01"
    assert leaf.remove_command == "snapl remove leaf-01"
    assert leaf.note is not None


def test_scan_without_direction_is_drifted(states):
    """A scan recorded before FR-012a has `paths` but no `undesired_paths`."""
    event = _scan(LEAF, T0, status="drifted", paths=["/a"], undesired=None)

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.DRIFTED
    assert leaf.unclassified_paths == ["/a"]
    assert leaf.missing_paths == []
    assert leaf.undesired_paths == []
    assert leaf.suggested_command == "snapl reconcile leaf-01"


def test_failed_scan_is_error_with_its_message(states):
    event = _scan(LEAF, T0, status="error", error="gNMI dial failed: connection refused")

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.ERROR
    assert leaf.error == "gNMI dial failed: connection refused"
    assert leaf.last_scanned_at == T0


def test_device_with_no_scan_is_never_scanned(states):
    views = _by_name(project_devices([], states, {}))

    assert views["leaf-01"].drift_state is DriftState.NEVER_SCANNED
    assert views["leaf-01"].last_scanned_at is None


def test_latest_scan_wins_by_timestamp_not_arrival(states):
    newer = _scan(LEAF, T0 + timedelta(minutes=5))
    older = _scan(LEAF, T0, status="drifted", paths=["/a"], undesired=[])

    leaf = _by_name(project_devices([newer, older], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.IN_SYNC
    assert leaf.last_scanned_at == T0 + timedelta(minutes=5)


def test_deploy_verification_is_not_a_scan(states):
    """DeployIntent also writes `detect_drift` against the device, with an empty
    payload. It must not overwrite the last scan's state."""
    scan = _scan(LEAF, T0, status="drifted", paths=["/a"], undesired=[])
    verify = _deploy(
        LEAF,
        T0 + timedelta(minutes=1),
        event_type=AuditEventType.ACTIVITY_COMPLETED,
        activity_name="detect_drift",
        reason=None,
    )
    failed_apply = _deploy(
        LEAF,
        T0 + timedelta(minutes=2),
        event_type=AuditEventType.ACTIVITY_FAILED,
        activity_name="apply_config",
        outcome="failure",
        reason=None,
    )

    leaf = _by_name(project_devices([scan, verify, failed_apply], states, {}))["leaf-01"]

    assert leaf.drift_state is DriftState.MISSING
    assert leaf.last_scanned_at == T0


# --- last deploy ---------------------------------------------------------------


def test_last_deploy_is_the_latest_terminal_event(states):
    events = [
        _deploy(LEAF, T0, outcome="success", reason=WorkflowReason.SUCCEEDED),
        _deploy(LEAF, T0 + timedelta(minutes=3), outcome="failure", reason=WorkflowReason.APPLY_FAILED),
        _deploy(LEAF, T0 + timedelta(minutes=1), event_type=AuditEventType.WORKFLOW_STARTED, outcome=None, reason=None),
    ]

    leaf = _by_name(project_devices(events, states, {}))["leaf-01"]

    assert leaf.last_deploy is not None
    assert leaf.last_deploy.success is False
    assert leaf.last_deploy.reason is WorkflowReason.APPLY_FAILED
    assert leaf.last_deploy.ended_at == T0 + timedelta(minutes=3)
    assert leaf.last_deploy.workflow_id == f"deploy-intent-{LEAF}"


def test_cancelled_deploy_counts_and_carries_no_reason(states):
    event = _deploy(LEAF, T0, event_type=AuditEventType.WORKFLOW_CANCELLED, outcome="cancelled", reason=None)

    leaf = _by_name(project_devices([event], states, {}))["leaf-01"]

    assert leaf.last_deploy is not None
    assert leaf.last_deploy.success is False
    assert leaf.last_deploy.reason is None


def test_no_deploy_leaves_last_deploy_empty(states):
    assert _by_name(project_devices([], states, {}))["leaf-01"].last_deploy is None


# --- membership and order ------------------------------------------------------


def test_device_only_in_the_audit_trail_is_excluded(states):
    gone = uuid4()
    events = [_scan(gone, T0, status="drifted", paths=["/a"], undesired=[])]

    views = project_devices(events, states, {gone: "leaf-99"})

    assert {view.name for view in views} == {"spine-01", "leaf-01"}
    assert all(view.in_intent for view in views)


def test_spines_sort_first_then_by_name():
    states = [
        _state(uuid4(), "leaf-02", "leaf"),
        _state(uuid4(), "spine-02", "spine"),
        _state(uuid4(), "leaf-01", "leaf"),
        _state(uuid4(), "spine-01", "spine"),
    ]

    assert [view.name for view in project_devices([], states, {})] == ["spine-01", "spine-02", "leaf-01", "leaf-02"]


def test_roles_come_from_intent(states):
    views = _by_name(project_devices([], states, {}))

    assert views["spine-01"].role == "spine"
    assert views["leaf-01"].role == "leaf"


# --- degraded view (SoT unavailable, research R13) -----------------------------


def test_degraded_view_lists_devices_seen_in_the_audit_trail():
    unknown = uuid4()
    events = [
        _scan(LEAF, T0, status="drifted", paths=["/a"], undesired=[]),
        _deploy(SPINE, T0),
        _scan(unknown, T0),
    ]

    views = project_devices(events, None, {LEAF: "leaf-01", SPINE: "spine-01"})

    by_id = {view.device_id: view for view in views}
    assert set(by_id) == {LEAF, SPINE, unknown}
    assert all(view.role is None for view in views)
    assert by_id[LEAF].name == "leaf-01"
    assert by_id[LEAF].drift_state is DriftState.MISSING
    assert by_id[LEAF].in_intent is True
    # A device the SoT never named in this process: its name is its id, and
    # nothing says it is in intent.
    assert by_id[unknown].name == str(unknown)
    assert by_id[unknown].in_intent is False


def test_degraded_view_ignores_use_case_level_events():
    """Workflow-level events are keyed on the use case, not a device."""
    started = AuditEvent(
        event_id=uuid4(),
        workflow_id="scan-drift-dcfabric-1",
        workflow_type="ScanDrift",
        target_id="dcfabric",
        event_type=AuditEventType.WORKFLOW_STARTED,
        timestamp=T0,
    )

    assert project_devices([started], None, {}) == []


# --- the live capture (T013) ---------------------------------------------------

# The six devices of the capture, ids from the deploys in the order the README
# lists them (spine-01, spine-02, leaf-01 to leaf-04).
_ARC = {
    "spine-01": ("spine", "18e29d6d-e0c5-0ba7-32d1-c510fc3ef077"),
    "spine-02": ("spine", "18e29d6e-1959-3451-32dc-c51d9065aa58"),
    "leaf-01": ("leaf", "18e29d6e-246e-5cd1-32d2-c51d13d4de9e"),
    "leaf-02": ("leaf", "18e29d6e-2e5b-c496-32da-c510ade043a0"),
    "leaf-03": ("leaf", "18e29d6e-3794-c788-32d5-c519c5f18e3a"),
    "leaf-04": ("leaf", "18e29d6e-422b-a401-32d9-c5162961ffbe"),
}


async def test_live_demo_arc_ends_with_only_leaf_01_drifted():
    log = SqliteAuditLog(database_url=str(FIXTURE), read_only=True)
    await log.initialize()
    events = await log.query_by_time_range(datetime(1970, 1, 1, tzinfo=UTC), datetime(9999, 1, 1, tzinfo=UTC))
    await log.close()
    states = [_state(UUID(device_id), name, role) for name, (role, device_id) in _ARC.items()]

    views = _by_name(project_devices(events, states, {}))

    assert list(views) == ["spine-01", "spine-02", "leaf-01", "leaf-02", "leaf-03", "leaf-04"]
    leaf = views["leaf-01"]
    # Reconcile does not remove undesired config (#65), so the last scan still sees it.
    assert leaf.drift_state is DriftState.UNDESIRED
    assert leaf.undesired_paths == ["/interface[name=ethernet-1/7]/description"]
    assert leaf.suggested_command is None
    # spine-01's missing path was repaired by the reconcile; the third scan is clean.
    for name in ("spine-01", "spine-02", "leaf-02", "leaf-03", "leaf-04"):
        assert views[name].drift_state is DriftState.IN_SYNC, name
    # Every device's last deploy succeeded; spine-01 and leaf-01 were redeployed by the reconcile.
    assert all(view.last_deploy is not None and view.last_deploy.success for view in views.values())
    assert views["spine-01"].last_deploy.workflow_id == f"deploy-intent-{_ARC['spine-01'][1]}"
    assert views["spine-01"].last_deploy.ended_at.minute == 20


# =============================================================================
# Runs (T024, research R5)
# =============================================================================

UI = "http://localhost:18034"
NOW = T0 + timedelta(hours=1)


def _wf(
    workflow_id: str,
    workflow_type: str,
    event_type: AuditEventType,
    at: datetime,
    *,
    target=None,
    outcome: str | None = None,
    reason: WorkflowReason | None = None,
    payload: dict | None = None,
    actor: str | None = None,
) -> AuditEvent:
    return AuditEvent(
        event_id=uuid4(),
        workflow_id=workflow_id,
        workflow_type=workflow_type,
        target_id=target,
        event_type=event_type,
        outcome=outcome,
        reason=reason,
        payload=payload or {},
        timestamp=at,
        actor=actor,
    )


def _run(workflow_id, workflow_type, start, end=None, *, target=None, ok=True, start_payload=None, actor=None):
    """A run's start and, optionally, its end."""
    events = [
        _wf(
            workflow_id,
            workflow_type,
            AuditEventType.WORKFLOW_STARTED,
            start,
            target=target,
            payload=start_payload,
            actor=actor,
        )
    ]
    if end is not None:
        events.append(
            _wf(
                workflow_id,
                workflow_type,
                AuditEventType.WORKFLOW_TERMINATED,
                end,
                target=target,
                outcome="success" if ok else "failure",
                reason=WorkflowReason.SUCCEEDED if ok else WorkflowReason.APPLY_FAILED,
                payload=None if ok else {"detail": "apply rejected by device"},
                actor=actor,
            )
        )
    return events


def _runs(events, running_ids=(), **kwargs):
    return project_runs(
        events,
        set(running_ids) if running_ids is not None else None,
        NOW,
        names={LEAF: "leaf-01", SPINE: "spine-01"},
        ui_address=UI,
        namespace="default",
        **kwargs,
    )


DEPLOY_LEAF = f"deploy-intent-{LEAF}"
SCHEDULED = "drift-response-dcfabric-2026-11-07T21:00:00Z"


def test_two_runs_under_one_workflow_id_are_two_views():
    events = [
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            T0,
            T0 + timedelta(seconds=4),
            target=LEAF,
            start_payload={"parent_workflow_id": None},
        ),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            T0 + timedelta(minutes=10),
            T0 + timedelta(minutes=10, seconds=3),
            target=LEAF,
            ok=False,
            start_payload={"parent_workflow_id": None},
        ),
    ]

    runs = _runs(events)

    assert [(r.workflow_id, r.started_at) for r in runs] == [
        (DEPLOY_LEAF, T0 + timedelta(minutes=10)),
        (DEPLOY_LEAF, T0),
    ]
    newest, oldest = runs
    assert newest.state is RunState.FAILED
    assert newest.reason == "apply_failed: apply rejected by device"
    assert newest.duration_s == 3
    assert oldest.state is RunState.SUCCEEDED
    assert oldest.reason is None
    assert oldest.target == "leaf-01"


def test_open_run_is_running_only_if_temporal_lists_it():
    events = _run("scan-drift-dcfabric-1", "ScanDrift", T0, target="dcfabric")

    [running] = _runs(events, running_ids={"scan-drift-dcfabric-1"})
    [unfinished] = _runs(events, running_ids=set())

    assert running.state is RunState.RUNNING
    assert running.duration_s == 3600
    assert running.ended_at is None
    assert unfinished.state is RunState.UNFINISHED
    assert unfinished.duration_s is None


def test_a_new_start_closes_an_open_run_as_unfinished():
    """A worker that died mid-deploy leaves a start with no end. The next run
    under the same id must not swallow it, and only the latest can be running."""
    events = [
        *_run(DEPLOY_LEAF, "DeployIntent", T0, target=LEAF, start_payload={"parent_workflow_id": None}),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            T0 + timedelta(minutes=5),
            target=LEAF,
            start_payload={"parent_workflow_id": None},
        ),
    ]

    newest, oldest = _runs(events, running_ids={DEPLOY_LEAF})

    assert newest.state is RunState.RUNNING
    assert oldest.state is RunState.UNFINISHED


def test_cancelled_run():
    events = [
        *_run(DEPLOY_LEAF, "DeployIntent", T0, target=LEAF, start_payload={"parent_workflow_id": None}),
        _wf(
            DEPLOY_LEAF,
            "DeployIntent",
            AuditEventType.WORKFLOW_CANCELLED,
            T0 + timedelta(seconds=2),
            target=LEAF,
            outcome="cancelled",
        ),
    ]

    [run] = _runs(events)

    assert run.state is RunState.CANCELLED
    assert run.ended_at == T0 + timedelta(seconds=2)


def test_events_before_their_start_row_are_ignored():
    """A late row whose start has not arrived yet does not invent a run."""
    events = [
        _wf(
            DEPLOY_LEAF,
            "DeployIntent",
            AuditEventType.WORKFLOW_TERMINATED,
            T0,
            target=LEAF,
            outcome="success",
            reason=WorkflowReason.SUCCEEDED,
        ),
    ]

    assert _runs(events) == []


def test_unknown_temporal_state_leaves_open_runs_unfinished():
    events = _run("scan-drift-dcfabric-1", "ScanDrift", T0, target="dcfabric")

    [run] = _runs(events, running_ids=None)

    assert run.state is RunState.UNFINISHED


# --- triggers ------------------------------------------------------------------


def _scheduled_arc(*, reconcile_parent_payload=True):
    """A scheduled remediate run: DriftResponse, its scan and reconcile children,
    and the deploy the reconcile started."""
    actor = "schedule:drift-response-dcfabric"
    return [
        *_run(
            SCHEDULED,
            "DriftResponse",
            T0,
            T0 + timedelta(seconds=30),
            target="dcfabric",
            actor=actor,
            start_payload={"mode": "remediate"},
        ),
        *_run(
            f"{SCHEDULED}-scan", "ScanDrift", T0 + timedelta(seconds=1), T0 + timedelta(seconds=10), target="dcfabric"
        ),
        *_run(f"{SCHEDULED}-reconcile", "ReconcileDevices", T0 + timedelta(seconds=11), T0 + timedelta(seconds=25)),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            T0 + timedelta(seconds=12),
            T0 + timedelta(seconds=20),
            target=LEAF,
            start_payload={"parent_workflow_id": f"{SCHEDULED}-reconcile"},
        ),
    ]


def test_a_scheduled_response_and_everything_it_started_is_schedule():
    runs = {r.workflow_id: r for r in _runs(_scheduled_arc())}

    assert {wf: r.trigger for wf, r in runs.items()} == {
        SCHEDULED: Trigger.SCHEDULE,
        f"{SCHEDULED}-scan": Trigger.SCHEDULE,
        f"{SCHEDULED}-reconcile": Trigger.SCHEDULE,
        DEPLOY_LEAF: Trigger.SCHEDULE,
    }
    assert runs[SCHEDULED].actor == "schedule:drift-response-dcfabric"
    assert runs[f"{SCHEDULED}-scan"].actor is None


def test_a_deploy_from_an_operator_reconcile_is_operator():
    events = [
        *_run("reconcile-1", "ReconcileDevices", T0, T0 + timedelta(seconds=20)),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            T0 + timedelta(seconds=1),
            T0 + timedelta(seconds=5),
            target=LEAF,
            start_payload={"parent_workflow_id": "reconcile-1"},
        ),
    ]

    runs = {r.workflow_id: r.trigger for r in _runs(events)}

    assert runs == {"reconcile-1": Trigger.OPERATOR, DEPLOY_LEAF: Trigger.OPERATOR}


def test_an_operator_deploy_is_operator():
    events = _run(
        DEPLOY_LEAF,
        "DeployIntent",
        T0,
        T0 + timedelta(seconds=4),
        target=LEAF,
        start_payload={"parent_workflow_id": None},
    )

    assert _runs(events)[0].trigger is Trigger.OPERATOR


def test_a_deploy_recorded_before_fr_016a_is_unknown():
    events = _run(DEPLOY_LEAF, "DeployIntent", T0, T0 + timedelta(seconds=4), target=LEAF)

    assert _runs(events)[0].trigger is Trigger.UNKNOWN


def test_a_deploy_whose_scheduled_parent_is_not_in_the_trail_is_unknown():
    """A `{wf}-reconcile` parent names a scheduled run by its form, but the run
    itself is not in the trail to confirm it."""
    events = _run(
        DEPLOY_LEAF,
        "DeployIntent",
        T0,
        T0 + timedelta(seconds=4),
        target=LEAF,
        start_payload={"parent_workflow_id": "drift-response-x-2026-01-01T00:00:00Z-reconcile"},
    )

    assert _runs(events)[0].trigger is Trigger.UNKNOWN


def test_operator_deploy_inside_a_scheduled_reconcile_window_stays_operator():
    """Regression for the timing rule R5 rejected: only the parent id is evidence."""
    spine_deploy = f"deploy-intent-{SPINE}"
    events = [
        *_scheduled_arc(),
        *_run(
            spine_deploy,
            "DeployIntent",
            T0 + timedelta(seconds=13),
            T0 + timedelta(seconds=18),
            target=SPINE,
            start_payload={"parent_workflow_id": None},
        ),
    ]

    runs = {r.workflow_id: r.trigger for r in _runs(events)}

    assert runs[spine_deploy] is Trigger.OPERATOR


def test_a_cli_scan_is_operator_with_no_invented_actor():
    events = _run("scan-drift-dcfabric-1", "ScanDrift", T0, T0 + timedelta(seconds=9), target="dcfabric")

    [run] = _runs(events)

    assert run.trigger is Trigger.OPERATOR
    assert run.actor is None
    assert run.target == "dcfabric"


# --- limits, filters and links -------------------------------------------------


def test_limit_keeps_the_newest():
    events = [
        e
        for minute in range(5)
        for e in _run(
            f"scan-{minute}",
            "ScanDrift",
            T0 + timedelta(minutes=minute),
            T0 + timedelta(minutes=minute, seconds=5),
            target="dcfabric",
        )
    ]

    assert [r.workflow_id for r in _runs(events, limit=2)] == ["scan-4", "scan-3"]


def test_filters_by_workflow_type_and_device():
    events = _scheduled_arc()

    deploys = _runs(events, filters=RunFilters(workflow_types=frozenset({"DeployIntent"})))
    leaf = _runs(events, filters=RunFilters(device="leaf-01"))
    spine = _runs(events, filters=RunFilters(device="spine-01"))

    assert [r.workflow_id for r in deploys] == [DEPLOY_LEAF]
    assert [r.workflow_id for r in leaf] == [DEPLOY_LEAF]
    assert spine == []


def test_web_ui_link_opens_the_workflow_id():
    events = _run(SCHEDULED, "DriftResponse", T0, target="dcfabric", actor="schedule:drift-response-dcfabric")

    [run] = _runs(events)

    assert run.web_ui_url == f"{UI}/namespaces/default/workflows/drift-response-dcfabric-2026-11-07T21%3A00%3A00Z"


# --- running, from Temporal ----------------------------------------------------


def test_running_view_prefers_the_audit_run_and_keeps_temporal_only_ones():
    events = _run(SCHEDULED, "DriftResponse", T0, target="dcfabric", actor="schedule:drift-response-dcfabric")
    runs = _runs(events, running_ids={SCHEDULED, "scan-drift-dcfabric-9"})
    infos = [
        RunningWorkflowInfo(workflow_id=SCHEDULED, workflow_type="DriftResponse", start_time=T0, task_queue="q"),
        RunningWorkflowInfo(
            workflow_id="scan-drift-dcfabric-9",
            workflow_type="ScanDrift",
            start_time=NOW - timedelta(seconds=7),
            task_queue="q",
        ),
    ]

    running = project_running(infos, runs, NOW, ui_address=UI, namespace="default")

    assert [r.workflow_id for r in running] == ["scan-drift-dcfabric-9", SCHEDULED]
    assert all(r.state is RunState.RUNNING for r in running)
    assert running[1].trigger is Trigger.SCHEDULE
    # Not in the trail yet: what started it is not known.
    assert running[0].trigger is Trigger.UNKNOWN
    assert running[0].duration_s == 7


# =============================================================================
# Repeated failed repairs (T025, research R7)
# =============================================================================


def _response(device_id, at, *, decision="remediated", result="failed"):
    payload = {"decision": decision, "scan_workflow_id": "s", "paths": ["/a"]}
    if decision == "remediated":
        payload |= {"reconcile_workflow_id": "r", "result": result}
    return _wf(
        SCHEDULED,
        "DriftResponse",
        AuditEventType.DRIFT_RESPONSE,
        at,
        target=device_id,
        payload=payload,
        actor="schedule:drift-response-dcfabric",
    )


def _failures(events):
    return project_repeated_failures(events, {LEAF: "leaf-01", SPINE: "spine-01"}, use_case="dcfabric")


def test_three_consecutive_failed_repairs_are_reported():
    events = [_response(LEAF, T0 + timedelta(minutes=5 * i)) for i in range(3)]

    [failure] = _failures(events)

    assert failure.device_id == LEAF
    assert failure.name == "leaf-01"
    assert failure.consecutive_failures == 3
    assert failure.last_failed_at == T0 + timedelta(minutes=10)
    assert failure.suggested_command == "snapl schedule mode report --use-case dcfabric"


def test_a_success_resets_the_count():
    events = [
        _response(LEAF, T0),
        _response(LEAF, T0 + timedelta(minutes=5)),
        _response(LEAF, T0 + timedelta(minutes=10), result="succeeded"),
        _response(LEAF, T0 + timedelta(minutes=15)),
        _response(LEAF, T0 + timedelta(minutes=20)),
    ]

    assert _failures(events) == []


def test_unknown_and_skipped_neither_count_nor_reset():
    events = [
        _response(LEAF, T0),
        _response(LEAF, T0 + timedelta(minutes=5), result="unknown"),
        _response(LEAF, T0 + timedelta(minutes=10)),
        _response(LEAF, T0 + timedelta(minutes=15), result="skipped"),
        _response(LEAF, T0 + timedelta(minutes=20)),
    ]

    [failure] = _failures(events)

    assert failure.consecutive_failures == 3


def test_a_run_that_did_not_attempt_the_device_does_not_reset():
    events = [
        _response(LEAF, T0),
        _response(LEAF, T0 + timedelta(minutes=5)),
        _response(LEAF, T0 + timedelta(minutes=10), decision="undesired_only"),
        _response(LEAF, T0 + timedelta(minutes=15)),
    ]

    [failure] = _failures(events)

    assert failure.consecutive_failures == 3
    assert failure.last_failed_at == T0 + timedelta(minutes=15)


def test_devices_under_the_threshold_are_omitted():
    events = [_response(LEAF, T0), _response(LEAF, T0 + timedelta(minutes=5)), _response(SPINE, T0)]

    assert _failures(events) == []


def test_use_case_level_responses_are_not_device_repairs():
    events = [
        _wf(
            SCHEDULED,
            "DriftResponse",
            AuditEventType.DRIFT_RESPONSE,
            T0 + timedelta(minutes=i),
            target="dcfabric",
            payload={"mode": "remediate", "remediated": 1},
            actor="schedule:drift-response-dcfabric",
        )
        for i in range(3)
    ]

    assert _failures(events) == []


# =============================================================================
# Schedule pause details
# =============================================================================


def _schedule_change(at, change, *, actor="anton", target="dcfabric"):
    return _wf(
        "drift-response-dcfabric",
        "DriftSchedule",
        AuditEventType.SCHEDULE_CHANGED,
        at,
        target=target,
        payload={"change": change},
        actor=actor,
    )


def test_latest_pause_for_the_use_case():
    events = [
        _schedule_change(T0, "paused", actor="alice"),
        _schedule_change(T0 + timedelta(minutes=1), "resumed", actor="bob"),
        _schedule_change(T0 + timedelta(minutes=2), "paused", actor="carol"),
        _schedule_change(T0 + timedelta(minutes=3), "paused", actor="dave", target="campus"),
    ]

    assert latest_pause(events, use_case="dcfabric") == ("carol", T0 + timedelta(minutes=2))


def test_no_pause_recorded():
    assert latest_pause([], use_case="dcfabric") is None


# =============================================================================
# History series (T033, research R8)
# =============================================================================

H0 = datetime(2026, 5, 1, tzinfo=UTC)
# Six months of history with a 30-day gap in the middle.
GAP_START = H0 + timedelta(days=60)
GAP_END = GAP_START + timedelta(days=30)


def _scan_run(workflow_id: str, at: datetime, *, drifted: dict[UUID, list[str]], clean: int = 1, ok: bool = True):
    """A ScanDrift run: start, one record per drifted device, and its end."""
    events = [_wf(workflow_id, "ScanDrift", AuditEventType.WORKFLOW_STARTED, at, target="dcfabric")]
    for device_id, undesired in drifted.items():
        events.append(
            _scan(
                device_id,
                at + timedelta(seconds=1),
                status="drifted",
                paths=["/a", *undesired],
                undesired=undesired,
                workflow_id=workflow_id,
            )
        )
    end_payload = {"total": len(drifted) + clean, "clean": clean, "drifted": len(drifted), "errored": 0}
    events.append(
        _wf(
            workflow_id,
            "ScanDrift",
            AuditEventType.WORKFLOW_TERMINATED,
            at + timedelta(seconds=2),
            target="dcfabric",
            outcome="success" if ok else "failure",
            reason=WorkflowReason.SUCCEEDED if ok else WorkflowReason.INTENT_UNAVAILABLE,
            payload=end_payload if ok else {"error": "SoT down"},
        )
    )
    return events


def _history():
    """Daily scans for six months, none in the gap, with one drift spike."""
    events = []
    day = H0
    while day < H0 + timedelta(days=180):
        if not GAP_START <= day < GAP_END:
            drifted = {LEAF: ["/x", "/y"], SPINE: []} if day == H0 + timedelta(days=10) else {}
            events += _scan_run(f"scan-{day:%Y%m%d}", day + timedelta(hours=3), drifted=drifted)
        day += timedelta(days=1)
    return events


def test_drifted_devices_is_one_point_per_scan_with_no_points_in_the_gap():
    events = _history()

    series = project_series(events, SeriesName.DRIFTED_DEVICES, H0, H0 + timedelta(days=180), Bucket.DAY)

    assert series.bucket is None
    assert len(series.points) == 150
    assert not [p for p in series.points if GAP_START <= p.t < GAP_END]
    spike = [p for p in series.points if p.value]
    assert [(p.t, p.value) for p in spike] == [(H0 + timedelta(days=10, hours=3, seconds=2), 2)]
    assert series.first_event_at == H0 + timedelta(hours=3)


def test_undesired_paths_counts_the_scans_undesired_paths():
    events = _history()

    series = project_series(
        events, SeriesName.UNDESIRED_PATHS, H0 + timedelta(days=9), H0 + timedelta(days=12), Bucket.HOUR
    )

    assert [p.value for p in series.points] == [0, 2, 0]


def test_undesired_paths_is_unknown_for_a_scan_recorded_before_fr_012a():
    events = _scan_run("scan-old", H0, drifted={})
    events.append(
        _scan(LEAF, H0 + timedelta(seconds=1), status="drifted", paths=["/a"], undesired=None, workflow_id="scan-old")
    )

    [point] = project_series(events, SeriesName.UNDESIRED_PATHS, H0, H0 + timedelta(days=1), Bucket.HOUR).points

    assert point.value is None


def test_a_failed_scan_is_not_a_point():
    events = _scan_run("scan-failed", H0, drifted={}, ok=False)

    assert project_series(events, SeriesName.DRIFTED_DEVICES, H0, H0 + timedelta(days=1), Bucket.HOUR).points == []


def _deploy_end(at: datetime, *, ok: bool = True, device: UUID = LEAF):
    return _run(
        f"deploy-intent-{device}",
        "DeployIntent",
        at - timedelta(seconds=3),
        at,
        target=device,
        ok=ok,
        start_payload={"parent_workflow_id": None},
    )


def test_deploys_are_counted_per_bucket_by_outcome_with_null_for_empty_buckets():
    start = H0
    events = [
        *_deploy_end(start + timedelta(minutes=10)),
        *_deploy_end(start + timedelta(minutes=20), ok=False),
        *_deploy_end(start + timedelta(minutes=30)),
        *_scan_run("scan-2", start + timedelta(hours=2, minutes=5), drifted={}),
    ]

    series = project_series(events, SeriesName.DEPLOYS, start, start + timedelta(hours=3), Bucket.HOUR)

    assert series.bucket is Bucket.HOUR
    assert [(p.t, p.by_outcome) for p in series.points] == [
        (start, {"succeeded": 2, "failed": 1}),
        # Nothing ran: no data, not zero.
        (start + timedelta(hours=1), {"succeeded": None, "failed": None}),
        # A scan ran and no deploy did: a real zero.
        (start + timedelta(hours=2), {"succeeded": 0, "failed": 0}),
    ]


def test_repairs_are_counted_per_bucket_by_result():
    start = H0
    events = [
        *_scan_run("scan-r", start + timedelta(minutes=1), drifted={LEAF: []}),
        _response(LEAF, start + timedelta(minutes=2), result="succeeded"),
        _response(SPINE, start + timedelta(minutes=2), result="failed"),
        _response(LEAF, start + timedelta(minutes=3), result="unknown"),
        _response(LEAF, start + timedelta(minutes=4), decision="undesired_only"),
    ]

    [point] = project_series(events, SeriesName.REPAIRS, start, start + timedelta(hours=1), Bucket.HOUR).points

    assert point.by_outcome == {"succeeded": 1, "failed": 1}


def test_markers_for_reconciles_and_remediating_responses():
    events = [
        *_run("reconcile-1", "ReconcileDevices", H0 + timedelta(minutes=5), H0 + timedelta(minutes=6)),
        *_run(
            SCHEDULED,
            "DriftResponse",
            H0 + timedelta(minutes=10),
            H0 + timedelta(minutes=11),
            target="dcfabric",
            actor="schedule:drift-response-dcfabric",
            start_payload={"mode": "remediate"},
        ),
        *_run(
            "drift-response-report",
            "DriftResponse",
            H0 + timedelta(minutes=15),
            H0 + timedelta(minutes=16),
            target="dcfabric",
            actor="schedule:drift-response-dcfabric",
            start_payload={"mode": "report"},
        ),
        # Outside the range.
        *_run("reconcile-2", "ReconcileDevices", H0 + timedelta(days=2), H0 + timedelta(days=2, minutes=1)),
    ]

    series = project_series(events, SeriesName.DEPLOYS, H0, H0 + timedelta(hours=1), Bucket.HOUR)

    assert [(m.kind, m.workflow_id, m.trigger) for m in series.markers] == [
        ("reconcile", "reconcile-1", Trigger.OPERATOR),
        ("remediation", SCHEDULED, Trigger.SCHEDULE),
    ]
    assert series.markers[0].t == H0 + timedelta(minutes=5)


def test_bucket_edges_are_utc_aligned():
    start = datetime(2026, 5, 6, 10, 37, tzinfo=UTC)  # a Wednesday
    events = _deploy_end(start + timedelta(minutes=1))

    hourly = project_series(events, SeriesName.DEPLOYS, start, start + timedelta(hours=2), Bucket.HOUR)
    five = project_series(events, SeriesName.DEPLOYS, start, start + timedelta(minutes=10), Bucket.FIVE_MINUTES)
    daily = project_series(events, SeriesName.DEPLOYS, start, start + timedelta(days=1), Bucket.DAY)
    weekly = project_series(events, SeriesName.DEPLOYS, start, start + timedelta(days=1), Bucket.WEEK)

    assert hourly.points[0].t == datetime(2026, 5, 6, 10, tzinfo=UTC)
    assert five.points[0].t == datetime(2026, 5, 6, 10, 35, tzinfo=UTC)
    assert daily.points[0].t == datetime(2026, 5, 6, tzinfo=UTC)
    # Weeks start on Monday.
    assert weekly.points[0].t == datetime(2026, 5, 4, tzinfo=UTC)
    assert [p.t for p in hourly.points] == [datetime(2026, 5, 6, h, tzinfo=UTC) for h in (10, 11, 12)]


def test_more_than_2000_buckets_is_refused():
    with pytest.raises(ValueError, match="2,000"):
        project_series([], SeriesName.DEPLOYS, H0, H0 + timedelta(minutes=5 * 2001), Bucket.FIVE_MINUTES)
    assert project_series([], SeriesName.DEPLOYS, H0, H0 + timedelta(minutes=5 * 2000), Bucket.FIVE_MINUTES)


def test_empty_trail_has_no_first_event():
    series = project_series([], SeriesName.DRIFTED_DEVICES, H0, H0 + timedelta(hours=1), Bucket.HOUR)

    assert series.first_event_at is None
    assert series.points == []


# --- the four series of spec 015 (T001, research R5) --------------------------------

GONE = UUID("00000000-0000-0000-0000-000000000003")
INTENT = [IntentDevice(SPINE, "spine-01", "spine"), IntentDevice(LEAF, "leaf-01", "leaf")]


def _full_scan(workflow_id: str, at: datetime, results: dict[UUID, str], *, ok: bool = True) -> list[AuditEvent]:
    """A ScanDrift run with one record per device, as `scan_drift._audit_device`
    writes them: "c" for clean, "d" for drifted, "e" for an error."""
    events = [_wf(workflow_id, "ScanDrift", AuditEventType.WORKFLOW_STARTED, at, target="dcfabric")]
    for device_id, code in results.items():
        record_at = at + timedelta(seconds=1)
        if code == "c":
            events.append(_scan(device_id, record_at, workflow_id=workflow_id))
        elif code == "d":
            events.append(
                _scan(device_id, record_at, status="drifted", paths=["/a"], undesired=[], workflow_id=workflow_id)
            )
        else:
            events.append(_scan(device_id, record_at, status="error", error="collect failed", workflow_id=workflow_id))
    events.append(
        _wf(
            workflow_id,
            "ScanDrift",
            AuditEventType.WORKFLOW_TERMINATED,
            at + timedelta(seconds=2),
            target="dcfabric",
            outcome="success" if ok else "failure",
            reason=WorkflowReason.SUCCEEDED if ok else WorkflowReason.INTENT_UNAVAILABLE,
        )
    )
    return events


def _drift_arc() -> list[AuditEvent]:
    """Four hourly scans and a failed one. GONE has left intent.

    spine-01: clean, error, drifted, clean. leaf-01: drifted, drifted, clean,
    clean. GONE: drifted, drifted, clean.
    """
    return [
        *_full_scan("scan-1", H0, {SPINE: "c", LEAF: "d", GONE: "d"}),
        *_full_scan("scan-2", H0 + timedelta(hours=1), {SPINE: "e", LEAF: "d", GONE: "d"}),
        *_full_scan("scan-3", H0 + timedelta(hours=2), {SPINE: "d", LEAF: "c", GONE: "c"}),
        *_full_scan("scan-4", H0 + timedelta(hours=3), {SPINE: "c", LEAF: "c"}),
        *_full_scan("scan-5", H0 + timedelta(hours=4), {SPINE: "c", LEAF: "c"}, ok=False),
    ]


def _scan_ends(*hours: int) -> list[datetime]:
    return [H0 + timedelta(hours=hour, seconds=2) for hour in hours]


def _values(series) -> list[tuple[datetime, int | None]]:
    return [(point.t, point.value) for point in series.points]


def test_in_sync_devices_counts_devices_in_intent_that_each_scan_found_in_sync():
    series = project_series(
        _drift_arc(), SeriesName.IN_SYNC_DEVICES, H0, H0 + timedelta(hours=6), Bucket.HOUR, states=INTENT
    )

    assert series.bucket is None
    # A scan error is not in sync, GONE is never counted, and the failed scan is no point.
    assert _values(series) == list(zip(_scan_ends(0, 1, 2, 3), [1, 0, 1, 2], strict=True))


def test_open_drifts_follows_the_episodes_on_devices_in_intent():
    series = project_series(
        _drift_arc(), SeriesName.OPEN_DRIFTS, H0, H0 + timedelta(hours=6), Bucket.HOUR, states=INTENT
    )

    assert series.bucket is None
    # leaf-01's episode stays open through scan 2 and closes at scan 3, as
    # spine-01's opens there. spine-01's error at scan 2 opens nothing.
    assert _values(series) == list(zip(_scan_ends(0, 1, 2, 3), [1, 1, 1, 0], strict=True))


def test_open_drifts_counts_an_episode_opened_before_the_range():
    start = H0 + timedelta(hours=1)

    series = project_series(
        _drift_arc(), SeriesName.OPEN_DRIFTS, start, start + timedelta(hours=1), Bucket.HOUR, states=INTENT
    )

    assert _values(series) == [(_scan_ends(1)[0], 1)]


def test_with_the_sot_down_devices_in_intent_are_the_ones_last_named():
    """The degraded rule of `project_devices`: in intent means named by the last SoT read."""
    events = _drift_arc()
    end = H0 + timedelta(hours=6)

    in_sync = project_series(events, SeriesName.IN_SYNC_DEVICES, H0, end, Bucket.HOUR, names={LEAF: "leaf-01"})
    open_drifts = project_series(events, SeriesName.OPEN_DRIFTS, H0, end, Bucket.HOUR, names={LEAF: "leaf-01"})

    assert [value for _, value in _values(in_sync)] == [0, 0, 1, 1]
    assert [value for _, value in _values(open_drifts)] == [1, 1, 0, 0]


def test_with_nothing_known_about_intent_every_device_in_the_trail_counts():
    series = project_series(_drift_arc(), SeriesName.IN_SYNC_DEVICES, H0, H0 + timedelta(hours=6), Bucket.HOUR)

    assert [value for _, value in _values(series)] == [1, 0, 2, 2]


def test_repair_duration_is_one_point_per_closed_episode_at_its_close():
    series = project_series(
        _drift_arc(), SeriesName.REPAIR_DURATION, H0, H0 + timedelta(hours=6), Bucket.HOUR, states=INTENT
    )

    assert series.bucket is None
    closed_at = H0 + timedelta(hours=2, seconds=1)
    # Scan to scan: from the record that first saw the drift to the one that first saw it gone.
    assert _values(series) == [
        (closed_at, 7200),
        (closed_at, 7200),
        (H0 + timedelta(hours=3, seconds=1), 3600),
    ]


def test_repair_duration_keeps_only_episodes_closed_in_the_range():
    start = H0 + timedelta(hours=2, minutes=30)

    series = project_series(_drift_arc(), SeriesName.REPAIR_DURATION, start, start + timedelta(hours=1), Bucket.HOUR)

    assert _values(series) == [(H0 + timedelta(hours=3, seconds=1), 3600)]


@pytest.mark.parametrize(
    "name", [SeriesName.IN_SYNC_DEVICES, SeriesName.OPEN_DRIFTS, SeriesName.REPAIR_DURATION, SeriesName.RUNS]
)
def test_a_range_with_nothing_in_it_has_no_points(name):
    later = H0 + timedelta(days=1)

    series = project_series(_drift_arc(), name, later, later + timedelta(minutes=10), Bucket.FIVE_MINUTES)

    assert [point for point in series.points if point.value is not None] == []
    assert series.first_event_at == H0


def test_runs_are_counted_by_start_bucket_trigger_and_outcome():
    operator = {"parent_workflow_id": None}
    events = [
        # The first hour.
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            H0 + timedelta(minutes=10),
            H0 + timedelta(minutes=11),
            target=LEAF,
            start_payload=operator,
        ),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            H0 + timedelta(minutes=20),
            H0 + timedelta(minutes=21),
            target=LEAF,
            ok=False,
            start_payload=operator,
        ),
        *_run(
            SCHEDULED,
            "DriftResponse",
            H0 + timedelta(minutes=30),
            H0 + timedelta(minutes=33),
            target="dcfabric",
            start_payload={"mode": "report"},
        ),
        *_run(
            f"{SCHEDULED}-scan", "ScanDrift", H0 + timedelta(minutes=31), H0 + timedelta(minutes=32), target="dcfabric"
        ),
        # The second hour: one still open, one cancelled, one superseded by a
        # new start under its id, and one recorded before FR-016a.
        *_run("reconcile-1", "ReconcileDevices", H0 + timedelta(hours=1, minutes=5)),
        _wf("reconcile-2", "ReconcileDevices", AuditEventType.WORKFLOW_STARTED, H0 + timedelta(hours=1, minutes=30)),
        _wf("reconcile-2", "ReconcileDevices", AuditEventType.WORKFLOW_CANCELLED, H0 + timedelta(hours=1, minutes=31)),
        *_run(DEPLOY_LEAF, "DeployIntent", H0 + timedelta(hours=1, minutes=10), target=LEAF, start_payload=operator),
        *_run(
            DEPLOY_LEAF,
            "DeployIntent",
            H0 + timedelta(hours=1, minutes=20),
            H0 + timedelta(hours=1, minutes=21),
            target=LEAF,
            start_payload=operator,
        ),
        *_run(
            f"deploy-intent-{SPINE}",
            "DeployIntent",
            H0 + timedelta(hours=1, minutes=40),
            H0 + timedelta(hours=1, minutes=41),
            target=SPINE,
        ),
    ]

    series = project_series(events, SeriesName.RUNS, H0, H0 + timedelta(hours=3), Bucket.HOUR)

    assert series.bucket is Bucket.HOUR
    assert [(point.t, point.value, point.by_outcome) for point in series.points] == [
        (H0, 4, {"operator.succeeded": 1, "operator.failed": 1, "schedule.succeeded": 2}),
        (
            H0 + timedelta(hours=1),
            5,
            # Cancelled and superseded runs did not succeed: they count as failed.
            {"operator.running": 1, "operator.failed": 2, "operator.succeeded": 1, "unknown.succeeded": 1},
        ),
        # No run started: no data, not zero.
        (H0 + timedelta(hours=2), None, {}),
    ]


# --- the drift summary (spec 015 T006) ----------------------------------------------


def _summary(events, start=H0, end=H0 + timedelta(hours=6), **kwargs):
    kwargs.setdefault("states", INTENT)
    kwargs.setdefault("names", {GONE: "old-leaf"})
    return project_drift_summary(events, kwargs.pop("states"), kwargs.pop("names"), start, end, **kwargs)


def _rows(summary):
    return [(d.name, d.in_intent, d.episodes, d.open, d.drifted_s) for d in summary.devices]


def test_drift_summary_counts_each_devices_episodes_most_first_then_longest_then_name():
    summary = _summary(_drift_arc())

    assert (summary.start, summary.end) == (H0, H0 + timedelta(hours=6))
    assert _rows(summary) == [
        ("leaf-01", True, 1, 0, 7200),
        ("old-leaf", False, 1, 0, 7200),
        ("spine-01", True, 1, 0, 3600),
    ]


def test_drift_summary_clips_episodes_to_the_range_and_counts_the_open_ones_at_its_end():
    start, end = H0 + timedelta(hours=1), H0 + timedelta(hours=2, minutes=30)

    summary = _summary(_drift_arc(), start, end)

    # leaf-01 drifted before the range and closed in it; spine-01 opened at
    # 2 h and is open at the range's end, drifted scan to scan: one scan, 0 s.
    assert _rows(summary) == [
        ("leaf-01", True, 1, 0, 3601),
        ("old-leaf", False, 1, 0, 3601),
        ("spine-01", True, 1, 1, 0),
    ]


def test_drift_summary_leaves_out_devices_with_no_episode_in_the_range():
    later = H0 + timedelta(hours=3, minutes=30)

    assert _summary(_drift_arc(), later, later + timedelta(hours=2)).devices == []


def test_drift_summary_gives_the_most_paths_missing_and_undesired_in_the_range():
    events = [
        _scan(LEAF, H0, status="drifted", paths=["/a", "/b", "/c"], undesired=["/c"], workflow_id="s1"),
        _scan(LEAF, H0 + timedelta(hours=1), status="drifted", paths=["/a", "/u", "/v"], undesired=["/u", "/v"]),
        _scan(LEAF, H0 + timedelta(hours=2)),
    ]

    [leaf] = _summary(events).devices

    assert (leaf.most_missing, leaf.most_undesired) == (2, 2)


def test_drift_summary_undesired_is_unknown_for_scans_before_the_split():
    events = [
        _scan(LEAF, H0, status="drifted", paths=["/a", "/b"], undesired=None),
        _scan(LEAF, H0 + timedelta(hours=1)),
    ]

    [leaf] = _summary(events).devices

    assert (leaf.most_missing, leaf.most_undesired) == (0, None)


def test_drift_summary_refuses_a_range_over_the_timelines_limit():
    with pytest.raises(TimelineTooLongError):
        _summary(_drift_arc(), max_points=5)
    with pytest.raises(ValueError, match="before"):
        _summary(_drift_arc(), H0, H0)


# --- intent devices (spec 011 research R6) -----------------------------------------


def test_devices_project_the_same_from_intent_device_records(states):
    """Archive mode has names and roles but no DesiredState (spec 011 R13)."""
    events = [
        _scan(LEAF, T0, status="drifted", paths=["/a"], undesired=[]),
        _deploy(SPINE, T0 + timedelta(seconds=1)),
    ]
    records = [IntentDevice(id=s.device.id, name=s.device.name, role=s.device.role) for s in states]

    assert project_devices(events, records, {}) == project_devices(events, states, {})


def test_intent_devices_takes_desired_states_and_records_alike(states):
    records = intent_devices(states)

    assert records == [IntentDevice(LEAF, "leaf-01", "leaf"), IntentDevice(SPINE, "spine-01", "spine")]
    assert intent_devices(records) == records


def test_devices_sort_by_role_tier_then_natural_name():
    devices = [("leaf-10", "leaf"), ("leaf-2", "leaf"), ("spine-1", "spine")]
    states = [_state(uuid4(), name, role) for name, role in devices]

    assert [view.name for view in project_devices([], states, {})] == ["spine-1", "leaf-2", "leaf-10"]


# =============================================================================
# Health from the trail (spec 016 T027, contracts/telemetry.md)
# =============================================================================


def _health(
    device_id: UUID,
    t: datetime,
    after: str,
    before: str = "unknown",
    reasons: tuple[str, ...] = (),
    last_sample_at: datetime | None = None,
    name: str = "leaf-01",
) -> AuditEvent:
    return AuditEvent(
        event_id=uuid4(),
        workflow_id=f"telemetry:{name}",
        workflow_type="DeviceTelemetry",
        target_id=device_id,
        event_type=AuditEventType.HEALTH_CHANGED,
        payload={
            "before": before,
            "after": after,
            "reasons": [
                {"kind": "interface", "item": text.split()[0], "expected": "up", "actual": "down", "text": text}
                for text in reasons
            ],
            "last_sample_at": (last_sample_at or t).isoformat(),
        },
        timestamp=t,
        actor="worker",
    )


_DOWN = "ethernet-1/49 down (expected up)"


class TestLatestHealth:
    def test_a_device_with_no_health_event_has_none(self):
        views = _by_name(project_devices([_scan(LEAF, T0)], [_state(LEAF, "leaf-01", "leaf")], {}))
        assert views["leaf-01"].health is None

    def test_the_latest_event_gives_the_devices_health(self):
        from snapl_observability.models import DeviceHealthState

        events = [
            _scan(LEAF, T0),
            _health(LEAF, T0 + timedelta(minutes=1), "healthy"),
            _health(LEAF, T0 + timedelta(minutes=5), "unhealthy", "healthy", (_DOWN,), T0 + timedelta(minutes=4)),
        ]
        view = _by_name(project_devices(events, [_state(LEAF, "leaf-01", "leaf")], {}))["leaf-01"]

        assert view.health is not None
        assert view.health.state is DeviceHealthState.UNHEALTHY
        assert [r.text for r in view.health.reasons] == [_DOWN]
        assert view.health.reasons[0].kind == "interface"
        assert view.health.since == T0 + timedelta(minutes=5)
        assert view.health.last_sample_at == T0 + timedelta(minutes=4)

    def test_health_never_changes_the_drift_fields(self):
        """FR-010."""
        scans = [_scan(LEAF, T0, status="drifted", paths=["/a"])]
        states = [_state(LEAF, "leaf-01", "leaf")]
        without = project_devices(scans, states, {})
        with_health = project_devices([*scans, _health(LEAF, T0, "unhealthy", reasons=(_DOWN,))], states, {})

        assert [v.model_dump(exclude={"health"}) for v in with_health] == [
            v.model_dump(exclude={"health"}) for v in without
        ]
        assert with_health[0].health is not None

    def test_a_health_event_does_not_add_a_device_to_the_degraded_list(self):
        other = uuid4()
        views = project_devices([_scan(LEAF, T0), _health(other, T0, "healthy")], None, {LEAF: "leaf-01"})
        assert [v.name for v in views] == ["leaf-01"]


class TestProjectHealth:
    START = T0
    END = T0 + timedelta(hours=24)

    def _project(self, events, *, start=None, end=None, states=None, **kw):
        from snapl_presentation.dashboard.projections import project_health

        return project_health(
            events,
            [_state(LEAF, "leaf-01", "leaf"), _state(SPINE, "spine-01", "spine")] if states is None else states,
            {},
            start or self.START,
            end or self.END,
            **kw,
        )

    def test_devices_in_intent_by_name_with_their_current_health(self):
        health = self._project([_health(LEAF, T0 + timedelta(hours=1), "healthy")])

        assert [(d.name, d.device_id) for d in health.devices] == [("leaf-01", LEAF), ("spine-01", SPINE)]
        assert health.devices[0].current is not None
        assert health.devices[0].current.state == "healthy"
        assert health.devices[1].current is None
        assert health.first_event_at == T0 + timedelta(hours=1)
        assert (health.start, health.end) == (self.START, self.END)

    def test_an_episode_opens_on_unhealthy_and_closes_on_healthy(self):
        events = [
            _health(LEAF, T0 + timedelta(hours=1), "healthy"),
            _health(LEAF, T0 + timedelta(hours=2), "unhealthy", "healthy", (_DOWN,)),
            _health(LEAF, T0 + timedelta(hours=3), "healthy", "unhealthy"),
        ]
        [episode] = self._project(events).devices[0].episodes

        assert episode.opened_at == T0 + timedelta(hours=2)
        assert episode.closed_at == T0 + timedelta(hours=3)
        assert episode.duration_s == 3600
        assert [r.text for r in episode.reasons] == [_DOWN]

    def test_unknown_closes_an_episode_and_opens_none(self):
        events = [
            _health(LEAF, T0 + timedelta(hours=2), "unhealthy", reasons=(_DOWN,)),
            _health(LEAF, T0 + timedelta(hours=3), "unknown", "unhealthy"),
            _health(LEAF, T0 + timedelta(hours=4), "healthy", "unknown"),
        ]
        [episode] = self._project(events).devices[0].episodes
        assert episode.closed_at == T0 + timedelta(hours=3)

    def test_an_episode_keeps_the_reasons_it_opened_with(self):
        second = "BGP 10.10.1.0 idle (expected established)"
        events = [
            _health(LEAF, T0 + timedelta(hours=2), "unhealthy", reasons=(_DOWN,)),
            _health(LEAF, T0 + timedelta(hours=2, minutes=1), "unhealthy", "unhealthy", (_DOWN, second)),
        ]
        [episode] = self._project(events).devices[0].episodes
        assert [r.text for r in episode.reasons] == [_DOWN]
        assert (episode.closed_at, episode.duration_s) == (None, None)

    def test_an_episode_still_open_at_the_end_is_open(self):
        events = [
            _health(LEAF, T0 + timedelta(hours=2), "unhealthy", reasons=(_DOWN,)),
            _health(LEAF, T0 + timedelta(hours=30), "healthy", "unhealthy"),  # after the end: not used
        ]
        health = self._project(events)
        [episode] = health.devices[0].episodes
        assert episode.closed_at is None
        assert health.devices[0].current is not None
        assert health.devices[0].current.state == "unhealthy"

    def test_episodes_are_those_overlapping_the_range(self):
        events = [
            _health(LEAF, T0 - timedelta(hours=5), "unhealthy", reasons=(_DOWN,)),
            _health(LEAF, T0 - timedelta(hours=4), "healthy", "unhealthy"),  # before the range
            _health(LEAF, T0 - timedelta(hours=1), "unhealthy", "healthy", (_DOWN,)),
            _health(LEAF, T0 + timedelta(hours=1), "healthy", "unhealthy"),  # overlaps the start
            _health(LEAF, T0 + timedelta(hours=2), "unhealthy", "healthy", (_DOWN,)),  # inside, still open
        ]
        episodes = self._project(events).devices[0].episodes
        assert [e.opened_at for e in episodes] == [T0 - timedelta(hours=1), T0 + timedelta(hours=2)]

    def test_start_must_be_before_end(self):
        with pytest.raises(ValueError, match="start must be before end"):
            self._project([], start=T0, end=T0)

    def test_too_many_events_in_the_range_is_refused(self):
        events = [_health(LEAF, T0 + timedelta(minutes=m), "healthy" if m % 2 else "unknown") for m in range(5)]
        with pytest.raises(TimelineTooLongError, match="5 health events"):
            self._project(events, max_events=4)

    def test_with_the_sot_down_devices_come_from_the_trail(self):
        from snapl_presentation.dashboard.projections import project_health

        health = project_health(
            [_health(LEAF, T0 + timedelta(hours=1), "healthy")], None, {LEAF: "leaf-01"}, self.START, self.END
        )
        assert [d.name for d in health.devices] == ["leaf-01"]


class TestHealthLeavesEveryProjectionAlone:
    """SC-007: the captured trail answers the same with health events interleaved."""

    async def test_every_existing_projection_answers_the_same(self):
        from snapl_presentation.dashboard.projections import (
            project_steps,
            project_timeline,
            run_events,
        )
        from tests.unit.test_presentation.dashboard_fakes import ARC, arc_events, arc_states

        events = await arc_events()
        states = arc_states()
        first = min(e.timestamp for e in events)
        last = max(e.timestamp for e in events)
        start, end = first - timedelta(hours=1), last + timedelta(hours=1)
        step = (last - first) / 40
        health: list[AuditEvent] = []
        for i in range(40):
            for name, (_, device_id) in ARC.items():
                after = ("healthy", "unhealthy", "unknown")[(i + len(name)) % 3]
                health.append(_health(device_id, first + step * i, after, reasons=(_DOWN,), name=name))
        # The worker records health from before the first scan: no first_event_at may move.
        spine = ARC["spine-01"][1]
        health.append(_health(spine, first - timedelta(minutes=30), "healthy", name="spine-01"))
        mixed = sorted([*events, *health], key=lambda e: e.timestamp)
        names = {device_id: name for name, (_, device_id) in ARC.items()}

        def devices(trail):
            return [v.model_dump(exclude={"health"}) for v in project_devices(trail, states, names)]

        def runs(trail):
            return project_runs(trail, set(), end, names=names, ui_address=UI, namespace="default", limit=500)

        def degraded(trail):
            return [v.model_dump(exclude={"health"}) for v in project_devices(trail, None, names)]

        assert devices(mixed) == devices(events)
        assert degraded(mixed) == degraded(events)
        assert runs(mixed) == runs(events)
        for run in runs(events):
            assert project_steps(run, run_events(mixed, run.workflow_id, run.started_at)) == project_steps(
                run, run_events(events, run.workflow_id, run.started_at)
            )
        assert project_timeline(mixed, states, names, start, end) == project_timeline(events, states, names, start, end)
        assert project_drift_summary(mixed, states, names, start, end) == project_drift_summary(
            events, states, names, start, end
        )
        for series in SeriesName:
            for bucket in (Bucket.HOUR, Bucket.DAY):
                assert project_series(mixed, series, start, end, bucket, states=states, names=names) == project_series(
                    events, series, start, end, bucket, states=states, names=names
                ), (series, bucket)


# --- removals (spec 013 T042 to T045, research R10) ---------------------------------

REMOVE_LEAF = f"remove-config-{LEAF}"
_PORT = "/interface[name=ethernet-1/7]"
_NEIGHBOR = "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=192.0.2.0]"
_POLICY = "/routing-policy/policy[name=c-probe]"


def _removal(start, end=None, *, reason=WorkflowReason.SUCCEEDED, payload=None, device=LEAF):
    """A RemoveConfig run as ``workflows/removal.py`` writes it: actor and confirmed paths on the start."""
    workflow_id = f"remove-config-{device}"
    events = [
        _wf(
            workflow_id,
            "RemoveConfig",
            AuditEventType.WORKFLOW_STARTED,
            start,
            target=device,
            payload={"confirmed_paths": [_PORT, _NEIGHBOR]},
            actor="anton",
        )
    ]
    if end is not None:
        events.append(
            _wf(
                workflow_id,
                "RemoveConfig",
                AuditEventType.WORKFLOW_TERMINATED,
                end,
                target=device,
                outcome="success" if reason is WorkflowReason.SUCCEEDED else "failure",
                reason=reason,
                payload=payload,
            )
        )
    return events


_VERIFIED = {
    "deleted_paths": [_PORT, _NEIGHBOR],
    "device_response": "{'timestamp': 1}",
    "gone": [_PORT, _NEIGHBOR],
    "remaining": [],
    "new_forward": [],
    "still_refused": [f"{_POLICY}/default_action"],
    "detail": None,
}


def _preview(at, *, device=LEAF, ok=True, plan=(_PORT,), refused=(_POLICY,), suffix="a"):
    workflow_id = f"plan-removal-{device}-{suffix}"
    return [
        _wf(workflow_id, "PlanRemoval", AuditEventType.WORKFLOW_STARTED, at, target=device),
        _wf(
            workflow_id,
            "PlanRemoval",
            AuditEventType.WORKFLOW_TERMINATED,
            at + timedelta(seconds=2),
            target=device,
            outcome="success" if ok else "failure",
            reason=WorkflowReason.SUCCEEDED if ok else WorkflowReason.COLLECT_FAILED,
            payload={"plan_paths": list(plan), "refused_paths": list(refused)} if ok else {"detail": "timeout"},
        ),
    ]


class TestRemovalRuns:
    def test_removals_and_previews_are_operator_runs(self):
        events = [*_preview(T0), *_removal(T0 + timedelta(minutes=1), T0 + timedelta(minutes=2), payload=_VERIFIED)]

        runs = _runs(events)

        assert [(r.workflow_type, r.trigger, r.target) for r in runs] == [
            ("RemoveConfig", Trigger.OPERATOR, "leaf-01"),
            ("PlanRemoval", Trigger.OPERATOR, "leaf-01"),
        ]
        assert runs[0].actor == "anton"

    def test_the_type_filter_selects_only_removals(self):
        events = [
            *_preview(T0),
            *_removal(T0 + timedelta(minutes=1), T0 + timedelta(minutes=2), payload=_VERIFIED),
            *_run(DEPLOY_LEAF, "DeployIntent", T0 + timedelta(minutes=3), T0 + timedelta(minutes=4), target=LEAF),
        ]

        removals = _runs(events, filters=RunFilters(workflow_types=frozenset({"RemoveConfig"})))

        assert [r.workflow_id for r in removals] == [REMOVE_LEAF]


class TestRemoveCommand:
    @pytest.mark.parametrize(
        ("paths", "undesired", "command"),
        [
            (["/x"], ["/x"], "snapl remove leaf-01"),
            (["/a", "/x"], ["/x"], "snapl remove leaf-01"),
            (["/a"], [], None),
            (["/a"], None, None),
        ],
        ids=["undesired", "missing-and-undesired", "missing", "unclassified"],
    )
    def test_only_a_device_with_undesired_config_gets_it(self, states, paths, undesired, command):
        event = _scan(LEAF, T0, status="drifted", paths=paths, undesired=undesired)

        assert _by_name(project_devices([event], states, {}))["leaf-01"].remove_command == command

    def test_in_sync_and_errored_devices_have_none(self, states):
        events = [_scan(LEAF, T0), _scan(SPINE, T0, error="timeout")]

        views = _by_name(project_devices(events, states, {}))

        assert views["leaf-01"].remove_command is None
        assert views["spine-01"].remove_command is None

    def test_the_note_no_longer_says_removal_is_unavailable(self):
        from snapl_presentation.dashboard.projections import UNDESIRED_NOTE

        assert "not removed automatically" not in UNDESIRED_NOTE
        assert "#65" not in UNDESIRED_NOTE
        assert "snapl remove" in UNDESIRED_NOTE


class TestAclRemovalDetail:
    """Spec 008 T063: an ACL removal projects like any other, through the same fields."""

    _ENTRY = "/acl/acl-filter[name=ot-ingress][type=ipv4]/entry[sequence-id=5]"
    _BINDING = "/acl/interface[interface-id=ethernet-1/2.0]"

    def _run(self, reason, payload):
        workflow_id = "remove-config-site-edge-01"
        events = [
            _wf(
                workflow_id,
                "RemoveConfig",
                AuditEventType.WORKFLOW_STARTED,
                T0,
                target="site-edge-01",
                payload={"confirmed_paths": [self._ENTRY, self._BINDING]},
                actor="anton",
            ),
            _wf(
                workflow_id,
                "RemoveConfig",
                AuditEventType.WORKFLOW_TERMINATED,
                T0 + timedelta(seconds=5),
                target="site-edge-01",
                outcome="success" if reason is WorkflowReason.SUCCEEDED else "failure",
                reason=reason,
                payload=payload,
            ),
        ]
        (run,) = _runs(events, filters=RunFilters(workflow_types=frozenset({"RemoveConfig"})))
        return run.removal

    def test_a_verified_acl_removal(self):
        both = [self._ENTRY, self._BINDING]
        payload = {
            "deleted_paths": both,
            "device_response": "{'timestamp': 1}",
            "gone": both,
            "remaining": [],
            "new_forward": [],
            "still_refused": [],
            "detail": None,
        }
        removal = self._run(WorkflowReason.SUCCEEDED, payload)
        assert removal.confirmed_paths == both
        assert removal.deleted_paths == both
        assert removal.gone == both
        assert removal.reason == "succeeded"

    def test_a_changed_plan_deleted_nothing(self):
        """The page's NOTHING_WRITTEN line keys on the reason alone, so ACLs need no new line."""
        payload = {"plan_paths": [self._ENTRY], "device_response": None, "detail": "site-edge-01 changed"}
        removal = self._run(WorkflowReason.PLAN_CHANGED, payload)
        assert (removal.reason, removal.deleted_paths, removal.plan_paths) == ("plan_changed", [], [self._ENTRY])


class TestRemovalDetail:
    def _view(self, events):
        (run,) = _runs(events, filters=RunFilters(workflow_types=frozenset({"RemoveConfig"})))
        return run.removal

    def test_a_verified_removal(self):
        removal = self._view(_removal(T0, T0 + timedelta(seconds=5), payload=_VERIFIED))

        assert removal is not None
        assert removal.actor == "anton"
        assert removal.confirmed_paths == [_PORT, _NEIGHBOR]
        assert removal.deleted_paths == [_PORT, _NEIGHBOR]
        assert removal.device_response == "{'timestamp': 1}"
        assert removal.gone == [_PORT, _NEIGHBOR]
        assert removal.remaining == []
        assert removal.new_forward == []
        assert removal.still_refused == [f"{_POLICY}/default_action"]
        assert removal.reason == "succeeded"
        assert removal.detail is None

    def test_a_changed_plan_deleted_nothing_and_shows_the_new_plan(self):
        payload = {"plan_paths": [_PORT], "device_response": None, "detail": "leaf-01 changed since the preview"}

        removal = self._view(
            _removal(T0, T0 + timedelta(seconds=5), reason=WorkflowReason.PLAN_CHANGED, payload=payload)
        )

        assert removal.reason == "plan_changed"
        assert removal.deleted_paths == []
        assert removal.plan_paths == [_PORT]
        assert removal.detail == "leaf-01 changed since the preview"

    def test_a_rejection_keeps_the_devices_text(self):
        text = "[FailedPrecondition] subinterface ethernet-1/7.0 not found"
        payload = {"deleted_paths": [], "device_response": None, "detail": text}

        removal = self._view(
            _removal(T0, T0 + timedelta(seconds=5), reason=WorkflowReason.REMOVE_FAILED, payload=payload)
        )

        assert (removal.reason, removal.detail, removal.deleted_paths) == ("remove_failed", text, [])

    def test_a_removal_in_flight_has_only_its_start(self):
        removal = self._view(_removal(T0))

        assert removal.actor == "anton"
        assert removal.confirmed_paths == [_PORT, _NEIGHBOR]
        assert removal.reason is None
        assert removal.deleted_paths == []
        assert removal.device_response is None

    def test_other_runs_have_no_removal(self):
        events = [*_run(DEPLOY_LEAF, "DeployIntent", T0, T0 + timedelta(minutes=1), target=LEAF), *_preview(T0)]

        assert all(run.removal is None for run in _runs(events))


class TestLatestPreview:
    def test_is_the_latest_successful_preview_of_the_device(self, states):
        events = [
            _scan(LEAF, T0, status="drifted", paths=["/x"], undesired=["/x"]),
            *_preview(T0 + timedelta(minutes=1), plan=(_PORT, _NEIGHBOR), suffix="a"),
            *_preview(T0 + timedelta(minutes=2), plan=(_PORT,), refused=(_POLICY,), suffix="b"),
            *_preview(T0 + timedelta(minutes=3), ok=False, suffix="c"),
            *_preview(T0 + timedelta(minutes=4), device=SPINE, suffix="d"),
        ]

        leaf = _by_name(project_devices(events, states, {}))["leaf-01"]

        preview = leaf.last_removal_preview
        assert preview is not None
        assert preview.at == T0 + timedelta(minutes=2, seconds=2)
        assert preview.workflow_id == f"plan-removal-{LEAF}-b"
        assert preview.plan_paths == [_PORT]
        assert preview.refused_paths == [_POLICY]

    def test_a_device_never_previewed_has_none(self, states):
        leaf = _by_name(project_devices([_scan(LEAF, T0)], states, {}))["leaf-01"]

        assert leaf.last_removal_preview is None

    def test_it_respects_the_as_of_time(self, states):
        from snapl_presentation.dashboard.projections import events_until

        events = [
            _scan(LEAF, T0),
            *_preview(T0 + timedelta(minutes=1), suffix="a"),
            *_preview(T0 + timedelta(minutes=5), plan=(_NEIGHBOR,), suffix="b"),
        ]

        leaf = _by_name(project_devices(events_until(events, T0 + timedelta(minutes=3)), states, {}))["leaf-01"]

        assert leaf.last_removal_preview.workflow_id == f"plan-removal-{LEAF}-a"

    def test_a_preview_never_counts_as_a_scan_or_a_deploy(self, states):
        leaf = _by_name(project_devices(_preview(T0), states, {}))["leaf-01"]

        assert leaf.drift_state is DriftState.NEVER_SCANNED
        assert leaf.last_deploy is None


class TestLiveRemovalTrail:
    """Spec 013 T039 and T053: the three RemoveConfig runs recorded on the lab's leaf-04
    on 2026-11-26 (evidence.md, US2), as `snapl audit --json` read them back."""

    LEAF_04 = UUID("18e67b75-bdcd-e7ea-371e-c51b22443f1d")

    def _runs(self):
        trail = Path(__file__).parent / "fixtures" / "remove_config_leaf04_trail.json"
        # The audit log reads target_id back as a UUID; JSON leaves it a string.
        events = [
            AuditEvent.model_validate({**event, "target_id": UUID(event["target_id"])})
            for event in json.loads(trail.read_text())
        ]
        return project_runs(
            events,
            set(),
            datetime(2026, 11, 26, 9, 0, tzinfo=UTC),
            names={self.LEAF_04: "leaf-04"},
            ui_address=UI,
            namespace="default",
            filters=RunFilters(workflow_types=frozenset({"RemoveConfig"})),
        )

    def test_each_run_shows_who_confirmed_it_and_how_it_ended(self):
        runs = self._runs()

        assert [(run.target, run.state, run.removal.reason) for run in runs] == [
            ("leaf-04", RunState.SUCCEEDED, "succeeded"),
            ("leaf-04", RunState.SUCCEEDED, "succeeded"),
            ("leaf-04", RunState.FAILED, "plan_changed"),
        ]
        assert {run.removal.actor for run in runs} == {"anton"}

    def test_a_verified_removal_deleted_what_was_confirmed_and_the_scan_after_agrees(self):
        port_and_binding, four, _ = self._runs()

        for run in (port_and_binding, four):
            removal = run.removal
            assert removal.deleted_paths == removal.confirmed_paths == removal.gone
            assert removal.remaining == removal.new_forward == removal.still_refused == []
            assert removal.device_response.count("'op': 'DELETE'") == len(removal.deleted_paths)
        assert port_and_binding.removal.deleted_paths == [
            "/interface[name=ethernet-1/7]",
            "/network-instance[name=default]/interface[name=ethernet-1/7.0]",
        ]

    def test_the_device_changing_at_the_prompt_wrote_nothing_and_shows_the_new_plan(self):
        *_, changed = self._runs()

        assert len(changed.removal.confirmed_paths) == 3
        assert changed.removal.deleted_paths == []
        assert "/interface[name=ethernet-1/8]" in changed.removal.plan_paths
        assert len(changed.removal.plan_paths) == 4
