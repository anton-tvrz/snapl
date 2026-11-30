"""The site_edge seed (spec 008): the segmentation rule as intent.

The seed is data, so these tests read it as data: it parses, it carries the
rule data-model §6 writes, its routing policies have the shape capture C10
proved on the lab, and nothing in it lands on a dcfabric record (FR-015).
"""

from __future__ import annotations

from ipaddress import IPv4Network
from pathlib import Path
from typing import Any

import pytest

from snapl_intent.infrahub.seed import SeedIngester, load_seed_file
from snapl_intent.models import RoutingPolicy

pytestmark = pytest.mark.unit

_SEEDS = Path(__file__).parents[3] / "packages" / "intent" / "snapl_intent" / "seed"
SITE_EDGE = _SEEDS / "site_edge" / "topology.yml"
DCFABRIC = _SEEDS / "dcfabric" / "topology.yml"


@pytest.fixture(scope="module")
def seed() -> dict[str, Any]:
    return load_seed_file(SITE_EDGE)


@pytest.fixture(scope="module")
def dcfabric() -> dict[str, Any]:
    return load_seed_file(DCFABRIC)


def _by_name(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in items}


def test_the_seed_passes_the_seeders_own_checks(seed: dict[str, Any]):
    SeedIngester._validate(seed)


def test_both_routers_are_site_edge_devices_with_the_r20_roles(seed: dict[str, Any]):
    devices = _by_name(seed["devices"])
    assert {name: (d["role"], d["use_case"]) for name, d in devices.items()} == {
        "site-edge-01": ("edge", "site_edge"),
        "carrier-a": ("core", "site_edge"),
    }


def test_the_rule_is_data_model_section_6(seed: dict[str, Any]):
    [acl] = seed["access_lists"]
    assert (acl["device"], acl["name"]) == ("site-edge-01", "ot-ingress")
    entries = [(e["sequence"], e["action"], e["source_prefix"], e["destination_prefix"]) for e in acl["entries"]]
    assert entries == [
        (10, "accept", "10.40.20.0/24", "10.50.10.0/24"),
        # "Any" is written out, as the device keeps it (research R2).
        (20, "drop", "0.0.0.0/0", "0.0.0.0/0"),
    ]


def test_only_the_ot_port_is_bound(seed: dict[str, Any]):
    bound = [(i["device"], i["name"], i["ingress_acl"]) for i in seed["interfaces"] if i.get("ingress_acl")]
    assert bound == [("site-edge-01", "ethernet-1/3", "ot-ingress")]


def test_the_segments_sit_where_research_r14_puts_them(seed: dict[str, Any]):
    addresses = {(i["device"], i["name"]): i.get("ip_address") for i in seed["interfaces"]}
    assert addresses[("site-edge-01", "ethernet-1/1")] == "10.41.1.0/31"
    assert addresses[("site-edge-01", "ethernet-1/2")] == "10.40.10.1/24"
    assert addresses[("site-edge-01", "ethernet-1/3")] == "10.40.20.1/24"
    assert addresses[("carrier-a", "ethernet-1/1")] == "10.41.1.1/31"
    assert addresses[("carrier-a", "ethernet-1/2")] == "10.50.10.1/24"
    assert addresses[("carrier-a", "ethernet-1/3")] == "10.50.99.1/24"


def test_each_side_exports_its_own_subnets_and_imports_everything(seed: dict[str, Any]):
    """Capture C10: exact-match exports with default reject, an accept-all import."""
    policies = {p["name"]: RoutingPolicy(**p) for p in seed["routing_policies"]}
    groups = _by_name(seed["bgp_peer_groups"])
    sessions = {s["local_device"]: s for s in seed["bgp_sessions"]}
    assert set(sessions) == {"site-edge-01", "carrier-a"}

    def policy_of(device: str, field: str) -> RoutingPolicy:
        return policies[groups[sessions[device]["peer_group"]][field]]

    site_export = policy_of("site-edge-01", "export_policies")
    carrier_export = policy_of("carrier-a", "export_policies")
    assert (site_export.accept_prefixes, site_export.default_action) == (
        ["10.40.10.0/24 exact", "10.40.20.0/24 exact"],
        "reject",
    )
    assert (carrier_export.accept_prefixes, carrier_export.default_action) == (
        ["10.50.10.0/24 exact", "10.50.99.0/24 exact"],
        "reject",
    )
    for device in sessions:
        imported = policy_of(device, "import_policies")
        assert (imported.accept_prefixes, imported.default_action) == ([], "accept")


def test_the_session_is_seeded_on_both_ends(seed: dict[str, Any]):
    pairs = {(s["local_device"], s["remote_device"], s["local_ip"], s["remote_ip"]) for s in seed["bgp_sessions"]}
    assert pairs == {
        ("site-edge-01", "carrier-a", "10.41.1.0/31", "10.41.1.1/31"),
        ("carrier-a", "site-edge-01", "10.41.1.1/31", "10.41.1.0/31"),
    }


class TestNothingLandsOnDcfabric:
    """Seeding site_edge beside a seeded dcfabric must not update a dcfabric record."""

    def test_devices(self, seed: dict[str, Any], dcfabric: dict[str, Any]):
        assert not {d["name"] for d in seed["devices"]} & {d["name"] for d in dcfabric["devices"]}

    def test_organization_location_and_as_records(self, seed: dict[str, Any], dcfabric: dict[str, Any]):
        assert seed["organization"]["name"] != dcfabric["organization"]["name"]
        assert seed["location"]["shortname"] != dcfabric["location"]["shortname"]
        assert not {a["asn"] for a in seed["autonomous_systems"]} & {a["asn"] for a in dcfabric["autonomous_systems"]}
        assert not {a["name"] for a in seed["autonomous_systems"]} & {a["name"] for a in dcfabric["autonomous_systems"]}

    def test_prefixes_and_addresses(self, seed: dict[str, Any], dcfabric: dict[str, Any]):
        def networks(data: dict[str, Any]) -> list[IPv4Network]:
            found = [IPv4Network(p["prefix"]) for p in data.get("ip_prefixes") or []]
            found += [IPv4Network(i["ip_address"], strict=False) for i in data["interfaces"] if i.get("ip_address")]
            found += [IPv4Network(d["management_ip"], strict=False) for d in data["devices"]]
            return found

        ours, theirs = networks(seed), networks(dcfabric)
        clashes = [(a, b) for a in ours for b in theirs if a.overlaps(b)]
        assert clashes == []

    def test_policies_and_peer_groups(self, seed: dict[str, Any], dcfabric: dict[str, Any]):
        assert not {p["name"] for p in seed["routing_policies"]} & {p["name"] for p in dcfabric["routing_policies"]}
        assert not {g["name"] for g in seed["bgp_peer_groups"]} & {g["name"] for g in dcfabric["bgp_peer_groups"]}
