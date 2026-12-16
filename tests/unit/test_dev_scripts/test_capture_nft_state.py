"""The nftables capture script (spec 019 T010).

``capture(...)`` runs with a recorded ``run`` in place of ssh, so no lab is
needed. The script lives in dev/scripts/, which is not a package, so it is
loaded from its path.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "dev" / "scripts" / "capture_nft_state.py"
FIXTURES = ROOT / "tests" / "unit" / "test_orchestrator" / "fixtures"

RULESET = {"nftables": [{"metainfo": {"version": "1.1.1", "json_schema_version": 1}}, {"table": {"family": "inet"}}]}


@pytest.fixture(scope="module")
def script():
    spec = importlib.util.spec_from_file_location("capture_nft_state", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Ssh:
    """Records each ssh call; answers ``list ruleset`` with RULESET."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, *, input=None, capture_output, text, check):  # noqa: A002 - subprocess.run's name
        assert capture_output
        assert text
        assert check
        self.calls.append((list(argv), input))
        stdout = json.dumps(RULESET) if argv[-3:] == ["-j", "list", "ruleset"] else ""
        return SimpleNamespace(stdout=stdout)


@pytest.fixture
def out(tmp_path) -> tuple[Path, Path]:
    readme = tmp_path / "README.md"
    readme.write_text("# Fixtures\n\nSomething else.\n")
    return tmp_path, readme


def _capture(script, out, ssh, **kwargs):
    fixtures, readme = out
    defaults = {
        "node": "db-01",
        "label": "factory",
        "address": "172.20.23.43",
        "key": Path("/k/id"),
        "known_hosts": Path("/k/kh"),
        "fixtures": fixtures,
        "readme": readme,
        "run": ssh,
        "today": "2026-12-17",
    }
    return script.capture(**{**defaults, **kwargs})


def test_a_fixture_is_named_after_node_and_label(script) -> None:
    assert script.fixture_path("db-01", "factory") == FIXTURES / "nft_db-01_factory.json"


@pytest.mark.parametrize(("node", "label"), [("DB", "x"), ("db-01", "a b"), ("../x", "y"), ("db-01", "")])
def test_a_node_or_label_outside_the_pattern_is_refused(script, node: str, label: str) -> None:
    with pytest.raises(ValueError, match="node and label"):
        script.fixture_path(node, label)


def test_it_lists_the_ruleset_over_key_only_ssh_with_known_hosts_enforced(script, out) -> None:
    ssh = _Ssh()
    _capture(script, out, ssh)
    [(argv, stdin)] = ssh.calls
    assert argv[0] == "ssh"
    joined = " ".join(argv)
    for option in (
        "-i /k/id",
        "IdentitiesOnly=yes",
        "UserKnownHostsFile=/k/kh",
        "StrictHostKeyChecking=yes",
        "BatchMode=yes",
        "PasswordAuthentication=no",
    ):
        assert option in joined
    assert "snapl@172.20.23.43" in argv
    assert argv[-6:] == ["sudo", "-n", "nft", "-j", "list", "ruleset"]
    assert stdin is None


def test_it_writes_the_ruleset_as_the_fixture(script, out) -> None:
    path = _capture(script, out, _Ssh())
    assert path == out[0] / "nft_db-01_factory.json"
    assert json.loads(path.read_text()) == RULESET
    assert path.read_text().endswith("\n")


def test_a_change_is_sent_as_one_nft_script_on_stdin_before_the_capture(script, out) -> None:
    ssh = _Ssh()
    change = 'add rule inet filter input tcp dport 5432 accept comment "by hand"'
    _capture(script, out, ssh, change=change)
    (first, first_in), (second, _) = ssh.calls
    assert first[-4:] == ["sudo", "-n", "nft", "-f"] or first[-5:] == ["sudo", "-n", "nft", "-f", "-"]
    assert first_in == change + "\n"
    assert second[-3:] == ["-j", "list", "ruleset"]


def test_a_provenance_line_is_added_to_the_readme(script, out) -> None:
    _capture(script, out, _Ssh())
    text = out[1].read_text()
    assert "Something else." in text
    assert "## `nft_*.json` (spec 019)" in text
    [line] = [line for line in text.splitlines() if "nft_db-01_factory.json" in line]
    assert "db-01 (172.20.23.43)" in line
    assert "2026-12-17" in line
    assert "nft 1.1.1" in line


def test_a_recapture_replaces_its_line_and_keeps_the_others(script, out) -> None:
    _capture(script, out, _Ssh())
    _capture(script, out, _Ssh(), node="fw-01", address="172.20.23.11")
    _capture(script, out, _Ssh(), today="2026-12-18", change="flush ruleset")
    text = out[1].read_text()
    assert text.count("## `nft_*.json` (spec 019)") == 1
    [line] = [line for line in text.splitlines() if "nft_db-01_factory.json" in line]
    assert "2026-12-18" in line
    assert "flush ruleset" in line
    assert "nft_fw-01_factory.json" in text


def test_a_failed_ssh_writes_nothing(script, out) -> None:
    def fail(argv, **_kwargs):
        raise subprocess.CalledProcessError(255, argv)

    with pytest.raises(subprocess.CalledProcessError):
        _capture(script, out, fail)
    assert not (out[0] / "nft_db-01_factory.json").exists()
    assert "nft_db-01" not in out[1].read_text()


def test_the_default_address_is_the_nodes_pin_in_the_topology(script) -> None:
    assert script.mgmt_address("db-01") == "172.20.23.43"
    assert script.mgmt_address("fw-01") == "172.20.23.11"
    with pytest.raises(ValueError, match="no linux node"):
        script.mgmt_address("dc-leaf")


def test_parse_args_defaults_to_the_labs_key_and_known_hosts(script) -> None:
    args = script.parse_args(["--node", "web-01", "--label", "factory"])
    assert args.key == ROOT / ".snapl" / "app_policy_id_ed25519"
    assert args.known_hosts == ROOT / ".snapl" / "app_policy_known_hosts"
    assert args.address is None
    assert args.change is None


def test_a_multi_line_change_stays_on_its_one_readme_line(script, out) -> None:
    _capture(script, out, _Ssh(), change='add table inet probe\nadd chain inet probe c { comment "x"; }\n')
    [line] = [line for line in out[1].read_text().splitlines() if "nft_db-01_factory.json" in line]
    assert 'after `add table inet probe; add chain inet probe c { comment "x"; }`' in line


def test_the_first_line_is_a_list_apart_from_the_sections_paragraph(script, out) -> None:
    _capture(script, out, _Ssh())
    lines = out[1].read_text().splitlines()
    at = next(i for i, line in enumerate(lines) if "nft_db-01_factory.json" in line)
    assert lines[at - 1] == ""
    assert lines[at - 2].startswith("`nft -j list ruleset`")
