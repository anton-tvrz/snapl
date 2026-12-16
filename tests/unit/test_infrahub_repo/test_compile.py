"""compile_rules on plain data (spec 019 T032, data-model §2 and §6).

The seed snapshot compiles to the four rules of data-model §6. Each other test
changes one thing in the seed and pins which rules move.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app_policy.compile import (
    Application,
    BoundaryKind,
    Component,
    Consumption,
    FirewallSide,
    Host,
    PolicySnapshot,
    RuleSpec,
    Service,
    StandardRow,
    Zone,
    compile_rules,
)

pytestmark = pytest.mark.unit


def _rule(
    service: str, kind: BoundaryKind, boundary: str | None, consumers: tuple[str, ...], component: str, port: int
) -> RuleSpec:
    return RuleSpec(
        service_key=f"APP0001-{service}",
        boundary_kind=kind,
        boundary=boundary,
        consumer_groups=consumers,
        destination_group=f"APP0001-{component}",
        source_group=f"APP0001-{service}-consumers",
        protocol="tcp",
        port_min=port,
        port_max=port,
    )


API_HOST = _rule("orders-api", "host", None, ("APP0001-orders-web",), "orders-api", 8080)
DB_HOST = _rule("orders-db", "host", None, ("APP0001-orders-api",), "orders-db", 5432)
WEB_HOST = _rule("orders-web", "host", None, ("APP0002-backoffice-client",), "orders-web", 443)
WEB_FW = _rule("orders-web", "firewall", "fw-01", ("APP0002-backoffice-client",), "orders-web", 443)


def _of_service(rules: list[RuleSpec], service: str) -> list[RuleSpec]:
    """The rules of one APP0001 service, in compile order."""
    return [r for r in rules if r.service_key.removeprefix("APP0001-") == service]


def _consume(snapshot: PolicySnapshot, *consumptions: Consumption) -> PolicySnapshot:
    return replace(snapshot, consumptions=snapshot.consumptions + consumptions)


def _without(snapshot: PolicySnapshot, consumption: Consumption) -> PolicySnapshot:
    return replace(snapshot, consumptions=tuple(c for c in snapshot.consumptions if c != consumption))


def test_the_seed_compiles_to_the_four_rules_of_the_data_model(seed: PolicySnapshot) -> None:
    assert compile_rules(seed) == [API_HOST, DB_HOST, WEB_HOST, WEB_FW]


def test_a_same_zone_consumption_is_enforced_at_the_provider_hosts_only(seed: PolicySnapshot) -> None:
    rules = compile_rules(seed)

    assert _of_service(rules, "orders-api") == [API_HOST]


def test_a_corp_to_dc_consumption_is_enforced_at_the_hosts_and_on_fw_01(seed: PolicySnapshot) -> None:
    rules = compile_rules(seed)

    assert _of_service(rules, "orders-web") == [WEB_HOST, WEB_FW]


def test_the_firewall_rule_holds_only_the_consumers_whose_traffic_crosses_it(seed: PolicySnapshot) -> None:
    # orders-web is now consumed from dc (orders-api) and from corp (backoffice-client).
    snapshot = _consume(seed, Consumption("APP0001", "orders-api", "APP0001", "orders-web"))

    rules = _of_service(compile_rules(snapshot), "orders-web")

    assert rules == [
        replace(WEB_HOST, consumer_groups=("APP0001-orders-api", "APP0002-backoffice-client")),
        WEB_FW,
    ]


def test_changing_the_corp_to_dc_row_to_host_only_removes_exactly_the_fw_01_rule(seed: PolicySnapshot) -> None:
    snapshot = replace(seed, standard=(StandardRow("dc", "dc", ("host",)), StandardRow("corp", "dc", ("host",))))

    assert compile_rules(snapshot) == [API_HOST, DB_HOST, WEB_HOST]


def test_a_service_with_no_consumers_keeps_its_host_rule_with_an_empty_source(seed: PolicySnapshot) -> None:
    metrics = Service("APP0001", "orders-db", "orders-db-metrics", "tcp", 9187, 9187)
    snapshot = replace(seed, services=(*seed.services, metrics))

    rules = _of_service(compile_rules(snapshot), "orders-db-metrics")

    assert rules == [_rule("orders-db-metrics", "host", None, (), "orders-db", 9187)]
    # The destination is the providing component; the source is named after the service.
    assert rules[0].destination_group == "APP0001-orders-db"
    assert rules[0].source_group == "APP0001-orders-db-metrics-consumers"


def test_self_consumption_is_enforced_at_the_hosts_only(seed: PolicySnapshot) -> None:
    snapshot = _consume(seed, Consumption("APP0001", "orders-db", "APP0001", "orders-db"))

    rules = _of_service(compile_rules(snapshot), "orders-db")

    assert rules == [replace(DB_HOST, consumer_groups=("APP0001-orders-api", "APP0001-orders-db"))]


def test_when_the_consumer_stops_the_host_rule_stays_empty_and_the_fw_01_rule_goes(seed: PolicySnapshot) -> None:
    snapshot = _without(seed, Consumption("APP0002", "backoffice-client", "APP0001", "orders-web"))

    assert compile_rules(snapshot) == [API_HOST, DB_HOST, replace(WEB_HOST, consumer_groups=())]


def test_renaming_an_application_changes_no_output(seed: PolicySnapshot) -> None:
    renamed = replace(seed, applications=(Application("APP0001", "Orders and Billing"), seed.applications[1]))

    assert compile_rules(renamed) == compile_rules(seed)


def test_a_firewall_inside_one_zone_is_not_crossed_by_traffic_within_it(seed: PolicySnapshot) -> None:
    # dc-to-dc traffic is routed by dc-leaf and never reaches fw-01 (research R12),
    # even when the standard asks for a firewall between dc and dc.
    snapshot = replace(seed, standard=(StandardRow("dc", "dc", ("firewall", "host")), seed.standard[1]))

    assert compile_rules(snapshot) == [API_HOST, DB_HOST, WEB_HOST, WEB_FW]


def test_only_a_firewall_with_sides_on_both_zones_gets_the_rule(seed: PolicySnapshot) -> None:
    snapshot = replace(
        seed,
        zones=(*seed.zones, Zone("lab", ("10.70.0.0/16",))),
        firewall_sides=(
            *seed.firewall_sides,
            FirewallSide("fw-02", "corp", "eth1"),
            FirewallSide("fw-02", "lab", "eth2"),
        ),
    )

    assert compile_rules(snapshot) == [API_HOST, DB_HOST, WEB_HOST, WEB_FW]


def test_a_consumption_whose_zone_pair_has_no_standard_row_is_placed_nowhere(seed: PolicySnapshot) -> None:
    snapshot = replace(seed, standard=(StandardRow("dc", "dc", ("host",)),))

    assert compile_rules(snapshot) == [API_HOST, DB_HOST, replace(WEB_HOST, consumer_groups=())]


def test_a_component_with_no_hosts_provides_an_empty_destination_and_is_no_error(seed: PolicySnapshot) -> None:
    cache = Component("APP0001", "orders-cache", ())
    snapshot = replace(
        seed,
        components=(*seed.components, cache),
        services=(*seed.services, Service("APP0001", "orders-cache", "orders-cache", "tcp", 6379, 6379)),
        consumptions=(*seed.consumptions, Consumption("APP0001", "orders-api", "APP0001", "orders-cache")),
    )

    rules = _of_service(compile_rules(snapshot), "orders-cache")

    # No hosts, no zone: the standard cannot place its consumers yet.
    assert [(r.boundary_kind, r.destination_group, r.consumer_groups) for r in rules] == [
        ("host", "APP0001-orders-cache", ())
    ]


def test_host_addresses_may_carry_a_prefix_length(seed: PolicySnapshot) -> None:
    # Infrahub holds interface addresses as 10.60.21.10/24.
    web = Component("APP0001", "orders-web", (Host("web-01", "10.60.21.10/24"),))
    snapshot = replace(seed, components=(web, *seed.components[1:]))

    assert compile_rules(snapshot) == compile_rules(seed)


@pytest.mark.parametrize(
    ("change", "named"),
    [
        (lambda s: replace(s, zones=(Zone("dc", ("10.60.16.0/20",)),)), "corp-host"),
        (
            lambda s: replace(
                s,
                components=(
                    *s.components[:3],
                    Component(
                        "APP0002",
                        "backoffice-client",
                        (Host("corp-host", "10.60.10.10"), Host("corp-dc", "10.60.24.10")),
                    ),
                ),
            ),
            "APP0002-backoffice-client",
        ),
        (
            lambda s: replace(
                s, consumptions=(*s.consumptions, Consumption("APP0001", "orders-web", "APP0001", "orders-cache"))
            ),
            "APP0001-orders-cache",
        ),
    ],
    ids=["host-in-no-zone", "component-split-across-zones", "missing-service"],
)
def test_a_snapshot_the_guard_refuses_is_not_compiled(seed: PolicySnapshot, change, named: str) -> None:
    with pytest.raises(ValueError, match=named):
        compile_rules(change(seed))


def test_the_snapshot_types_are_plain_frozen_data() -> None:
    host = Host("web-01", "10.60.21.10")

    with pytest.raises(AttributeError):
        host.address = "10.0.0.1"  # type: ignore[misc]


def test_an_ipv6_host_address_is_refused_by_name() -> None:
    # The policy area is IPv4 only (data-model §3: address groups hold IPv4 addresses).
    with pytest.raises(ValueError, match="web-01"):
        _ = Host("web-01", "2001:db8::10").ip


def test_an_ipv6_zone_prefix_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match="corp"):
        _ = Zone("corp", ("2001:db8::/64",)).networks
