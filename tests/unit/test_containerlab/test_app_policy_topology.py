"""Unit tests for the app_policy containerlab topology (spec 019 T006, T007, research R12).

A sibling of test_site_edge_topology.py: the same address-registry invariants
for the third lab, so all three run at once without sharing an address.

Subnet registry (one /24 per lab, dev/knowledge/host-resource-registry.md):
    172.20.20.0/24  project-network-synapse-quattro  spine-leaf-lab
    172.20.21.0/24  snapl                            dcfabric
    172.20.22.0/24  snapl                            site_edge
    172.20.23.0/24  snapl                            app_policy (this lab)
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).parents[3]
TOPOLOGY_PATH = _ROOT / "containerlab" / "app_policy.yml"
DCFABRIC_PATH = _ROOT / "containerlab" / "dcfabric.yml"
FRR_CONF_PATH = _ROOT / "containerlab" / "app_policy" / "fw-01-frr.conf"
REGISTRY_PATH = _ROOT / "dev" / "knowledge" / "host-resource-registry.md"

APP_POLICY_SUBNET = IPv4Network("172.20.23.0/24")
OTHER_SUBNETS = (IPv4Network("172.20.20.0/24"), IPv4Network("172.20.21.0/24"), IPv4Network("172.20.22.0/24"))

PINS = {
    "fw-01": "172.20.23.11",
    "dc-leaf": "172.20.23.21",
    "corp-host": "172.20.23.31",
    "web-01": "172.20.23.41",
    "api-01": "172.20.23.42",
    "db-01": "172.20.23.43",
    "api-02": "172.20.23.44",
}
HOSTS = ("corp-host", "web-01", "api-01", "db-01", "api-02")
LINUX_NODES = ("fw-01", *HOSTS)

# Research R12: each host's data address and its gateway.
HOST_ADDRESSING = {
    "corp-host": ("10.60.10.10/24", "10.60.10.1"),
    "web-01": ("10.60.21.10/24", "10.60.21.1"),
    "api-01": ("10.60.22.10/24", "10.60.22.1"),
    "db-01": ("10.60.23.10/24", "10.60.23.1"),
    "api-02": ("10.60.24.10/24", "10.60.24.1"),
}

# The providers' service ports (research R12): a listener answers the traffic checks.
LISTENERS = {"web-01": "443", "api-01": "8080", "api-02": "8080", "db-01": "5432"}

LINKS = {
    frozenset({"corp-host:eth1", "fw-01:eth1"}),
    frozenset({"fw-01:eth2", "dc-leaf:e1-1"}),
    frozenset({"dc-leaf:e1-2", "web-01:eth1"}),
    frozenset({"dc-leaf:e1-3", "api-01:eth1"}),
    frozenset({"dc-leaf:e1-4", "db-01:eth1"}),
    frozenset({"dc-leaf:e1-5", "api-02:eth1"}),
}

KEY_BIND = "../.snapl/app_policy_id_ed25519.pub:/etc/snapl/authorized_keys:ro"


@pytest.fixture(scope="module")
def topology() -> dict:
    return yaml.safe_load(TOPOLOGY_PATH.read_text())


@pytest.fixture(scope="module")
def nodes(topology: dict) -> dict:
    return topology["topology"]["nodes"]


@pytest.fixture(scope="module")
def links(topology: dict) -> list[frozenset[str]]:
    return [frozenset(link["endpoints"]) for link in topology["topology"]["links"]]


def _kind(topology: dict, node: dict) -> str:
    return node.get("kind", topology["topology"].get("defaults", {}).get("kind"))


def _image(topology: dict, node: dict) -> str:
    return node.get("image", topology["topology"]["kinds"].get(_kind(topology, node), {}).get("image"))


def test_the_lab_is_named_app_policy(topology: dict) -> None:
    """Container names come out as clab-app-policy-<node>, which the lab tasks rely on."""
    assert topology["name"] == "app-policy"


def test_declares_its_own_mgmt_network(topology: dict) -> None:
    assert topology["mgmt"]["network"] == "clab-snapl-app-policy"
    assert topology["mgmt"]["ipv4-subnet"] == str(APP_POLICY_SUBNET)


def test_mgmt_network_overlaps_no_other_registered_lab(topology: dict) -> None:
    subnet = IPv4Network(topology["mgmt"]["ipv4-subnet"])
    for other in OTHER_SUBNETS:
        assert not subnet.overlaps(other), f"{subnet} overlaps {other}"


def test_the_registry_lists_this_lab() -> None:
    """T007: the subnet and the bridge are registered, so no later lab takes them."""
    rows = [line for line in REGISTRY_PATH.read_text().splitlines() if line.startswith("|")]
    assert any(str(APP_POLICY_SUBNET) in row and "clab-snapl-app-policy" in row for row in rows)


def test_the_nodes_are_research_r12s(nodes: dict) -> None:
    assert set(nodes) == set(PINS)


@pytest.mark.parametrize(("name", "pin"), sorted(PINS.items()))
def test_every_node_is_pinned_inside_the_subnet(nodes: dict, name: str, pin: str) -> None:
    assert nodes[name]["mgmt-ipv4"] == pin
    assert IPv4Address(pin) in APP_POLICY_SUBNET


def test_dc_leaf_is_srlinux_on_the_same_pinned_image_as_dcfabric(topology: dict, nodes: dict) -> None:
    dcfabric = yaml.safe_load(DCFABRIC_PATH.read_text())
    assert _kind(topology, nodes["dc-leaf"]) == "nokia_srlinux"
    assert _image(topology, nodes["dc-leaf"]) == dcfabric["topology"]["kinds"]["nokia_srlinux"]["image"]


def test_fw_01_uses_the_local_fw_image(topology: dict, nodes: dict) -> None:
    assert _kind(topology, nodes["fw-01"]) == "linux"
    assert _image(topology, nodes["fw-01"]) == "snapl/fw:lab"


@pytest.mark.parametrize("name", HOSTS)
def test_every_host_uses_the_local_app_host_image(topology: dict, nodes: dict, name: str) -> None:
    assert _kind(topology, nodes[name]) == "linux"
    assert _image(topology, nodes[name]) == "snapl/app-host:lab"


def test_the_links_are_research_r12s(links: list[frozenset[str]]) -> None:
    assert len(links) == len(set(links)), "a link is declared twice"
    assert set(links) == LINKS


@pytest.mark.parametrize("name", LINUX_NODES)
def test_every_linux_node_mounts_the_labs_public_key(nodes: dict, name: str) -> None:
    """Key-only SSH as `snapl` (FR-038); the start script installs it for the user."""
    assert KEY_BIND in nodes[name].get("binds", []), name


@pytest.mark.parametrize(("name", "addressing"), sorted(HOST_ADDRESSING.items()))
def test_every_host_sets_its_data_address_and_route(nodes: dict, name: str, addressing: tuple[str, str]) -> None:
    """Hosts route only the data plane into the lab. Their default route stays on
    the management network, so SSH replies to the Mac never take the data plane."""
    address, gateway = addressing
    lines = nodes[name].get("exec", [])
    assert f"ip addr add {address} dev eth1" in lines, name
    assert f"ip route add 10.60.0.0/16 via {gateway} dev eth1" in lines, name
    assert not any("default" in line for line in lines), name


@pytest.mark.parametrize(("name", "port"), sorted(LISTENERS.items()))
def test_every_provider_listens_on_its_service_port(nodes: dict, name: str, port: str) -> None:
    assert nodes[name].get("env", {}).get("SNAPL_LISTEN") == port


def test_consumers_listen_on_nothing(nodes: dict) -> None:
    for name in ("corp-host", "fw-01"):
        assert "SNAPL_LISTEN" not in nodes[name].get("env", {}), name


def test_fw_01_addresses_both_zone_sides_and_forwards(nodes: dict) -> None:
    fw = nodes["fw-01"]
    assert "ip addr add 10.60.10.1/24 dev eth1" in fw["exec"]
    assert "ip addr add 10.60.1.1/31 dev eth2" in fw["exec"]
    assert str(fw.get("sysctls", {}).get("net.ipv4.ip_forward")) == "1"


def test_fw_01_mounts_its_frr_config(nodes: dict) -> None:
    assert "app_policy/fw-01-frr.conf:/etc/frr/frr.conf:ro" in nodes["fw-01"]["binds"]


def test_every_gateway_is_on_its_hosts_subnet() -> None:
    for name, (address, gateway) in HOST_ADDRESSING.items():
        assert IPv4Address(gateway) in IPv4Interface(address).network, name


def test_the_dc_hosts_are_inside_the_dc_zone_and_corp_is_not() -> None:
    """Research R12: corp = 10.60.10.0/24, dc = 10.60.16.0/20."""
    dc = IPv4Network("10.60.16.0/20")
    for name, (address, _) in HOST_ADDRESSING.items():
        inside = IPv4Interface(address).ip in dc
        assert inside == (name != "corp-host"), name


def test_frr_peers_with_dc_leaf_and_announces_corp() -> None:
    conf = FRR_CONF_PATH.read_text()
    assert "router bgp 65311" in conf
    assert "neighbor 10.60.1.0 remote-as 65310" in conf
    assert "network 10.60.10.0/24" in conf
