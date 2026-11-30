"""Worker entry point — wire concrete downstream blocks and run the Temporal worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

from temporalio.client import Client
from temporalio.common import MetricMeter
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker

from snapl_collector.gnmi.collector import GnmiCollector
from snapl_executor.gnmi.executor import GnmiExecutor
from snapl_intent.infrahub.client import build_client as build_infrahub_client
from snapl_intent.infrahub.store import InfrahubIntentStore
from snapl_observability.audit import BoundedAuditLog
from snapl_observability.events import EventBus
from snapl_observability.models import EventType, ObservabilityEvent
from snapl_observability.structural.diff import removal_protected_names
from snapl_observability.structural.observer import StructuralObserver
from snapl_orchestrator.activities import Activities, set_activities
from snapl_orchestrator.activities.audit import record_audit_event
from snapl_orchestrator.activities.collector import collect_drift_state
from snapl_orchestrator.activities.executor import apply_config, dry_run_remove, remove_config
from snapl_orchestrator.activities.intent import (
    fetch_desired_state,
    fetch_devices_for_use_case,
)
from snapl_orchestrator.activities.observability import detect_drift, plan_removal
from snapl_orchestrator.activities.schedule import stand_down_schedule
from snapl_orchestrator.activities.workflows import deploy_in_flight
from snapl_orchestrator.audit.sqlite import SqliteAuditLog
from snapl_orchestrator.exceptions import OrchestratorConfigError
from snapl_orchestrator.telemetry import TelemetryRunner
from snapl_orchestrator.worker.client import DEFAULT_NAMESPACE, DEFAULT_TEMPORAL_HOST
from snapl_orchestrator.worker.metrics import build_runtime, metrics_settings_from_env
from snapl_orchestrator.worker.sandbox import build_workflow_runner
from snapl_orchestrator.workflows.deploy_intent import DeployIntentWorkflow
from snapl_orchestrator.workflows.drift_response import DriftResponseWorkflow
from snapl_orchestrator.workflows.reconcile_devices import ReconcileDevicesWorkflow
from snapl_orchestrator.workflows.removal import PlanRemovalWorkflow, RemoveConfigWorkflow
from snapl_orchestrator.workflows.scan_drift import ScanDriftWorkflow

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_AUDIT_DB", "DEFAULT_NAMESPACE", "DEFAULT_TASK_QUEUE", "DEFAULT_TEMPORAL_HOST", "run_worker"]

# Connection defaults live in worker.client (importable without pulling in
# every workflow) and are re-exported here, so the demo tasks (#97), the CLI
# (#63) and this module can never disagree about where the cluster is.
DEFAULT_TASK_QUEUE = "snapl-orchestrator"
DEFAULT_AUDIT_DB = "./snapl-audit.sqlite"


async def run_worker(*, activities: Activities | None = None) -> None:
    """Bootstrap the Temporal worker.

    Args:
        activities: Pre-built Activities container. When None, the worker
            reads env vars and constructs concrete downstream blocks. Tests
            pass their own container with mocks/stubs.

    Env vars (when activities is None):
        TEMPORAL_HOST           — frontend gRPC endpoint (default localhost:18033)
        TEMPORAL_NAMESPACE      — Temporal namespace (default 'default')
        TEMPORAL_TASK_QUEUE     — task queue (default 'snapl-orchestrator')
        SNAPL_AUDIT_DB          — SQLite path for the durable audit log
        INFRAHUB_ADDRESS        — Source of Truth address (default: the intent
                                  client's DEFAULT_ADDRESS, http://localhost:18000)
        INFRAHUB_API_TOKEN      — required
        SRLINUX_USERNAME        — gNMI username (default 'admin')
        SRLINUX_PASSWORD        — required
        SRLINUX_PORT            — gNMI port (default 57400)
        SRLINUX_INSECURE        — plaintext gNMI (default 'true'; set 'false' for TLS)

    Env vars (always):
        WORKER_METRICS_PORT     — Prometheus endpoint port (default 18091; 'off' disables)
        WORKER_METRICS_BIND     — its bind address (default 127.0.0.1)
        SNAPL_TELEMETRY         — 'off' starts no device telemetry (spec 016); anything
                                  else, or unset, streams the devices below
        SNAPL_TELEMETRY_USE_CASE — the one use case whose devices telemetry streams;
                                  unset or blank, every use case's (spec 008 FR-019)
    """
    temporal_host = os.environ.get("TEMPORAL_HOST", DEFAULT_TEMPORAL_HOST)
    namespace = os.environ.get("TEMPORAL_NAMESPACE", DEFAULT_NAMESPACE)
    task_queue = os.environ.get("TEMPORAL_TASK_QUEUE", DEFAULT_TASK_QUEUE)
    audit_db = os.environ.get("SNAPL_AUDIT_DB", DEFAULT_AUDIT_DB)

    if activities is None:
        activities = await _build_default_activities(audit_db=audit_db)

    set_activities(activities)

    # Before connecting: the runtime is fixed for the client's lifetime, and a
    # taken port fails here, at construction (spec 012 R3). None keeps the
    # SDK's default runtime, so the worker runs without metrics (FR-002).
    metrics = metrics_settings_from_env()
    runtime = build_runtime(port=metrics.port, bind=metrics.bind)
    if runtime is not None:
        logger.info("metrics: %s", metrics.url)
    elif metrics.port == "off":
        logger.info("metrics off: WORKER_METRICS_PORT=off")

    client = await Client.connect(
        temporal_host,
        namespace=namespace,
        data_converter=pydantic_data_converter,
        runtime=runtime,
    )

    worker = Worker(
        client,
        task_queue=task_queue,
        workflow_runner=build_workflow_runner(),
        workflows=[
            DeployIntentWorkflow,
            ScanDriftWorkflow,
            ReconcileDevicesWorkflow,
            # Started only by drift schedules; the worker never creates one (009 FR-009).
            DriftResponseWorkflow,
            # Started only by `snapl remove`; a schedule never starts either (spec 013 FR-012).
            PlanRemovalWorkflow,
            RemoveConfigWorkflow,
        ],
        activities=[
            fetch_desired_state,
            fetch_devices_for_use_case,
            apply_config,
            collect_drift_state,
            detect_drift,
            record_audit_event,
            stand_down_schedule,
            plan_removal,
            dry_run_remove,
            remove_config,
            deploy_in_flight,
        ],
    )

    logger.info(
        "snapl-orchestrator worker starting: host=%s namespace=%s task_queue=%s audit_db=%s",
        temporal_host,
        namespace,
        task_queue,
        audit_db,
    )

    # Device telemetry runs beside the Temporal worker, in this process, with the
    # same blocks and the one audit writer (spec 016 R3). Without a metrics
    # runtime the figures go to a no-op meter; health is still recorded.
    telemetry: asyncio.Task[None] | None = None
    if telemetry_enabled():
        use_case = telemetry_use_case()
        if use_case is None:
            logger.info("telemetry: streaming every use case")
        else:
            logger.info("telemetry: streaming use case %s", use_case)
        runner = TelemetryRunner(
            intent_store=activities.intent_store,
            collector=activities.collector,
            observer=activities.observer,
            audit_log=activities.audit_log,
            meter=runtime.metric_meter if runtime is not None else MetricMeter.noop,
            use_case=use_case,
        )
        telemetry = asyncio.create_task(_run_telemetry(runner), name="snapl-telemetry")
    else:
        logger.info("telemetry off: SNAPL_TELEMETRY=off")
    try:
        await worker.run()
    finally:
        if telemetry is not None:
            telemetry.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await telemetry


def telemetry_enabled() -> bool:
    """Device telemetry runs unless ``SNAPL_TELEMETRY`` is ``off``."""
    return os.environ.get("SNAPL_TELEMETRY", "").strip().lower() != "off"


def telemetry_use_case() -> str | None:
    """The one use case telemetry streams, from ``SNAPL_TELEMETRY_USE_CASE``; ``None`` for every use case.

    One worker streams the devices of every use case in intent (spec 008 FR-019).
    Setting the variable narrows it to one, for a worker that serves one lab.
    """
    return os.environ.get("SNAPL_TELEMETRY_USE_CASE", "").strip() or None


async def _run_telemetry(runner: TelemetryRunner) -> None:
    """Run the telemetry runner; a failure is logged and never stops the worker (FR-003)."""
    try:
        await runner.run()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("telemetry runner stopped; the worker carries on without device telemetry")


async def _build_default_activities(*, audit_db: str) -> Activities:
    """Build the concrete Activities container from env-driven configuration."""
    # Lazy imports keep this module testable without the full downstream stack.
    audit_log = SqliteAuditLog(database_url=audit_db)
    await audit_log.initialize()

    try:
        intent_store = _build_intent_store()
        executor = _build_executor()
        collector = _build_collector()
        observer = _build_observer()
    except Exception as exc:
        raise OrchestratorConfigError(f"failed to bootstrap downstream blocks: {exc}") from exc

    return Activities(
        intent_store=intent_store,
        executor=executor,
        collector=collector,
        observer=observer,
        audit_log=audit_log,
    )


def _build_intent_store():
    token = os.environ.get("INFRAHUB_API_TOKEN")
    if not token:
        raise OrchestratorConfigError("INFRAHUB_API_TOKEN is required")
    # No worker-level address default: build_client resolves INFRAHUB_ADDRESS
    # itself and falls back to the intent client's DEFAULT_ADDRESS, so there is
    # a single source of truth for where the SoT lives (#61).
    client = build_infrahub_client(api_token=token)
    return InfrahubIntentStore(client=client)


def _srlinux_conn_env() -> dict:
    """Shared gNMI connection settings for the executor and collector builders."""
    password = os.environ.get("SRLINUX_PASSWORD")
    if not password:
        raise OrchestratorConfigError("SRLINUX_PASSWORD is required")
    raw_port = os.environ.get("SRLINUX_PORT", "57400")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise OrchestratorConfigError(f"SRLINUX_PORT must be an integer, got {raw_port!r}") from exc
    insecure = os.environ.get("SRLINUX_INSECURE", "true").strip().lower() not in ("false", "0", "no")
    return {
        "username": os.environ.get("SRLINUX_USERNAME", "admin"),
        "password": password,
        "port": port,
        "insecure": insecure,
    }


def _build_executor():
    # No fixed host: the executor resolves the dial target per device
    # (lab_node_name, then management_address). The protected names are the
    # drift field map's own: interfaces and, since spec 008, the factory ACL
    # filter. So detection, planning and the executor's delete guard can never
    # disagree (spec 013 FR-004, research R5). The parameter keeps its spec 013
    # name; it now holds filter names too.
    return GnmiExecutor(**_srlinux_conn_env(), protected_interfaces=removal_protected_names())


def _build_collector():
    return GnmiCollector(**_srlinux_conn_env())


def _log_drift_event(event: ObservabilityEvent) -> None:
    """Structured-log handler for drift events — the worker's minimal real
    subscriber, so the notification surface is exercised in production (#67)."""
    if event.event_type is EventType.STATE_CLEAN:
        logger.info("drift check clean: device=%s", event.device_name)
    else:
        logger.warning(
            "drift event %s: device=%s items=%d error=%s",
            event.event_type.value,
            event.device_name,
            len(event.report.items),
            event.report.error,
        )


def _build_observer():
    # Not a bare StructuralObserver(): that self-provisions an unbounded
    # in-memory audit log nothing reads (the Orchestrator's AuditLog is the
    # durable sink) and an EventBus nothing subscribes to (#67).
    event_bus = EventBus()
    event_bus.register(_log_drift_event)
    return StructuralObserver(event_bus=event_bus, audit_log=BoundedAuditLog())
