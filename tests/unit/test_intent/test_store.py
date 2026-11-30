"""Unit tests for :class:`InfrahubIntentStore` using a mock SDK client.

These tests exercise the store's query paths without a running Infrahub —
the mock_infrahub_client fixture from ``tests/conftest.py`` stands in for
the SDK client. Tests grow across phases (US1 -> US2 -> US3 -> US4 -> Polish).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import yaml

import snapl_intent
from snapl_intent.exceptions import (
    IntentAttributionError,
    IntentConnectionError,
    IntentDeletionError,
    IntentNotFoundError,
    IntentSchemaError,
    IntentValidationError,
)
from snapl_intent.infrahub.store import InfrahubIntentStore
from snapl_intent.models import DeleteResult, DesiredState, ProvisionResult, Schema, SeedResult

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers — build SDK-shaped mock nodes the store can translate
# ---------------------------------------------------------------------------


def _attr(value):
    """SDK nodes expose scalar attributes via a ``.value`` property."""
    return SimpleNamespace(value=value)


def _rel_one(node):
    """An SDK cardinality-one relation exposes its peer via ``.peer``."""
    return SimpleNamespace(peer=node)


def _rel_many(nodes):
    """An SDK cardinality-many relation exposes ``.peers``."""
    return SimpleNamespace(peers=list(nodes))


def _make_interface_node(
    *,
    device_uuid: UUID,
    name: str,
    ip: str | None = None,
    status: str | None = "active",
    mtu: int | None = 9214,
    description: str | None = None,
    peer_device: str | None = None,
    peer_interface: str | None = None,
    ingress_acl: SimpleNamespace | None = None,
):
    # Mirrors the live InterfacePhysical shape (#33): the IP lives on an
    # ``ip_addresses`` relation whose peer carries a CIDR ``address``; there
    # are no ``ip_address``/``prefix_length``/``enabled`` attributes.
    ip_peers = [_rel_one(SimpleNamespace(address=_attr(ip)))] if ip else []
    return SimpleNamespace(
        id=str(uuid4()),
        device=_rel_one(SimpleNamespace(id=str(device_uuid))),
        name=_attr(name),
        description=_attr(description),
        status=_attr(status),
        speed=_attr(None),
        mtu=_attr(mtu),
        peer_device=_attr(peer_device),
        peer_interface=_attr(peer_interface),
        ip_addresses=_rel_many(ip_peers),
        ingress_acl=_rel_one_by_id(ingress_acl),
    )


class _UnsetRelation:
    """An unset cardinality-one relation as the live SDK returns it (spec 008 C7):
    ``id`` is None and reading ``.peer`` raises."""

    id = None

    @property
    def peer(self):
        raise ValueError("Node must have at least one identifier (ID or HFID) to query it.")


def _rel_one_by_id(node):
    """A cardinality-one relation the SDK fills with the peer's id as well as the peer."""
    if node is None:
        return _UnsetRelation()
    return SimpleNamespace(id=node.id, peer=node)


def _make_acl_node(*, device_uuid: UUID, name: str, description: str | None = None):
    """A SecurityAccessList node (spec 008): name and description, under one device."""
    return SimpleNamespace(
        id=str(uuid4()),
        name=_attr(name),
        description=_attr(description),
        device=_rel_one_by_id(SimpleNamespace(id=str(device_uuid))),
    )


def _make_acl_entry_node(
    *,
    acl,
    sequence: int,
    action: str,
    source_prefix=None,
    destination_prefix=None,
    description: str | None = None,
):
    """A SecurityAccessListEntry node: its list is a Parent relation."""
    return SimpleNamespace(
        id=str(uuid4()),
        sequence=_attr(sequence),
        action=_attr(action),
        source_prefix=_attr(source_prefix),
        destination_prefix=_attr(destination_prefix),
        description=_attr(description),
        access_list=_rel_one_by_id(acl),
    )


def _make_bgp_session_node(
    *,
    device_uuid: UUID,
    local_asn: int,
    peer_address: str,
    peer_asn: int,
    peer_group: str | None = None,
    status: str | None = "active",
    export_policies: str | None = None,
    import_policies: str | None = None,
    group_export_policies: str | None = None,
    group_import_policies: str | None = None,
):
    # Mirrors the live RoutingBGPSession shape (#33): ASNs and IPs are
    # relations (local_as/remote_as → RoutingAutonomousSystem, remote_ip →
    # IpamIPAddress with CIDR address), not scalar attributes.
    group = SimpleNamespace(
        name=_attr(peer_group),
        export_policies=_attr(group_export_policies),
        import_policies=_attr(group_import_policies),
    )
    return SimpleNamespace(
        id=str(uuid4()),
        device=_rel_one(SimpleNamespace(id=str(device_uuid))),
        local_as=_rel_one(SimpleNamespace(asn=_attr(local_asn))),
        remote_as=_rel_one(SimpleNamespace(asn=_attr(peer_asn))),
        remote_ip=_rel_one(SimpleNamespace(address=_attr(peer_address))),
        peer_group=_rel_one(group) if peer_group else _rel_one(None),
        status=_attr(status),
        description=_attr(None),
        export_policies=_attr(export_policies),
        import_policies=_attr(import_policies),
    )


def _make_policy_node(*, name: str, accept_prefixes: list[str] | None = None, default_action: str = "reject"):
    """A RoutingPolicy node (#317): plain attributes, no relations."""
    return SimpleNamespace(
        id=str(uuid4()),
        name=_attr(name),
        description=_attr(None),
        accept_prefixes=_attr(accept_prefixes),
        default_action=_attr(default_action),
    )


def _dispatch_filters(mock, *, devices, interfaces=None, sessions=None, policies=None, acls=None, acl_entries=None):
    """Route mock ``client.filters`` calls by kind, like the live SDK."""

    by_kind = {
        "DcimDevice": devices,
        "InterfacePhysical": interfaces,
        "RoutingBGPSession": sessions,
        "SecurityAccessList": acls,
    }

    async def _filters(kind=None, **kwargs):
        if kind == "SecurityAccessListEntry":
            wanted = set(kwargs.get("access_list__ids") or [])
            return [e for e in acl_entries or [] if e.access_list.id in wanted]
        if kind == "RoutingPolicy":
            wanted = set(kwargs.get("name__values") or [])
            return [p for p in policies or [] if p.name.value in wanted]
        return list(by_kind.get(kind) or [])

    mock.filters = AsyncMock(name="client.filters", side_effect=_filters)


def _make_device_node(
    *,
    name: str,
    role: str = "spine",
    use_case: str = "dcfabric",
    management: str | None = "10.0.0.1/24",
    lab_node_name: str | None = None,
    device_id: UUID | None = None,
):
    # Mirrors the real Infrahub schema (schemas/network_device.yml): the
    # attribute is ``management_ip`` (IPHost, so CIDR-suffixed), not
    # ``management_address`` — that mismatch is what issue #31 fixed. Live
    # device nodes carry no usable interface/session peers (#33): those are
    # queried from the child side (InterfacePhysical / RoutingBGPSession).
    dev_uuid = device_id or uuid4()
    return SimpleNamespace(
        id=str(dev_uuid),
        name=_attr(name),
        management_ip=_attr(management),
        lab_node_name=_attr(lab_node_name),
        role=_attr(role),
        use_case=_attr(use_case),
        platform=_attr("nokia-srlinux"),
        description=_attr(None),
    )


# ---------------------------------------------------------------------------
# US1 — get_desired_state
# ---------------------------------------------------------------------------


class TestGetDesiredState:
    async def test_returns_empty_list_when_no_matches(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result == []

    async def test_returns_single_device(self, mock_infrahub_client):
        dev_uuid = uuid4()
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1", ip="10.1.1.0/31")
        bgp = _make_bgp_session_node(device_uuid=dev_uuid, local_asn=65000, peer_address="10.1.1.1/31", peer_asn=65001)
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(device_id=dev_uuid)

        assert len(result) == 1
        state = result[0]
        assert isinstance(state, DesiredState)
        assert state.device.name == "spine-01"
        assert state.device.id == dev_uuid
        assert len(state.interfaces) == 1
        assert state.interfaces[0].device_id == dev_uuid
        assert len(state.bgp_sessions) == 1

    async def test_management_address_reads_management_ip_and_strips_prefix(self, mock_infrahub_client):
        """Regression for #31: the schema attribute is management_ip (IPHost,
        CIDR-suffixed); the Device contract carries a prefix-free address."""
        node = _make_device_node(name="spine-01", management="10.0.0.1/24")
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result[0].device.management_address == "10.0.0.1"

    async def test_management_ip_as_ip_interface_object(self, mock_infrahub_client):
        """The live SDK materialises IPHost attributes as ipaddress objects,
        not strings — the mapping must cope with both."""
        from ipaddress import IPv4Interface

        node = _make_device_node(name="spine-01", management=IPv4Interface("10.0.0.1/24"))
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result[0].device.management_address == "10.0.0.1"

    async def test_management_ip_missing_yields_empty_address(self, mock_infrahub_client):
        node = _make_device_node(name="spine-01", management=None)
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result[0].device.management_address == ""

    async def test_lab_node_name_mapped(self, mock_infrahub_client):
        node = _make_device_node(name="spine-01", lab_node_name="clab-dcfabric-spine-01")
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result[0].device.lab_node_name == "clab-dcfabric-spine-01"

    async def test_lab_node_name_absent_defaults_to_none(self, mock_infrahub_client):
        node = _make_device_node(name="spine-01")
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result[0].device.lab_node_name is None

    async def test_filters_by_role(self, mock_infrahub_client):
        spine_nodes = [_make_device_node(name=f"spine-{i:02d}", role="spine") for i in range(1, 3)]
        _dispatch_filters(mock_infrahub_client, devices=spine_nodes)
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(role="spine")

        assert len(result) == 2
        assert all(state.device.role == "spine" for state in result)
        # The store must pass role to the SDK's filter call
        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("role__value") == "spine" or kwargs.get("role") == "spine"

    async def test_filters_by_use_case(self, mock_infrahub_client):
        _dispatch_filters(mock_infrahub_client, devices=[_make_device_node(name="spine-01", use_case="dcfabric")])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(use_case="dcfabric")

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("use_case__value") == "dcfabric" or kwargs.get("use_case") == "dcfabric"

    async def test_filters_combine(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(use_case="dcfabric", role="leaf", name="leaf-01")

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        # All three filter keys must be present; keys may use __value suffix for the SDK
        assert any(k.startswith("use_case") for k in kwargs)
        assert any(k.startswith("role") for k in kwargs)
        assert any(k.startswith("name") for k in kwargs)

    async def test_connection_failure_raises_domain_exception(self, mock_infrahub_client):
        mock_infrahub_client.filters = AsyncMock(side_effect=OSError("connection refused"))
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentConnectionError):
            await store.get_desired_state(use_case="dcfabric")

    async def test_device_id_filter_translated_to_uuid_string(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)
        dev_uuid = uuid4()

        await store.get_desired_state(device_id=dev_uuid)

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        # Infrahub's GraphQL expects ``ids: [String]`` rather than a single
        # ``id`` argument, so the store wraps the UUID in a one-element list.
        assert kwargs.get("ids") == [str(dev_uuid)]


# ---------------------------------------------------------------------------
# US2 — provision_schema / seed
# ---------------------------------------------------------------------------


class TestProvisionSchema:
    async def test_returns_provision_result(self, mock_infrahub_client):
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.provision_schema("dcfabric")

        assert isinstance(result, ProvisionResult)
        assert result.use_case == "dcfabric"
        # Three batches = three await calls on schema.load
        assert mock_infrahub_client.schema.load.await_count == 3
        assert result.schemas_loaded >= 7

    async def test_translates_schema_validation_failure(self, mock_infrahub_client):
        mock_infrahub_client.schema.load.return_value = {"errors": [{"message": "unknown kind"}]}
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentSchemaError) as exc_info:
            await store.provision_schema("dcfabric")

        assert "unknown kind" in str(exc_info.value)


class TestSeed:
    def _write_dataset(self, tmp_path: Path) -> Path:
        dataset = {
            "organization": {"name": "Test Org"},
            "manufacturer": {"name": "Nokia"},
            "platform": {"name": "SR Linux"},
            "location": {"name": "Lab", "shortname": "lab"},
            "device_types": [{"name": "IXR-D2", "manufacturer": "Nokia"}],
            "devices": [
                {
                    "name": "spine-01",
                    "role": "spine",
                    "use_case": "dcfabric",
                    "device_type": "IXR-D2",
                    "location": "lab",
                }
            ],
        }
        path = tmp_path / "topology.yml"
        path.write_text(yaml.safe_dump(dataset))
        return path

    @staticmethod
    def _wire_peer_resolver(client: MagicMock) -> None:
        """Return stub peers for relationship-resolution filter calls.

        The same stub shape doubles as an "existing" node when the ingester's
        upsert lookup hits the same kind — the stub has an awaitable ``save``
        so the update path completes without blowing up. Semantic idempotency
        is covered by ``test_seed.py``; here we only need the end-to-end
        call chain to succeed so the :class:`SeedResult` assertions fire.
        """
        peer_kinds = {
            "OrganizationManufacturer",
            "DcimDeviceType",
            "LocationSite",
        }

        async def fake_filters(*, kind: str, **_kwargs):
            if kind in peer_kinds:
                stub = MagicMock()
                stub.id = f"{kind}-peer-id"
                stub.save = AsyncMock()
                return [stub]
            return []

        client.filters = AsyncMock(side_effect=fake_filters)

    async def test_seed_returns_seed_result(self, mock_infrahub_client, tmp_path: Path):
        self._wire_peer_resolver(mock_infrahub_client)
        mock_infrahub_client.create.side_effect = lambda **_: MagicMock(save=AsyncMock())
        store = InfrahubIntentStore(client=mock_infrahub_client)
        data_path = self._write_dataset(tmp_path)

        result = await store.seed("dcfabric", data_path=data_path, branch="feature-branch")

        assert isinstance(result, SeedResult)
        assert result.use_case == "dcfabric"
        assert result.branch == "feature-branch"
        assert result.total_records > 0
        assert result.devices_created == 1

    async def test_seed_default_branch_is_main(self, mock_infrahub_client, tmp_path: Path):
        self._wire_peer_resolver(mock_infrahub_client)
        mock_infrahub_client.create.side_effect = lambda **_: MagicMock(save=AsyncMock())
        store = InfrahubIntentStore(client=mock_infrahub_client)
        data_path = self._write_dataset(tmp_path)

        result = await store.seed("dcfabric", data_path=data_path)

        assert result.branch == "main"

    async def test_seed_validation_error(self, mock_infrahub_client, tmp_path: Path):
        dataset = {"devices": [{"name": "incomplete"}]}
        path = tmp_path / "bad.yml"
        path.write_text(yaml.safe_dump(dataset))
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentValidationError):
            await store.seed("dcfabric", data_path=path)


# ---------------------------------------------------------------------------
# US3 — get_schema
# ---------------------------------------------------------------------------


def _schema_kind(kind: str) -> SimpleNamespace:
    """Return a minimal stand-in for ``NodeSchemaAPI`` — only ``kind`` matters here."""
    return SimpleNamespace(kind=kind)


class TestGetSchema:
    async def test_returns_schema_for_known_use_case(self, mock_infrahub_client):
        # schema.all() returns a mixture of Infrahub built-ins and our kinds —
        # the store should filter down to project namespaces and sort.
        mock_infrahub_client.schema.all.return_value = {
            "BuiltinTag": _schema_kind("BuiltinTag"),
            "CoreAccount": _schema_kind("CoreAccount"),
            "DcimDevice": _schema_kind("DcimDevice"),
            "InterfacePhysical": _schema_kind("InterfacePhysical"),
            "IpamPrefix": _schema_kind("IpamPrefix"),
            "RoutingBGPSession": _schema_kind("RoutingBGPSession"),
        }
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_schema("dcfabric")

        assert isinstance(result, Schema)
        assert result.use_case == "dcfabric"
        assert "DcimDevice" in result.entities
        assert "InterfacePhysical" in result.entities
        assert "RoutingBGPSession" in result.entities
        # Infrahub built-ins must not leak through.
        assert "BuiltinTag" not in result.entities
        assert "CoreAccount" not in result.entities
        # Source files are discovered from the packaged schemas tree.
        assert result.source_files, "expected non-empty source_files"
        assert all(f.endswith(".yml") for f in result.source_files)

    async def test_no_provisioned_kinds_raises_schema_error(self, mock_infrahub_client):
        # Infrahub is reachable but only built-ins are present — schema was
        # never provisioned for this project.
        mock_infrahub_client.schema.all.return_value = {
            "BuiltinTag": _schema_kind("BuiltinTag"),
            "CoreAccount": _schema_kind("CoreAccount"),
        }
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentSchemaError):
            await store.get_schema("dcfabric")

    async def test_connection_error_translated(self, mock_infrahub_client):
        mock_infrahub_client.schema.all.side_effect = OSError("connection refused")
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentConnectionError):
            await store.get_schema("dcfabric")


# ---------------------------------------------------------------------------
# US4 — use-case isolation
# ---------------------------------------------------------------------------


class TestRelationshipQueries:
    """Regression for #33: live device nodes carry no usable interface/session
    peers, so get_desired_state must query InterfacePhysical and
    RoutingBGPSession from the child side with prefetched relations."""

    async def test_relation_queries_pin_call_signature(self, mock_infrahub_client):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(use_case="dcfabric")

        calls = {c.kwargs.get("kind"): c.kwargs for c in mock_infrahub_client.filters.await_args_list}
        # No list, so no entry read (spec 008).
        assert set(calls) == {"DcimDevice", "InterfacePhysical", "RoutingBGPSession", "SecurityAccessList"}
        for kind in ("InterfacePhysical", "RoutingBGPSession", "SecurityAccessList"):
            kwargs = calls[kind]
            assert kwargs.get("device__ids") == [str(dev_uuid)]
            assert kwargs.get("prefetch_relationships") is True
            assert kwargs.get("populate_store") is True

    async def test_no_relation_queries_without_devices(self, mock_infrahub_client):
        _dispatch_filters(mock_infrahub_client, devices=[])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert result == []
        assert mock_infrahub_client.filters.await_count == 1

    async def test_interface_mapped_from_live_shape(self, mock_infrahub_client):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(
            device_uuid=dev_uuid,
            name="ethernet-1/1",
            ip="10.10.1.0/31",
            status="active",
            mtu=9214,
            description="to leaf-01:ethernet-1/49",
            peer_device="leaf-01",
            peer_interface="ethernet-1/49",
        )
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.name == "ethernet-1/1"
        assert mapped.ip_address == "10.10.1.0"
        assert mapped.prefix_length == 31
        assert mapped.enabled is True
        assert mapped.mtu == 9214
        assert mapped.description == "to leaf-01:ethernet-1/49"
        assert mapped.peer_device == "leaf-01"
        assert mapped.peer_interface == "ethernet-1/49"

    async def test_interface_without_mtu_maps_to_none(self, mock_infrahub_client):
        """A null mtu in the SoT stays None — loopbacks must not inherit a
        fabric-port default the renderer would push to the device (#78)."""
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(
            device_uuid=dev_uuid,
            name="lo0",
            ip="10.1.0.1/32",
            status="active",
            mtu=None,
        )
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.mtu is None

    async def test_interface_without_ip_and_inactive_status(self, mock_infrahub_client):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/9", ip=None, status="disabled")
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.ip_address is None
        assert mapped.prefix_length is None
        assert mapped.enabled is False

    async def test_bgp_session_mapped_from_live_shape(self, mock_infrahub_client):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        bgp = _make_bgp_session_node(
            device_uuid=dev_uuid,
            local_asn=65000,
            peer_asn=65011,
            peer_address="10.10.1.1/31",
            peer_group="underlay-ipv4",
            export_policies="export-all",
        )
        _dispatch_filters(mock_infrahub_client, devices=[node], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].bgp_sessions
        assert mapped.local_asn == 65000
        assert mapped.peer_asn == 65011
        assert mapped.peer_address == "10.10.1.1"
        assert mapped.peer_group == "underlay-ipv4"
        assert mapped.export_policy == "export-all"
        assert mapped.enabled is True

    async def test_relations_grouped_by_device(self, mock_infrahub_client):
        spine_id, leaf_id = uuid4(), uuid4()
        spine = _make_device_node(name="spine-01", device_id=spine_id)
        leaf = _make_device_node(name="leaf-01", role="leaf", device_id=leaf_id)
        ifaces = [
            _make_interface_node(device_uuid=spine_id, name="ethernet-1/1"),
            _make_interface_node(device_uuid=leaf_id, name="ethernet-1/49"),
            _make_interface_node(device_uuid=leaf_id, name="ethernet-1/50"),
        ]
        sessions = [
            _make_bgp_session_node(device_uuid=spine_id, local_asn=65000, peer_address="10.10.1.1/31", peer_asn=65011)
        ]
        _dispatch_filters(mock_infrahub_client, devices=[spine, leaf], interfaces=ifaces, sessions=sessions)
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = {s.device.name: s for s in await store.get_desired_state(use_case="dcfabric")}

        assert len(result["spine-01"].interfaces) == 1
        assert len(result["leaf-01"].interfaces) == 2
        assert len(result["spine-01"].bgp_sessions) == 1
        assert len(result["leaf-01"].bgp_sessions) == 0

    async def test_unresolvable_relation_peers_fall_back_to_defaults(self, mock_infrahub_client):
        """Live RelatedNode.peer raises when the peer isn't in the SDK store —
        mapping must degrade to defaults, not crash."""

        class _RaisingRel:
            @property
            def peer(self):
                raise ValueError("Unable to find the node in the store")

        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        bgp = _make_bgp_session_node(device_uuid=dev_uuid, local_asn=65000, peer_address="10.10.1.1/31", peer_asn=65011)
        bgp.local_as = _RaisingRel()
        bgp.peer_group = _RaisingRel()
        _dispatch_filters(mock_infrahub_client, devices=[node], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].bgp_sessions
        assert mapped.local_asn == 0
        assert mapped.peer_group is None
        assert mapped.peer_asn == 65011

    async def test_unresolvable_interface_ip_peer_falls_back_to_none(self, mock_infrahub_client):
        """A cardinality-many ip_addresses peer whose live .peer property raises
        (SDK store miss) must degrade to ip_address=None, not crash the whole
        get_desired_state call (#45)."""

        class _RaisingRel:
            @property
            def peer(self):
                raise ValueError("Unable to find the node in the store")

        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1")
        iface.ip_addresses = _rel_many([_RaisingRel()])
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.ip_address is None
        assert mapped.prefix_length is None

    async def test_dual_stack_interface_prefers_ipv4_deterministically(self, mock_infrahub_client):
        """A dual-stack interface exposes both a v6 and a v4 ip_addresses peer in
        unstable relation order; mapping must deterministically pick the IPv4
        address so rendered config and drift comparison don't flip (#48)."""
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1")
        # v6 peer listed *before* the v4 peer — the first-truthy loop would pick v6.
        iface.ip_addresses = _rel_many(
            [
                _rel_one(SimpleNamespace(address=_attr("2001:db8::1/64"))),
                _rel_one(SimpleNamespace(address=_attr("10.10.1.0/31"))),
            ]
        )
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.ip_address == "10.10.1.0"
        assert mapped.prefix_length == 31

    async def test_interface_device_peer_id_as_uuid_object(self, mock_infrahub_client):
        """Some SDK nodes expose ``id`` as a ``uuid.UUID`` object rather than a
        string; the peer side must stringify it (as the device side already does)
        or ``UUID(peer_id)`` raises and the interface is dropped (#48)."""
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1", ip="10.10.1.0/31")
        # Live SDK sometimes hands back a UUID object, not str.
        iface.device = _rel_one(SimpleNamespace(id=dev_uuid))
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        (mapped,) = result[0].interfaces
        assert mapped.device_id == dev_uuid


class TestRoutingPolicies:
    """#317: a session with no policy gets SR Linux's eBGP default, which
    advertises and accepts nothing. The seed names the policy on the peer group,
    so a session inherits it, and the store reads the policies sessions name."""

    async def test_a_session_takes_its_peer_groups_policies(self, mock_infrahub_client):
        dev_uuid = uuid4()
        session = _make_bgp_session_node(
            device_uuid=dev_uuid,
            local_asn=65011,
            peer_address="10.10.1.0/31",
            peer_asn=65000,
            peer_group="underlay-ipv4@leaf-01",
            group_export_policies="underlay-loopbacks",
            group_import_policies="underlay-loopbacks",
        )
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="leaf-01", device_id=dev_uuid)],
            sessions=[session],
        )

        (state,) = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        (mapped,) = state.bgp_sessions
        assert (mapped.export_policy, mapped.import_policy) == ("underlay-loopbacks", "underlay-loopbacks")

    async def test_a_sessions_own_policy_wins_over_its_groups(self, mock_infrahub_client):
        dev_uuid = uuid4()
        session = _make_bgp_session_node(
            device_uuid=dev_uuid,
            local_asn=65011,
            peer_address="10.10.1.0/31",
            peer_asn=65000,
            peer_group="underlay-ipv4@leaf-01",
            export_policies="leaf-only",
            group_export_policies="underlay-loopbacks",
            group_import_policies="underlay-loopbacks",
        )
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="leaf-01", device_id=dev_uuid)],
            sessions=[session],
        )

        (state,) = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        (mapped,) = state.bgp_sessions
        assert (mapped.export_policy, mapped.import_policy) == ("leaf-only", "underlay-loopbacks")

    async def test_the_named_policies_are_read_once_by_name_on_the_branch(self, mock_infrahub_client):
        leaf_id = uuid4()
        sessions = [
            _make_bgp_session_node(
                device_uuid=leaf_id,
                local_asn=65011,
                peer_address=f"10.10.{n}.0/31",
                peer_asn=65000 + n - 1,
                peer_group="underlay-ipv4@leaf-01",
                group_export_policies="underlay-loopbacks",
                group_import_policies="accept-all",
            )
            for n in (1, 2)
        ]
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="leaf-01", device_id=leaf_id)],
            sessions=sessions,
            policies=[
                _make_policy_node(name="underlay-loopbacks", accept_prefixes=["10.1.0.0/24 32..32"]),
                _make_policy_node(name="accept-all", default_action="accept"),
            ],
        )

        await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric", branch="b1")

        policy_calls = [
            c.kwargs for c in mock_infrahub_client.filters.await_args_list if c.kwargs.get("kind") == "RoutingPolicy"
        ]
        assert policy_calls == [
            {"kind": "RoutingPolicy", "branch": "b1", "name__values": ["accept-all", "underlay-loopbacks"]}
        ]

    async def test_a_policy_is_mapped_from_its_node(self, mock_infrahub_client):
        leaf_id = uuid4()
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="leaf-01", device_id=leaf_id)],
            sessions=[
                _make_bgp_session_node(
                    device_uuid=leaf_id,
                    local_asn=65011,
                    peer_address="10.10.1.0/31",
                    peer_asn=65000,
                    peer_group="underlay-ipv4@leaf-01",
                    group_export_policies="underlay-loopbacks",
                )
            ],
            policies=[_make_policy_node(name="underlay-loopbacks", accept_prefixes=["10.1.0.0/24 32..32"])],
        )

        (state,) = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        (policy,) = state.routing_policies
        assert (policy.name, policy.accept_prefixes, policy.default_action) == (
            "underlay-loopbacks",
            ["10.1.0.0/24 32..32"],
            "reject",
        )

    async def test_each_device_gets_only_the_policies_its_sessions_name(self, mock_infrahub_client):
        spine_id, leaf_id = uuid4(), uuid4()
        _dispatch_filters(
            mock_infrahub_client,
            devices=[
                _make_device_node(name="spine-01", device_id=spine_id),
                _make_device_node(name="leaf-01", role="leaf", device_id=leaf_id),
            ],
            sessions=[
                _make_bgp_session_node(
                    device_uuid=spine_id,
                    local_asn=65000,
                    peer_address="10.10.1.1/31",
                    peer_asn=65011,
                    export_policies="spine-export",
                ),
                _make_bgp_session_node(
                    device_uuid=leaf_id,
                    local_asn=65011,
                    peer_address="10.10.1.0/31",
                    peer_asn=65000,
                    export_policies="leaf-export",
                ),
            ],
            policies=[_make_policy_node(name="spine-export"), _make_policy_node(name="leaf-export")],
        )

        states = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        by_name = {s.device.name: [p.name for p in s.routing_policies] for s in states}
        assert by_name == {"spine-01": ["spine-export"], "leaf-01": ["leaf-export"]}

    async def test_no_policy_is_read_when_no_session_names_one(self, mock_infrahub_client):
        dev_uuid = uuid4()
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="spine-01", device_id=dev_uuid)],
            sessions=[
                _make_bgp_session_node(
                    device_uuid=dev_uuid, local_asn=65000, peer_address="10.10.1.1/31", peer_asn=65011
                )
            ],
        )

        (state,) = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        assert state.routing_policies == []
        kinds = {c.kwargs.get("kind") for c in mock_infrahub_client.filters.await_args_list}
        assert "RoutingPolicy" not in kinds

    async def test_a_named_policy_missing_from_intent_is_left_for_the_renderer_to_refuse(self, mock_infrahub_client):
        """Raising here would fail every device's read over one bad name; the
        renderer refuses the one device whose session names it instead."""
        dev_uuid = uuid4()
        _dispatch_filters(
            mock_infrahub_client,
            devices=[_make_device_node(name="leaf-01", device_id=dev_uuid)],
            sessions=[
                _make_bgp_session_node(
                    device_uuid=dev_uuid,
                    local_asn=65011,
                    peer_address="10.10.1.0/31",
                    peer_asn=65000,
                    export_policies="nowhere",
                )
            ],
        )

        (state,) = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        assert state.bgp_sessions[0].export_policy == "nowhere"
        assert state.routing_policies == []


class _UnresolvableDeviceRel:
    """A live ``RelatedNode`` whose peer misses the SDK store: ``.peer`` raises,
    while ``.id`` still carries whatever id the GraphQL response held."""

    def __init__(self, peer_id: str | None = None):
        self.id = peer_id

    @property
    def peer(self):
        raise ValueError("Unable to find the node in the store")


class TestDeviceAttribution:
    """Regression for #46: a child whose ``device`` peer won't resolve must not
    silently vanish from desired state — reconcile would read the gap as
    live-only config and remove it."""

    async def test_unresolvable_device_peer_stays_under_queried_device(self, mock_infrahub_client):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1")
        iface.device = _UnresolvableDeviceRel()
        bgp = _make_bgp_session_node(device_uuid=dev_uuid, local_asn=65000, peer_address="10.10.1.1/31", peer_asn=65011)
        bgp.device = _UnresolvableDeviceRel()
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        (state,) = await store.get_desired_state(device_id=dev_uuid)

        assert [(i.name, i.device_id) for i in state.interfaces] == [("ethernet-1/1", dev_uuid)]
        assert [s.device_id for s in state.bgp_sessions] == [dev_uuid]

    async def test_store_miss_grouped_by_relation_id_across_devices(self, mock_infrahub_client):
        """A multi-device query can't attribute by membership alone, but the
        live relation still carries the peer id when ``.peer`` misses the store."""
        spine_id, leaf_id = uuid4(), uuid4()
        spine = _make_device_node(name="spine-01", device_id=spine_id)
        leaf = _make_device_node(name="leaf-01", role="leaf", device_id=leaf_id)
        iface = _make_interface_node(device_uuid=spine_id, name="ethernet-1/1")
        iface.device = _UnresolvableDeviceRel(str(spine_id))
        bgp = _make_bgp_session_node(device_uuid=leaf_id, local_asn=65011, peer_address="10.10.1.0/31", peer_asn=65000)
        bgp.device = _UnresolvableDeviceRel(str(leaf_id))
        _dispatch_filters(mock_infrahub_client, devices=[spine, leaf], interfaces=[iface], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = {s.device.name: s for s in await store.get_desired_state(use_case="dcfabric")}

        assert [i.device_id for i in result["spine-01"].interfaces] == [spine_id]
        assert [s.device_id for s in result["leaf-01"].bgp_sessions] == [leaf_id]
        assert result["leaf-01"].interfaces == []
        assert result["spine-01"].bgp_sessions == []

    async def test_unattributable_interfaces_fail_closed(self, mock_infrahub_client):
        """A child naming no queried device must not be left out: the gap would
        read as live-only config, so no desired state is returned at all."""
        spine_id, leaf_id = uuid4(), uuid4()
        spine = _make_device_node(name="spine-01", device_id=spine_id)
        leaf = _make_device_node(name="leaf-01", role="leaf", device_id=leaf_id)
        no_ref = _make_interface_node(device_uuid=spine_id, name="ethernet-1/1")
        no_ref.device = _UnresolvableDeviceRel()
        foreign_ref = _make_interface_node(device_uuid=uuid4(), name="ethernet-1/2")
        _dispatch_filters(mock_infrahub_client, devices=[spine, leaf], interfaces=[no_ref, foreign_ref], sessions=[])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentAttributionError, match="2 InterfacePhysical") as excinfo:
            await store.get_desired_state(use_case="dcfabric")

        assert str(no_ref.id) in str(excinfo.value)
        assert str(foreign_ref.id) in str(excinfo.value)

    async def test_unattributable_sessions_fail_closed(self, mock_infrahub_client):
        spine_id, leaf_id = uuid4(), uuid4()
        spine = _make_device_node(name="spine-01", device_id=spine_id)
        leaf = _make_device_node(name="leaf-01", role="leaf", device_id=leaf_id)
        bgp = _make_bgp_session_node(device_uuid=leaf_id, local_asn=65011, peer_address="10.10.1.0/31", peer_asn=65000)
        bgp.device = _UnresolvableDeviceRel()
        _dispatch_filters(mock_infrahub_client, devices=[spine, leaf], interfaces=[], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentAttributionError, match="1 RoutingBGPSession"):
            await store.get_desired_state(use_case="dcfabric")


# Deliberate SoT status → enabled mapping (#47). The keys must match the
# packaged schema's choices exactly — test_tables_cover_schema_choices pins it,
# so a new status can't slip in unclassified.
_INTERFACE_STATUS_ENABLED = {
    "provisioning": True,
    "free": False,
    "active": True,
    "maintenance": True,
    "disabled": False,
    "deleted": False,
    "outage": True,
}
_BGP_STATUS_ENABLED = {"active": True, "disabled": False, "deleted": False}


def _schema_status_choices(relative_path: str, generic_name: str) -> set[str]:
    """Read the ``status`` dropdown choices of a generic in the packaged schema."""
    schemas_root = Path(snapl_intent.__file__).resolve().parent / "schemas"
    doc = yaml.safe_load((schemas_root / relative_path).read_text())
    (generic,) = [g for g in doc["generics"] if g["name"] == generic_name]
    (status,) = [a for a in generic["attributes"] if a["name"] == "status"]
    return {choice["name"] for choice in status["choices"]}


class TestStatusEnablement:
    """Regression for #47: ``status == "active"`` rendered provisioning and
    maintenance interfaces admin-shutdown."""

    @pytest.mark.parametrize(("status", "enabled"), [*_INTERFACE_STATUS_ENABLED.items(), (None, True)])
    async def test_interface_status_maps_to_enabled(self, mock_infrahub_client, status, enabled):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        iface = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/1", status=status)
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        (state,) = await store.get_desired_state(device_id=dev_uuid)

        assert state.interfaces[0].enabled is enabled

    @pytest.mark.parametrize(("status", "enabled"), [*_BGP_STATUS_ENABLED.items(), (None, True)])
    async def test_bgp_session_status_maps_to_enabled(self, mock_infrahub_client, status, enabled):
        dev_uuid = uuid4()
        node = _make_device_node(name="spine-01", device_id=dev_uuid)
        bgp = _make_bgp_session_node(
            device_uuid=dev_uuid, local_asn=65000, peer_address="10.10.1.1/31", peer_asn=65011, status=status
        )
        _dispatch_filters(mock_infrahub_client, devices=[node], sessions=[bgp])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        (state,) = await store.get_desired_state(device_id=dev_uuid)

        assert state.bgp_sessions[0].enabled is enabled

    def test_tables_cover_schema_choices(self):
        # InterfacePhysical inherits status from DcimInterface; RoutingBGPSession
        # from RoutingProtocol.
        assert set(_INTERFACE_STATUS_ENABLED) == _schema_status_choices("base/dcim.yml", "Interface")
        assert set(_BGP_STATUS_ENABLED) == _schema_status_choices("extensions/routing.yml", "Protocol")


class TestUseCaseIsolation:
    async def test_get_desired_state_passes_use_case_filter_to_sdk(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(use_case="dcfabric")

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("use_case__value") == "dcfabric"

    async def test_get_desired_state_without_use_case_sends_no_filter(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state()

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert "use_case__value" not in kwargs
        assert "use_case" not in kwargs

    async def test_get_desired_state_returns_only_sdk_result_for_use_case(self, mock_infrahub_client):
        dev_uuid = uuid4()
        dcfabric_node = _make_device_node(name="spine-01", use_case="dcfabric", device_id=dev_uuid)
        _dispatch_filters(mock_infrahub_client, devices=[dcfabric_node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.get_desired_state(use_case="dcfabric")

        assert len(result) == 1
        assert result[0].device.use_case == "dcfabric"
        assert result[0].device.name == "spine-01"

    async def test_different_use_cases_produce_independent_queries(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(use_case="dcfabric")
        await store.get_desired_state(use_case="test_edge")

        calls = mock_infrahub_client.filters.await_args_list
        assert calls[0].kwargs.get("use_case__value") == "dcfabric"
        assert calls[1].kwargs.get("use_case__value") == "test_edge"


# ---------------------------------------------------------------------------
# Phase 7 — T036: delete_device
# ---------------------------------------------------------------------------


class TestDeleteDevice:
    def _make_deletable_node(
        self,
        *,
        device_id: UUID | None = None,
        name: str = "spine-01",
        num_interfaces: int = 2,
        num_sessions: int = 1,
    ):
        """Build a SimpleNamespace device node with a delete coroutine attached."""
        dev_uuid = device_id or uuid4()
        ifaces = [SimpleNamespace(id=str(uuid4())) for _ in range(num_interfaces)]
        sessions = [SimpleNamespace(id=str(uuid4())) for _ in range(num_sessions)]
        node = _make_device_node(name=name, device_id=dev_uuid)
        # delete_device still reads embedded peers off the device node
        # (prefetch path) — out of #33's scope, so keep that shape here.
        node.interfaces = _rel_many(ifaces)
        node.bgp_sessions = _rel_many(sessions)
        node.delete = AsyncMock()
        return node, dev_uuid

    async def test_delete_device_returns_delete_result(self, mock_infrahub_client):
        node, dev_uuid = self._make_deletable_node()
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.delete_device(dev_uuid)

        assert isinstance(result, DeleteResult)
        assert result.device_id == dev_uuid
        assert result.device_name == "spine-01"

    async def test_delete_device_counts_children_in_records_removed(self, mock_infrahub_client):
        node, dev_uuid = self._make_deletable_node(num_interfaces=3, num_sessions=2)
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        result = await store.delete_device(dev_uuid)

        # 1 device + 3 interfaces + 2 bgp_sessions = 6
        assert result.records_removed == 6

    async def test_delete_device_calls_node_delete_once(self, mock_infrahub_client):
        node, dev_uuid = self._make_deletable_node()
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.delete_device(dev_uuid)

        node.delete.assert_awaited_once()

    async def test_delete_device_queries_with_prefetch(self, mock_infrahub_client):
        node, dev_uuid = self._make_deletable_node()
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.delete_device(dev_uuid)

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("prefetch_relationships") is True

    async def test_delete_device_not_found_raises_not_found_error(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentNotFoundError):
            await store.delete_device(uuid4())

    async def test_delete_device_sdk_failure_raises_deletion_error(self, mock_infrahub_client):
        node, dev_uuid = self._make_deletable_node()
        node.delete = AsyncMock(side_effect=Exception("lock conflict"))
        _dispatch_filters(mock_infrahub_client, devices=[node])
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentDeletionError):
            await store.delete_device(dev_uuid)


# ---------------------------------------------------------------------------
# Phase 7 — T038: branch parameter support
# ---------------------------------------------------------------------------


class TestBranchSupport:
    async def test_get_desired_state_passes_explicit_branch_to_sdk(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client)

        await store.get_desired_state(branch="feature-branch")

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("branch") == "feature-branch"

    async def test_get_desired_state_uses_store_default_branch(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client, branch="staging")

        await store.get_desired_state()

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("branch") == "staging"

    async def test_get_desired_state_per_call_branch_overrides_default(self, mock_infrahub_client):
        mock_infrahub_client.filters.return_value = []
        store = InfrahubIntentStore(client=mock_infrahub_client, branch="main")

        await store.get_desired_state(branch="hotfix-branch")

        kwargs = mock_infrahub_client.filters.await_args_list[0].kwargs
        assert kwargs.get("branch") == "hotfix-branch"


# ---------------------------------------------------------------------------
# #49 and #68: store cleanup and schema contract accuracy
# ---------------------------------------------------------------------------


class _SdkError(Exception):
    """Stands in for an exception raised from inside the Infrahub SDK."""


_SdkError.__module__ = "infrahub_sdk.exceptions"


class TestDeleteDeviceErrorsMatchTheOtherReads:
    async def test_an_sdk_error_is_a_connection_error(self, mock_infrahub_client):
        """delete_device looked the device up with its own try/except, which let
        SDK errors through raw. It now reads through the same wrapper (#49)."""
        mock_infrahub_client.filters = AsyncMock(side_effect=_SdkError("graphql error"))
        store = InfrahubIntentStore(client=mock_infrahub_client)

        with pytest.raises(IntentConnectionError, match="graphql error"):
            await store.delete_device(uuid4())


class TestChildQueriesOverlap:
    async def test_interfaces_and_sessions_are_queried_at_the_same_time(self, mock_infrahub_client):
        """Two independent round-trips on the drift hot path (#49). Each query
        waits for the other to start, so queries made one after another time out."""
        import asyncio

        node = _make_device_node(name="spine-01")
        # The access lists (spec 008) are a third read on the same path.
        started = {
            "InterfacePhysical": asyncio.Event(),
            "RoutingBGPSession": asyncio.Event(),
            "SecurityAccessList": asyncio.Event(),
        }

        async def _filters(kind=None, **_kwargs):
            if kind == "DcimDevice":
                return [node]
            started[kind].set()
            others = [event.wait() for name, event in started.items() if name != kind]
            await asyncio.wait_for(asyncio.gather(*others), timeout=2)
            return []

        mock_infrahub_client.filters = AsyncMock(side_effect=_filters)
        store = InfrahubIntentStore(client=mock_infrahub_client)

        states = await store.get_desired_state(use_case="dcfabric")

        assert [state.device.name for state in states] == ["spine-01"]


class TestSchemaVersionAndUseCase:
    @property
    def _KINDS(self) -> dict:  # noqa: N802 — reads as the constant it stands for
        return {"DcimDevice": _schema_kind("DcimDevice")}

    async def test_the_version_is_the_live_schema_hash(self, mock_infrahub_client):
        """Not a constant "1.0" (#68): the hash the SDK holds for the branch's schema."""
        mock_infrahub_client.schema.all.return_value = self._KINDS
        mock_infrahub_client.schema.cache = {"main": SimpleNamespace(hash="a1b2c3d4")}
        store = InfrahubIntentStore(client=mock_infrahub_client)

        assert (await store.get_schema("dcfabric")).version == "a1b2c3d4"

    async def test_the_version_is_unknown_when_the_sdk_holds_no_hash(self, mock_infrahub_client):
        mock_infrahub_client.schema.all.return_value = self._KINDS
        mock_infrahub_client.schema.cache = {}
        store = InfrahubIntentStore(client=mock_infrahub_client)

        assert (await store.get_schema("dcfabric")).version == "unknown"

    async def test_a_use_case_without_seed_data_still_has_the_schema(self, mock_infrahub_client):
        """One schema serves every use case, so whether seed data ships for a
        use case says nothing about its schema (#68)."""
        mock_infrahub_client.schema.all.return_value = self._KINDS
        store = InfrahubIntentStore(client=mock_infrahub_client)

        schema = await store.get_schema("a-use-case-with-no-seed")

        assert schema.use_case == "a-use-case-with-no-seed"
        assert schema.entities == ["DcimDevice"]


# ---------------------------------------------------------------------------
# Spec 008 — access lists and their bindings
# ---------------------------------------------------------------------------


class TestAccessLists:
    def _site_edge(self):
        import ipaddress

        dev_uuid = uuid4()
        device = _make_device_node(name="site-edge-01", role="edge", use_case="site_edge", device_id=dev_uuid)
        acl = _make_acl_node(device_uuid=dev_uuid, name="ot-ingress")
        entries = [
            # The SDK may hand an IPNetwork back as an ipaddress object; the model takes text.
            _make_acl_entry_node(
                acl=acl,
                sequence=20,
                action="drop",
                source_prefix=ipaddress.IPv4Network("0.0.0.0/0"),
                destination_prefix="0.0.0.0/0",
            ),
            _make_acl_entry_node(
                acl=acl,
                sequence=10,
                action="accept",
                source_prefix="10.40.20.0/24",
                destination_prefix=ipaddress.IPv4Network("10.50.10.0/24"),
                description="OT to historian",
            ),
        ]
        ot = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/3", ip="10.40.20.1/24", ingress_acl=acl)
        office = _make_interface_node(device_uuid=dev_uuid, name="ethernet-1/2", ip="10.40.10.1/24")
        return dev_uuid, device, acl, entries, [ot, office]

    async def test_entries_and_bindings_are_mapped(self, mock_infrahub_client):
        dev_uuid, device, acl, entries, ifaces = self._site_edge()
        _dispatch_filters(mock_infrahub_client, devices=[device], interfaces=ifaces, acls=[acl], acl_entries=entries)

        [state] = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="site_edge")

        assert [
            (e.acl_name, e.sequence, e.action, e.source_prefix, e.destination_prefix) for e in state.acl_entries
        ] == [
            ("ot-ingress", 10, "accept", "10.40.20.0/24", "10.50.10.0/24"),
            ("ot-ingress", 20, "drop", "0.0.0.0/0", "0.0.0.0/0"),
        ]
        assert all(e.device_id == dev_uuid for e in state.acl_entries)
        assert state.acl_entries[0].id == UUID(entries[1].id)
        assert state.acl_entries[0].description == "OT to historian"
        assert [(b.device_id, b.interface, b.acl_name) for b in state.acl_bindings] == [
            (dev_uuid, "ethernet-1/3", "ot-ingress")
        ]

    async def test_the_reads_prefetch_and_entries_are_read_by_list(self, mock_infrahub_client):
        _dev_uuid, device, acl, entries, ifaces = self._site_edge()
        _dispatch_filters(mock_infrahub_client, devices=[device], interfaces=ifaces, acls=[acl], acl_entries=entries)

        await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="site_edge", branch="b1")

        calls = {c.kwargs.get("kind"): c.kwargs for c in mock_infrahub_client.filters.await_args_list}
        assert calls["SecurityAccessList"]["device__ids"] == [device.id]
        assert calls["SecurityAccessListEntry"]["access_list__ids"] == [acl.id]
        for kind in ("SecurityAccessList", "SecurityAccessListEntry"):
            assert calls[kind]["prefetch_relationships"] is True
            assert calls[kind]["populate_store"] is True
            assert calls[kind]["branch"] == "b1"

    async def test_a_device_without_lists_gets_both_empty(self, mock_infrahub_client):
        node = _make_device_node(name="spine-01")
        iface = _make_interface_node(device_uuid=UUID(node.id), name="ethernet-1/1", ip="10.10.1.0/31")
        _dispatch_filters(mock_infrahub_client, devices=[node], interfaces=[iface])

        [state] = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="dcfabric")

        assert state.acl_entries == []
        assert state.acl_bindings == []

    async def test_each_device_gets_only_its_own_lists(self, mock_infrahub_client):
        _dev_uuid, device, acl, entries, ifaces = self._site_edge()
        other_uuid = uuid4()
        other = _make_device_node(name="carrier-a", role="core", use_case="site_edge", device_id=other_uuid)
        other_acl = _make_acl_node(device_uuid=other_uuid, name="carrier-in")
        other_entry = _make_acl_entry_node(acl=other_acl, sequence=5, action="accept", source_prefix="0.0.0.0/0")
        _dispatch_filters(
            mock_infrahub_client,
            devices=[device, other],
            interfaces=ifaces,
            acls=[acl, other_acl],
            acl_entries=[*entries, other_entry],
        )

        states = await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="site_edge")

        by_name = {s.device.name: s for s in states}
        assert {e.acl_name for e in by_name["site-edge-01"].acl_entries} == {"ot-ingress"}
        assert [(e.acl_name, e.sequence, e.destination_prefix) for e in by_name["carrier-a"].acl_entries] == [
            ("carrier-in", 5, None)
        ]

    async def test_an_entry_naming_no_queried_list_fails_closed(self, mock_infrahub_client):
        """As for interfaces (#46): left out, it would read as live-only config to remove."""
        dev_uuid, device, acl, entries, ifaces = self._site_edge()
        # Two lists, so the entry's own list id decides; with one, the query alone does.
        second = _make_acl_node(device_uuid=dev_uuid, name="office-ingress")
        stray = _make_acl_entry_node(acl=SimpleNamespace(id=str(uuid4())), sequence=30, action="drop")

        async def _filters(kind=None, **kwargs):
            return {
                "DcimDevice": [device],
                "InterfacePhysical": ifaces,
                "SecurityAccessList": [acl, second],
                "SecurityAccessListEntry": [*entries, stray],
            }.get(kind, [])

        mock_infrahub_client.filters = AsyncMock(side_effect=_filters)

        with pytest.raises(IntentAttributionError, match="SecurityAccessListEntry"):
            await InfrahubIntentStore(client=mock_infrahub_client).get_desired_state(use_case="site_edge")


async def test_get_schema_keeps_the_security_kinds(mock_infrahub_client):
    mock_infrahub_client.schema.all.return_value = {
        "DcimDevice": _schema_kind("DcimDevice"),
        "SecurityAccessList": _schema_kind("SecurityAccessList"),
        "SecurityAccessListEntry": _schema_kind("SecurityAccessListEntry"),
    }

    result = await InfrahubIntentStore(client=mock_infrahub_client).get_schema("site_edge")

    assert {"SecurityAccessList", "SecurityAccessListEntry"} <= set(result.entities)


class TestAnSoTWithoutTheAclSchema:
    """A stack that runs this code before re-provisioning has no ACL kinds yet.
    Then no ACL intent can exist, so every device reads with none; failing the
    whole read would stop dcfabric's scans until someone re-seeds (spec 008, T058)."""

    def _client(self, mock, *, missing: str):
        from infrahub_sdk.exceptions import SchemaNotFoundError

        node = _make_device_node(name="spine-01")
        iface = _make_interface_node(device_uuid=UUID(node.id), name="ethernet-1/1", ip="10.10.1.0/31")

        async def _filters(kind=None, **_kwargs):
            if kind == missing:
                raise SchemaNotFoundError(identifier=kind)
            return {"DcimDevice": [node], "InterfacePhysical": [iface]}.get(kind, [])

        mock.filters = AsyncMock(side_effect=_filters)
        return mock

    async def test_devices_read_with_no_lists_and_a_warning(self, mock_infrahub_client, caplog):
        client = self._client(mock_infrahub_client, missing="SecurityAccessList")

        with caplog.at_level("WARNING", logger="snapl_intent.infrahub.store"):
            [state] = await InfrahubIntentStore(client=client).get_desired_state(use_case="dcfabric")

        assert [i.name for i in state.interfaces] == ["ethernet-1/1"]
        assert (state.acl_entries, state.acl_bindings) == ([], [])
        assert "SecurityAccessList" in caplog.text
        assert "provision" in caplog.text.lower()

    async def test_any_other_missing_kind_still_fails_the_read(self, mock_infrahub_client):
        client = self._client(mock_infrahub_client, missing="InterfacePhysical")

        with pytest.raises(IntentConnectionError, match="InterfacePhysical"):
            await InfrahubIntentStore(client=client).get_desired_state(use_case="dcfabric")
