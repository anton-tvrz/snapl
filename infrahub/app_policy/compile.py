"""Compile the policy area into rules: a pure function on plain data (spec 019 data-model §2).

The generator (PR F) turns its query result into a `PolicySnapshot`, calls
`compile_rules`, and writes one `PolicyRule` per `RuleSpec`. Nothing here
imports Infrahub, so the policy logic is tested on plain data.

The rules, in order:

1. A component's zone is the zone holding its hosts' addresses. A component
   with no hosts has no zone yet, so the standard cannot place its consumers.
2. For each consumption, the standard row `(consumer zone, provider zone)`
   gives the kinds of boundary that enforce it.
3. Every service has one `host` rule, holding each consumer whose row includes
   `host`.
4. A `firewall` rule goes on each firewall with a side on both zones, for the
   consumers whose row includes `firewall` and whose traffic crosses it (FR-011).
   Traffic within one zone crosses no firewall.
5. A service with no consumers keeps its `host` rule, with an empty source.
6. Names come from the application identifier, never its human-friendly name
   (FR-010): `<app id>-<component>` and `<app id>-<service>-consumers`.

The guard (`guard.violations`) refuses what cannot be placed. `compile_rules`
raises `ValueError` on it rather than guess.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, ip_interface, ip_network
from typing import Literal

Protocol = Literal["tcp", "udp"]
Visibility = Literal["private", "public"]
BoundaryKind = Literal["host", "firewall"]


@dataclass(frozen=True)
class Application:
    app_id: str
    name: str


@dataclass(frozen=True)
class Host:
    name: str
    address: str  # an IPv4 address, with or without a prefix length

    @property
    def ip(self) -> IPv4Address:
        ip = ip_interface(self.address).ip
        if not isinstance(ip, IPv4Address):
            raise ValueError(f"host {self.name} has a non-IPv4 address {self.address}")
        return ip


@dataclass(frozen=True)
class Component:
    app_id: str
    name: str
    hosts: tuple[Host, ...] = ()

    @property
    def group(self) -> str:
        return f"{self.app_id}-{self.name}"


@dataclass(frozen=True)
class Service:
    app_id: str
    component: str  # the providing component, in the same application
    name: str
    protocol: Protocol
    port_min: int
    port_max: int
    visibility: Visibility = "private"

    @property
    def key(self) -> str:
        return f"{self.app_id}-{self.name}"


@dataclass(frozen=True)
class Consumption:
    consumer_app: str
    consumer: str
    service_app: str
    service: str

    @property
    def consumer_group(self) -> str:
        return f"{self.consumer_app}-{self.consumer}"

    @property
    def service_key(self) -> str:
        return f"{self.service_app}-{self.service}"


@dataclass(frozen=True)
class Zone:
    name: str
    prefixes: tuple[str, ...]

    @property
    def networks(self) -> tuple[IPv4Network, ...]:
        networks = tuple(ip_network(prefix) for prefix in self.prefixes)
        if not all(isinstance(n, IPv4Network) for n in networks):
            raise ValueError(f"zone {self.name} has a non-IPv4 prefix in {', '.join(self.prefixes)}")
        return tuple(n for n in networks if isinstance(n, IPv4Network))


@dataclass(frozen=True)
class FirewallSide:
    firewall: str
    zone: str
    interface: str


@dataclass(frozen=True)
class StandardRow:
    consumer_zone: str
    provider_zone: str
    enforce_at: tuple[BoundaryKind, ...]


@dataclass(frozen=True)
class PolicySnapshot:
    applications: tuple[Application, ...] = ()
    components: tuple[Component, ...] = ()
    services: tuple[Service, ...] = ()
    consumptions: tuple[Consumption, ...] = ()
    zones: tuple[Zone, ...] = ()
    firewall_sides: tuple[FirewallSide, ...] = ()
    standard: tuple[StandardRow, ...] = ()


@dataclass(frozen=True)
class RuleSpec:
    service_key: str
    boundary_kind: BoundaryKind
    boundary: str | None  # the firewall's name; None for the host class
    consumer_groups: tuple[str, ...]  # sorted
    destination_group: str
    source_group: str
    protocol: Protocol
    port_min: int
    port_max: int


def host_zones(snapshot: PolicySnapshot, host: Host) -> list[str]:
    """The names of the zones holding the host's address: one, unless the guard would refuse it."""
    return [zone.name for zone in snapshot.zones if any(host.ip in network for network in zone.networks)]


def compile_rules(snapshot: PolicySnapshot) -> list[RuleSpec]:
    """Every rule the snapshot asks for, sorted by service, then host before firewalls."""
    services = {(s.app_id, s.name): s for s in snapshot.services}
    zone_of = {(c.app_id, c.name): _component_zone(snapshot, c) for c in snapshot.components}
    rows = {(r.consumer_zone, r.provider_zone): set(r.enforce_at) for r in snapshot.standard}
    firewall_zones: dict[str, set[str]] = defaultdict(set)
    for side in snapshot.firewall_sides:
        firewall_zones[side.firewall].add(side.zone)

    at_hosts: dict[str, set[str]] = defaultdict(set)
    at_firewalls: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for consumption in snapshot.consumptions:
        service = services.get((consumption.service_app, consumption.service))
        if service is None:
            raise ValueError(f"{consumption.consumer_group} consumes {consumption.service_key}, which does not exist")
        consumer_zone = zone_of.get((consumption.consumer_app, consumption.consumer))
        provider_zone = zone_of.get((service.app_id, service.component))
        if consumer_zone is None or provider_zone is None:
            continue
        enforce_at = rows.get((consumer_zone, provider_zone), set())
        if "host" in enforce_at:
            at_hosts[service.key].add(consumption.consumer_group)
        if "firewall" in enforce_at and consumer_zone != provider_zone:
            for firewall, zones in firewall_zones.items():
                if {consumer_zone, provider_zone} <= zones:
                    at_firewalls[service.key][firewall].add(consumption.consumer_group)

    rules: list[RuleSpec] = []
    for service in sorted(services.values(), key=lambda s: s.key):
        rules.append(_rule(service, "host", None, at_hosts[service.key]))
        for firewall, consumers in sorted(at_firewalls[service.key].items()):
            rules.append(_rule(service, "firewall", firewall, consumers))
    return rules


def _component_zone(snapshot: PolicySnapshot, component: Component) -> str | None:
    zones: set[str] = set()
    for host in component.hosts:
        found = host_zones(snapshot, host)
        if len(found) != 1:
            raise ValueError(f"host {host.name} of {component.group} is in {len(found)} zones, not one")
        zones.update(found)
    if len(zones) > 1:
        raise ValueError(f"{component.group} has hosts in zones {', '.join(sorted(zones))}")
    return zones.pop() if zones else None


def _rule(service: Service, kind: BoundaryKind, boundary: str | None, consumers: set[str]) -> RuleSpec:
    return RuleSpec(
        service_key=service.key,
        boundary_kind=kind,
        boundary=boundary,
        consumer_groups=tuple(sorted(consumers)),
        destination_group=f"{service.app_id}-{service.component}",
        source_group=f"{service.key}-consumers",
        protocol=service.protocol,
        port_min=service.port_min,
        port_max=service.port_max,
    )
