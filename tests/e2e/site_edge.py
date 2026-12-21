"""What the site edge arcs share (spec 008 PR H): names, hand changes, pings.

Not a test module. ``test_site_edge_arc.py`` and ``test_site_edge_traffic.py``
both start from a converged site edge and change it the way someone at the
device would, so the hand changes live here once.

A hand change goes over gNMI, as ``test_demo_arc.py`` induces its drift: an
out-of-band write that bypasses snapl. Each one is the change a capture made
with ``sr_cli`` (``specs/008-site-edge/captures.md``, C3 to C6), with the same
values, so what the arcs see is what the fixtures pin.
"""

from __future__ import annotations

# Bandit B404: docker exec with fixed arguments, no shell.
import subprocess  # nosec B404
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from snapl_intent.infrahub.seed import load_seed_file

USE_CASE = "site_edge"
EDGE = "site-edge-01"
CARRIER = "carrier-a"
DEVICES = (EDGE, CARRIER)

OT_FILTER = "/acl/acl-filter[name=ot-ingress][type=ipv4]"
OT_BINDING = "/acl/interface[interface-id=ethernet-1/3.0]"
OFFICE_BINDING = "/acl/interface[interface-id=ethernet-1/2.0]"
PERMIT_SEQUENCE = 5


def entry(sequence: int) -> str:
    return f"{OT_FILTER}/entry[sequence-id={sequence}]"


# The lab's hosts (containerlab/site_edge.yml): containers to ping from, and
# addresses to ping.
CONTAINER_PREFIX = "clab-site-edge-"
OT_HOST = "ot-host"
HISTORIAN = "10.50.10.10"  # the one subnet OT may reach
WAN_HOST = "10.50.99.10"  # any other WAN destination

_SEED = Path(__file__).parents[2] / "packages" / "intent" / "snapl_intent" / "seed" / USE_CASE / "topology.yml"


def seeded_rule() -> dict[str, Any]:
    """The rule as the seed declares it: what a converged site edge holds."""
    [acl] = load_seed_file(_SEED)["access_lists"]
    return dict(acl)


@dataclass(frozen=True)
class AclView:
    """The OT filter and the bindings, as the device's config holds them."""

    entries: dict[int, dict[str, Any]]
    bindings: list[str]

    @property
    def sequences(self) -> list[int]:
        return sorted(self.entries)

    def action(self, sequence: int) -> str:
        return " ".join(sorted(k for k in self.entries[sequence].get("action", {}) if k != "log"))


class Operator:
    """Someone at the site edge, changing it by hand over gNMI."""

    def __init__(self, target: str, credentials: tuple[str, str, int]) -> None:
        username, password, port = credentials
        self._client_args = {
            "target": (target, port),
            "username": username,
            "password": password,
            "insecure": True,
        }

    def _client(self):
        from pygnmi.client import gNMIclient

        return gNMIclient(**self._client_args)

    def acl_config(self) -> Any:
        """The device's whole /acl config, as it answers a GET."""
        with self._client() as client:
            response = client.get(path=["/acl"], datatype="config", encoding="json_ietf")
        updates = response["notification"][0].get("update") or [{}]
        return updates[0].get("val", {})

    def acl(self) -> AclView:
        config = self.acl_config()
        filters = config.get("acl-filter", [])
        ot: dict[str, Any] = next((f for f in filters if f["name"] == "ot-ingress" and f["type"] == "ipv4"), {})
        return AclView(
            entries={e["sequence-id"]: e for e in ot.get("entry", [])},
            bindings=sorted(i["interface-id"] for i in config.get("interface", [])),
        )

    def _update(self, path: str, value: Any) -> None:
        with self._client() as client:
            client.set(update=[(path, value)], encoding="json_ietf")

    def _delete(self, path: str) -> None:
        with self._client() as client:
            client.set(delete=[path], encoding="json_ietf")

    # The hand changes, one per capture.

    def delete_the_deny(self) -> None:
        """C3."""
        self._delete(entry(20))

    def flip_the_deny_to_accept(self) -> None:
        """C5: the other case of the action choice replaces drop."""
        self._update(f"{entry(20)}/action", {"accept": {}})

    def widen_the_allowed_destination(self) -> None:
        """US3 scenario 2: the historian /24 becomes the whole 10.50/16."""
        self._update(f"{entry(10)}/match/ipv4/destination-ip", {"prefix": "10.50.0.0/16"})

    def unbind_the_ot_port(self) -> None:
        """C6 binding-removed."""
        self._delete(OT_BINDING)

    def bind_the_office_port_too(self) -> None:
        """C6 binding-moved: an extra binding beside the OT one."""
        self._update(
            OFFICE_BINDING,
            {
                "interface-ref": {"interface": "ethernet-1/2", "subinterface": 0},
                "input": {"acl-filter": [{"name": "ot-ingress", "type": "ipv4"}]},
            },
        )

    def insert_a_permit(self) -> None:
        """C4: accept everything, ahead of the deny."""
        self._update(
            entry(PERMIT_SEQUENCE),
            {
                "description": "temporary vendor access",
                "match": {"ipv4": {"source-ip": {"prefix": "0.0.0.0/0"}, "destination-ip": {"prefix": "0.0.0.0/0"}}},
                "action": {"accept": {}},
            },
        )

    def restore_the_rule(self) -> None:
        """Put the seeded rule back by hand, whatever a failed arc left behind.

        A finalizer's tool: it needs no worker. It deletes the inserted permit
        and the extra binding if present, then writes the seeded entries and
        the OT binding back as the templates render them.
        """
        view = self.acl()
        if PERMIT_SEQUENCE in view.entries:
            self._delete(entry(PERMIT_SEQUENCE))
        if "ethernet-1/2.0" in view.bindings:
            self._delete(OFFICE_BINDING)
        rule = seeded_rule()
        for item in rule["entries"]:
            self._update(
                entry(item["sequence"]),
                {
                    "description": item["description"],
                    "match": {
                        "ipv4": {
                            "source-ip": {"prefix": item["source_prefix"]},
                            "destination-ip": {"prefix": item["destination_prefix"]},
                        }
                    },
                    "action": {item["action"]: {}},
                },
            )
        self._update(
            OT_BINDING,
            {
                "interface-ref": {"interface": "ethernet-1/3", "subinterface": 0},
                "input": {"acl-filter": [{"name": "ot-ingress", "type": "ipv4"}]},
            },
        )


def ping(source: str, address: str) -> bool:
    """Whether ``ping -c 3 -W 1`` from a lab host reaches ``address`` (contracts C-10)."""
    # Bandit B603/B607: docker with fixed arguments, no shell.
    result = subprocess.run(  # nosec B603 B607
        ["docker", "exec", f"{CONTAINER_PREFIX}{source}", "ping", "-c", "3", "-W", "1", address],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.returncode == 0


def report_for(scan: dict[str, Any], device: str) -> dict[str, Any]:
    """One device's report from a `snapl scan --json` document."""
    match = [r for r in scan["reports"].values() if r["device_name"] == device]
    assert match, f"{device} is not in the scan: {[r['device_name'] for r in scan['reports'].values()]}"
    return dict(match[0])


def items(scan: dict[str, Any], device: str = EDGE) -> list[tuple[str, Any, Any, bool]]:
    """A device's drift items as (path, desired, actual, undesired)."""
    return [(i["path"], i["desired"], i["actual"], i["undesired"]) for i in report_for(scan, device)["items"]]
