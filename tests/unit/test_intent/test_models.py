"""Unit tests for Pydantic models in snapl_intent.models.

Covers: Device, Interface, BGPSession, RoutingPolicy, AclEntry, AclBinding, DesiredState, Schema,
ProvisionResult, SeedResult, DeleteResult.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from snapl_intent.models import (
    AclBinding,
    AclEntry,
    BGPSession,
    DeleteResult,
    DesiredState,
    Device,
    Interface,
    ProvisionResult,
    RoutingPolicy,
    Schema,
    SeedResult,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------


class TestDevice:
    def test_minimal_valid_device(self):
        device = Device(
            id=uuid4(),
            name="spine-01",
            management_address="10.0.0.1",
            role="spine",
            use_case="dcfabric",
        )
        assert device.name == "spine-01"
        assert device.role == "spine"
        assert device.platform is None
        assert device.description is None

    def test_device_with_optional_fields(self):
        device = Device(
            id=uuid4(),
            name="spine-01",
            management_address="10.0.0.1",
            role="spine",
            use_case="dcfabric",
            platform="nokia-srlinux",
            description="primary spine",
        )
        assert device.platform == "nokia-srlinux"
        assert device.description == "primary spine"

    def test_device_requires_name(self):
        with pytest.raises(ValidationError):
            Device(
                id=uuid4(),
                management_address="10.0.0.1",
                role="spine",
                use_case="dcfabric",
            )

    def test_device_requires_management_address(self):
        with pytest.raises(ValidationError):
            Device(
                id=uuid4(),
                name="spine-01",
                role="spine",
                use_case="dcfabric",
            )

    def test_device_requires_use_case(self):
        with pytest.raises(ValidationError):
            Device(
                id=uuid4(),
                name="spine-01",
                management_address="10.0.0.1",
                role="spine",
            )


# ---------------------------------------------------------------------------
# Interface
# ---------------------------------------------------------------------------


class TestInterface:
    def test_minimal_valid_interface(self):
        iface = Interface(
            id=uuid4(),
            device_id=uuid4(),
            name="ethernet-1/1",
        )
        assert iface.enabled is True
        # No mtu default: intent must be able to express "no mtu" — SR Linux
        # rejects mtu on loopbacks outright (#78).
        assert iface.mtu is None
        assert iface.ip_address is None

    def test_interface_with_ip(self):
        iface = Interface(
            id=uuid4(),
            device_id=uuid4(),
            name="ethernet-1/1",
            ip_address="10.1.0.0",
            prefix_length=31,
            speed="100G",
            mtu=9214,
        )
        assert iface.ip_address == "10.1.0.0"
        assert iface.prefix_length == 31
        assert iface.mtu == 9214

    def test_interface_peer_link(self):
        iface = Interface(
            id=uuid4(),
            device_id=uuid4(),
            name="ethernet-1/1",
            peer_device="leaf-01",
            peer_interface="ethernet-1/49",
        )
        assert iface.peer_device == "leaf-01"

    def test_interface_requires_device_id(self):
        with pytest.raises(ValidationError):
            Interface(id=uuid4(), name="ethernet-1/1")


# ---------------------------------------------------------------------------
# BGPSession
# ---------------------------------------------------------------------------


class TestBGPSession:
    def test_minimal_valid_session(self):
        session = BGPSession(
            id=uuid4(),
            device_id=uuid4(),
            local_asn=65000,
            peer_address="10.1.0.1",
            peer_asn=65001,
        )
        assert session.address_family == "ipv4_unicast"
        assert session.enabled is True

    def test_session_with_policies(self):
        session = BGPSession(
            id=uuid4(),
            device_id=uuid4(),
            local_asn=65000,
            peer_address="10.1.0.1",
            peer_asn=65001,
            peer_group="underlay-ipv4",
            export_policy="deny-private",
            import_policy="accept-leaf-loopbacks",
        )
        assert session.peer_group == "underlay-ipv4"
        assert session.export_policy == "deny-private"

    def test_session_requires_asn(self):
        with pytest.raises(ValidationError):
            BGPSession(
                id=uuid4(),
                device_id=uuid4(),
                peer_address="10.1.0.1",
                peer_asn=65001,
            )


# ---------------------------------------------------------------------------
# RoutingPolicy (#317)
# ---------------------------------------------------------------------------


class TestRoutingPolicy:
    """A route filter a session names as its import or export policy: accept the
    listed prefixes, apply ``default_action`` to the rest. Without one, SR Linux's
    eBGP default policy advertises and accepts nothing (#317)."""

    def test_defaults_reject_everything_not_listed(self):
        policy = RoutingPolicy(name="underlay-loopbacks")
        assert policy.accept_prefixes == []
        assert policy.default_action == "reject"

    def test_a_prefix_with_a_mask_length_range_is_kept(self):
        policy = RoutingPolicy(name="p", accept_prefixes=["10.1.0.0/24 32..32"])
        assert policy.accept_prefixes == ["10.1.0.0/24 32..32"]

    def test_a_bare_prefix_matches_exactly(self):
        """SR Linux's own default for a prefix-set entry is ``exact``; writing it
        out keeps intent and the device's answer in the same form."""
        policy = RoutingPolicy(name="p", accept_prefixes=["10.1.0.0/24"])
        assert policy.accept_prefixes == ["10.1.0.0/24 exact"]

    def test_prefixes_are_sorted_so_order_is_not_drift(self):
        policy = RoutingPolicy(name="p", accept_prefixes=["10.2.0.0/24 32..32", "10.1.0.0/24 32..32"])
        assert policy.accept_prefixes == ["10.1.0.0/24 32..32", "10.2.0.0/24 32..32"]

    @pytest.mark.parametrize(
        "entry",
        [
            "10.1.0.1/24 32..32",  # host bits set
            "not-a-prefix",
            "10.1.0.0/24 32",  # not a range
            "10.1.0.0/24 16..24",  # shorter than the prefix itself
            "10.1.0.0/24 32..24",  # upside down
            "10.1.0.0/24 24..33",  # past /32
            "10.1.0.0/24 32..32 extra",
        ],
    )
    def test_an_entry_the_device_would_reject_is_refused(self, entry):
        with pytest.raises(ValidationError):
            RoutingPolicy(name="p", accept_prefixes=[entry])

    def test_default_action_is_accept_or_reject(self):
        assert RoutingPolicy(name="p", default_action="accept").default_action == "accept"
        with pytest.raises(ValidationError):
            RoutingPolicy(name="p", default_action="next-policy")


# ---------------------------------------------------------------------------
# AclEntry / AclBinding (spec 008, data-model §2)
# ---------------------------------------------------------------------------


class TestAclEntry:
    """One entry of an IPv4 interface ACL: a sequence, an action and what it matches."""

    def _entry(self, **overrides):
        fields = {
            "id": uuid4(),
            "device_id": uuid4(),
            "acl_name": "ot-ingress",
            "sequence": 20,
            "action": "drop",
            "source_prefix": "0.0.0.0/0",
            "destination_prefix": "0.0.0.0/0",
            "description": "deny OT to anything else",
        }
        fields.update(overrides)
        return AclEntry(**fields)

    def test_a_full_entry_is_kept_as_written(self):
        entry = self._entry()
        assert (entry.acl_name, entry.sequence, entry.action) == ("ot-ingress", 20, "drop")
        # "Any" written as 0.0.0.0/0 stays as written: the device keeps it too (C2).
        assert entry.source_prefix == "0.0.0.0/0"
        assert entry.destination_prefix == "0.0.0.0/0"

    def test_prefixes_and_description_are_optional(self):
        entry = AclEntry(id=uuid4(), device_id=uuid4(), acl_name="a", sequence=10, action="accept")
        assert entry.source_prefix is None
        assert entry.destination_prefix is None
        assert entry.description is None

    @pytest.mark.parametrize("sequence", [0, -1])
    def test_the_sequence_is_positive(self, sequence):
        with pytest.raises(ValidationError):
            self._entry(sequence=sequence)

    def test_the_action_is_accept_or_drop(self):
        assert self._entry(action="accept").action == "accept"
        with pytest.raises(ValidationError):
            self._entry(action="reject")

    @pytest.mark.parametrize(
        "prefix",
        [
            "10.40.20.1/24",  # host bits set
            "not-a-prefix",
            "2001:db8::/32",  # the first cut is IPv4 only
            "10.40.20.0",  # no length
        ],
    )
    def test_a_prefix_that_is_not_an_ipv4_network_is_refused(self, prefix):
        with pytest.raises(ValidationError):
            self._entry(source_prefix=prefix)
        with pytest.raises(ValidationError):
            self._entry(destination_prefix=prefix)

    def test_unknown_fields_are_refused(self):
        with pytest.raises(ValidationError):
            self._entry(protocol="icmp")


class TestAclBinding:
    """An ACL applied to an interface's ingress traffic."""

    def test_a_binding_names_the_interface_and_the_acl(self):
        binding = AclBinding(device_id=uuid4(), interface="ethernet-1/3", acl_name="ot-ingress")
        assert (binding.interface, binding.acl_name) == ("ethernet-1/3", "ot-ingress")

    def test_unknown_fields_are_refused(self):
        with pytest.raises(ValidationError):
            AclBinding(device_id=uuid4(), interface="ethernet-1/3", acl_name="ot-ingress", direction="egress")


# ---------------------------------------------------------------------------
# DesiredState
# ---------------------------------------------------------------------------


class TestDesiredState:
    def _make_device(self) -> Device:
        return Device(
            id=uuid4(),
            name="spine-01",
            management_address="10.0.0.1",
            role="spine",
            use_case="dcfabric",
        )

    def test_empty_desired_state(self):
        state = DesiredState(device=self._make_device(), interfaces=[], bgp_sessions=[])
        assert state.interfaces == []
        assert state.bgp_sessions == []
        assert state.routing_policies == []
        assert state.acl_entries == []
        assert state.acl_bindings == []

    def test_desired_state_carries_its_acl_entries_and_bindings(self):
        device = self._make_device()
        entry = AclEntry(id=uuid4(), device_id=device.id, acl_name="ot-ingress", sequence=10, action="accept")
        binding = AclBinding(device_id=device.id, interface="ethernet-1/3", acl_name="ot-ingress")
        state = DesiredState(device=device, acl_entries=[entry], acl_bindings=[binding])
        assert state.acl_entries == [entry]
        assert state.acl_bindings == [binding]

    def test_desired_state_carries_the_policies_its_sessions_name(self):
        policy = RoutingPolicy(name="underlay-loopbacks", accept_prefixes=["10.1.0.0/24 32..32"])
        state = DesiredState(device=self._make_device(), routing_policies=[policy])
        assert state.routing_policies == [policy]

    def test_desired_state_with_children(self):
        device = self._make_device()
        iface = Interface(id=uuid4(), device_id=device.id, name="ethernet-1/1")
        session = BGPSession(
            id=uuid4(),
            device_id=device.id,
            local_asn=65000,
            peer_address="10.1.0.1",
            peer_asn=65001,
        )
        state = DesiredState(device=device, interfaces=[iface], bgp_sessions=[session])
        assert len(state.interfaces) == 1
        assert state.interfaces[0].device_id == device.id
        assert len(state.bgp_sessions) == 1


# ---------------------------------------------------------------------------
# Schema / result models
# ---------------------------------------------------------------------------


class TestSchema:
    def test_schema_with_provisioned_at(self):
        schema = Schema(
            use_case="dcfabric",
            version="1.0",
            entities=["DcimDevice", "InterfacePhysical"],
            source_files=["schemas/base/dcim.yml"],
            provisioned_at=datetime.now(tz=UTC),
        )
        assert schema.use_case == "dcfabric"
        assert "DcimDevice" in schema.entities

    def test_schema_without_provisioned_at(self):
        schema = Schema(
            use_case="dcfabric",
            version="1.0",
            entities=[],
            source_files=[],
        )
        assert schema.provisioned_at is None


class TestResultModels:
    def test_provision_result(self):
        result = ProvisionResult(use_case="dcfabric", schemas_loaded=7, changed=True)
        assert result.schemas_loaded == 7
        assert result.changed is True

    def test_seed_result(self):
        result = SeedResult(
            use_case="dcfabric",
            devices_created=6,
            devices_updated=0,
            total_records=42,
            branch="main",
        )
        assert result.devices_created == 6
        assert result.branch == "main"

    def test_delete_result(self):
        device_id = uuid4()
        result = DeleteResult(device_id=device_id, device_name="spine-01", records_removed=5)
        assert result.device_id == device_id
        assert result.records_removed == 5
