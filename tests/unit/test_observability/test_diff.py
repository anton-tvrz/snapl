"""Unit tests for the pure structural diff function (T015)."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

pytestmark = pytest.mark.unit


def _build_desired_state(*, mtu: int | None = 9000, description: str | None = "spine link"):
    from snapl_intent.models import BGPSession, DesiredState, Device, Interface

    dev_id = UUID("00000000-0000-0000-0000-000000000001")
    device = Device(
        id=dev_id,
        name="spine-01",
        management_address="10.0.0.1",
        role="spine",
        use_case="dcfabric",
        platform="nokia-srlinux",
        description=description,
    )
    iface = Interface(
        id=uuid4(),
        device_id=dev_id,
        name="ethernet-1/1",
        description=description,
        ip_address="10.1.1.0",
        prefix_length=31,
        enabled=True,
        mtu=mtu,
    )
    bgp = BGPSession(
        id=uuid4(),
        device_id=dev_id,
        local_asn=65000,
        peer_address="10.1.1.1",
        peer_asn=65001,
        peer_group="underlay-ipv4",
        enabled=True,
    )
    return DesiredState(device=device, interfaces=[iface], bgp_sessions=[bgp])


def _matching_actual_data(desired):
    """Build an actual_data dict that exactly matches the desired state."""
    iface = desired.interfaces[0]
    bgp = desired.bgp_sessions[0]
    return {
        f"/interface[name={iface.name}]": {
            "description": iface.description,
            "ip_address": iface.ip_address,
            "prefix_length": iface.prefix_length,
            "enabled": iface.enabled,
            "mtu": iface.mtu,
        },
        f"/network-instance[name=default]/protocols/bgp/neighbor[peer-address={bgp.peer_address}]": {
            "peer_address": bgp.peer_address,
            "peer_asn": bgp.peer_asn,
            "peer_group": bgp.peer_group,
            "enabled": bgp.enabled,
        },
        # An addressed interface's subinterface is in the default instance (#315).
        **{
            f"/network-instance[name=default]/interface[name={i.name}.0]": {"name": f"{i.name}.0"}
            for i in desired.interfaces
            if i.ip_address
        },
    }


class TestEntityFieldMap:
    def test_map_covers_the_managed_entity_kinds(self):
        from snapl_observability.structural.diff import ENTITY_FIELD_MAP

        assert "interface" in ENTITY_FIELD_MAP
        assert "bgp_session" in ENTITY_FIELD_MAP
        # The executor manages no device-level (/system) fields, so the diff
        # must not compare any — a compared-but-never-rendered field is
        # permanent phantom drift (#59).
        assert "device" not in ENTITY_FIELD_MAP

    def test_interface_map_fields(self):
        from snapl_observability.structural.diff import ENTITY_FIELD_MAP

        entry = ENTITY_FIELD_MAP["interface"]
        assert entry["key_fields"] == ("name",)
        assert "{name}" in entry["path_template"]
        assert "mtu" in entry["fields"]


# A test-only two-key kind, passed straight to the helpers: the real map
# gains no new kind in this change.
_TWO_KEY_SPEC = {
    "fields": ["action"],
    "path_template": "/x[a={a}]/y[b={b}]",
    "key_fields": ("a", "b"),
    "value_fields": ("action",),
    "protected": (),
}


class TestCompositeKeys:
    """Spec 008 research R6: an entity may be keyed by more than one field."""

    def test_every_kind_declares_key_fields_as_a_non_empty_tuple(self):
        from snapl_observability.structural.diff import ENTITY_FIELD_MAP

        for kind, spec in ENTITY_FIELD_MAP.items():
            assert "key_field" not in spec, kind
            assert isinstance(spec["key_fields"], tuple), kind
            assert spec["key_fields"], kind
            for field in spec["key_fields"]:
                assert "{" + field + "}" in spec["path_template"], (kind, field)

    def test_key_pattern_captures_one_group_per_placeholder(self):
        from snapl_observability.structural.diff import _key_pattern

        match = _key_pattern("/x[a={a}]/y[b={b}]").match("/x[a=k1]/y[b=2]")
        assert match is not None
        assert match.groups() == ("k1", "2")

    def test_key_pattern_keeps_a_slash_in_a_key(self):
        from snapl_observability.structural.diff import _key_pattern

        match = _key_pattern("/interface[name={name}]").match("/interface[name=ethernet-1/7]")
        assert match is not None
        assert match.groups() == ("ethernet-1/7",)

    def test_key_pattern_does_not_match_a_deeper_path(self):
        from snapl_observability.structural.diff import _key_pattern

        assert _key_pattern("/x[a={a}]/y[b={b}]").match("/x[a=k1]/y[b=2]/z[c=3]") is None
        assert _key_pattern("/interface[name={name}]").match("/interface[name=e1]/subinterface[index=0]") is None

    def test_diff_entity_formats_the_path_from_every_key_field(self):
        from types import SimpleNamespace

        from snapl_observability.structural.diff import _diff_entity

        entity = SimpleNamespace(a="k1", b=2, action="drop")
        actual = {"/x[a=k1]/y[b=2]": {"action": "accept"}}
        items = _diff_entity(entity, _TWO_KEY_SPEC, actual, kind="two_key")
        assert [(i.path, i.desired, i.actual) for i in items] == [("/x[a=k1]/y[b=2]/action", "drop", "accept")]

    def test_undesired_entities_compares_key_tuples(self):
        from snapl_observability.structural.diff import _undesired_entities

        actual = {
            "/x[a=k1]/y[b=2]": {"action": "drop"},
            "/x[a=k1]/y[b=3]": {"action": "accept"},
            "/x[a=k2]/y[b=2]": {"action": "accept"},
        }
        items = _undesired_entities(_TWO_KEY_SPEC, actual, kind="two_key", desired_keys={("k1", "2")})
        assert [i.path for i in items] == ["/x[a=k1]/y[b=3]/action", "/x[a=k2]/y[b=2]/action"]
        assert all(i.undesired for i in items)

    def test_an_int_desired_key_equals_the_string_captured_from_the_path(self):
        # data-model §5, key types: a sequence is an int in the model, the
        # capture is a str. Both sides go through the template, so 2 == "2".
        from snapl_observability.structural.diff import _undesired_entities

        actual = {"/x[a=k1]/y[b=2]": {"action": "drop"}}
        assert _undesired_entities(_TWO_KEY_SPEC, actual, kind="two_key", desired_keys={("k1", 2)}) == []


class TestDiffMatchingState:
    def test_matching_returns_empty(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        assert diff_desired_vs_actual(desired, actual) == []


class TestDiffInterfaceMismatches:
    def test_mtu_mismatch_produces_one_item(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state(mtu=9000)
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/1]"]["mtu"] = 1500
        items = diff_desired_vs_actual(desired, actual)
        assert len(items) == 1
        assert items[0].path == "/interface[name=ethernet-1/1]/mtu"
        assert items[0].entity_kind == "interface"
        assert items[0].desired == 9000
        assert items[0].actual == 1500

    def test_mtu_unset_in_intent_does_not_drift_against_operational_default(self):
        """An ethernet interface with no mtu in intent renders without one, but
        the device still reports an operational mtu (e.g. 9232). An unset mtu
        means 'not managed' — it must not phantom-drift on every scan (#84)."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state(mtu=None)
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/1]"]["mtu"] = 9232
        items = diff_desired_vs_actual(desired, actual)
        assert [i for i in items if i.path.endswith("/mtu")] == []

    def test_description_mismatch(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/1]"]["description"] = "wrong"
        items = diff_desired_vs_actual(desired, actual)
        assert len(items) == 1
        assert items[0].path.endswith("/description")

    def test_missing_interface_in_actual_produces_items_for_each_field(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        del actual["/interface[name=ethernet-1/1]"]
        items = diff_desired_vs_actual(desired, actual)
        # one item per non-None desired interface field
        iface_items = [i for i in items if i.entity_kind == "interface"]
        assert len(iface_items) >= 1
        for item in iface_items:
            assert item.actual is None


class TestDiffBGPMismatches:
    def test_peer_asn_mismatch(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        bgp_path = "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.1.1.1]"
        actual[bgp_path]["peer_asn"] = 99999
        items = diff_desired_vs_actual(desired, actual)
        assert len(items) == 1
        assert items[0].entity_kind == "bgp_session"
        assert "peer-address=10.1.1.1" in items[0].path
        assert items[0].path.endswith("/peer_asn")
        assert items[0].desired == 65001
        assert items[0].actual == 99999


class TestDeviceDescriptionNotCompared:
    def test_device_description_produces_no_drift(self):
        """Nothing renders a device description, so the diff must not compare
        one — seeded devices all carry descriptions and would otherwise drift
        forever (#59)."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state(description="Spine 01")
        actual = _matching_actual_data(desired)
        assert "/system" not in actual
        items = diff_desired_vs_actual(desired, actual)
        assert [i for i in items if i.entity_kind == "device"] == []


class TestDiffMultipleEntityKinds:
    def test_multiple_kinds_produces_multiple_items(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/1]"]["mtu"] = 1500
        bgp_path = "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.1.1.1]"
        actual[bgp_path]["enabled"] = False
        items = diff_desired_vs_actual(desired, actual)
        kinds = {i.entity_kind for i in items}
        assert kinds == {"interface", "bgp_session"}
        assert len(items) == 2


# ---------------------------------------------------------------------------
# Undesired config — the reverse direction of the diff (#54, spec 007)
#
# The diff only ever walked *desired* entities, so config the device carries
# but intent never asked for produced zero drift. The naive fix is dangerous:
# a real SR Linux spine reports 31 interfaces intent does not name — 30 bare
# chassis ports plus mgmt0, whose address is the one snapl dials over. These
# tests pin the ownership rule that makes the difference tractable: an entity
# is undesired only when it carries a value-bearing field, and the protected
# set is never reported at all.
# ---------------------------------------------------------------------------


def _bare_interface() -> dict:
    """What SR Linux reports for a chassis port nobody configured."""
    return {"description": None, "ip_address": None, "prefix_length": None, "enabled": False, "mtu": None}


class TestUndesiredEntities:
    def test_unconfigured_chassis_ports_are_not_drift(self):
        """SC-001: 30 bare ports per spine must not bury the signal."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        for n in range(5, 35):
            actual[f"/interface[name=ethernet-1/{n}]"] = _bare_interface()

        assert diff_desired_vs_actual(desired, actual) == []

    def test_an_interface_configured_outside_intent_is_reported(self):
        """SC-002: a hand-added IP is exactly the sprawl this is for."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {
            **_bare_interface(),
            "ip_address": "192.0.2.1",
            "prefix_length": 30,
            "enabled": True,
        }

        items = diff_desired_vs_actual(desired, actual)

        paths = {item.path for item in items}
        assert any("ethernet-1/7" in path for path in paths), f"undesired interface not reported: {paths}"
        reported = [item for item in items if "ethernet-1/7" in item.path]
        assert all(item.desired is None for item in reported), "an undesired entity has no desired value"
        assert [(item.path, item.actual) for item in reported] == [
            ("/interface[name=ethernet-1/7]/ip_address", "192.0.2.1"),
            ("/interface[name=ethernet-1/7]/prefix_length", 30),
            ("/interface[name=ethernet-1/7]/enabled", True),
        ]

    # SR Linux v26.3.1 reports its default mtu (9232) on any port carrying config,
    # though nobody set one (#122). A default carries no operator intent.

    def test_a_device_default_mtu_alone_does_not_mark_a_port_configured(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {**_bare_interface(), "mtu": 9232}

        assert diff_desired_vs_actual(desired, actual) == []

    def test_a_device_default_mtu_is_not_reported_beside_real_config(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {
            **_bare_interface(),
            "description": "hand-added-by-operator",
            "enabled": True,
            "mtu": 9232,
        }

        items = diff_desired_vs_actual(desired, actual)

        assert [(item.path, item.actual) for item in items] == [
            ("/interface[name=ethernet-1/7]/description", "hand-added-by-operator"),
            ("/interface[name=ethernet-1/7]/enabled", True),
        ]

    def test_a_non_default_mtu_on_an_undesired_port_is_reported(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {**_bare_interface(), "enabled": True, "mtu": 1500}

        items = diff_desired_vs_actual(desired, actual)

        assert [(item.path, item.actual) for item in items] == [
            ("/interface[name=ethernet-1/7]/mtu", 1500),
            ("/interface[name=ethernet-1/7]/enabled", True),
        ]

    # An interface entry in SR Linux config defaults to admin-state enable the
    # moment it exists, while a port with no entry reports disable (#175). So an
    # enabled port is one somebody created, and it is reported like any other
    # value the port does not carry by default (spec 007 FR-003, amended).

    def test_an_enabled_port_outside_intent_is_reported_on_its_own(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {**_bare_interface(), "enabled": True}

        items = diff_desired_vs_actual(desired, actual)

        assert [(item.path, item.desired, item.actual, item.undesired) for item in items] == [
            ("/interface[name=ethernet-1/7]/enabled", None, True, True)
        ]

    def test_an_enabled_port_carrying_only_the_default_mtu_reports_enabled_only(self):
        """What SR Linux reports for an empty interface entry: enabled, mtu 9232."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {**_bare_interface(), "enabled": True, "mtu": 9232}

        items = diff_desired_vs_actual(desired, actual)

        assert [(item.path, item.actual) for item in items] == [("/interface[name=ethernet-1/7]/enabled", True)]

    def test_the_management_interface_is_never_reported(self):
        """SC-003: mgmt0 is shape-identical to real config, and deleting it
        would strand the device — it can only be excluded by name."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=mgmt0]"] = {
            "description": None,
            "ip_address": "172.20.21.11",
            "prefix_length": 24,
            "enabled": True,
            "mtu": 1514,
        }
        actual["/interface[name=system0]"] = {
            **_bare_interface(),
            "ip_address": "10.255.0.1",
            "prefix_length": 32,
        }

        items = diff_desired_vs_actual(desired, actual)

        assert not [i for i in items if "mgmt0" in i.path or "system0" in i.path], (
            f"a protected interface was reported: {[i.path for i in items]}"
        )

    def test_a_bgp_neighbor_outside_intent_is_reported(self):
        """US1 scenario 3 — the same rule applies to the other entity kind."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/network-instance[name=default]/protocols/bgp/neighbor[peer-address=203.0.113.9]"] = {
            "peer_address": "203.0.113.9",
            "peer_asn": 65099,
            "peer_group": "underlay-ipv4",
            "enabled": True,
        }

        items = diff_desired_vs_actual(desired, actual)

        assert any("203.0.113.9" in item.path for item in items), (
            f"undesired bgp neighbor not reported: {[i.path for i in items]}"
        )

    def test_undesired_items_are_marked_as_such(self):
        """FR-007: direction must be readable without inferring it from
        `desired is None`, which a missing-value case can also produce."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[name=ethernet-1/7]"] = {**_bare_interface(), "description": "hand-added"}

        items = diff_desired_vs_actual(desired, actual)

        undesired = [item for item in items if "ethernet-1/7" in item.path]
        assert undesired, "the undesired interface produced no drift items"
        assert all(item.undesired for item in undesired)

    def test_ordinary_drift_is_not_marked_undesired(self):
        """The existing direction must keep its meaning."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual[f"/interface[name={desired.interfaces[0].name}]"]["description"] = "changed by hand"

        items = diff_desired_vs_actual(desired, actual)

        assert items, "an ordinary mismatch produced no drift items"
        assert not any(item.undesired for item in items)

    def test_an_unparseable_key_is_ignored(self):
        """An unreadable key is not evidence of sprawl."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual["/interface[malformed"] = {**_bare_interface(), "description": "x"}
        actual["/something/entirely/unrelated"] = {"description": "x"}

        assert diff_desired_vs_actual(desired, actual) == []

    def test_report_is_deterministic(self):
        """FR-009: two scans of an unchanged device must be identical."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        for n in (12, 3, 30, 7):
            actual[f"/interface[name=ethernet-1/{n}]"] = {**_bare_interface(), "description": f"x{n}"}

        first = diff_desired_vs_actual(desired, actual)
        second = diff_desired_vs_actual(desired, actual)

        assert [i.path for i in first] == [i.path for i in second]
        assert len(first) == 4


class TestExtraAddressesOnIntentInterfaces:
    """An intent-managed interface carrying more addresses than intent gives it (#193)."""

    _IFACE = "/interface[name=ethernet-1/1]"

    @staticmethod
    def _address(prefix: str) -> dict[str, str]:
        return {"prefix": prefix, "path": f"subinterface[index=0]/ipv4/address[ip-prefix={prefix}]"}

    def _actual(self, desired, *prefixes: str):
        actual = _matching_actual_data(desired)
        entry = actual[self._IFACE]
        entry["ipv4_addresses"] = [self._address(prefix) for prefix in prefixes]
        first, _, length = prefixes[0].partition("/") if prefixes else (None, "", "")
        entry["ip_address"] = first
        entry["prefix_length"] = int(length) if length else None
        return actual

    def test_the_intended_address_alone_is_clean(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()

        assert diff_desired_vs_actual(desired, self._actual(desired, "10.1.1.0/31")) == []

    def test_an_extra_address_is_reported_as_undesired(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()

        items = diff_desired_vs_actual(desired, self._actual(desired, "10.1.1.0/31", "10.99.0.1/31"))

        assert len(items) == 1
        item = items[0]
        assert item.path == f"{self._IFACE}/subinterface[index=0]/ipv4/address[ip-prefix=10.99.0.1/31]"
        assert item.desired is None
        assert item.actual == "10.99.0.1/31"
        assert item.undesired is True
        assert item.entity_kind == "interface"

    def test_the_intended_address_is_found_wherever_the_device_lists_it(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()

        items = diff_desired_vs_actual(desired, self._actual(desired, "10.0.9.9/31", "10.1.1.0/31"))

        assert [(item.actual, item.undesired) for item in items] == [("10.0.9.9/31", True)]

    def test_a_missing_intended_address_is_forward_drift_and_the_rest_is_undesired(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()

        items = diff_desired_vs_actual(desired, self._actual(desired, "10.99.0.1/31", "10.99.0.3/31"))

        forward = [(item.path, item.desired, item.actual) for item in items if not item.undesired]
        assert forward == [(f"{self._IFACE}/ip_address", "10.1.1.0", "10.99.0.1")]
        assert [item.actual for item in items if item.undesired] == ["10.99.0.3/31"]

    def test_actual_data_without_the_address_list_compares_as_before(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        actual[self._IFACE]["ip_address"] = "10.9.9.9"

        items = diff_desired_vs_actual(desired, actual)

        assert [(item.path, item.actual) for item in items] == [(f"{self._IFACE}/ip_address", "10.9.9.9")]

    def test_the_report_orders_forward_drift_before_undesired(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = self._actual(desired, "10.1.1.0/31", "10.99.0.1/31")
        actual[self._IFACE]["description"] = "changed by hand"

        items = diff_desired_vs_actual(desired, actual)

        assert [item.undesired for item in items] == [False, True]


# ---------------------------------------------------------------------------
# ACL entries and bindings (spec 008, data-model §5). The normalized shapes are
# the adapter's, pinned against the PR D captures in
# tests/unit/test_orchestrator/adapters/test_srlinux.py.
# ---------------------------------------------------------------------------

_OT = "/acl/acl-filter[name=ot-ingress][type=ipv4]"
_OT_BINDING = "/acl/interface[interface-id=ethernet-1/3.0]"


def _site_edge_desired():
    from snapl_intent.models import AclBinding, AclEntry, DesiredState, Device

    dev_id = UUID("00000000-0000-0000-0000-000000000008")
    device = Device(id=dev_id, name="site-edge-01", management_address="10.0.0.8", role="edge", use_case="site_edge")
    entries = [
        AclEntry(
            id=uuid4(),
            device_id=dev_id,
            acl_name="ot-ingress",
            sequence=10,
            action="accept",
            source_prefix="10.40.20.0/24",
            destination_prefix="10.50.10.0/24",
            description="OT to historian",
        ),
        AclEntry(
            id=uuid4(),
            device_id=dev_id,
            acl_name="ot-ingress",
            sequence=20,
            action="drop",
            source_prefix="0.0.0.0/0",
            destination_prefix="0.0.0.0/0",
            description="deny OT to anything else",
        ),
    ]
    binding = AclBinding(device_id=dev_id, interface="ethernet-1/3", acl_name="ot-ingress")
    return DesiredState(device=device, acl_entries=entries, acl_bindings=[binding])


def _normalized_entry(acl_name, sequence, action, source, destination, description=None):
    return {
        "acl_name": acl_name,
        "sequence": sequence,
        "action": action,
        "source_prefix": source,
        "destination_prefix": destination,
        "description": description,
    }


def _site_edge_actual():
    """The rule as the adapter normalizes capture C2, with one factory cpm entry (C1)."""
    return {
        "/acl/acl-filter[name=cpm][type=ipv4]/entry[sequence-id=10]": _normalized_entry(
            "cpm", 10, "accept", None, None, "Accept incoming ICMP unreachable messages"
        ),
        f"{_OT}/entry[sequence-id=10]": _normalized_entry(
            "ot-ingress", 10, "accept", "10.40.20.0/24", "10.50.10.0/24", "OT to historian"
        ),
        f"{_OT}/entry[sequence-id=20]": _normalized_entry(
            "ot-ingress", 20, "drop", "0.0.0.0/0", "0.0.0.0/0", "deny OT to anything else"
        ),
        _OT_BINDING: {"interface": "ethernet-1/3", "acl_name": "ot-ingress"},
    }


class TestAclKinds:
    def test_the_map_keys_an_entry_by_list_and_sequence_and_a_binding_by_interface(self):
        from snapl_observability.structural.diff import ENTITY_FIELD_MAP

        entry = ENTITY_FIELD_MAP["acl_entry"]
        assert entry["key_fields"] == ("acl_name", "sequence")
        assert entry["path_template"] == "/acl/acl-filter[name={acl_name}][type=ipv4]/entry[sequence-id={sequence}]"
        assert entry["fields"] == ["action", "source_prefix", "destination_prefix", "description"]
        assert entry["value_fields"] == ("action", "source_prefix", "destination_prefix")
        # C1: the factory filter shares the list and keeps the device reachable.
        assert entry["protected"] == ("cpm",)

        binding = ENTITY_FIELD_MAP["acl_binding"]
        assert binding["key_fields"] == ("interface",)
        assert binding["path_template"] == "/acl/interface[interface-id={interface}.0]"
        assert binding["fields"] == ["acl_name"]
        assert binding["value_fields"] == ("acl_name",)
        # C1: the only factory binding is under /system, which no template matches.
        assert binding["protected"] == ()

    def test_the_rule_as_intent_wrote_it_is_clean(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        assert diff_desired_vs_actual(_site_edge_desired(), _site_edge_actual()) == []

    def test_the_factory_filter_is_never_undesired(self):
        from snapl_intent.models import DesiredState
        from snapl_observability.structural.diff import diff_desired_vs_actual

        bare = DesiredState(device=_site_edge_desired().device)
        cpm = {k: v for k, v in _site_edge_actual().items() if "name=cpm" in k}
        assert diff_desired_vs_actual(bare, cpm) == []

    def test_protection_names_the_filter_not_a_sequence(self):
        """Protected matches an entry key's first field, the filter name (C1)."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        actual = _site_edge_actual()
        actual["/acl/acl-filter[name=vendor][type=ipv4]/entry[sequence-id=10]"] = _normalized_entry(
            "vendor", 10, "accept", "0.0.0.0/0", None
        )
        items = diff_desired_vs_actual(_site_edge_desired(), actual)
        assert [(i.path, i.actual, i.undesired) for i in items] == [
            ("/acl/acl-filter[name=vendor][type=ipv4]/entry[sequence-id=10]/action", "accept", True),
            ("/acl/acl-filter[name=vendor][type=ipv4]/entry[sequence-id=10]/source_prefix", "0.0.0.0/0", True),
        ]
        assert all(i.entity_kind == "acl_entry" for i in items)

    def test_a_binding_intent_never_asked_for_is_undesired(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        actual = _site_edge_actual()
        actual["/acl/interface[interface-id=ethernet-1/2.0]"] = {"interface": "ethernet-1/2", "acl_name": "ot-ingress"}
        items = diff_desired_vs_actual(_site_edge_desired(), actual)
        assert [(i.path, i.desired, i.actual, i.undesired, i.entity_kind) for i in items] == [
            ("/acl/interface[interface-id=ethernet-1/2.0]/acl_name", None, "ot-ingress", True, "acl_binding")
        ]

    def test_a_destination_widened_by_hand_names_the_field(self):
        """Derived from C2: entry 10's destination edited, not captured."""
        from snapl_observability.structural.diff import diff_desired_vs_actual

        actual = _site_edge_actual()
        actual[f"{_OT}/entry[sequence-id=10]"]["destination_prefix"] = "10.50.0.0/16"
        items = diff_desired_vs_actual(_site_edge_desired(), actual)
        assert [(i.path, i.desired, i.actual, i.undesired) for i in items] == [
            (f"{_OT}/entry[sequence-id=10]/destination_prefix", "10.50.10.0/24", "10.50.0.0/16", False)
        ]

    def test_the_order_does_not_depend_on_the_order_the_device_answered_in(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        actual = _site_edge_actual()
        del actual[f"{_OT}/entry[sequence-id=20]"]
        actual[f"{_OT}/entry[sequence-id=5]"] = _normalized_entry("ot-ingress", 5, "accept", "0.0.0.0/0", "0.0.0.0/0")
        actual["/acl/interface[interface-id=ethernet-1/2.0]"] = {"interface": "ethernet-1/2", "acl_name": "ot-ingress"}
        reversed_actual = dict(reversed(list(actual.items())))

        first = diff_desired_vs_actual(_site_edge_desired(), actual)
        assert first == diff_desired_vs_actual(_site_edge_desired(), reversed_actual)
        assert len(first) == 4 + 3 + 1  # entry 20's four fields, entry 5's three values, the binding

    def test_a_dcfabric_device_with_the_factory_filter_diffs_as_before(self):
        from snapl_observability.structural.diff import diff_desired_vs_actual

        desired = _build_desired_state()
        actual = _matching_actual_data(desired)
        before = diff_desired_vs_actual(desired, actual)
        cpm = {k: v for k, v in _site_edge_actual().items() if "name=cpm" in k}
        assert diff_desired_vs_actual(desired, {**actual, **cpm}) == before
