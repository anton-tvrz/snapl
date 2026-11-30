"""Render → normalize → diff contract tests (#59, #64, #72).

The executor's rendered payload, replayed through the SR Linux adapter, must
diff CLEAN against the intent that produced it — otherwise the closed loop can
never verify green. These tests pin the contract from both ends:

- every field the structural diff compares is rendered by the templates, and
- every desired entity appears in the rendered payload.

If a field is ever added to ``ENTITY_FIELD_MAP`` without a matching renderer
change (or vice versa), these tests fail instead of production deploys
terminating VERIFICATION_FAILED forever.

Each use case has its own full fixture and its own templates, so the round trip
runs per use case, and the field coverage holds over their union (spec 008 R12).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from snapl_executor.gnmi.renderer import ConfigRenderer
from snapl_intent.models import (
    AclBinding,
    AclEntry,
    BGPSession,
    DesiredState,
    Device,
    Interface,
    RoutingPolicy,
)
from snapl_observability.structural.diff import ENTITY_FIELD_MAP, diff_desired_vs_actual
from snapl_orchestrator.adapters.srlinux import normalize_srlinux_state

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

_BGP_PATH = "/network-instance[name=default]/protocols/bgp"


def _full_desired_state() -> DesiredState:
    """A DesiredState that exercises every diff-compared field.

    Includes an IP-less enabled interface and a disabled interface (#64), and
    BGP sessions with and without a peer group, so entity-level coverage is
    enforced alongside field-level coverage.
    """
    dev_id = uuid4()
    device = Device(
        id=dev_id,
        name="spine-01",
        management_address="10.0.0.1",
        role="spine",
        use_case="dcfabric",
        description="Spine 01",
    )
    interfaces = [
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/1",
            description="to leaf-01:ethernet-1/49",
            ip_address="10.10.1.0",
            prefix_length=31,
            enabled=True,
            mtu=9214,
        ),
        # IP-less but enabled — must still be rendered (#64).
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/10",
            description="l2 access",
            enabled=True,
            mtu=9214,
        ),
        # Disabled — the shutdown must be pushed, not skipped (#64).
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/11",
            enabled=False,
        ),
        # Loopback — mtu-less, must render without an mtu key and round-trip
        # clean as mtu None == None (#78).
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="lo0",
            description="Router ID spine-01",
            ip_address="10.1.0.1",
            prefix_length=32,
            enabled=True,
            mtu=None,
        ),
    ]
    sessions = [
        BGPSession(
            id=uuid4(),
            device_id=dev_id,
            local_asn=65000,
            peer_address="10.10.1.1",
            peer_asn=65001,
            peer_group="underlay-ipv4",
            export_policy="underlay-loopbacks",
            import_policy="underlay-loopbacks",
            enabled=True,
        ),
        BGPSession(
            id=uuid4(),
            device_id=dev_id,
            local_asn=65000,
            peer_address="10.10.2.1",
            peer_asn=65002,
            enabled=False,
        ),
    ]
    # One policy that lists prefixes and one that lists none, the shapes the
    # template renders differently (#317).
    policies = [
        RoutingPolicy(name="underlay-loopbacks", accept_prefixes=["10.1.0.0/24 32..32", "10.2.0.0/24"]),
        RoutingPolicy(name="accept-all", default_action="accept"),
    ]
    sessions[1].import_policy = "accept-all"
    return DesiredState(device=device, interfaces=interfaces, bgp_sessions=sessions, routing_policies=policies)


def _site_edge_full_state() -> DesiredState:
    """site-edge-01 with the segmentation rule, the WAN session and its policies (spec 008).

    The ACL entries cover set and unset prefixes and an unset description; the
    binding sits on an interface intent holds.
    """
    dev_id = uuid4()
    device = Device(id=dev_id, name="site-edge-01", management_address="10.0.0.8", role="edge", use_case="site_edge")
    interfaces = [
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/1",
            description="WAN to carrier-a",
            ip_address="10.41.1.0",
            prefix_length=31,
        ),
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/2",
            description="office segment",
            ip_address="10.40.10.1",
            prefix_length=24,
        ),
        Interface(
            id=uuid4(),
            device_id=dev_id,
            name="ethernet-1/3",
            description="OT segment",
            ip_address="10.40.20.1",
            prefix_length=24,
        ),
    ]
    sessions = [
        BGPSession(
            id=uuid4(),
            device_id=dev_id,
            local_asn=65210,
            peer_address="10.41.1.1",
            peer_asn=64610,
            peer_group="carrier",
            export_policy="export-site",
            import_policy="accept-all",
        )
    ]
    policies = [
        RoutingPolicy(name="export-site", accept_prefixes=["10.40.10.0/24", "10.40.20.0/24"]),
        RoutingPolicy(name="accept-all", default_action="accept"),
    ]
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
        # Unset prefixes and description: rendered as absent, read back as None.
        AclEntry(id=uuid4(), device_id=dev_id, acl_name="office-ingress", sequence=10, action="accept"),
    ]
    bindings = [
        AclBinding(device_id=dev_id, interface="ethernet-1/3", acl_name="ot-ingress"),
        AclBinding(device_id=dev_id, interface="ethernet-1/2", acl_name="office-ingress"),
    ]
    return DesiredState(
        device=device,
        interfaces=interfaces,
        bgp_sessions=sessions,
        routing_policies=policies,
        acl_entries=entries,
        acl_bindings=bindings,
    )


_FULL_STATES: dict[str, Callable[[], DesiredState]] = {
    "dcfabric": _full_desired_state,
    "site_edge": _site_edge_full_state,
}
_USE_CASES = sorted(_FULL_STATES)


def _render(use_case: str) -> tuple[DesiredState, dict]:
    desired = _FULL_STATES[use_case]()
    return desired, ConfigRenderer(use_case=use_case).render(desired)


def _replay_through_adapter(payload: dict) -> dict:
    """Wrap a rendered payload in the collector's path-keyed shape and normalize.

    Simulates a device that accepted the SET verbatim and reported the same
    containers back through a gNMI GET on the drift paths.
    """
    data: dict = {"/interface": {"interface": payload["interface"]}}
    if "network-instance" in payload:
        instance = payload["network-instance"][0]
        if "protocols" in instance:
            data[_BGP_PATH] = instance["protocols"]["bgp"]
        if "interface" in instance:
            # Keyed by the instance entry, as SR Linux answers (#315).
            data["/network-instance[name=default]"] = {"interface": instance["interface"]}
    if "routing-policy" in payload:
        data["/routing-policy"] = payload["routing-policy"]
    if "acl" in payload:
        data["/acl"] = payload["acl"]
    return normalize_srlinux_state(data)


def test_fixture_exercises_every_diff_field() -> None:
    """Meta-guard: the contract fixture populates every compared field.

    If ENTITY_FIELD_MAP grows a field (or an entity kind), this fails until the
    fixture exercises it — which then forces the render contract below to hold.
    """
    entities: dict[str, list] = {kind: [] for kind in ENTITY_FIELD_MAP}
    for build in _FULL_STATES.values():
        desired = build()
        entities["interface"] += desired.interfaces
        entities["bgp_session"] += desired.bgp_sessions
        entities["routed_interface"] += [
            SimpleNamespace(name=f"{i.name}.0") for i in desired.interfaces if i.ip_address
        ]
        entities["routing_policy"] += desired.routing_policies
        entities["acl_entry"] += desired.acl_entries
        entities["acl_binding"] += desired.acl_bindings
    for kind, spec in ENTITY_FIELD_MAP.items():
        pool = entities[kind]
        for field in spec["fields"]:
            assert any(getattr(entity, field, None) is not None for entity in pool), (
                f"{kind}.{field} is compared by the diff but never populated in "
                f"any use case's contract fixture — extend one of _FULL_STATES"
            )


@pytest.mark.parametrize("use_case", _USE_CASES)
def test_rendered_payload_diffs_clean_against_its_intent(use_case: str) -> None:
    desired, payload = _render(use_case)

    items = diff_desired_vs_actual(desired, _replay_through_adapter(payload))

    assert items == [], "renderer/diff contract violated: " + ", ".join(
        f"{i.path} desired={i.desired!r} actual={i.actual!r}" for i in items
    )


@pytest.mark.parametrize("use_case", _USE_CASES)
def test_every_desired_entity_is_rendered(use_case: str) -> None:
    desired, payload = _render(use_case)
    normalized = _replay_through_adapter(payload)

    for iface in desired.interfaces:
        assert f"/interface[name={iface.name}]" in normalized, f"{iface.name} missing from rendered payload"
    for session in desired.bgp_sessions:
        key = f"{_BGP_PATH}/neighbor[peer-address={session.peer_address}]"
        assert key in normalized, f"neighbor {session.peer_address} missing from rendered payload"
    for iface in (i for i in desired.interfaces if i.ip_address):
        key = f"/network-instance[name=default]/interface[name={iface.name}.0]"
        assert key in normalized, f"{iface.name}.0 missing from the default instance (#315)"
    for policy in desired.routing_policies:
        assert f"/routing-policy/policy[name={policy.name}]" in normalized, f"policy {policy.name} not rendered (#317)"
    for entry in desired.acl_entries:
        key = f"/acl/acl-filter[name={entry.acl_name}][type=ipv4]/entry[sequence-id={entry.sequence}]"
        assert key in normalized, f"ACL entry {entry.acl_name}/{entry.sequence} not rendered (spec 008)"
    for binding in desired.acl_bindings:
        key = f"/acl/interface[interface-id={binding.interface}.0]"
        assert key in normalized, f"binding of {binding.acl_name} on {binding.interface} not rendered (spec 008)"


def test_both_use_cases_carry_acl_intent_where_expected() -> None:
    """The site_edge fixture is the one that exercises the ACL; dcfabric's renders none."""
    assert "acl" in _render("site_edge")[1]
    assert "acl" not in _render("dcfabric")[1]


_DCFABRIC_RENDER = Path(__file__).resolve().parent / "fixtures" / "dcfabric_full_render.json"


def test_the_dcfabric_payload_is_byte_identical_to_before_spec_008() -> None:
    """The full dcfabric fixture renders exactly what main rendered at 18a6351, before the
    ACL was added (contracts C-2). Regenerate only for a deliberate dcfabric change."""
    _, payload = _render("dcfabric")
    assert json.dumps(payload, indent=2) + "\n" == _DCFABRIC_RENDER.read_text()
