"""Unit tests for GnmiExecutor (T011, T019, T023, T026)."""

from __future__ import annotations

import shutil
import threading
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from jinja2 import UndefinedError

import snapl_executor.gnmi.renderer as renderer_module
from snapl_executor.gnmi.executor import GnmiExecutor
from snapl_executor.models import ApplyResult, BatchResult, DryRunResult

pytestmark = pytest.mark.unit


def _make_executor(**kwargs) -> GnmiExecutor:
    defaults: dict = {
        "host": "127.0.0.1",
        "port": 57400,
        "username": "admin",
        "password": "test",  # pragma: allowlist secret
    }
    defaults.update(kwargs)
    return GnmiExecutor(**defaults)


# ---------------------------------------------------------------------------
# T011 — apply()
# ---------------------------------------------------------------------------


class TestApply:
    @pytest.mark.asyncio
    async def test_apply_success(self, dcfabric_desired_state, mock_gnmi_client):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply(dcfabric_desired_state)
        assert isinstance(result, ApplyResult)
        assert result.success is True
        assert result.error is None
        assert result.is_rollback is False
        assert result.duration_ms >= 0
        assert result.payload

    @pytest.mark.asyncio
    async def test_apply_connection_error(self, dcfabric_desired_state):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            mock_cls.return_value.__enter__.side_effect = OSError("connection refused")
            result = await executor.apply(dcfabric_desired_state)
        assert result.success is False
        assert result.error is not None
        assert result.is_rollback is False

    @pytest.mark.asyncio
    async def test_apply_device_rejects_payload(self, dcfabric_desired_state, mock_gnmi_client):
        mock_gnmi_client.set.side_effect = Exception("gRPC status INVALID_ARGUMENT")
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply(dcfabric_desired_state)
        assert result.success is False
        assert "INVALID_ARGUMENT" in (result.error or "")

    @pytest.mark.asyncio
    async def test_apply_result_contains_payload(self, dcfabric_desired_state, mock_gnmi_client):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply(dcfabric_desired_state)
        assert isinstance(result.payload, dict)
        assert result.payload  # non-empty


# ---------------------------------------------------------------------------
# T019 — dry_run()
# ---------------------------------------------------------------------------


class TestDryRun:
    @pytest.mark.asyncio
    async def test_dry_run_success_no_gnmi_call(self, dcfabric_desired_state):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await executor.dry_run(dcfabric_desired_state)
            mock_cls.assert_not_called()
        assert isinstance(result, DryRunResult)
        assert result.success is True
        assert result.payload is not None
        assert result.render_error is None

    @pytest.mark.asyncio
    async def test_dry_run_result_not_committed(self, dcfabric_desired_state):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await executor.dry_run(dcfabric_desired_state)
            mock_cls.assert_not_called()
        assert result.success is True

    @pytest.mark.asyncio
    async def test_dry_run_render_error(self, dcfabric_desired_state):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.ConfigRenderer") as mock_renderer_cls:
            mock_renderer = MagicMock()
            mock_renderer.render.side_effect = UndefinedError("undefined variable: foo")
            mock_renderer_cls.return_value = mock_renderer
            result = await executor.dry_run(dcfabric_desired_state)
        assert result.success is False
        assert "undefined variable: foo" in (result.render_error or "")
        assert result.payload is None


# ---------------------------------------------------------------------------
# T023 — rollback()
# ---------------------------------------------------------------------------


class TestRollback:
    @pytest.mark.asyncio
    async def test_rollback_sets_is_rollback_flag(self, dcfabric_desired_state, mock_gnmi_client):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.rollback(dcfabric_desired_state)
        assert result.is_rollback is True

    @pytest.mark.asyncio
    async def test_rollback_success(self, dcfabric_desired_state, mock_gnmi_client):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.rollback(dcfabric_desired_state)
        assert result.success is True
        assert result.is_rollback is True

    @pytest.mark.asyncio
    async def test_rollback_failure_preserves_is_rollback(self, dcfabric_desired_state):
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            mock_cls.return_value.__enter__.side_effect = OSError("refused")
            result = await executor.rollback(dcfabric_desired_state)
        assert result.is_rollback is True
        assert result.success is False


# ---------------------------------------------------------------------------
# T026 — apply_batch()
# ---------------------------------------------------------------------------


class TestApplyBatch:
    @pytest.mark.asyncio
    async def test_batch_all_succeed(self, mock_gnmi_client, make_desired):
        states = [make_desired(f"dev-{i}") for i in range(3)]
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply_batch(states)
        assert isinstance(result, BatchResult)
        assert result.total == 3
        assert result.succeeded == 3
        assert result.failed == 0

    @pytest.mark.asyncio
    async def test_batch_partial_failure(self, mock_gnmi_client, make_desired):
        states = [make_desired(f"dev-{i}") for i in range(3)]
        executor = _make_executor()
        _lock = threading.Lock()
        _calls: list[int] = []

        def failing_set(*args, **kwargs):
            with _lock:
                n = len(_calls)
                _calls.append(n)
            if n == 0:
                raise Exception("device rejected")
            return {"response": [{"timestamp": 0}]}

        mock_gnmi_client.set.side_effect = failing_set
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply_batch(states)
        assert result.total == 3
        assert result.succeeded == 2
        assert result.failed == 1

    @pytest.mark.asyncio
    async def test_batch_empty_raises(self):
        executor = _make_executor()
        with pytest.raises(ValueError, match="empty"):
            await executor.apply_batch([])

    @pytest.mark.asyncio
    async def test_batch_duplicate_device_ids_raises(self, make_desired):
        shared_id = UUID("00000000-0000-0000-0000-000000000001")
        states = [make_desired("d1", shared_id), make_desired("d2", shared_id)]
        executor = _make_executor()
        with pytest.raises(ValueError, match="duplicate"):
            await executor.apply_batch(states)

    @pytest.mark.asyncio
    async def test_batch_results_keyed_by_device_id(self, mock_gnmi_client, make_desired):
        states = [make_desired(f"dev-{i}") for i in range(2)]
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply_batch(states)
        for ds in states:
            assert ds.device.id in result.results


class TestApplyBatchSerialization:
    @pytest.mark.asyncio
    async def test_apply_batch_serializes_sets_to_same_target(self, make_desired):
        """SR Linux rejects concurrent exclusive config sessions, so batch
        applies that resolve to the same dial host must run the gNMI sets
        one at a time."""
        import time as _time

        executor = _make_executor()
        in_flight = 0
        max_in_flight = 0
        lock = threading.Lock()

        def fake_set(host, payload):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            _time.sleep(0.05)
            with lock:
                in_flight -= 1
            return "ok"

        # make_desired gives every device the same management_address, so
        # both applies resolve to one host and must share its lock.
        states = [make_desired("spine-01"), make_desired("spine-02")]
        with patch.object(executor, "_blocking_set", side_effect=fake_set):
            result = await executor.apply_batch(states)

        assert result.succeeded == 2
        assert max_in_flight == 1, "gNMI sets to the same target overlapped"


# ---------------------------------------------------------------------------
# #30 — per-device dial-host resolution
# ---------------------------------------------------------------------------


class TestDialHostResolution:
    """The dial target comes from the Device: lab_node_name first, then
    management_address, then the constructor host as a last-resort fallback
    (regression for #30 — a worker-wide instance must reach every device)."""

    @pytest.mark.asyncio
    async def test_apply_dials_lab_node_name_first(self, dcfabric_desired_state, mock_gnmi_client):
        dcfabric_desired_state.device.lab_node_name = "clab-dcfabric-spine-01"
        executor = _make_executor(host=None)
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client) as mock_cls:
            result = await executor.apply(dcfabric_desired_state)
        assert result.success is True
        assert mock_cls.call_args.kwargs["target"] == ("clab-dcfabric-spine-01", 57400)

    @pytest.mark.asyncio
    async def test_apply_dials_management_address_without_lab_node_name(self, dcfabric_desired_state, mock_gnmi_client):
        executor = _make_executor(host=None)
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client) as mock_cls:
            result = await executor.apply(dcfabric_desired_state)
        assert result.success is True
        assert mock_cls.call_args.kwargs["target"] == ("10.0.0.1", 57400)

    @pytest.mark.asyncio
    async def test_apply_falls_back_to_constructor_host(self, dcfabric_desired_state, mock_gnmi_client):
        dcfabric_desired_state.device.management_address = ""
        executor = _make_executor(host="192.0.2.7")
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client) as mock_cls:
            result = await executor.apply(dcfabric_desired_state)
        assert result.success is True
        assert mock_cls.call_args.kwargs["target"] == ("192.0.2.7", 57400)

    @pytest.mark.asyncio
    async def test_apply_without_any_dial_target_fails(self, dcfabric_desired_state):
        dcfabric_desired_state.device.management_address = ""
        executor = _make_executor(host=None)
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await executor.apply(dcfabric_desired_state)
            mock_cls.assert_not_called()
        assert result.success is False
        assert "dial target" in (result.error or "")

    @pytest.mark.asyncio
    async def test_constructor_host_is_optional(self):
        executor = GnmiExecutor(password="test")  # pragma: allowlist secret
        assert executor is not None

    @pytest.mark.asyncio
    async def test_apply_batch_dials_each_device(self, make_desired, mock_gnmi_client):
        states = [make_desired("spine-01"), make_desired("leaf-01")]
        states[0].device.lab_node_name = "clab-dcfabric-spine-01"
        states[1].device.lab_node_name = "clab-dcfabric-leaf-01"
        executor = _make_executor(host=None)
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client) as mock_cls:
            result = await executor.apply_batch(states)
        assert result.succeeded == 2
        targets = {call.kwargs["target"] for call in mock_cls.call_args_list}
        assert targets == {("clab-dcfabric-spine-01", 57400), ("clab-dcfabric-leaf-01", 57400)}


# ---------------------------------------------------------------------------
# #56 — render failures are results on every entrypoint, never exceptions
# ---------------------------------------------------------------------------


@pytest.fixture(
    params=[
        pytest.param(("nonexistent_use_case_xyz", "No templates found"), id="unknown-use-case"),
        pytest.param(("undefined_var", "'no_such_variable' is undefined"), id="template-error"),
        pytest.param(("bad_json", "JSONDecodeError"), id="bad-json"),
    ]
)
def render_failure(request, tmp_path, monkeypatch, dcfabric_desired_state):
    """A DesiredState whose render fails, its use case, and the cause its error must name.

    The broken use cases are real template directories under a temporary
    templates root: one references an undefined variable (StrictUndefined
    raises UndefinedError, a TemplateError), one renders text that is not
    JSON. The real dcfabric templates are copied alongside so a healthy
    device still renders.
    """
    shutil.copytree(renderer_module._TEMPLATES_ROOT / "dcfabric", tmp_path / "dcfabric")
    (tmp_path / "undefined_var").mkdir()
    (tmp_path / "undefined_var" / "interfaces.j2").write_text("[{{ no_such_variable }}]")
    (tmp_path / "bad_json").mkdir()
    (tmp_path / "bad_json" / "interfaces.j2").write_text("not json")
    monkeypatch.setattr(renderer_module, "_TEMPLATES_ROOT", tmp_path)

    use_case, cause = request.param
    dcfabric_desired_state.device.use_case = use_case
    return dcfabric_desired_state, use_case, cause


def _assert_render_error(message: str | None, use_case: str, cause: str) -> None:
    assert message is not None
    assert message.startswith(f"render failed for use case {use_case!r}: ")
    assert cause in message


class TestRenderFailureContract:
    """An unknown use case, a template error and rendered text that is not
    JSON come back as a failed result from apply, rollback, dry_run and
    apply_batch alike, with no gNMI connection made (#56)."""

    @pytest.mark.asyncio
    async def test_apply_returns_failed_result(self, render_failure):
        desired, use_case, cause = render_failure
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await executor.apply(desired)
            mock_cls.assert_not_called()
        assert isinstance(result, ApplyResult)
        assert result.success is False
        assert result.is_rollback is False
        assert result.payload == {}
        _assert_render_error(result.error, use_case, cause)

    @pytest.mark.asyncio
    async def test_rollback_returns_failed_result(self, render_failure):
        desired, use_case, cause = render_failure
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await executor.rollback(desired)
            mock_cls.assert_not_called()
        assert isinstance(result, ApplyResult)
        assert result.success is False
        assert result.is_rollback is True
        assert result.payload == {}
        _assert_render_error(result.error, use_case, cause)

    @pytest.mark.asyncio
    async def test_dry_run_returns_failed_result(self, render_failure):
        desired, use_case, cause = render_failure
        executor = _make_executor()
        result = await executor.dry_run(desired)
        assert isinstance(result, DryRunResult)
        assert result.success is False
        assert result.payload is None
        _assert_render_error(result.render_error, use_case, cause)

    @pytest.mark.asyncio
    async def test_apply_batch_reports_failed_device_and_applies_the_rest(
        self, render_failure, make_desired, mock_gnmi_client
    ):
        desired, use_case, cause = render_failure
        healthy = make_desired("leaf-01")
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client) as mock_cls:
            result = await executor.apply_batch([desired, healthy])
        assert isinstance(result, BatchResult)
        assert (result.total, result.succeeded, result.failed) == (2, 1, 1)
        failed = result.results[desired.device.id]
        assert failed.success is False
        assert failed.payload == {}
        _assert_render_error(failed.error, use_case, cause)
        assert result.results[healthy.device.id].success is True
        assert mock_cls.call_count == 1  # only the healthy device was dialled


class _SilentError(Exception):
    """An exception whose ``str()`` is empty, like a dial that never connects (#194)."""

    def __str__(self) -> str:
        return ""


class TestApplyErrorIsNeverBlank:
    @pytest.mark.asyncio
    async def test_an_exception_with_no_message_is_named_with_the_dial_target(self, dcfabric_desired_state):
        executor = _make_executor()
        target = f"{executor._dial_host(dcfabric_desired_state.device)}:{executor._port}"
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            mock_cls.return_value.__enter__.side_effect = _SilentError()
            result = await executor.apply(dcfabric_desired_state)

        assert result.success is False
        assert result.error == f"_SilentError, dialing {target}"

    @pytest.mark.asyncio
    async def test_a_message_is_kept_as_it_was(self, dcfabric_desired_state, mock_gnmi_client):
        mock_gnmi_client.set.side_effect = Exception("gRPC status INVALID_ARGUMENT")
        executor = _make_executor()
        with patch("snapl_executor.gnmi.executor.gNMIclient", return_value=mock_gnmi_client):
            result = await executor.apply(dcfabric_desired_state)

        assert result.error == "gRPC status INVALID_ARGUMENT"


# ---------------------------------------------------------------------------
# #55 — a cap on how many devices a batch dials at once
# ---------------------------------------------------------------------------


class TestApplyBatchConcurrencyCap:
    @staticmethod
    def _states(make_desired, count: int):
        states = [make_desired(f"leaf-{i:02d}") for i in range(count)]
        # One host each, so the per-host set lock does not serialize them.
        for i, state in enumerate(states):
            state.device.management_address = f"10.0.0.{i + 1}"
        return states

    @pytest.mark.asyncio
    async def test_no_more_than_the_cap_are_dialed_at_once(self, make_desired):
        import time as _time

        from snapl_executor.gnmi.executor import GnmiExecutor

        executor = GnmiExecutor(password="test", max_concurrency=2)  # pragma: allowlist secret
        in_flight = 0
        max_in_flight = 0
        lock = threading.Lock()

        def fake_set(host, payload):
            nonlocal in_flight, max_in_flight
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            _time.sleep(0.03)
            with lock:
                in_flight -= 1
            return "ok"

        with patch.object(executor, "_blocking_set", side_effect=fake_set):
            result = await executor.apply_batch(self._states(make_desired, 6))

        assert result.succeeded == 6
        assert max_in_flight == 2

    def test_the_default_cap_is_documented(self):
        from snapl_executor.gnmi.executor import DEFAULT_MAX_CONCURRENCY

        assert DEFAULT_MAX_CONCURRENCY == 16

    @pytest.mark.parametrize("bad", [0, -1])
    def test_a_cap_below_one_is_a_config_error(self, bad):
        from snapl_executor.exceptions import ExecutorConfigError
        from snapl_executor.gnmi.executor import GnmiExecutor

        with pytest.raises(ExecutorConfigError, match="max_concurrency"):
            GnmiExecutor(password="test", max_concurrency=bad)  # pragma: allowlist secret


def test_the_executor_has_one_gnmi_set_path():
    """The unlocked ``gnmi_set`` helper is gone (#71): every set goes through
    ``GnmiExecutor``, which serializes them per host."""
    import importlib.util

    assert importlib.util.find_spec("snapl_executor.gnmi.client") is None


class TestAclGuardsBeforeAnySet:
    """A bad ACL intent is named by dry_run and never reaches the device (spec 008 contracts C-2)."""

    def _stray_binding(self, dcfabric_desired_state):
        from snapl_intent.models import AclBinding, AclEntry

        desired = dcfabric_desired_state.model_copy(deep=True)
        desired.device.use_case = "site_edge"
        dev = desired.device.id
        desired.acl_entries = [AclEntry(id=uuid4(), device_id=dev, acl_name="ot-ingress", sequence=10, action="drop")]
        desired.acl_bindings = [AclBinding(device_id=dev, interface="ethernet-1/1", acl_name="not-in-intent")]
        return desired

    @pytest.mark.asyncio
    async def test_dry_run_reports_the_guard_as_a_render_error(self, dcfabric_desired_state):
        result = await _make_executor().dry_run(self._stray_binding(dcfabric_desired_state))
        assert result.success is False
        assert result.payload is None
        _assert_render_error(result.render_error, "site_edge", "'not-in-intent'")

    @pytest.mark.asyncio
    async def test_apply_makes_no_connection(self, dcfabric_desired_state):
        with patch("snapl_executor.gnmi.executor.gNMIclient") as mock_cls:
            result = await _make_executor().apply(self._stray_binding(dcfabric_desired_state))
            mock_cls.assert_not_called()
        assert result.success is False
        _assert_render_error(result.error, "site_edge", "'not-in-intent'")
