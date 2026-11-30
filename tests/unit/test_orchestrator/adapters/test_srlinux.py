"""Adapter tests for the SR Linux collect→diff normalization (#32).

Driven by a fixture captured from a live dcfabric SR Linux node, so the adapter
is validated against the real device shape rather than a hand-idealized one.

The ``/network-instance[name=default]`` entry was read from the same node on
2026-11-19, after #315's deploy, and kept to the fixture's three addressed
interfaces (the node also binds ethernet-1/3.0 and ethernet-1/4.0).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from snapl_collector.models import CollectResult
from snapl_intent.models import AclBinding, AclEntry, BGPSession, DesiredState, Device, Interface
from snapl_observability.models import DriftStatus
from snapl_observability.structural.diff import ENTITY_FIELD_MAP, diff_desired_vs_actual
from snapl_observability.structural.observer import StructuralObserver
from snapl_orchestrator.adapters.srlinux import DRIFT_PATHS, normalize_srlinux_state

pytestmark = pytest.mark.unit

_FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "srlinux_spine01_collected.json"


@pytest.fixture
def collected() -> dict:
    return json.loads(_FIXTURE.read_text())


def _desired_matching_fixture() -> DesiredState:
    """A DesiredState matching the config applied to the fixture node."""
    dev_id = uuid4()
    device = Device(
        id=dev_id,
        name="spine-01",
        management_address="10.0.0.1",
        role="spine",
        use_case="dcfabric",
    )
    interfaces = [
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/1",
            ip_address="10.10.1.0",
            prefix_length=31,
            enabled=True,
            mtu=9232,
        ),
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/2",
            ip_address="10.10.1.2",
            prefix_length=31,
            enabled=True,
            mtu=9232,
        ),
        # Loopback: no mtu in intent, and the device reports none either (#78).
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="lo0",
            ip_address="10.0.0.1",
            prefix_length=32,
            enabled=True,
            mtu=None,
        ),
    ]
    sessions = [
        BGPSession(
            id=uuid4(),
            device_id=dev_id,
            local_asn=65001,
            peer_address="10.10.1.1",
            peer_asn=65011,
            peer_group="underlay-ipv4",
            enabled=True,
        ),
    ]
    return DesiredState(device=device, interfaces=interfaces, bgp_sessions=sessions)


def test_drift_paths_match_the_diff_contract_entities() -> None:
    # The collector must fetch the container paths the adapter expands.
    assert "/interface" in DRIFT_PATHS
    assert "/network-instance[name=default]/protocols/bgp" in DRIFT_PATHS
    # /system is no longer collected: the diff compares no device-level fields (#59).
    assert "/system" not in DRIFT_PATHS


def test_normalizes_interface_to_entity_keyed_flat_fields(collected: dict) -> None:
    out = normalize_srlinux_state(collected)

    eth1 = out["/interface[name=ethernet-1/1]"]
    assert eth1["ip_address"] == "10.10.1.0"
    assert eth1["prefix_length"] == 31
    assert eth1["enabled"] is True
    assert eth1["mtu"] == 9232


def test_normalizes_mtu_less_loopback_to_none(collected: dict) -> None:
    # SR Linux reports no mtu on lo0; the adapter must yield None so an
    # mtu-less loopback intent compares clean (#78).
    out = normalize_srlinux_state(collected)

    lo0 = out["/interface[name=lo0]"]
    assert lo0["mtu"] is None
    assert lo0["ip_address"] == "10.0.0.1"
    assert lo0["prefix_length"] == 32


def test_normalizes_bgp_neighbor_to_entity_keyed_flat_fields(collected: dict) -> None:
    out = normalize_srlinux_state(collected)

    key = "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.1]"
    neighbor = out[key]
    assert neighbor["peer_address"] == "10.10.1.1"
    assert neighbor["peer_asn"] == 65011
    assert neighbor["peer_group"] == "underlay-ipv4"
    assert neighbor["enabled"] is True


def test_normalized_output_yields_clean_diff_for_converged_device(collected: dict) -> None:
    # The whole point of #32: real collected state, run through the adapter,
    # must diff CLEAN against the intent that produced it.
    desired = _desired_matching_fixture()
    normalized = normalize_srlinux_state(collected)

    items = diff_desired_vs_actual(desired, normalized)

    assert items == [], f"unexpected drift on converged device: {items}"


def test_a_real_change_is_flagged_as_drift(collected: dict) -> None:
    desired = _desired_matching_fixture()
    # Intent wants the peer AS to be 65099; device has 65011 → must drift.
    desired.bgp_sessions[0].peer_asn = 65099
    normalized = normalize_srlinux_state(collected)

    items = diff_desired_vs_actual(desired, normalized)

    asn_drift = [i for i in items if i.path.endswith("/peer_asn")]
    assert len(asn_drift) == 1
    assert asn_drift[0].desired == 65099
    assert asn_drift[0].actual == 65011


_DESCRIPTION_ONLY_FIXTURE = _FIXTURE.parent / "srlinux_v26_3_1_description_only_port.json"


def test_a_description_only_port_reports_its_description_and_enabled_as_undesired() -> None:
    """Real v26.3.1 payload (#122, #175): the device adds its default mtu to a port given
    only a description, and that default must not read as hand-added config. Creating
    the entry also enables the port, which is reported (spec 007 FR-003, amended). The
    untouched neighbouring port reports disabled and stays invisible."""
    collected = json.loads(_DESCRIPTION_ONLY_FIXTURE.read_text())
    normalized = normalize_srlinux_state(collected)
    assert normalized["/interface[name=ethernet-1/7]"]["mtu"] == 9232, "fixture no longer shows the device default"
    assert normalized["/interface[name=ethernet-1/7]"]["enabled"] is True, "a created entry defaults to enable"
    assert normalized["/interface[name=ethernet-1/8]"]["enabled"] is False, "an untouched port reports disable"

    items = diff_desired_vs_actual(_desired_matching_fixture(), normalized)

    assert [(item.path, item.actual) for item in items if item.undesired] == [
        ("/interface[name=ethernet-1/7]/description", "hand-added-by-operator"),
        ("/interface[name=ethernet-1/7]/enabled", True),
    ]


# ---------------------------------------------------------------------------
# Every IPv4 address, not only the first (#193)
# ---------------------------------------------------------------------------


def _with_extra_address(collected: dict, name: str, prefix: str, *, first: bool = False) -> dict:
    """The captured payload with one more address on ``name``'s subinterface 0.

    The entry copies the shape the device returned for the address already
    there (``ip-prefix`` and ``origin``). The payload with a hand-added address
    has not been captured from the lab yet.
    """
    for iface in collected["/interface"]["srl_nokia-interfaces:interface"]:
        if iface["name"] == name:
            addresses = iface["subinterface"][0]["ipv4"]["address"]
            entry = {"ip-prefix": prefix, "origin": "static"}
            addresses.insert(0, entry) if first else addresses.append(entry)
            return collected
    raise AssertionError(f"{name} is not in the fixture")


def test_every_ipv4_address_is_normalized_with_its_path(collected: dict) -> None:
    out = normalize_srlinux_state(_with_extra_address(collected, "ethernet-1/1", "10.99.0.1/31"))

    eth1 = out["/interface[name=ethernet-1/1]"]
    assert eth1["ipv4_addresses"] == [
        {"prefix": "10.10.1.0/31", "path": "subinterface[index=0]/ipv4/address[ip-prefix=10.10.1.0/31]"},
        {"prefix": "10.99.0.1/31", "path": "subinterface[index=0]/ipv4/address[ip-prefix=10.99.0.1/31]"},
    ]
    # The single-address fields still carry the first address.
    assert eth1["ip_address"] == "10.10.1.0"
    assert eth1["prefix_length"] == 31


def test_an_interface_without_addresses_normalizes_to_an_empty_list() -> None:
    out = normalize_srlinux_state({"/interface": {"srl_nokia-interfaces:interface": [{"name": "ethernet-1/9"}]}})

    assert out["/interface[name=ethernet-1/9]"]["ipv4_addresses"] == []


def test_an_extra_address_on_an_intent_managed_interface_is_undesired(collected: dict) -> None:
    normalized = normalize_srlinux_state(_with_extra_address(collected, "ethernet-1/1", "10.99.0.1/31"))

    items = diff_desired_vs_actual(_desired_matching_fixture(), normalized)

    assert [(item.path, item.desired, item.actual, item.undesired) for item in items] == [
        (
            "/interface[name=ethernet-1/1]/subinterface[index=0]/ipv4/address[ip-prefix=10.99.0.1/31]",
            None,
            "10.99.0.1/31",
            True,
        )
    ]


def test_an_extra_address_listed_first_does_not_read_as_a_wrong_intended_address(collected: dict) -> None:
    """The device decides the order. The intended address is still there, so
    only the extra one is reported."""
    normalized = normalize_srlinux_state(_with_extra_address(collected, "ethernet-1/1", "10.1.0.1/31", first=True))

    items = diff_desired_vs_actual(_desired_matching_fixture(), normalized)

    assert [(item.path, item.undesired) for item in items] == [
        ("/interface[name=ethernet-1/1]/subinterface[index=0]/ipv4/address[ip-prefix=10.1.0.1/31]", True)
    ]


# --- #315: subinterfaces in the default network instance ---------------------

# Measured on SR Linux v26.3.1 (2026-11-19): a GET of
# /network-instance[name=<ni>]/interface comes back keyed by the instance entry,
# with state leaves beside the name. An instance with no binding comes back empty.
_BOUND = {
    "/network-instance[name=default]": {
        "interface": [
            {"name": "ethernet-1/1.0", "oper-state": "up", "index": "1"},
            {"name": "lo0.0", "oper-state": "up", "index": "2"},
        ]
    }
}


def test_drift_paths_collect_the_default_instances_interfaces() -> None:
    assert "/network-instance[name=default]/interface" in DRIFT_PATHS


def test_each_bound_subinterface_normalizes_to_its_own_entry() -> None:
    out = normalize_srlinux_state(_BOUND)

    assert out["/network-instance[name=default]/interface[name=ethernet-1/1.0]"] == {"name": "ethernet-1/1.0"}
    assert out["/network-instance[name=default]/interface[name=lo0.0]"] == {"name": "lo0.0"}


def test_bindings_keyed_by_the_requested_path_are_read_too() -> None:
    data = {"/network-instance[name=default]/interface": _BOUND["/network-instance[name=default]"]}

    assert "/network-instance[name=default]/interface[name=lo0.0]" in normalize_srlinux_state(data)


def test_an_instance_with_no_binding_normalizes_to_nothing() -> None:
    out = normalize_srlinux_state({})

    assert not [key for key in out if key.startswith("/network-instance[name=default]/interface")]


def _addressed(name: str, ip: str, length: int) -> Interface:
    return Interface(id=uuid4(), device_id=uuid4(), name=name, ip_address=ip, prefix_length=length, enabled=True)


def _desired_with(interfaces: list[Interface]) -> DesiredState:
    device = Device(id=uuid4(), name="spine-01", management_address="10.0.0.1", role="spine", use_case="dcfabric")
    return DesiredState(device=device, interfaces=interfaces)


def test_a_missing_binding_is_drift() -> None:
    desired = _desired_with([_addressed("ethernet-1/1", "10.10.1.0", 31)])
    actual = normalize_srlinux_state({"/interface": {"interface": []}})

    items = [i for i in diff_desired_vs_actual(desired, actual) if i.entity_kind == "routed_interface"]

    assert [(i.path, i.desired, i.actual, i.undesired) for i in items] == [
        ("/network-instance[name=default]/interface[name=ethernet-1/1.0]/name", "ethernet-1/1.0", None, False)
    ]


def test_a_binding_intent_never_asked_for_is_undesired() -> None:
    desired = _desired_with([_addressed("ethernet-1/1", "10.10.1.0", 31)])
    actual = normalize_srlinux_state(
        {
            "/network-instance[name=default]": {
                "interface": [{"name": "ethernet-1/1.0"}, {"name": "ethernet-1/9.0"}],
            }
        }
    )

    items = [i for i in diff_desired_vs_actual(desired, actual) if i.entity_kind == "routed_interface"]

    assert [(i.path, i.actual, i.undesired) for i in items] == [
        ("/network-instance[name=default]/interface[name=ethernet-1/9.0]/name", "ethernet-1/9.0", True)
    ]


# --- #317: routing policies, and the policies each neighbour names ------------

_POLICY = {
    "/routing-policy": {
        "srl_nokia-routing-policy:routing-policy": {
            "prefix-set": [
                {"name": "underlay-loopbacks", "prefix": [{"ip-prefix": "10.1.0.0/24", "mask-length-range": "32..32"}]}
            ],
            "policy": [
                {
                    "name": "underlay-loopbacks",
                    "default-action": {"policy-result": "reject"},
                    "statement": [
                        {
                            "name": "accept",
                            "match": {"prefix": {"prefix-set": "underlay-loopbacks"}},
                            "action": {"policy-result": "accept"},
                        }
                    ],
                }
            ],
        }
    }
}
_POLICY_PATH = "/routing-policy/policy[name=underlay-loopbacks]"


def _policy_container() -> dict:
    return json.loads(json.dumps(_POLICY["/routing-policy"]["srl_nokia-routing-policy:routing-policy"]))


def test_drift_paths_collect_the_routing_policies() -> None:
    assert "/routing-policy" in DRIFT_PATHS


def test_a_policy_normalizes_to_what_it_accepts_and_its_default() -> None:
    out = normalize_srlinux_state(_POLICY)

    assert out[_POLICY_PATH] == {
        "name": "underlay-loopbacks",
        "accept_prefixes": ["10.1.0.0/24 32..32"],
        "default_action": "reject",
    }


def test_a_policy_answered_without_its_container_is_read_too() -> None:
    assert _POLICY_PATH in normalize_srlinux_state({"/routing-policy": _policy_container()})


def test_a_prefix_with_no_mask_length_range_matches_exactly() -> None:
    container = _policy_container()
    del container["prefix-set"][0]["prefix"][0]["mask-length-range"]

    out = normalize_srlinux_state({"/routing-policy": container})

    assert out[_POLICY_PATH]["accept_prefixes"] == ["10.1.0.0/24 exact"]


def test_a_statement_intent_cannot_write_shows_as_itself() -> None:
    """Intent writes one shape of statement: accept a prefix-set. Anything else
    on the device changes what the policy does, so it must not vanish from the
    view, or the policy would look in sync while it accepts more."""
    container = _policy_container()
    container["policy"][0]["statement"].append(
        {"name": "everything-bgp", "match": {"protocol": "bgp"}, "action": {"policy-result": "accept"}}
    )

    out = normalize_srlinux_state({"/routing-policy": container})

    assert out[_POLICY_PATH]["accept_prefixes"] == ["10.1.0.0/24 32..32", "statement everything-bgp"]


def _neighbor(**extra) -> dict:
    return {
        "/network-instance[name=default]/protocols/bgp": {
            "neighbor": [{"peer-address": "10.10.1.0", "peer-as": 65000, "admin-state": "enable", **extra}]
        }
    }


def test_a_neighbours_policies_normalize_to_their_names() -> None:
    out = normalize_srlinux_state(
        _neighbor(**{"export-policy": ["underlay-loopbacks"], "import-policy": ["underlay-loopbacks"]})
    )

    entry = out["/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.0]"]
    assert (entry["export_policy"], entry["import_policy"]) == ("underlay-loopbacks", "underlay-loopbacks")


def test_a_neighbour_with_no_policy_normalizes_to_none() -> None:
    out = normalize_srlinux_state(_neighbor())
    entry = out["/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.0]"]

    assert (entry["export_policy"], entry["import_policy"]) == (None, None)


def test_a_neighbour_with_two_policies_shows_both() -> None:
    entry = normalize_srlinux_state(_neighbor(**{"export-policy": ["a", "b"]}))[
        "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.0]"
    ]

    assert entry["export_policy"] == "a, b"


def _desired_with_policy() -> DesiredState:
    from snapl_intent.models import RoutingPolicy

    device = Device(id=uuid4(), name="leaf-01", management_address="10.0.0.11", role="leaf", use_case="dcfabric")
    session = BGPSession(
        id=uuid4(),
        device_id=device.id,
        local_asn=65011,
        peer_address="10.10.1.0",
        peer_asn=65000,
        export_policy="underlay-loopbacks",
        import_policy="underlay-loopbacks",
    )
    policy = RoutingPolicy(name="underlay-loopbacks", accept_prefixes=["10.1.0.0/24 32..32"])
    return DesiredState(device=device, bgp_sessions=[session], routing_policies=[policy])


def test_a_device_without_the_policy_drifts_on_the_policy_and_each_neighbour() -> None:
    """The lab before #317's deploy: sessions up, no policy anywhere."""
    items = diff_desired_vs_actual(_desired_with_policy(), normalize_srlinux_state(_neighbor()))

    assert sorted((i.entity_kind, i.path, i.desired, i.actual) for i in items) == [
        (
            "bgp_session",
            "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.0]/export_policy",
            "underlay-loopbacks",
            None,
        ),
        (
            "bgp_session",
            "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=10.10.1.0]/import_policy",
            "underlay-loopbacks",
            None,
        ),
        ("routing_policy", f"{_POLICY_PATH}/accept_prefixes", ["10.1.0.0/24 32..32"], None),
        ("routing_policy", f"{_POLICY_PATH}/default_action", "reject", None),
    ]


def test_a_device_with_the_policy_is_in_sync() -> None:
    actual = normalize_srlinux_state(
        {
            **_POLICY,
            **_neighbor(**{"export-policy": ["underlay-loopbacks"], "import-policy": ["underlay-loopbacks"]}),
        }
    )

    assert diff_desired_vs_actual(_desired_with_policy(), actual) == []


def test_a_policy_intent_never_asked_for_is_undesired() -> None:
    container = _policy_container()
    container["policy"].append({"name": "hand-made", "default-action": {"policy-result": "accept"}})
    actual = normalize_srlinux_state(
        {
            "/routing-policy": container,
            **_neighbor(**{"export-policy": ["underlay-loopbacks"], "import-policy": ["underlay-loopbacks"]}),
        }
    )

    items = diff_desired_vs_actual(_desired_with_policy(), actual)

    assert [(i.path, i.undesired) for i in items] == [("/routing-policy/policy[name=hand-made]/default_action", True)]


# Measured on leaf-01, SR Linux v26.3.1 (2026-11-20), after #317's deploy: a GET
# of /routing-policy with datatype all answers with the container's children,
# and fills every match container with its defaults (match-set-options any).
_MEASURED_POLICY = Path(__file__).resolve().parent.parent / "fixtures" / "srlinux_leaf01_routing_policy.json"


def test_the_measured_policy_normalizes_to_what_intent_wrote() -> None:
    out = normalize_srlinux_state({"/routing-policy": json.loads(_MEASURED_POLICY.read_text())})

    assert out[_POLICY_PATH] == {
        "name": "underlay-loopbacks",
        "accept_prefixes": ["10.1.0.0/24 32..32"],
        "default_action": "reject",
    }


def test_a_default_filled_statement_with_a_real_second_condition_shows_as_itself() -> None:
    container = json.loads(_MEASURED_POLICY.read_text())
    container["policy"][0]["statement"][0]["match"]["protocol"] = "bgp"

    out = normalize_srlinux_state({"/routing-policy": container})

    assert out[_POLICY_PATH]["accept_prefixes"] == ["statement accept"]


# ---------------------------------------------------------------------------
# ACL entries and bindings (spec 008, data-model §4), against the PR D captures
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
_OT = "/acl/acl-filter[name=ot-ingress][type=ipv4]"


def _acl_capture(case: str) -> dict:
    """One /acl capture from site-edge-01 (or a dcfabric leaf), as the collector returned it."""
    return json.loads((_FIXTURES / f"srlinux_v26_3_1_acl_{case}.json").read_text())


def _acl_keys(normalized: dict) -> dict:
    return {path: fields for path, fields in normalized.items() if path.startswith("/acl")}


def test_drift_paths_collect_the_acls() -> None:
    assert "/acl" in DRIFT_PATHS


@pytest.mark.parametrize("case", ["baseline", "dcfabric_leaf_baseline"])
def test_a_factory_acl_normalizes_to_protected_entries_only(case: str) -> None:
    """C1: the factory ``cpm`` filter shares the list, so it is emitted and protected by name."""
    protected = ENTITY_FIELD_MAP["acl_entry"]["protected"]
    acl = _acl_keys(normalize_srlinux_state(_acl_capture(case)))

    assert acl, "the factory cpm filter is expected in the capture"
    assert all(fields["acl_name"] in protected for fields in acl.values())
    assert not any(path.startswith("/acl/interface[") for path in acl)


def test_only_ipv4_filters_are_normalized() -> None:
    """cpm comes as type ipv4 and type ipv6 (C1); the first cut reads IPv4 only."""
    acl = _acl_keys(normalize_srlinux_state(_acl_capture("baseline")))
    assert acl
    assert all("[type=ipv4]" in path for path in acl)


def test_the_applied_rule_normalizes_to_its_entries_and_binding() -> None:
    acl = _acl_keys(normalize_srlinux_state(_acl_capture("applied")))
    ours = {path: fields for path, fields in acl.items() if "cpm" not in path}

    assert ours == {
        f"{_OT}/entry[sequence-id=10]": {
            "acl_name": "ot-ingress",
            "sequence": 10,
            "action": "accept",
            "source_prefix": "10.40.20.0/24",
            "destination_prefix": "10.50.10.0/24",
            "description": "OT to historian",
        },
        f"{_OT}/entry[sequence-id=20]": {
            "acl_name": "ot-ingress",
            "sequence": 20,
            "action": "drop",
            "source_prefix": "0.0.0.0/0",
            "destination_prefix": "0.0.0.0/0",
            "description": "deny OT to anything else",
        },
        "/acl/interface[interface-id=ethernet-1/3.0]": {"interface": "ethernet-1/3", "acl_name": "ot-ingress"},
    }


def _acl_container(*, filters: list | None = None, interfaces: list | None = None) -> dict:
    container: dict = {"acl-filter": filters or []}
    if interfaces is not None:
        container["interface"] = interfaces
    return {"/acl": container}


def _ot_entry(sequence: int, action: dict, **match: str) -> dict:
    ipv4 = {f"{side}-ip": {"prefix": prefix} for side, prefix in match.items()}
    return {"sequence-id": sequence, "match": {"ipv4": ipv4}, "action": action}


def test_an_entry_with_no_prefix_normalizes_to_none() -> None:
    data = _acl_container(filters=[{"name": "a", "type": "ipv4", "entry": [_ot_entry(5, {"accept": {}})]}])
    fields = normalize_srlinux_state(data)["/acl/acl-filter[name=a][type=ipv4]/entry[sequence-id=5]"]
    assert fields["source_prefix"] is None
    assert fields["destination_prefix"] is None
    assert fields["description"] is None


def test_a_binding_with_only_an_egress_filter_is_not_emitted() -> None:
    """The first cut reads ingress bindings only (spec Edge Cases)."""
    egress = {
        "interface-id": "ethernet-1/2.0",
        "interface-ref": {"interface": "ethernet-1/2", "subinterface": 0},
        "output": {"acl-filter": [{"name": "ot-ingress", "type": "ipv4"}]},
    }
    assert _acl_keys(normalize_srlinux_state(_acl_container(interfaces=[egress]))) == {}


def test_a_binding_reads_its_ipv4_input_filter() -> None:
    both = {
        "interface-id": "ethernet-1/2.0",
        "interface-ref": {"interface": "ethernet-1/2", "subinterface": 0},
        "input": {"acl-filter": [{"name": "v6-in", "type": "ipv6"}, {"name": "v4-in", "type": "ipv4"}]},
        "output": {"acl-filter": [{"name": "v4-out", "type": "ipv4"}]},
    }
    acl = _acl_keys(normalize_srlinux_state(_acl_container(interfaces=[both])))
    assert acl == {"/acl/interface[interface-id=ethernet-1/2.0]": {"interface": "ethernet-1/2", "acl_name": "v4-in"}}


def _site_edge_desired() -> DesiredState:
    """The rule as dev/scripts/site_edge_capture.cli writes it, as intent."""
    dev_id = uuid4()
    device = Device(id=dev_id, name="site-edge-01", management_address="10.0.0.1", role="edge", use_case="site_edge")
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


def test_an_entry_with_both_action_cases_normalizes_to_both_and_is_drift() -> None:
    """C5 never produced it, but if a device ever holds both cases it must not hide (data-model §4)."""
    data = _acl_capture("applied")
    for acl in data["/acl"]["acl-filter"]:
        if acl["name"] == "ot-ingress":
            for entry in acl["entry"]:
                if entry["sequence-id"] == 20:
                    entry["action"] = {"log": False, "accept": {}, "drop": {}}  # derived from C2, not captured
    actual = normalize_srlinux_state(data)
    assert actual[f"{_OT}/entry[sequence-id=20]"]["action"] == "accept+drop"

    items = diff_desired_vs_actual(_site_edge_desired(), actual)
    acl_items = [i for i in items if i.path.startswith("/acl") and "cpm" not in i.path]
    assert [(i.path, i.desired, i.actual) for i in acl_items] == [
        (f"{_OT}/entry[sequence-id=20]/action", "drop", "accept+drop")
    ]


# The user-story arcs against the captures: each case normalized and diffed
# against the rule as intent (spec 008 T041, T044, T046; C4 for PR G).


def _acl_diff(case: str) -> list:
    items = diff_desired_vs_actual(_site_edge_desired(), normalize_srlinux_state(_acl_capture(case)))
    return [(i.path, i.desired, i.actual, i.undesired) for i in items]


@pytest.mark.parametrize("case", ["applied", "action-flipped-applied"])
def test_the_rule_as_written_and_the_rule_merged_back_are_clean(case: str) -> None:
    """C2, and C5 after a merge at / restored drop: the factory cpm filter never shows."""
    assert _acl_diff(case) == []


@pytest.mark.parametrize("case", ["baseline", "dcfabric_leaf_baseline"])
def test_a_factory_acl_gives_no_drift_on_a_device_without_acl_intent(case: str) -> None:
    bare = DesiredState(device=_site_edge_desired().device)
    assert diff_desired_vs_actual(bare, normalize_srlinux_state(_acl_capture(case))) == []


def test_a_deny_deleted_by_hand_is_drift_on_each_of_its_fields() -> None:
    """US2 against C3: the entry is absent, so every field reads None. Nothing is undesired."""
    entry = f"{_OT}/entry[sequence-id=20]"
    assert _acl_diff("deny-deleted") == [
        (f"{entry}/action", "drop", None, False),
        (f"{entry}/source_prefix", "0.0.0.0/0", None, False),
        (f"{entry}/destination_prefix", "0.0.0.0/0", None, False),
        (f"{entry}/description", "deny OT to anything else", None, False),
    ]

    desired = _site_edge_desired()
    collected = CollectResult(
        device_id=desired.device.id,
        device_name=desired.device.name,
        success=True,
        data=normalize_srlinux_state(_acl_capture("deny-deleted")),
    )
    report = asyncio.run(StructuralObserver().detect_drift(desired, collected))
    assert report.status == DriftStatus.DRIFTED


def test_an_action_flipped_by_hand_is_one_item() -> None:
    """US3 against C5."""
    assert _acl_diff("action-flipped") == [(f"{_OT}/entry[sequence-id=20]/action", "drop", "accept", False)]


def test_a_removed_binding_is_drift() -> None:
    """US3 against C6 binding-removed."""
    assert _acl_diff("binding-removed") == [
        ("/acl/interface[interface-id=ethernet-1/3.0]/acl_name", "ot-ingress", None, False)
    ]


def test_an_extra_binding_is_undesired_and_the_ot_binding_stays_clean() -> None:
    """US3 against C6 binding-moved: the OT binding is still there."""
    assert _acl_diff("binding-moved") == [
        ("/acl/interface[interface-id=ethernet-1/2.0]/acl_name", None, "ot-ingress", True)
    ]


def test_an_inserted_permit_is_undesired_on_its_values() -> None:
    """US4 against C4: what snapl remove will plan (PR G)."""
    entry = f"{_OT}/entry[sequence-id=5]"
    assert _acl_diff("permit-inserted") == [
        (f"{entry}/action", None, "accept", True),
        (f"{entry}/source_prefix", None, "0.0.0.0/0", True),
        (f"{entry}/destination_prefix", None, "0.0.0.0/0", True),
    ]


# snapl remove against the captures (spec 008 T061, contracts C-8): what the
# planner makes of each normalized state, and what the worker's guard admits.

_ACL_CASES = [
    "applied",
    "baseline",
    "deny-deleted",
    "permit-inserted",
    "action-flipped",
    "action-flipped-applied",
    "binding-removed",
    "binding-moved",
]


def _acl_plan(case: str):
    from snapl_observability.structural.removal import plan_removal

    desired = _site_edge_desired()
    collected = CollectResult(
        device_id=desired.device.id,
        device_name=desired.device.name,
        success=True,
        data=normalize_srlinux_state(_acl_capture(case)),
    )
    return plan_removal(asyncio.run(StructuralObserver().detect_drift(desired, collected)))


def test_an_inserted_permit_plans_one_delete_of_its_entry() -> None:
    """C4: the entry-5 path, answering its three compared fields."""
    entry = f"{_OT}/entry[sequence-id=5]"
    plan = _acl_plan("permit-inserted")
    assert [(d.path, d.entity_kind, d.answers) for d in plan.deletes] == [
        (
            entry,
            "acl_entry",
            [f"{entry}/action", f"{entry}/source_prefix", f"{entry}/destination_prefix"],
        )
    ]
    assert plan.refused == []


def test_an_extra_binding_plans_one_delete_of_the_whole_binding() -> None:
    """C6 binding-moved: the ethernet-1/2.0 entry goes; the OT binding stays."""
    plan = _acl_plan("binding-moved")
    assert plan.delete_paths == ["/acl/interface[interface-id=ethernet-1/2.0]"]
    assert plan.refused == []


@pytest.mark.parametrize("case", _ACL_CASES)
def test_the_rule_itself_is_never_planned(case: str) -> None:
    """Entries 10 and 20 and the OT binding are intent: whatever the device holds, no delete names them."""
    rule = {
        f"{_OT}/entry[sequence-id=10]",
        f"{_OT}/entry[sequence-id=20]",
        "/acl/interface[interface-id=ethernet-1/3.0]",
    }
    plan = _acl_plan(case)
    assert not rule & set(plan.delete_paths)
    assert not any("name=cpm" in r.entity_path for r in plan.refused), "the factory filter never reaches the plan"


@pytest.mark.parametrize("case", _ACL_CASES)
def test_every_planned_acl_delete_passes_the_workers_guard(case: str) -> None:
    from snapl_executor.gnmi.executor import check_delete_paths
    from snapl_observability.structural.diff import removal_protected_names

    assert check_delete_paths(_acl_plan(case).delete_paths, removal_protected_names()) == {}
