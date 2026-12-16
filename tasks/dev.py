"""Dev environment tasks — manage the docker compose dependency stack."""

from __future__ import annotations

import hashlib
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING

from invoke import task

from .shared import PROJECT_ROOT, execute_command

if TYPE_CHECKING:
    from pathlib import Path

COMPOSE = f"docker compose -f {PROJECT_ROOT / 'development' / 'docker-compose.yml'}"

# Containerlab runs Docker-outside-of-Docker (no native binary needed):
# the clab container drives the host Docker daemon through the mounted socket.
CLAB_IMAGE = "ghcr.io/srl-labs/clab:latest"
DEFAULT_LAB = "dcfabric"


@dataclass(frozen=True)
class Lab:
    """One use case's containerlab topology (spec 008 research R15)."""

    topology: Path
    # Container names are clab-<lab name>-<node>.
    prefix: str
    # The SR Linux nodes. Hosts are left out: they have no gNMI to fix.
    routers: tuple[str, ...]
    # Policy boundaries (spec 019): the local images the lab runs, the key
    # pair snapl logs in with, and where their host keys are recorded.
    images: tuple[str, ...] = ()
    ssh_key: Path | None = None
    known_hosts: Path | None = None


LABS: dict[str, Lab] = {
    "dcfabric": Lab(
        topology=PROJECT_ROOT / "containerlab" / "dcfabric.yml",
        prefix="clab-dcfabric-",
        routers=("spine-01", "spine-02", "leaf-01", "leaf-02", "leaf-03", "leaf-04"),
    ),
    "site_edge": Lab(
        topology=PROJECT_ROOT / "containerlab" / "site_edge.yml",
        prefix="clab-site-edge-",
        routers=("site-edge-01", "carrier-a"),
    ),
    "app_policy": Lab(
        topology=PROJECT_ROOT / "containerlab" / "app_policy.yml",
        prefix="clab-app-policy-",
        routers=("dc-leaf",),
        images=("app-host", "fw"),
        ssh_key=PROJECT_ROOT / ".snapl" / "app_policy_id_ed25519",
        known_hosts=PROJECT_ROOT / ".snapl" / "app_policy_known_hosts",
    ),
}

# The app_policy lab's images (spec 019 research R6): one directory each, plus
# the files they share in common/. The directory is the build context.
LAB_IMAGES_DIR = PROJECT_ROOT / "containerlab" / "images"

# Prometheus's data, bind-mounted by the compose file (spec 012 R6). Under
# .snapl/ so that `down --volumes` (demo.reset) never touches it.
PROMETHEUS_DATA = PROJECT_ROOT / ".snapl" / "prometheus"


def _clab_command(clab_args: str) -> str:
    root = shlex.quote(str(PROJECT_ROOT))
    return (
        "docker run --rm --privileged --pid host --network host "
        "-v /var/run/docker.sock:/var/run/docker.sock "
        "-v /var/run/netns:/var/run/netns "
        "-v /etc/hosts:/etc/hosts "
        "-v /var/lib/docker/containers:/var/lib/docker/containers "
        f"-v {root}:{root} -w {root} "
        f"{CLAB_IMAGE} {clab_args}"
    )


@task
def deps(ctx):
    """Start the dev dependency stack (Infrahub + backing stores + Temporal + Prometheus) and wait for health."""
    # Created before compose up: a directory Docker creates for a bind mount is
    # root's, and the Prometheus image runs as `nobody`. chmod, not mkdir's
    # mode, which the umask would narrow.
    PROMETHEUS_DATA.mkdir(parents=True, exist_ok=True)
    PROMETHEUS_DATA.chmod(0o777)  # nosec B103 — container user differs; dir is under the git-ignored .snapl/
    print("Starting dev dependency stack...")
    execute_command(ctx, f"{COMPOSE} up -d --wait")
    print("Stack is healthy.")
    print("  Infrahub:        http://localhost:18000  (admin / infrahub)")
    print("  Temporal:        localhost:18033")
    print("  Temporal Web UI: http://localhost:18034")
    print("  Prometheus:      http://127.0.0.1:18090")


@task
def stop(ctx):
    """Stop the dev dependency stack without removing containers."""
    execute_command(ctx, f"{COMPOSE} stop")


@task
def down(ctx, volumes=False):
    """Tear down the dev dependency stack. Pass --volumes to also delete data."""
    command = f"{COMPOSE} down"
    if volumes:
        command += " --volumes"
    execute_command(ctx, command)


def _lab(use_case: str) -> Lab:
    try:
        return LABS[use_case]
    except KeyError:
        raise ValueError(f"no lab for use case {use_case!r}; known: {', '.join(sorted(LABS))}") from None


def image_tag(name: str) -> str:
    """``snapl/<name>:<hash>``, the hash of the Dockerfile and the shared files it copies."""
    digest = hashlib.sha256()
    sources = [LAB_IMAGES_DIR / name / "Dockerfile", *sorted((LAB_IMAGES_DIR / "common").iterdir())]
    for source in sources:
        digest.update(source.relative_to(LAB_IMAGES_DIR).as_posix().encode())
        digest.update(source.read_bytes())
    return f"snapl/{name}:{digest.hexdigest()[:12]}"


def _build_images(ctx, names: tuple[str, ...]) -> None:
    """Build each image unless its content tag exists, then point ``:lab``, the tag the topology runs, at it."""
    for name in names:
        tag = image_tag(name)
        if ctx.run(f"docker image inspect {tag}", hide=True, warn=True).ok:
            print(f"{tag}: already built")
        else:
            dockerfile = shlex.quote(str(LAB_IMAGES_DIR / name / "Dockerfile"))
            execute_command(ctx, f"docker build -f {dockerfile} -t {tag} {shlex.quote(str(LAB_IMAGES_DIR))}")
        execute_command(ctx, f"docker tag {tag} snapl/{name}:lab")


@task
def lab_images(ctx):
    """Build the app_policy lab's local images (spec 019), skipping any already built."""
    _build_images(ctx, LABS["app_policy"].images)


@task(help={"use-case": f"Whose lab to deploy: {', '.join(sorted(LABS))} (default: {DEFAULT_LAB})"})
def lab_deploy(ctx, use_case: str = DEFAULT_LAB):
    """Deploy a use case's Containerlab topology (dcfabric: 2 spines, 4 leaves; site_edge: R13; app_policy: R12)."""
    lab = _lab(use_case)
    _build_images(ctx, lab.images)
    if lab.ssh_key is not None:
        _ensure_key(ctx, lab.ssh_key)
    execute_command(ctx, _clab_command(f"containerlab deploy --topo {shlex.quote(str(lab.topology))}"))
    _strip_gnmi_tls(ctx, lab)
    print(f"Lab is up. gNMI (plaintext) on {', '.join(lab.prefix + r for r in lab.routers)}:57400, admin/NokiaSrl1!")
    if lab.known_hosts is not None:
        _record_host_keys(ctx, lab.known_hosts, _ssh_addresses(lab))
        print(f"SSH (key only) as snapl with {lab.ssh_key}; host keys in {lab.known_hosts}")


def _ensure_key(ctx, path: Path) -> None:
    """Generate the lab's key pair once. An existing key is never replaced."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    execute_command(ctx, f"ssh-keygen -q -t ed25519 -N '' -C snapl-lab -f {shlex.quote(str(path))}")


def _ssh_addresses(lab: Lab) -> list[str]:
    """The management pin of every linux node in the topology: the nodes snapl reaches over SSH."""
    import yaml  # noqa: PLC0415 - keeps `invoke --list` import-light

    nodes = yaml.safe_load(lab.topology.read_text())["topology"]["nodes"]
    return [node["mgmt-ipv4"] for node in nodes.values() if node.get("kind") == "linux"]


def _record_host_keys(ctx, known_hosts: Path, addresses: list[str]) -> None:
    """Write each node's ed25519 host key to ``known_hosts``, replacing the file whole.

    Host keys are generated when a node starts, so a line from an earlier
    deploy would be a mismatch, which snapl refuses (spec 019 FR-038). Waits
    for each sshd, up to a minute.
    """
    target = shlex.quote(str(known_hosts))
    script = f"""
        tmp={target}.new; : > "$tmp"
        for a in {" ".join(addresses)}; do
          n=0
          until key=$(ssh-keyscan -T 3 -t ed25519 "$a" 2>/dev/null) && [ -n "$key" ]; do
            n=$((n+1)); [ $n -ge 30 ] && {{ echo "no SSH host key from $a" >&2; exit 1; }}; sleep 2
          done
          printf '%s\\n' "$key" >> "$tmp"
        done
        mv "$tmp" {target}
        """
    execute_command(ctx, script)


def _strip_gnmi_tls(ctx, lab: Lab):
    """Force plaintext gNMI on 57400 on every node, waiting for boot first.

    The topology ships srlinux-insecure-gnmi.partial.cfg for this, but
    containerlab does not reliably apply partial startup configs in the
    dockerized setup (observed as a silent no-op with clab 0.74/0.77 against
    SR Linux 26.x), so the deploy task enforces it post-deploy. Idempotent:
    nodes already running plaintext are left untouched.
    """
    script = "\n".join(
        f"""
        c={lab.prefix}{node}
        until docker exec $c sr_cli 'info flat system grpc-server mgmt' >/dev/null 2>&1; do sleep 2; done
        if docker exec $c sr_cli 'info flat system grpc-server mgmt' | grep -q tls-profile; then
          docker exec $c sr_cli -ec 'delete / system grpc-server mgmt tls-profile' >/dev/null
          echo "{node}: stripped TLS from gNMI (plaintext on 57400)"
        else
          echo "{node}: gNMI already plaintext"
        fi
        """
        for node in lab.routers
    )
    execute_command(ctx, script)


@task(help={"use-case": f"Whose lab to destroy: {', '.join(sorted(LABS))} (default: {DEFAULT_LAB})"})
def lab_destroy(ctx, use_case: str = DEFAULT_LAB):
    """Destroy a use case's Containerlab topology."""
    lab = _lab(use_case)
    execute_command(ctx, _clab_command(f"containerlab destroy --topo {shlex.quote(str(lab.topology))}"))
