"""Unit tests for dependency-ordered data ingestion (seed).

Covers YAML parsing, dependency ordering of ``SEED_ORDER``, upsert-by-default
semantics, validation rejection, and idempotent re-run behaviour. Uses a mock
SDK client so no Infrahub is needed.
"""

from __future__ import annotations

import pathlib
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

if TYPE_CHECKING:
    from pathlib import Path

import pytest
import yaml

from snapl_intent.exceptions import IntentConnectionError, IntentValidationError
from snapl_intent.infrahub.seed import (
    SEED_DEFERRED,
    SEED_ORDER,
    SeedIngester,
    load_seed_file,
)

# Full dependency order = SEED_ORDER plus remaining deferred sections
# (IP-namespace, interfaces, RoutingProtocol shadow copies — see
# T028-followup). Invariants below cover the whole chain so they remain
# meaningful as deferred sections graduate into SEED_ORDER.
FULL_ORDER: list[str] = SEED_ORDER + SEED_DEFERRED

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# YAML parsing
# ---------------------------------------------------------------------------


class TestLoadSeedFile:
    def test_load_valid_yaml(self, tmp_path: Path):
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump({"devices": [{"name": "spine-01"}]}))

        data = load_seed_file(path)

        assert data["devices"][0]["name"] == "spine-01"

    def test_load_empty_file_returns_empty_dict(self, tmp_path: Path):
        path = tmp_path / "empty.yml"
        path.write_text("")

        assert load_seed_file(path) == {}

    def test_load_missing_file_raises(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            load_seed_file(tmp_path / "nope.yml")

    def test_load_malformed_yaml_raises_validation(self, tmp_path: Path):
        path = tmp_path / "bad.yml"
        path.write_text("devices:\n  - name: spine-01\n   bad-indent")

        with pytest.raises(IntentValidationError):
            load_seed_file(path)


# ---------------------------------------------------------------------------
# Dependency ordering
# ---------------------------------------------------------------------------


class TestSeedOrder:
    def test_supporting_entities_precede_devices(self):
        assert FULL_ORDER.index("organization") < FULL_ORDER.index("devices")
        assert FULL_ORDER.index("manufacturer") < FULL_ORDER.index("devices")
        assert FULL_ORDER.index("platform") < FULL_ORDER.index("devices")
        assert FULL_ORDER.index("device_types") < FULL_ORDER.index("devices")
        assert FULL_ORDER.index("location") < FULL_ORDER.index("devices")
        assert FULL_ORDER.index("autonomous_systems") < FULL_ORDER.index("devices")

    def test_interfaces_come_after_devices(self):
        assert FULL_ORDER.index("devices") < FULL_ORDER.index("interfaces")

    def test_bgp_sessions_come_last(self):
        assert FULL_ORDER.index("bgp_peer_groups") < FULL_ORDER.index("bgp_sessions")
        assert FULL_ORDER.index("interfaces") < FULL_ORDER.index("bgp_sessions")

    def test_active_and_deferred_are_disjoint(self):
        assert set(SEED_ORDER).isdisjoint(SEED_DEFERRED)

    def test_vrfs_precede_devices(self):
        assert SEED_ORDER.index("vrfs") < SEED_ORDER.index("devices")

    def test_ip_prefixes_precede_devices(self):
        assert SEED_ORDER.index("ip_prefixes") < SEED_ORDER.index("devices")

    def test_vrfs_follow_autonomous_systems(self):
        assert SEED_ORDER.index("autonomous_systems") < SEED_ORDER.index("vrfs")

    def test_interfaces_in_seed_order(self):
        assert "interfaces" in SEED_ORDER

    def test_interfaces_not_deferred(self):
        assert "interfaces" not in SEED_DEFERRED

    def test_interfaces_follow_devices_in_seed_order(self):
        assert SEED_ORDER.index("devices") < SEED_ORDER.index("interfaces")


# ---------------------------------------------------------------------------
# Ingester — order, upsert, idempotency
# ---------------------------------------------------------------------------


def _stub_node(name: str = "name") -> MagicMock:
    """Return a fake Infrahub node with a ``save`` coroutine."""
    node = MagicMock(name=name)
    node.save = AsyncMock()
    return node


class TestSeedIngester:
    def _make_client(self) -> MagicMock:
        client = MagicMock()
        # ``create`` returns a node which the ingester then saves.
        client.create = AsyncMock(side_effect=lambda **kwargs: _stub_node(name=kwargs.get("kind", "node")))
        # ``all`` returns existing nodes — empty for a first run.
        client.all = AsyncMock(return_value=[])
        client.filters = AsyncMock(return_value=[])
        return client

    async def test_ingest_upserts_in_declared_order(self, tmp_path: Path):
        # Attribute-only sections — no relationship resolution needed, so the
        # default ``filters=[]`` mock is sufficient. Relationship resolution is
        # covered by ``test_ingest_resolves_relationships_to_peer_ids`` below.
        dataset: dict[str, Any] = {
            "organization": {"name": "Test Org"},
            "location": {"name": "Lab", "shortname": "lab"},
            "manufacturer": {"name": "Nokia"},
            "platform": {"name": "SR Linux"},
        }
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)

        result = await ingester.seed(use_case="dcfabric", data_path=path, branch="main")

        assert client.create.await_count == len(dataset)
        create_kinds = [call.kwargs.get("kind") for call in client.create.await_args_list]
        assert any("Organization" in (k or "") for k in create_kinds)
        assert result.use_case == "dcfabric"
        assert result.branch == "main"
        assert result.devices_created == 0
        assert result.total_records == len(dataset)

    async def test_ingest_resolves_relationships_to_peer_ids(self, tmp_path: Path):
        dataset: dict[str, Any] = {
            "device_types": [
                {"name": "IXR-D2", "manufacturer": "Nokia"},
            ],
        }
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))

        peer = _stub_node()
        peer.id = "mfr-1"

        async def fake_filters(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "OrganizationManufacturer" and kwargs.get("name__value") == "Nokia":
                return [peer]
            return []

        client = self._make_client()
        client.filters = AsyncMock(side_effect=fake_filters)
        ingester = SeedIngester(client=client)

        await ingester.seed(use_case="dcfabric", data_path=path)

        device_type_call = next(
            call for call in client.create.await_args_list if call.kwargs.get("kind") == "DcimDeviceType"
        )
        assert device_type_call.kwargs["data"]["manufacturer"] == "mfr-1"

    async def test_ingest_raises_when_relationship_peer_missing(self, tmp_path: Path):
        dataset: dict[str, Any] = {
            "device_types": [
                {"name": "IXR-D2", "manufacturer": "Unknown"},
            ],
        }
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)

        with pytest.raises(IntentValidationError, match="Unresolved manufacturer"):
            await ingester.seed(use_case="dcfabric", data_path=path)

    async def test_ingest_second_run_upserts_in_place(self, tmp_path: Path):
        dataset: dict[str, Any] = {
            "organization": {"name": "Test Org"},
            "location": {"name": "Lab", "shortname": "lab"},
            "manufacturer": {"name": "Nokia"},
            "platform": {"name": "SR Linux"},
        }
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)

        await ingester.seed(use_case="dcfabric", data_path=path)
        create_calls_before = client.create.await_count

        # Second run: ``filters`` now returns an existing node so the ingester
        # takes the update branch instead of calling ``create``.
        existing = _stub_node(name="existing")
        existing.name = MagicMock(value="Test Org")
        client.filters.return_value = [existing]

        result = await ingester.seed(use_case="dcfabric", data_path=path)

        # No new create calls after the second seed — everything was an upsert.
        assert client.create.await_count == create_calls_before
        assert result.total_records == len(dataset)

    async def test_missing_data_path_raises(self, tmp_path: Path):
        client = self._make_client()
        ingester = SeedIngester(client=client)

        with pytest.raises(FileNotFoundError):
            await ingester.seed(use_case="dcfabric", data_path=tmp_path / "nope.yml")

    async def test_validation_error_for_device_without_required_fields(self, tmp_path: Path):
        # Device missing required 'role' — ingester should refuse before SDK.
        dataset = {"devices": [{"name": "incomplete"}]}
        path = tmp_path / "bad.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)

        with pytest.raises(IntentValidationError):
            await ingester.seed(use_case="dcfabric", data_path=path)

    async def test_connection_failure_translated(self, tmp_path: Path):
        dataset = {"organization": {"name": "Test Org"}}
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        client.create.side_effect = OSError("connection refused")
        ingester = SeedIngester(client=client)

        with pytest.raises(IntentConnectionError):
            await ingester.seed(use_case="dcfabric", data_path=path)


# ---------------------------------------------------------------------------
# Namespace bootstrap (Milestone B)
# ---------------------------------------------------------------------------


class TestNamespaceBootstrap:
    """Default IpamNamespace ID is looked up once and injected into vrfs/ip_prefixes."""

    def _make_client_with_namespace(self, ns_id: str = "ns-1") -> MagicMock:
        ns = _stub_node("namespace")
        ns.id = ns_id

        async def fake_filters(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "IpamNamespace":
                return [ns]
            return []

        client = MagicMock()
        client.create = AsyncMock(side_effect=lambda **kwargs: _stub_node(kwargs.get("kind", "node")))
        client.filters = AsyncMock(side_effect=fake_filters)
        return client

    async def test_vrfs_inject_namespace_id(self, tmp_path: Path):
        dataset = {"vrfs": [{"name": "default", "description": "Global VRF"}]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client_with_namespace("ns-1")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        vrf_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamVRF")
        assert vrf_call.kwargs["data"]["namespace"] == "ns-1"

    async def test_ip_prefixes_inject_namespace_id(self, tmp_path: Path):
        dataset = {"ip_prefixes": [{"prefix": "10.0.0.0/8", "status": "active"}]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client_with_namespace("ns-1")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        prefix_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamPrefix")
        assert prefix_call.kwargs["data"]["ip_namespace"] == "ns-1"

    async def test_missing_namespace_raises_validation_error(self, tmp_path: Path):
        dataset = {"vrfs": [{"name": "default"}]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = MagicMock()
        client.filters = AsyncMock(return_value=[])
        client.create = AsyncMock(side_effect=lambda **_: _stub_node())
        ingester = SeedIngester(client=client)

        with pytest.raises(IntentValidationError, match="namespace"):
            await ingester.seed(use_case="dcfabric", data_path=path)

    async def test_namespace_fetched_once_for_multiple_sections(self, tmp_path: Path):
        dataset = {
            "vrfs": [{"name": "default"}, {"name": "mgmt"}],
            "ip_prefixes": [{"prefix": "10.0.0.0/8", "status": "active"}],
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client_with_namespace("ns-1")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        ns_calls = [c for c in client.filters.await_args_list if c.kwargs.get("kind") == "IpamNamespace"]
        assert len(ns_calls) == 1


# ---------------------------------------------------------------------------
# Milestone C — interfaces + IP materialisation
# ---------------------------------------------------------------------------


def _make_client_with_ns_and_peers(
    ns_id: str = "ns-1",
    device_id: str = "dev-1",
) -> MagicMock:
    """Client stub that resolves IpamNamespace, DcimDevice and common device peers."""
    ns = _stub_node("namespace")
    ns.id = ns_id
    device = _stub_node("device")
    device.id = device_id

    async def fake_filters(*, kind: str, **kwargs: Any) -> list[Any]:
        if kind == "IpamNamespace":
            return [ns]
        if kind == "DcimDevice":
            return [device]
        if kind in ("DcimDeviceType", "DcimPlatform", "LocationSite", "RoutingAutonomousSystem"):
            peer = _stub_node(kind)
            peer.id = f"{kind}-id"
            return [peer]
        # upsert lookups (InterfacePhysical, IpamIPAddress, ...) — nothing exists yet
        return []

    client = MagicMock()
    client.create = AsyncMock(side_effect=lambda **kw: _stub_node(kw.get("kind", "node")))
    client.filters = AsyncMock(side_effect=fake_filters)
    return client


class TestInterfaceSeeding:
    """Milestone C — interfaces promoted from SEED_DEFERRED to SEED_ORDER."""

    async def test_interface_device_relationship_resolved(self, tmp_path: Path):
        dataset = {
            "interfaces": [
                {"device": "spine-01", "name": "ethernet-1/1", "role": "fabric"},
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_client_with_ns_and_peers(device_id="dev-1")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        iface_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "InterfacePhysical")
        assert iface_call.kwargs["data"]["device"] == "dev-1"

    async def test_interface_ip_address_materialised(self, tmp_path: Path):
        """ip_address on an interface creates an IpamIPAddress node."""
        dataset = {
            "interfaces": [
                {
                    "device": "spine-01",
                    "name": "ethernet-1/1",
                    "role": "fabric",
                    "ip_address": "10.10.1.0/31",
                },
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_client_with_ns_and_peers()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        ip_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamIPAddress")
        assert ip_call.kwargs["data"]["address"] == "10.10.1.0/31"
        assert ip_call.kwargs["data"]["ip_namespace"] == "ns-1"

    async def test_interface_ip_addresses_rel_populated(self, tmp_path: Path):
        """ip_address materialisation wires IpamIPAddress id into ip_addresses list."""
        ip_node = _stub_node("ip")
        ip_node.id = "ip-1"

        async def fake_create(**kw: Any) -> MagicMock:
            if kw.get("kind") == "IpamIPAddress":
                return ip_node
            return _stub_node(kw.get("kind", "node"))

        dataset = {
            "interfaces": [
                {
                    "device": "spine-01",
                    "name": "ethernet-1/1",
                    "role": "fabric",
                    "ip_address": "10.10.1.0/31",
                },
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_client_with_ns_and_peers()
        client.create = AsyncMock(side_effect=fake_create)
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        iface_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "InterfacePhysical")
        assert iface_call.kwargs["data"].get("ip_addresses") == ["ip-1"]

    async def test_interface_without_ip_skips_materialisation(self, tmp_path: Path):
        """Interface with no ip_address creates no IpamIPAddress."""
        dataset = {
            "interfaces": [
                {"device": "spine-01", "name": "lo0", "role": "loopback"},
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_client_with_ns_and_peers()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        ip_creates = [c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamIPAddress"]
        assert ip_creates == []

    async def test_interface_lookup_uses_device_ids_filter(self, tmp_path: Path):
        """Upsert lookup for existing InterfacePhysical uses device__ids, not device__value."""
        dataset = {
            "interfaces": [
                {"device": "spine-01", "name": "ethernet-1/1", "role": "fabric"},
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_client_with_ns_and_peers(device_id="dev-42")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        iface_lookup = next(c for c in client.filters.await_args_list if c.kwargs.get("kind") == "InterfacePhysical")
        assert iface_lookup.kwargs.get("device__ids") == ["dev-42"]
        assert "device__value" not in iface_lookup.kwargs

    async def test_interface_idempotency_on_second_run(self, tmp_path: Path):
        """Second seed run finds existing InterfacePhysical and updates in place."""
        dataset = {
            "interfaces": [
                {"device": "spine-01", "name": "ethernet-1/1", "role": "fabric"},
            ]
        }
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        existing_iface = _stub_node("existing-iface")

        async def fake_filters_second(*, kind: str, **kwargs: Any) -> list[Any]:
            ns = _stub_node("namespace")
            ns.id = "ns-1"
            device = _stub_node("device")
            device.id = "dev-1"
            if kind == "IpamNamespace":
                return [ns]
            if kind == "DcimDevice":
                return [device]
            if kind == "InterfacePhysical":
                return [existing_iface]
            return []

        client = _make_client_with_ns_and_peers()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)
        creates_after_first = client.create.await_count

        client.filters = AsyncMock(side_effect=fake_filters_second)
        await ingester.seed(use_case="dcfabric", data_path=path)

        # No new InterfacePhysical created on second run.
        assert client.create.await_count == creates_after_first


# ---------------------------------------------------------------------------
# Milestone C (Broad) — management_ip → IpamIPAddress + primary_address
# ---------------------------------------------------------------------------


class TestDeviceManagementIP:
    """management_ip on a device is materialised as IpamIPAddress and wired to primary_address."""

    def _make_client(self, ns_id: str = "ns-1") -> MagicMock:
        ns = _stub_node("namespace")
        ns.id = ns_id

        async def fake_filters(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "IpamNamespace":
                return [ns]
            if kind in ("DcimDeviceType", "DcimPlatform", "LocationSite", "RoutingAutonomousSystem"):
                peer = _stub_node(kind)
                peer.id = f"{kind}-id"
                return [peer]
            return []

        client = MagicMock()
        client.create = AsyncMock(side_effect=lambda **kw: _stub_node(kw.get("kind", "node")))
        client.filters = AsyncMock(side_effect=fake_filters)
        return client

    def _minimal_device(self, *, management_ip: str | None = None) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": "spine-01",
            "role": "spine",
            "use_case": "dcfabric",
            "device_type": "7220 IXR-D3",
            "location": "local-lab",
        }
        if management_ip is not None:
            d["management_ip"] = management_ip
        return d

    async def test_management_ip_creates_ipam_address(self, tmp_path: Path):
        dataset = {"devices": [self._minimal_device(management_ip="10.0.0.1/24")]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        ip_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamIPAddress")
        assert ip_call.kwargs["data"]["address"] == "10.0.0.1/24"
        assert ip_call.kwargs["data"]["ip_namespace"] == "ns-1"

    async def test_management_ip_wires_primary_address(self, tmp_path: Path):
        """primary_address on the DcimDevice is set to the IpamIPAddress id."""
        ip_node = _stub_node("ip")
        ip_node.id = "mgmt-ip-1"

        async def fake_create(**kw: Any) -> MagicMock:
            if kw.get("kind") == "IpamIPAddress":
                return ip_node
            return _stub_node(kw.get("kind", "node"))

        dataset = {"devices": [self._minimal_device(management_ip="10.0.0.1/24")]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        client.create = AsyncMock(side_effect=fake_create)
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        device_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "DcimDevice")
        assert device_call.kwargs["data"].get("primary_address") == "mgmt-ip-1"

    async def test_device_without_management_ip_skips_materialisation(self, tmp_path: Path):
        """Device without management_ip creates no IpamIPAddress."""
        dataset = {"devices": [self._minimal_device()]}
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = self._make_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        ip_creates = [c for c in client.create.await_args_list if c.kwargs.get("kind") == "IpamIPAddress"]
        assert ip_creates == []


# ---------------------------------------------------------------------------
# Milestone D — BGP peer-group shadow copies + BGP sessions
# ---------------------------------------------------------------------------


def _make_bgp_client(
    ns_id: str = "ns-1",
    vrf_id: str = "vrf-1",
    spine01_id: str = "dev-s1",
    spine02_id: str = "dev-s2",
) -> MagicMock:
    """Client stub that resolves namespace, VRF, spine devices, and AS nodes."""
    ns = _stub_node("namespace")
    ns.id = ns_id
    vrf = _stub_node("vrf")
    vrf.id = vrf_id
    spine01 = _stub_node("spine-01")
    spine01.id = spine01_id
    spine02 = _stub_node("spine-02")
    spine02.id = spine02_id

    def _as_node(asn: int) -> MagicMock:
        node = _stub_node(f"as-{asn}")
        node.id = f"as-id-{asn}"
        return node

    async def fake_filters(*, kind: str, **kwargs: Any) -> list[Any]:
        if kind == "IpamNamespace":
            return [ns]
        if kind == "IpamVRF":
            return [vrf]
        if kind == "DcimDevice":
            name = kwargs.get("name__value")
            if name == "spine-01":
                return [spine01]
            if name == "spine-02":
                return [spine02]
        if kind == "RoutingAutonomousSystem":
            asn = kwargs.get("asn__value")
            if asn is not None:
                return [_as_node(asn)]
        # upsert lookups (BGPPeerGroup, BGPSession, IpamIPAddress, ...) — nothing exists yet
        return []

    client = MagicMock()
    client.create = AsyncMock(side_effect=lambda **kw: _stub_node(kw.get("kind", "node")))
    client.filters = AsyncMock(side_effect=fake_filters)
    return client


def _minimal_bgp_dataset(*, num_spines: int = 2) -> dict[str, Any]:
    """Two sessions (one per spine) using the same peer group."""
    sessions = [
        {
            "description": f"spine-0{i} <-> leaf-01 eBGP",
            "session_type": "EXTERNAL",
            "role": "backbone",
            "local_device": f"spine-0{i}",
            "remote_device": "leaf-01",
            "local_as": 65000 + i - 1,
            "remote_as": 65011,
            "peer_group": "underlay-ipv4",
        }
        for i in range(1, num_spines + 1)
    ]
    return {
        "bgp_peer_groups": [
            {
                "name": "underlay-ipv4",
                "description": "eBGP underlay peer group",
                "address_family": "ipv4",
                "send_community": True,
            }
        ],
        "bgp_sessions": sessions,
    }


class TestBGPPeerGroupShadowCopies:
    """Milestone D — one BGPPeerGroup shadow per (peer_group, device) pair."""

    async def test_creates_one_shadow_per_device(self, tmp_path: Path):
        """Two sessions with different local_devices → two BGPPeerGroup creates."""
        dataset = _minimal_bgp_dataset(num_spines=2)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_creates = [c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup"]
        assert len(pg_creates) == 2

    async def test_shadow_name_is_scoped_to_device(self, tmp_path: Path):
        """Shadow name = '{pg_name}@{device_name}'."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup")
        assert pg_call.kwargs["data"]["name"] == "underlay-ipv4@spine-01"

    async def test_shadow_description_is_scoped(self, tmp_path: Path):
        """Shadow description includes device name for RoutingProtocol uniqueness."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup")
        desc = pg_call.kwargs["data"]["description"]
        assert "spine-01" in desc

    async def test_shadow_wires_device_and_vrf(self, tmp_path: Path):
        """Shadow has device=dev_id and vrf=vrf_id in payload."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client(vrf_id="vrf-42", spine01_id="dev-99")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup")
        assert pg_call.kwargs["data"]["device"] == "dev-99"
        assert pg_call.kwargs["data"]["vrf"] == "vrf-42"

    async def test_shadow_defaults_status_active(self, tmp_path: Path):
        """YAML entry without status → shadow payload has status='active'."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup")
        assert pg_call.kwargs["data"]["status"] == "active"

    async def test_peer_group_idempotent(self, tmp_path: Path):
        """Second seed run finds existing shadow by scoped name — no new BGPPeerGroup create."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)
        pg_creates_first_run = [
            c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup"
        ]

        existing_shadow = _stub_node("existing-shadow")
        existing_shadow.id = "shadow-id"

        original_filters = client.filters.side_effect

        async def filters_with_existing(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "RoutingBGPPeerGroup" and kwargs.get("name__value") == "underlay-ipv4@spine-01":
                return [existing_shadow]
            return await original_filters(kind=kind, **kwargs)

        client.filters = AsyncMock(side_effect=filters_with_existing)
        await ingester.seed(use_case="dcfabric", data_path=path)

        pg_creates_total = [c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPPeerGroup"]
        assert len(pg_creates_total) == len(pg_creates_first_run)

    async def test_missing_vrf_raises_validation_error(self, tmp_path: Path):
        """No VRF in Infrahub → IntentValidationError before any BGP creates."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        async def no_vrf(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "IpamNamespace":
                ns = _stub_node("ns")
                ns.id = "ns-1"
                return [ns]
            return []

        client = MagicMock()
        client.create = AsyncMock(side_effect=lambda **_: _stub_node())
        client.filters = AsyncMock(side_effect=no_vrf)
        ingester = SeedIngester(client=client)

        with pytest.raises(IntentValidationError, match="VRF"):
            await ingester.seed(use_case="dcfabric", data_path=path)


class TestBGPSessionSeeding:
    """Milestone D — BGPSession upsert with full relationship resolution."""

    async def test_session_device_resolved_from_local_device(self, tmp_path: Path):
        """device in payload = resolved local_device DcimDevice id."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client(spine01_id="dev-spine01")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession")
        assert session_call.kwargs["data"]["device"] == "dev-spine01"

    async def test_session_local_as_resolved_by_asn(self, tmp_path: Path):
        """local_as integer → RoutingAutonomousSystem id."""
        as_node = _stub_node("as")
        as_node.id = "as-65000"

        original_client = _make_bgp_client()
        original_side = original_client.filters.side_effect

        async def with_as(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "RoutingAutonomousSystem" and kwargs.get("asn__value") == 65000:
                return [as_node]
            return await original_side(kind=kind, **kwargs)

        original_client.filters = AsyncMock(side_effect=with_as)
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))
        ingester = SeedIngester(client=original_client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_call = next(
            c for c in original_client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession"
        )
        assert session_call.kwargs["data"]["local_as"] == "as-65000"

    async def test_session_peer_group_resolves_to_device_shadow(self, tmp_path: Path):
        """peer_group in session payload = shadow id for local_device, not the prototype."""
        shadow_node = _stub_node("shadow")
        shadow_node.id = "shadow-spine01"

        original_client = _make_bgp_client()
        original_side = original_client.filters.side_effect

        async def with_shadow(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "RoutingBGPPeerGroup" and kwargs.get("name__value") == "underlay-ipv4@spine-01":
                return [shadow_node]
            return await original_side(kind=kind, **kwargs)

        original_client.filters = AsyncMock(side_effect=with_shadow)
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))
        ingester = SeedIngester(client=original_client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_call = next(
            c for c in original_client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession"
        )
        assert session_call.kwargs["data"].get("peer_group") == "shadow-spine01"

    async def test_session_uses_description_for_upsert_lookup(self, tmp_path: Path):
        """Upsert lookup uses description__value, not local_device/remote_device."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_lookups = [c for c in client.filters.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession"]
        assert session_lookups, "Expected at least one RoutingBGPSession filter call"
        assert all("description__value" in c.kwargs for c in session_lookups)

    async def test_session_idempotent(self, tmp_path: Path):
        """Second seed run finds existing session by description — no new create."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client()
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)
        creates_after_first = client.create.await_count

        existing_session = _stub_node("existing-session")

        original_side = client.filters.side_effect

        async def filters_with_existing_session(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == "RoutingBGPSession":
                return [existing_session]
            return await original_side(kind=kind, **kwargs)

        client.filters = AsyncMock(side_effect=filters_with_existing_session)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_creates = [c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession"]
        first_run_session_count = sum(
            1
            for c in client.create.await_args_list[:creates_after_first]
            if c.kwargs.get("kind") == "RoutingBGPSession"
        )
        total_session_creates = len(session_creates)
        assert total_session_creates == first_run_session_count

    async def test_session_vrf_wired(self, tmp_path: Path):
        """vrf in session payload = resolved default VRF id."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump(dataset))

        client = _make_bgp_client(vrf_id="vrf-xyz")
        ingester = SeedIngester(client=client)
        await ingester.seed(use_case="dcfabric", data_path=path)

        session_call = next(c for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingBGPSession")
        assert session_call.kwargs["data"]["vrf"] == "vrf-xyz"


# ---------------------------------------------------------------------------
# Repo seed content guards (#78)
# ---------------------------------------------------------------------------


class TestRepoSeedContent:
    """Guards on the shipped seed/schema files.

    The dcfabric seed shipped an invalid ``loopback0`` name (SR Linux only
    accepts ``lo0``-``lo255``) and the schema's mtu default poisoned loopbacks
    with an mtu the device rejects — every deploy failed at apply (#78)."""

    @staticmethod
    def _package_root():
        import snapl_intent

        return pathlib.Path(snapl_intent.__file__).resolve().parent

    def _seed_interface_rows(self):
        for topo in sorted(self._package_root().glob("seed/*/topology.yml")):
            data = yaml.safe_load(topo.read_text())
            for row in data.get("interfaces", []):
                yield topo.parent.name, row

    def test_seed_interface_names_are_valid_srlinux(self):
        pattern = re.compile(r"^(ethernet-\d+/\d+|lo\d+|mgmt0)$")
        rows = list(self._seed_interface_rows())
        assert rows, "no seed interface rows found — glob broken?"
        for use_case, row in rows:
            assert pattern.match(row["name"]), (
                f"{use_case}: interface name {row['name']!r} is not a valid "
                "SR Linux interface name (device rejects the whole SET)"
            )

    def test_seed_loopbacks_carry_no_mtu(self):
        loopbacks = [(uc, row) for uc, row in self._seed_interface_rows() if row.get("role") == "loopback"]
        assert loopbacks, "expected loopback rows in the shipped seeds"
        for use_case, row in loopbacks:
            assert "mtu" not in row, f"{use_case}: loopback {row['name']!r} has an mtu — SR Linux rejects it"

    def test_schema_mtu_is_optional_without_default(self):
        dcim = yaml.safe_load((self._package_root() / "schemas" / "base" / "dcim.yml").read_text())
        generic = next(g for g in dcim["generics"] if g["name"] == "Interface" and g["namespace"] == "Dcim")
        mtu_attr = next(a for a in generic["attributes"] if a["name"] == "mtu")
        assert mtu_attr.get("optional") is True, "mtu must be optional — loopbacks cannot carry one (#78)"
        assert "default_value" not in mtu_attr, "an mtu default poisons mtu-less seed rows in the SoT (#78)"

    def test_every_session_between_seeded_devices_is_seeded_on_both_ends(self):
        """A session reaches only its ``local_device`` (the store groups by it), so a
        peer in intent needs its own, mirrored row, or it is never configured and
        the session never comes up (#311)."""
        checked = 0
        for topo in sorted(self._package_root().glob("seed/*/topology.yml")):
            data = yaml.safe_load(topo.read_text())
            devices = {row["name"] for row in data.get("devices", [])}
            ends = {(s["local_device"], s["local_ip"]): s for s in data.get("bgp_sessions", [])}
            for session in data.get("bgp_sessions", []):
                if session.get("remote_device") not in devices:
                    continue  # a peer outside intent (a carrier) has no row to mirror
                checked += 1
                where = f"{topo.parent.name}: {session['description']}"
                mirror = ends.get((session["remote_device"], session["remote_ip"]))
                assert mirror is not None, f"{where}: no session on {session['remote_device']}"
                assert mirror["remote_device"] == session["local_device"], where
                assert mirror["remote_ip"] == session["local_ip"], where
                assert (mirror["local_as"], mirror["remote_as"]) == (session["remote_as"], session["local_as"]), where
                # Both ends name a peer group, but not necessarily the same one: each
                # device gets its own copy of a group, so the ends never share one on
                # the device. site_edge gives each side its own export (spec 008, C10).
                assert bool(mirror.get("peer_group")) == bool(session.get("peer_group")), where
        assert checked, "no session between seeded devices found: glob broken?"

    def test_every_leaf_of_the_fabric_has_its_own_sessions(self):
        """#62's related gap: sessions were seeded on the spine side only, so a
        leaf had none in intent. Closed by #316 and #318 (spec 017 T013)."""
        data = yaml.safe_load((self._package_root() / "seed" / "dcfabric" / "topology.yml").read_text())
        leaves = {row["name"] for row in data["devices"] if row["role"] == "leaf"}
        with_sessions = {session["local_device"] for session in data["bgp_sessions"]}

        assert leaves, "no leaves in the dcfabric seed"
        assert leaves <= with_sessions, f"leaves with no session: {sorted(leaves - with_sessions)}"

    def test_session_descriptions_are_unique(self):
        """The seed upserts a session by its description, so two rows sharing one
        would overwrite each other (#311)."""
        for topo in sorted(self._package_root().glob("seed/*/topology.yml")):
            descriptions = [s["description"] for s in yaml.safe_load(topo.read_text()).get("bgp_sessions", [])]
            assert len(descriptions) == len(set(descriptions)), topo.parent.name


# ---------------------------------------------------------------------------
# #62: branch on every lookup, domain errors only, no silent skips
# ---------------------------------------------------------------------------


class _SdkError(Exception):
    """Stands in for an exception raised from inside the Infrahub SDK."""


_SdkError.__module__ = "infrahub_sdk.exceptions"


def _bgp_file(tmp_path: Path, dataset: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "t.yml"
    path.write_text(yaml.safe_dump(dataset or _minimal_bgp_dataset(num_spines=1)))
    return path


class TestSeedBranchIsUsedForEveryLookup:
    async def test_lookups_read_the_branch_the_seed_writes(self, tmp_path: Path):
        """Lookups read main while creates wrote the branch, so a node that
        existed only on main was updated there and branch nodes were wired to
        main's peers."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["organization"] = {"name": "Test Org"}
        dataset["vrfs"] = [{"name": "default"}]
        client = _make_bgp_client()

        await SeedIngester(client=client).seed(
            use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset), branch="feature"
        )

        lookups = client.filters.await_args_list
        assert lookups, "the seed made no lookups"
        without = [call.kwargs.get("kind") for call in lookups if call.kwargs.get("branch") != "feature"]
        assert without == [], f"lookups that did not read the branch: {without}"
        assert all(call.kwargs.get("branch") == "feature" for call in client.create.await_args_list)

    async def test_every_kind_of_lookup_reads_the_branch(self, tmp_path: Path):
        """The default namespace and VRF, a relationship's peer, the upsert's own
        lookup, the session's addresses and both BGP methods (spec 017 T013)."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["manufacturer"] = {"name": "Nokia"}
        dataset["device_types"] = [{"name": "7220 IXR-D2L", "manufacturer": "Nokia"}]
        dataset["vrfs"] = [{"name": "default"}]
        dataset["bgp_sessions"][0] |= {"local_ip": "10.10.1.0/31", "remote_ip": "10.10.1.1/31"}
        client = _make_bgp_client()
        bgp_filters = client.filters.side_effect

        async def every_peer_exists(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind in {"OrganizationManufacturer", "IpamIPAddress"}:
                return [_stub_node(kind)]
            return await bgp_filters(kind=kind, **kwargs)

        client.filters = AsyncMock(side_effect=every_peer_exists)

        await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset), branch="b")

        looked_up = {call.kwargs["kind"] for call in client.filters.await_args_list}
        assert looked_up >= {
            "IpamNamespace",
            "IpamVRF",
            "OrganizationManufacturer",
            "DcimDeviceType",
            "DcimDevice",
            "RoutingAutonomousSystem",
            "IpamIPAddress",
            "RoutingBGPPeerGroup",
            "RoutingBGPSession",
        }
        assert {call.kwargs.get("branch") for call in client.filters.await_args_list} == {"b"}


class TestSeedRaisesOnlyDomainErrors:
    async def test_an_unreachable_sot_during_the_namespace_lookup(self, tmp_path: Path):
        """The first lookup ran before the try block and escaped as a raw OSError."""
        client = _make_bgp_client()
        client.filters = AsyncMock(side_effect=OSError("connection refused"))
        path = tmp_path / "t.yml"
        path.write_text(yaml.safe_dump({"vrfs": [{"name": "default"}]}))

        with pytest.raises(IntentConnectionError, match="connection refused"):
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=path)

    @pytest.mark.parametrize("error", [OSError("connection refused"), TimeoutError("timed out")])
    @pytest.mark.parametrize("failing_kind", ["IpamNamespace", "IpamVRF", "DcimDevice", "RoutingBGPSession"])
    async def test_a_lost_connection_from_any_lookup(self, tmp_path: Path, error: Exception, failing_kind: str):
        client = _make_bgp_client()
        lookups = client.filters.side_effect

        async def fails_once_it_reaches(*, kind: str, **kwargs: Any) -> list[Any]:
            if kind == failing_kind:
                raise error
            return await lookups(kind=kind, **kwargs)

        client.filters = AsyncMock(side_effect=fails_once_it_reaches)
        dataset = _minimal_bgp_dataset(num_spines=1) | {"vrfs": [{"name": "default"}]}

        with pytest.raises(IntentConnectionError, match=str(error)) as raised:
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset))

        assert raised.value.__cause__ is error

    async def test_an_sdk_error_from_a_lookup(self, tmp_path: Path):
        client = _make_bgp_client()
        client.filters = AsyncMock(side_effect=_SdkError("graphql error"))

        with pytest.raises(IntentConnectionError, match="graphql error"):
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path))

    async def test_an_sdk_error_from_a_write(self, tmp_path: Path):
        client = _make_bgp_client()
        client.create = AsyncMock(side_effect=_SdkError("node rejected"))

        with pytest.raises(IntentConnectionError, match="node rejected"):
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path))

    async def test_a_validation_error_is_not_rewrapped(self, tmp_path: Path):
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["bgp_sessions"][0]["local_device"] = "no-such-device"

        with pytest.raises(IntentValidationError, match="no-such-device"):
            await SeedIngester(client=_make_bgp_client()).seed(
                use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset)
            )


class TestSeedDoesNotSkipSilently:
    @pytest.mark.parametrize("field", ["local_ip", "remote_ip"])
    async def test_a_session_address_that_was_never_seeded_is_a_data_error(self, tmp_path: Path, field: str):
        """It was left out of the session, which then rendered a neighbor with
        an empty peer-address that the device rejected at deploy time."""
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["bgp_sessions"][0][field] = "10.10.1.1/31"

        with pytest.raises(IntentValidationError, match=r"10\.10\.1\.1/31") as raised:
            await SeedIngester(client=_make_bgp_client()).seed(
                use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset)
            )

        assert raised.value.field == field

    async def test_a_session_naming_an_undeclared_peer_group_is_a_data_error(self, tmp_path: Path):
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["bgp_sessions"][0]["peer_group"] = "overlay-evpn"

        with pytest.raises(IntentValidationError, match="overlay-evpn") as raised:
            await SeedIngester(client=_make_bgp_client()).seed(
                use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset)
            )

        assert raised.value.field == "peer_group"

    async def test_a_declared_peer_group_no_session_uses_is_warned_about(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        dataset = _minimal_bgp_dataset(num_spines=1)
        dataset["bgp_peer_groups"].append({"name": "overlay-evpn"})

        with caplog.at_level("WARNING", logger="snapl_intent.infrahub.seed"):
            await SeedIngester(client=_make_bgp_client()).seed(
                use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset)
            )

        assert "overlay-evpn" in caplog.text
        assert "no session" in caplog.text

    def test_the_shipped_seeds_resolve_every_session_address_and_peer_group(self):
        """The stricter rules must not break the seeds snapl ships."""
        import snapl_intent

        root = pathlib.Path(snapl_intent.__file__).resolve().parent
        for topo in sorted(root.glob("seed/*/topology.yml")):
            data = yaml.safe_load(topo.read_text())
            addresses = {row["ip_address"] for row in data.get("interfaces", []) if row.get("ip_address")}
            groups = {group["name"] for group in data.get("bgp_peer_groups", [])}
            for session in data.get("bgp_sessions", []):
                for field in ("local_ip", "remote_ip"):
                    if field in session:
                        assert session[field] in addresses, f"{topo.parent.name}: {session['description']} {field}"
                if "peer_group" in session:
                    assert session["peer_group"] in groups, f"{topo.parent.name}: {session['description']}"


# ---------------------------------------------------------------------------
# #317: routing policies as intent
# ---------------------------------------------------------------------------


_LOOPBACKS_POLICY = {
    "name": "underlay-loopbacks",
    "description": "the fabric's loopback /32s",
    "accept_prefixes": ["10.1.0.0/24 32..32"],
    "default_action": "reject",
}


def _policy_dataset(**group_policies: str) -> dict[str, Any]:
    dataset = _minimal_bgp_dataset(num_spines=1)
    dataset["routing_policies"] = [dict(_LOOPBACKS_POLICY)]
    dataset["bgp_peer_groups"][0].update(group_policies)
    return dataset


class TestRoutingPolicySeeding:
    """A session with no policy carries no routes (#317). The policy is intent:
    declared in the seed, named by the peer group."""

    def test_policies_are_seeded_before_the_peer_groups_that_name_them(self):
        assert SEED_ORDER.index("routing_policies") < SEED_ORDER.index("bgp_peer_groups")

    async def test_a_declared_policy_becomes_a_routing_policy_node(self, tmp_path: Path):
        client = _make_bgp_client()

        await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, _policy_dataset()))

        creates = [c.kwargs for c in client.create.await_args_list if c.kwargs.get("kind") == "RoutingPolicy"]
        assert [c["data"] for c in creates] == [_LOOPBACKS_POLICY]

    async def test_the_peer_group_carries_the_policy_names(self, tmp_path: Path):
        client = _make_bgp_client()
        dataset = _policy_dataset(export_policies="underlay-loopbacks", import_policies="underlay-loopbacks")

        await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset))

        creates = client.create.await_args_list
        (group,) = [c.kwargs["data"] for c in creates if c.kwargs.get("kind") == "RoutingBGPPeerGroup"]
        assert (group["export_policies"], group["import_policies"]) == ("underlay-loopbacks", "underlay-loopbacks")

    @pytest.mark.parametrize("field", ["export_policies", "import_policies"])
    async def test_a_peer_group_naming_an_undeclared_policy_is_a_data_error(self, tmp_path: Path, field: str):
        """Left in, every neighbour in the group names a policy the device does
        not have, and the whole SET is refused at deploy time."""
        dataset = _policy_dataset(**{field: "nowhere"})
        client = _make_bgp_client()

        with pytest.raises(IntentValidationError, match="nowhere") as raised:
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset))

        assert raised.value.field == field
        assert client.create.await_count == 0, "validation runs before anything is written"

    async def test_a_policy_the_device_would_reject_is_a_data_error(self, tmp_path: Path):
        dataset = _policy_dataset()
        dataset["routing_policies"][0]["accept_prefixes"] = ["10.1.0.1/24 32..32"]
        client = _make_bgp_client()

        with pytest.raises(IntentValidationError, match="underlay-loopbacks") as raised:
            await SeedIngester(client=client).seed(use_case="dcfabric", data_path=_bgp_file(tmp_path, dataset))

        assert raised.value.field == "routing_policies"
        assert client.create.await_count == 0


class TestShippedUnderlayPolicy:
    """The decision on #317 (2026-11-19): the underlay advertises each device's
    loopback /32 and not the fabric /31 links, and the policy comes from the seed."""

    @staticmethod
    def _dcfabric() -> dict[str, Any]:
        import snapl_intent

        root = pathlib.Path(snapl_intent.__file__).resolve().parent
        return yaml.safe_load((root / "seed" / "dcfabric" / "topology.yml").read_text())

    def _underlay_policy(self):
        from snapl_intent.models import RoutingPolicy

        data = self._dcfabric()
        (group,) = data["bgp_peer_groups"]
        assert group["export_policies"] == group["import_policies"], "one policy both ways"
        policies = {p["name"]: p for p in data["routing_policies"]}
        return RoutingPolicy(**policies[group["export_policies"]]), data

    @staticmethod
    def _accepts(policy, address: str) -> bool:
        import ipaddress

        interface = ipaddress.ip_interface(address)
        route = interface.network if interface.network.prefixlen < interface.max_prefixlen else interface.ip
        route_net = ipaddress.ip_network(route)
        for entry in policy.accept_prefixes:
            prefix, lengths = entry.split()
            low, high = (route_net.prefixlen,) * 2 if lengths == "exact" else map(int, lengths.split(".."))
            if route_net.subnet_of(ipaddress.ip_network(prefix)) and low <= route_net.prefixlen <= high:
                return True
        return policy.default_action == "accept"

    def test_every_loopback_is_accepted(self):
        policy, data = self._underlay_policy()
        loopbacks = [row["ip_address"] for row in data["interfaces"] if row.get("role") == "loopback"]
        assert len(loopbacks) == 6
        for address in loopbacks:
            assert self._accepts(policy, address), address

    def test_no_fabric_link_is_accepted(self):
        policy, data = self._underlay_policy()
        links = [row["ip_address"] for row in data["interfaces"] if row.get("ip_address", "").endswith("/31")]
        assert links
        for address in links:
            assert not self._accepts(policy, address), address

    def test_the_policy_rejects_what_it_does_not_list(self):
        policy, _ = self._underlay_policy()
        assert policy.default_action == "reject"


class TestPolicySchema:
    """The seed writes RoutingPolicy nodes, so the packaged schema must declare them."""

    @staticmethod
    def _declared_nodes() -> dict[str, dict[str, Any]]:
        import snapl_intent

        root = pathlib.Path(snapl_intent.__file__).resolve().parent / "schemas"
        nodes: dict[str, dict[str, Any]] = {}
        for path in sorted(root.rglob("*.yml")):
            for node in (yaml.safe_load(path.read_text()) or {}).get("nodes", []):
                nodes[f"{node['namespace']}{node['name']}"] = node
        return nodes

    def test_every_seed_section_writes_a_declared_kind(self):
        from snapl_intent.infrahub.seed import _SECTIONS

        declared = self._declared_nodes()
        for name, section in _SECTIONS.items():
            assert section.kind in declared, f"seed section {name!r} writes {section.kind}, which no schema declares"

    def test_the_policy_node_holds_what_the_model_reads(self):
        policy = self._declared_nodes()["RoutingPolicy"]
        attrs = {a["name"]: a for a in policy["attributes"]}

        assert set(attrs) == {"name", "description", "accept_prefixes", "default_action"}
        assert attrs["name"].get("unique") is True, "the seed upserts a policy by its name"
        assert attrs["accept_prefixes"]["kind"] == "List"
        assert attrs["default_action"]["enum"] == ["accept", "reject"]
        assert attrs["default_action"]["default_value"] == "reject"


# ---------------------------------------------------------------------------
# Spec 008: access lists, their entries and the interface binding
# ---------------------------------------------------------------------------


class TestAccessListOrder:
    def test_access_lists_come_after_devices_and_before_interfaces(self):
        """An interface's ingress_acl names a list that must already exist."""
        assert SEED_ORDER.index("devices") < SEED_ORDER.index("access_lists") < SEED_ORDER.index("interfaces")


def _acl_dataset(**interface_extra: Any) -> dict[str, Any]:
    return {
        "access_lists": [
            {
                "device": "site-edge-01",
                "name": "ot-ingress",
                "description": "OT may reach the historian and nothing else",
                "entries": [
                    {
                        "sequence": 10,
                        "action": "accept",
                        "source_prefix": "10.40.20.0/24",
                        "destination_prefix": "10.50.10.0/24",
                        "description": "OT to historian",
                    },
                    {
                        "sequence": 20,
                        "action": "drop",
                        "source_prefix": "0.0.0.0/0",
                        "destination_prefix": "0.0.0.0/0",
                        "description": "deny OT to anything else",
                    },
                ],
            }
        ],
        "interfaces": [
            {"device": "site-edge-01", "name": "ethernet-1/3", "role": "access", **interface_extra},
        ],
    }


class _AclClient:
    """A client stub that remembers what it created, so later lookups find it."""

    def __init__(self, *, existing: dict[str, list[Any]] | None = None) -> None:
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.lookups: list[dict[str, Any]] = []
        self.existing = existing or {}
        self.client = MagicMock()
        self.client.create = AsyncMock(side_effect=self._create)
        self.client.filters = AsyncMock(side_effect=self._filters)

    async def _create(self, *, kind: str, data: dict[str, Any], **_: Any) -> MagicMock:
        node = _stub_node(kind)
        node.id = f"{kind}-{len(self.created)}"
        node.seeded = data
        self.created.append((kind, data))
        self.existing.setdefault(kind, []).append(node)
        return node

    @staticmethod
    def _matches(node: Any, filters: dict[str, Any]) -> bool:
        """A node this stub created matches on what it was created with; a preset one matches anything."""
        data = getattr(node, "seeded", None)
        if not isinstance(data, dict):
            return True
        for key, wanted in filters.items():
            field, _, op = key.rpartition("__")
            if op == "value" and data.get(field) != wanted:
                return False
            if op == "ids" and data.get(field) not in wanted:
                return False
        return True

    async def _filters(self, *, kind: str, **kwargs: Any) -> list[Any]:
        self.lookups.append({"kind": kind, **kwargs})
        if kind == "IpamNamespace":
            ns = _stub_node("ns")
            ns.id = "ns-1"
            return [ns]
        if kind == "DcimDevice":
            device = _stub_node("device")
            device.id = "dev-1"
            return [device]
        filters = {k: v for k, v in kwargs.items() if k != "branch"}
        return [node for node in self.existing.get(kind, []) if self._matches(node, filters)]

    def creates(self, kind: str) -> list[dict[str, Any]]:
        return [data for created_kind, data in self.created if created_kind == kind]


def _write(tmp_path: Path, dataset: dict[str, Any]) -> Path:
    path = tmp_path / "topology.yml"
    path.write_text(yaml.safe_dump(dataset))
    return path


class TestAccessListSeeding:
    async def test_a_list_and_its_entries_are_created_on_the_device(self, tmp_path: Path):
        stub = _AclClient()
        result = await SeedIngester(client=stub.client).seed(
            use_case="site_edge", data_path=_write(tmp_path, _acl_dataset())
        )

        [acl] = stub.creates("SecurityAccessList")
        assert acl == {
            "name": "ot-ingress",
            "description": "OT may reach the historian and nothing else",
            "device": "dev-1",
        }
        entries = stub.creates("SecurityAccessListEntry")
        assert [(e["sequence"], e["action"], e["source_prefix"], e["destination_prefix"]) for e in entries] == [
            (10, "accept", "10.40.20.0/24", "10.50.10.0/24"),
            (20, "drop", "0.0.0.0/0", "0.0.0.0/0"),
        ]
        assert all(e["access_list"] == "SecurityAccessList-0" for e in entries)
        assert result.total_records == 1 + 2 + 1  # the list, two entries, the interface

    async def test_the_list_is_found_by_device_and_name(self, tmp_path: Path):
        stub = _AclClient()
        await SeedIngester(client=stub.client).seed(use_case="site_edge", data_path=_write(tmp_path, _acl_dataset()))

        lookup = next(lk for lk in stub.lookups if lk["kind"] == "SecurityAccessList")
        assert lookup["device__ids"] == ["dev-1"]
        assert lookup["name__value"] == "ot-ingress"

    async def test_entries_upsert_by_list_and_sequence(self, tmp_path: Path):
        stub = _AclClient()
        path = _write(tmp_path, _acl_dataset())
        ingester = SeedIngester(client=stub.client)
        await ingester.seed(use_case="site_edge", data_path=path)
        entry_lookups = [lk for lk in stub.lookups if lk["kind"] == "SecurityAccessListEntry"]
        assert [(lk["access_list__ids"], lk["sequence__value"]) for lk in entry_lookups] == [
            (["SecurityAccessList-0"], 10),
            (["SecurityAccessList-0"], 20),
        ]

    async def test_a_second_run_creates_nothing_new(self, tmp_path: Path):
        path = _write(tmp_path, _acl_dataset(ingress_acl="ot-ingress"))
        stub = _AclClient()
        ingester = SeedIngester(client=stub.client)
        await ingester.seed(use_case="site_edge", data_path=path)
        first = len(stub.created)

        # The stub finds what it created, so every lookup now hits (one node per kind is enough here).
        await ingester.seed(use_case="site_edge", data_path=path)

        assert len(stub.created) == first

    async def test_an_interface_binds_the_list_by_device_and_name(self, tmp_path: Path):
        stub = _AclClient()
        await SeedIngester(client=stub.client).seed(
            use_case="site_edge", data_path=_write(tmp_path, _acl_dataset(ingress_acl="ot-ingress"))
        )

        [iface] = stub.creates("InterfacePhysical")
        assert iface["ingress_acl"] == "SecurityAccessList-0"

    async def test_a_reseed_moves_the_binding_on_an_existing_interface(self, tmp_path: Path):
        """The generic update path skips relationships; the binding must not be skipped."""
        acl = _stub_node("acl")
        acl.id = "acl-9"
        iface = _stub_node("iface")
        stub = _AclClient(existing={"SecurityAccessList": [acl], "InterfacePhysical": [iface]})

        await SeedIngester(client=stub.client).seed(
            use_case="site_edge", data_path=_write(tmp_path, _acl_dataset(ingress_acl="ot-ingress"))
        )

        assert iface.ingress_acl == "acl-9"
        iface.save.assert_awaited()

    async def test_an_interface_without_a_binding_names_none(self, tmp_path: Path):
        stub = _AclClient()
        await SeedIngester(client=stub.client).seed(use_case="site_edge", data_path=_write(tmp_path, _acl_dataset()))

        [iface] = stub.creates("InterfacePhysical")
        assert "ingress_acl" not in iface


class TestAccessListValidation:
    """Every mistake is named before anything is written (IntentValidationError, as for peers)."""

    async def _refused(self, tmp_path: Path, dataset: dict[str, Any], match: str) -> None:
        stub = _AclClient()
        with pytest.raises(IntentValidationError, match=match):
            await SeedIngester(client=stub.client).seed(use_case="site_edge", data_path=_write(tmp_path, dataset))
        stub.client.create.assert_not_awaited()

    async def test_a_binding_to_a_list_the_device_does_not_declare(self, tmp_path: Path):
        await self._refused(tmp_path, _acl_dataset(ingress_acl="no-such-acl"), "no-such-acl")

    async def test_a_binding_to_another_devices_list(self, tmp_path: Path):
        dataset = _acl_dataset(ingress_acl="ot-ingress")
        dataset["interfaces"][0]["device"] = "carrier-a"
        await self._refused(tmp_path, dataset, "ot-ingress")

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("action", "reject"),
            ("sequence", 0),
            ("source_prefix", "10.40.20.1/24"),
            ("destination_prefix", "2001:db8::/32"),
        ],
    )
    async def test_an_entry_the_model_refuses(self, tmp_path: Path, field: str, value: Any):
        dataset = _acl_dataset()
        dataset["access_lists"][0]["entries"][1][field] = value
        await self._refused(tmp_path, dataset, "ot-ingress")

    async def test_a_sequence_used_twice_in_one_list(self, tmp_path: Path):
        dataset = _acl_dataset()
        dataset["access_lists"][0]["entries"][1]["sequence"] = 10
        await self._refused(tmp_path, dataset, "sequence 10")

    async def test_a_list_declared_twice_on_one_device(self, tmp_path: Path):
        dataset = _acl_dataset()
        dataset["access_lists"].append(dict(dataset["access_lists"][0]))
        await self._refused(tmp_path, dataset, "declared twice")
