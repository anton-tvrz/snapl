"""The check on a proposed change: what the policy area must not hold (spec 019 FR-005, FR-014).

`violations` is pure, like `compile_rules`: one message per problem, each
naming the object at fault. An empty list means the change may be compiled.
The check class that runs it in Infrahub comes in PR F.
"""

from __future__ import annotations

from app_policy.compile import PolicySnapshot, host_zones


def violations(snapshot: PolicySnapshot) -> list[str]:
    """Every problem in the snapshot, not just the first."""
    return [
        *_overlapping_zones(snapshot),
        *_unplaceable_components(snapshot),
        *_backwards_port_ranges(snapshot),
        *_refused_consumptions(snapshot),
    ]


def _overlapping_zones(snapshot: PolicySnapshot) -> list[str]:
    problems = []
    zones = snapshot.zones
    for i, first in enumerate(zones):
        for second in zones[i + 1 :]:
            if any(a.overlaps(b) for a in first.networks for b in second.networks):
                problems.append(f"zones {first.name} and {second.name} overlap")
    return problems


def _unplaceable_components(snapshot: PolicySnapshot) -> list[str]:
    # A host in two zones is the overlap's problem, already reported above.
    problems = []
    for component in snapshot.components:
        zones: set[str] = set()
        for host in component.hosts:
            found = host_zones(snapshot, host)
            if not found:
                problems.append(f"host {host.name} ({host.address}) of {component.group} is in no zone")
            elif len(found) == 1:
                zones.update(found)
        if len(zones) > 1:
            problems.append(f"{component.group} has hosts in more than one zone: {', '.join(sorted(zones))}")
    return problems


def _backwards_port_ranges(snapshot: PolicySnapshot) -> list[str]:
    return [
        f"service {s.key} has port_min {s.port_min} above port_max {s.port_max}"
        for s in snapshot.services
        if s.port_min > s.port_max
    ]


def _refused_consumptions(snapshot: PolicySnapshot) -> list[str]:
    applications = {a.app_id: a.name for a in snapshot.applications}
    services = {(s.app_id, s.name): s for s in snapshot.services}
    problems = []
    for consumption in snapshot.consumptions:
        service = services.get((consumption.service_app, consumption.service))
        if service is None:
            problems.append(f"{consumption.consumer_group} consumes {consumption.service_key}, which does not exist")
        elif service.visibility == "private" and consumption.consumer_app != service.app_id:
            owner = f"{service.app_id} ({applications.get(service.app_id, 'unknown application')})"
            problems.append(
                f"{consumption.consumer_group} may not consume {service.key}: the service is private to {owner}"
            )
    return problems
