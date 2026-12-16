"""Unit tests for the dev environment tasks (dev.deps / dev.stop / dev.down)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from invoke import Context

from tasks import dev, ns

pytestmark = pytest.mark.unit

# Read before the autouse fixture below points it at a temp dir.
REAL_PROMETHEUS_DATA = getattr(dev, "PROMETHEUS_DATA", None)


def _ctx() -> MagicMock:
    return MagicMock(spec=Context)


def _run_commands(ctx: MagicMock) -> list[str]:
    return [call.args[0] for call in ctx.run.call_args_list]


@pytest.fixture(autouse=True)
def prometheus_data(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """dev.deps creates the metrics store's directory; never the real checkout's."""
    path = tmp_path / ".snapl" / "prometheus"
    monkeypatch.setattr(dev, "PROMETHEUS_DATA", path)
    return path


def test_deps_starts_stack_and_waits_for_health() -> None:
    ctx = _ctx()
    dev.deps(ctx)
    (command,) = _run_commands(ctx)
    assert "development/docker-compose.yml" in command
    assert "up -d --wait" in command


def test_stop_stops_containers_without_removing() -> None:
    ctx = _ctx()
    dev.stop(ctx)
    (command,) = _run_commands(ctx)
    assert "development/docker-compose.yml" in command
    assert command.endswith("stop")


def test_down_removes_containers_keeping_volumes() -> None:
    ctx = _ctx()
    dev.down(ctx)
    (command,) = _run_commands(ctx)
    assert "development/docker-compose.yml" in command
    assert command.endswith("down")
    assert "--volumes" not in command


def test_down_with_volumes_flag_removes_data() -> None:
    ctx = _ctx()
    dev.down(ctx, volumes=True)
    (command,) = _run_commands(ctx)
    assert command.endswith("down --volumes")


def test_lab_deploy_runs_containerlab_against_dcfabric() -> None:
    ctx = _ctx()
    dev.lab_deploy(ctx)
    commands = _run_commands(ctx)
    assert "containerlab deploy" in commands[0]
    assert "containerlab/dcfabric.yml" in commands[0]


def test_lab_deploy_strips_gnmi_tls_on_every_node() -> None:
    """Containerlab does not reliably apply the partial startup config, so the
    deploy task enforces plaintext gNMI itself, on all six nodes."""
    ctx = _ctx()
    dev.lab_deploy(ctx)
    commands = _run_commands(ctx)
    tls_strip = commands[1]
    assert "delete / system grpc-server mgmt tls-profile" in tls_strip
    for node in ("spine-01", "spine-02", "leaf-01", "leaf-02", "leaf-03", "leaf-04"):
        assert node in tls_strip


def test_lab_destroy_runs_containerlab_against_dcfabric() -> None:
    ctx = _ctx()
    dev.lab_destroy(ctx)
    (command,) = _run_commands(ctx)
    assert "containerlab destroy" in command
    assert "containerlab/dcfabric.yml" in command


def test_lab_tasks_use_dockerized_containerlab() -> None:
    """No native containerlab binary is assumed — the wrapper runs ghcr.io/srl-labs/clab."""
    ctx = _ctx()
    dev.lab_deploy(ctx)
    command = _run_commands(ctx)[0]
    assert command.startswith("docker run")
    assert "ghcr.io/srl-labs/clab" in command
    assert "/var/run/docker.sock" in command


# ---------------------------------------------------------------------------
# One lab per use case (spec 008 research R15)
# ---------------------------------------------------------------------------


def test_lab_tasks_default_to_dcfabric() -> None:
    ctx = _ctx()
    dev.lab_deploy(ctx)
    dev.lab_destroy(ctx)
    commands = _run_commands(ctx)
    assert "containerlab/dcfabric.yml" in commands[0]
    assert "c=clab-dcfabric-spine-01" in commands[1]
    assert "containerlab/dcfabric.yml" in commands[2]


def test_lab_deploy_site_edge_uses_its_topology_and_prefix() -> None:
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="site_edge")
    deploy, tls_strip = _run_commands(ctx)[:2]
    assert "containerlab deploy" in deploy
    assert "containerlab/site_edge.yml" in deploy
    assert "c=clab-site-edge-site-edge-01" in tls_strip
    assert "c=clab-site-edge-carrier-a" in tls_strip
    assert "clab-dcfabric-" not in tls_strip


def test_lab_deploy_strips_tls_on_routers_only_never_on_a_host() -> None:
    """A linux host has no sr_cli: the wait loop would spin forever on one."""
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="site_edge")
    tls_strip = _run_commands(ctx)[1]
    for host in ("ot-host", "office-host", "historian", "wan-host"):
        assert host not in tls_strip


def test_lab_destroy_site_edge_uses_its_topology() -> None:
    ctx = _ctx()
    dev.lab_destroy(ctx, use_case="site_edge")
    (command,) = _run_commands(ctx)
    assert "containerlab destroy" in command
    assert "containerlab/site_edge.yml" in command


@pytest.mark.parametrize("task", ["lab_deploy", "lab_destroy"])
def test_an_unknown_use_case_raises_before_any_command(task: str) -> None:
    ctx = _ctx()
    with pytest.raises(ValueError, match="no lab for use case 'nope'"):
        getattr(dev, task)(ctx, use_case="nope")
    ctx.run.assert_not_called()


def test_every_lab_topology_exists_and_names_its_routers() -> None:
    """The table and the topology files are one registry: each router listed is a node."""
    import yaml

    for use_case, lab in dev.LABS.items():
        topology = yaml.safe_load(lab.topology.read_text())
        assert f"clab-{topology['name']}-" == lab.prefix, use_case
        assert set(lab.routers) <= set(topology["topology"]["nodes"]), use_case


def test_dev_collection_is_registered() -> None:
    collection = ns.collections["dev"]
    assert set(collection.tasks) == {"deps", "stop", "down", "lab-deploy", "lab-destroy", "lab-images"}


# --- the metrics store's data directory (spec 012 T024, research R6) ----------


def test_deps_creates_the_prometheus_data_dir_before_compose_up(prometheus_data) -> None:
    """The container runs as `nobody`; a directory Docker creates on demand is root's."""
    seen: list[bool] = []
    ctx = _ctx()
    ctx.run.side_effect = lambda *_a, **_k: seen.append(prometheus_data.is_dir())

    dev.deps(ctx)

    assert seen == [True]
    assert prometheus_data.stat().st_mode & 0o777 == 0o777


def test_deps_keeps_an_existing_prometheus_data_dir(prometheus_data) -> None:
    prometheus_data.mkdir(parents=True)
    (prometheus_data / "wal").mkdir()

    dev.deps(_ctx())

    assert (prometheus_data / "wal").is_dir()
    assert prometheus_data.stat().st_mode & 0o777 == 0o777


def test_the_prometheus_data_dir_is_the_one_compose_mounts() -> None:
    import yaml

    from tasks.shared import PROJECT_ROOT

    compose_dir = PROJECT_ROOT / "development"
    service = yaml.safe_load((compose_dir / "docker-compose.yml").read_text())["services"]["prometheus"]
    [source] = [m.split(":")[0] for m in service["volumes"] if m.split(":")[1] == "/prometheus"]
    assert (compose_dir / source).resolve() == REAL_PROMETHEUS_DATA.resolve()


def test_down_with_volumes_never_names_snapl() -> None:
    """FR-009: a reset must not delete metrics. Only named volumes go."""
    ctx = _ctx()

    dev.down(ctx, volumes=True)

    assert not any(".snapl" in command for command in _run_commands(ctx))


# --- the app_policy lab: local images, a key pair, recorded host keys (spec 019 T009) ---


@pytest.fixture
def app_policy(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """The app_policy lab with its key and known_hosts under a temp dir, never the checkout's .snapl/."""
    import dataclasses

    lab = dataclasses.replace(
        dev.LABS["app_policy"],
        ssh_key=tmp_path / ".snapl" / "app_policy_id_ed25519",
        known_hosts=tmp_path / ".snapl" / "app_policy_known_hosts",
    )
    monkeypatch.setitem(dev.LABS, "app_policy", lab)
    return lab


def _inspect_finds_nothing(command: str, **_kwargs) -> MagicMock:
    result = MagicMock()
    result.ok = not command.startswith("docker image inspect")
    return result


def test_app_policy_is_a_lab() -> None:
    lab = dev.LABS["app_policy"]
    assert lab.prefix == "clab-app-policy-"
    assert lab.topology.name == "app_policy.yml"
    assert lab.routers == ("dc-leaf",)
    assert lab.images == ("app-host", "fw")


def test_the_other_labs_have_no_images_key_or_known_hosts() -> None:
    for use_case in ("dcfabric", "site_edge"):
        lab = dev.LABS[use_case]
        assert (lab.images, lab.ssh_key, lab.known_hosts) == ((), None, None), use_case


def test_the_app_policy_key_and_known_hosts_live_under_dot_snapl() -> None:
    """.snapl/ is git-ignored: the private key never reaches a commit."""
    from tasks.shared import PROJECT_ROOT

    lab = dev.LABS["app_policy"]
    assert lab.ssh_key == PROJECT_ROOT / ".snapl" / "app_policy_id_ed25519"
    assert lab.known_hosts == PROJECT_ROOT / ".snapl" / "app_policy_known_hosts"


def test_an_image_tag_is_the_hash_of_what_builds_it() -> None:
    tag = dev.image_tag("app-host")
    name, _, digest = tag.partition(":")
    assert name == "snapl/app-host"
    assert len(digest) == 12
    assert all(c in "0123456789abcdef" for c in digest)
    assert dev.image_tag("fw") != tag.replace("app-host", "fw")


def test_the_hash_covers_the_dockerfile_and_the_shared_files(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "common").mkdir()
    (tmp_path / "x").mkdir()
    (tmp_path / "common" / "sshd_config").write_text("a")
    (tmp_path / "x" / "Dockerfile").write_text("FROM y")
    monkeypatch.setattr(dev, "LAB_IMAGES_DIR", tmp_path)
    first = dev.image_tag("x")

    (tmp_path / "common" / "sshd_config").write_text("b")
    second = dev.image_tag("x")
    (tmp_path / "x" / "Dockerfile").write_text("FROM z")

    assert len({first, second, dev.image_tag("x")}) == 3


def test_lab_images_builds_both_when_neither_exists() -> None:
    ctx = _ctx()
    ctx.run.side_effect = _inspect_finds_nothing
    dev.lab_images(ctx)
    builds = [c for c in _run_commands(ctx) if c.startswith("docker build")]
    assert len(builds) == 2
    for name in ("app-host", "fw"):
        [build] = [b for b in builds if f"containerlab/images/{name}/Dockerfile" in b]
        assert f"-t {dev.image_tag(name)}" in build
        assert build.rstrip().endswith("containerlab/images")


def test_lab_images_skips_a_tag_that_exists_and_still_points_lab_at_it() -> None:
    ctx = _ctx()  # MagicMock results: every inspect succeeds
    dev.lab_images(ctx)
    commands = _run_commands(ctx)
    assert not any(c.startswith("docker build") for c in commands)
    for name in ("app-host", "fw"):
        assert f"docker tag {dev.image_tag(name)} snapl/{name}:lab" in commands


def test_lab_deploy_app_policy_builds_images_and_a_key_before_deploying(app_policy) -> None:
    order: list[str] = []
    ctx = _ctx()

    def run(command: str, **kwargs):
        order.append(command)
        return _inspect_finds_nothing(command)

    ctx.run.side_effect = run
    dev.lab_deploy(ctx, use_case="app_policy")

    deploy = next(i for i, c in enumerate(order) if "containerlab deploy" in c)
    assert "containerlab/app_policy.yml" in order[deploy]
    assert any(c.startswith("docker build") for c in order[:deploy])
    [keygen] = [i for i, c in enumerate(order) if c.startswith("ssh-keygen")]
    assert keygen < deploy
    assert "-t ed25519" in order[keygen]
    assert "-N ''" in order[keygen]
    assert str(app_policy.ssh_key) in order[keygen]


def test_lab_deploy_app_policy_never_overwrites_an_existing_key(app_policy) -> None:
    app_policy.ssh_key.parent.mkdir(parents=True)
    app_policy.ssh_key.write_text("existing")
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="app_policy")
    assert not any(c.startswith("ssh-keygen") for c in _run_commands(ctx))
    assert app_policy.ssh_key.read_text() == "existing"


def test_lab_deploy_app_policy_records_every_linux_nodes_host_key(app_policy) -> None:
    import yaml

    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="app_policy")
    commands = _run_commands(ctx)
    deploy = next(i for i, c in enumerate(commands) if "containerlab deploy" in c)
    [scan] = [c for c in commands if "ssh-keyscan" in c]
    assert commands.index(scan) > deploy

    nodes = yaml.safe_load(app_policy.topology.read_text())["topology"]["nodes"]
    linux = {n["mgmt-ipv4"] for n in nodes.values() if n.get("kind") == "linux"}
    assert len(linux) == 6
    for address in linux:
        assert address in scan
    assert nodes["dc-leaf"]["mgmt-ipv4"] not in scan


def test_the_known_hosts_file_is_replaced_whole(app_policy) -> None:
    """Host keys are new on every deploy; a stale line would be a mismatch, refused (FR-038)."""
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="app_policy")
    [scan] = [c for c in _run_commands(ctx) if "ssh-keyscan" in c]
    assert ">>" not in scan.replace('>> "$tmp"', "")
    assert f'mv "$tmp" {app_policy.known_hosts}' in scan
    assert "-t ed25519" in scan


def test_lab_deploy_app_policy_strips_tls_on_dc_leaf_only(app_policy) -> None:
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case="app_policy")
    [strip] = [c for c in _run_commands(ctx) if "tls-profile" in c]
    assert "c=clab-app-policy-dc-leaf" in strip
    for host in ("fw-01", "corp-host", "web-01"):
        assert host not in strip


@pytest.mark.parametrize("use_case", ["dcfabric", "site_edge"])
def test_the_other_labs_deploy_as_before(use_case: str) -> None:
    ctx = _ctx()
    dev.lab_deploy(ctx, use_case=use_case)
    commands = _run_commands(ctx)
    assert len(commands) == 2
    assert "containerlab deploy" in commands[0]
    assert not any(word in " ".join(commands) for word in ("docker build", "ssh-keygen", "ssh-keyscan"))
