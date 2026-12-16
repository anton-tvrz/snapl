#!/usr/bin/env python
"""Capture a policy boundary's nftables ruleset from the app_policy lab (spec 019 T015).

Runs ``nft -j list ruleset`` on one node over SSH, as ``snapl`` with the lab's
key and recorded host keys (never with relaxed checking), and writes
tests/unit/test_orchestrator/fixtures/nft_<node>_<label>.json. It optionally
makes one hand change first, sent as an ``nft -f -`` script on stdin, so no
quoting survives a remote shell. Each capture adds or replaces its provenance
line in the fixtures directory's README.

Usage (lab up: uv run invoke dev.lab-deploy --use-case app_policy):
    uv run python dev/scripts/capture_nft_state.py --node db-01 --label factory
    uv run python dev/scripts/capture_nft_state.py --node db-01 --label hand-accept \\
        --change 'add rule inet snapl input tcp dport 5432 accept'
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess  # nosec B404 - runs ssh against the local lab only
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
_FIXTURES = _ROOT / "tests" / "unit" / "test_orchestrator" / "fixtures"
_TOPOLOGY = _ROOT / "containerlab" / "app_policy.yml"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SECTION = "## `nft_*.json` (spec 019)"


def fixture_path(node: str, label: str, fixtures: Path = _FIXTURES) -> Path:
    if not (_NAME.match(node) and _NAME.match(label)):
        raise ValueError(f"node and label must match {_NAME.pattern}: {node!r}, {label!r}")
    return fixtures / f"nft_{node}_{label}.json"


def mgmt_address(node: str, topology: Path = _TOPOLOGY) -> str:
    """The node's management pin in the lab topology, the one address registry."""
    import yaml  # noqa: PLC0415 - keeps parse_args free of third-party imports

    nodes = yaml.safe_load(topology.read_text())["topology"]["nodes"]
    if nodes.get(node, {}).get("kind") != "linux":
        raise ValueError(f"no linux node {node!r} in {topology.name}")
    return str(nodes[node]["mgmt-ipv4"])


def _ssh(address: str, key: Path, known_hosts: Path) -> list[str]:
    return [
        "ssh",
        "-i",
        str(key),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "PasswordAuthentication=no",
        f"snapl@{address}",
    ]


def _record(readme: Path, line: str, fixture: str) -> None:
    """Add ``line`` under the nft section, replacing an earlier line for the same fixture."""
    lines = readme.read_text().splitlines()
    if _SECTION not in lines:
        lines += [
            "",
            _SECTION,
            "",
            "`nft -j list ruleset` from the app_policy lab, captured over SSH by `dev/scripts/capture_nft_state.py`.",
            "",
        ]
    lines = [existing for existing in lines if f"`{fixture}`" not in existing]
    at = lines.index(_SECTION) + 1
    while at < len(lines) and not lines[at].startswith("## "):
        at += 1
    while lines[at - 1] == "":
        at -= 1
    if not lines[at - 1].startswith("- "):
        lines.insert(at, "")
        at += 1
    lines.insert(at, line)
    readme.write_text("\n".join(lines) + "\n")


def capture(
    *,
    node: str,
    label: str,
    address: str,
    key: Path,
    known_hosts: Path,
    change: str | None = None,
    fixtures: Path = _FIXTURES,
    readme: Path | None = None,
    run: Any = subprocess.run,
    today: str | None = None,
) -> Path:
    """Make the hand change, if any, then capture ``node``'s ruleset. Returns the fixture written."""
    out = fixture_path(node, label, fixtures)
    ssh = _ssh(address, key, known_hosts)
    if change is not None:
        run([*ssh, "sudo", "-n", "nft", "-f", "-"], input=change + "\n", capture_output=True, text=True, check=True)
    listed = run([*ssh, "sudo", "-n", "nft", "-j", "list", "ruleset"], capture_output=True, text=True, check=True)
    ruleset = json.loads(listed.stdout)

    out.write_text(json.dumps(ruleset, indent=2) + "\n")
    version = next((item["metainfo"]["version"] for item in ruleset["nftables"] if "metainfo" in item), "unknown")
    # One README line per fixture, so a multi-line change is shown with "; ".
    shown = "; ".join(part.strip() for part in (change or "").splitlines() if part.strip())
    made = f"after `{shown}`" if change is not None else "no hand change"
    day = today or datetime.datetime.now(datetime.UTC).date().isoformat()
    _record(
        readme or fixtures / "README.md",
        f"- `{out.name}`: {node} ({address}), nft {version}, captured {day}; {made}",
        out.name,
    )
    return out


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--node", required=True, help="a linux node in containerlab/app_policy.yml, e.g. db-01")
    ap.add_argument("--label", required=True, help="what the capture shows, e.g. factory, converged, hand-accept")
    ap.add_argument("--address", default=None, help="SSH address (default: the node's mgmt pin)")
    ap.add_argument("--change", default=None, help="an nft script to run (nft -f -) before capturing")
    ap.add_argument("--key", type=Path, default=_ROOT / ".snapl" / "app_policy_id_ed25519")
    ap.add_argument("--known-hosts", type=Path, default=_ROOT / ".snapl" / "app_policy_known_hosts")
    return ap.parse_args(argv)


def main() -> None:
    args = parse_args()
    out = capture(
        node=args.node,
        label=args.label,
        address=args.address or mgmt_address(args.node),
        key=args.key,
        known_hosts=args.known_hosts,
        change=args.change,
    )
    print("wrote", out)


if __name__ == "__main__":
    main()
