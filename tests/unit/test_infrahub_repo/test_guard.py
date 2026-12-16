"""violations on plain data (spec 019 T033, User Story 6, FR-005, FR-014).

The check of a proposed change fails with one message per problem, each naming
the object at fault, so its author knows what to change.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app_policy.compile import Component, Consumption, Host, PolicySnapshot, Service, Zone
from app_policy.guard import violations

pytestmark = pytest.mark.unit


def _consume(snapshot: PolicySnapshot, consumption: Consumption) -> PolicySnapshot:
    return replace(snapshot, consumptions=(*snapshot.consumptions, consumption))


def test_the_seed_has_no_violations(seed: PolicySnapshot) -> None:
    assert violations(seed) == []


def test_a_private_service_consumed_from_another_application_is_refused(seed: PolicySnapshot) -> None:
    snapshot = _consume(seed, Consumption("APP0002", "backoffice-client", "APP0001", "orders-db"))

    problems = violations(snapshot)

    assert len(problems) == 1
    for word in ("orders-db", "private", "APP0001 (Orders)", "APP0002-backoffice-client"):
        assert word in problems[0]


def test_a_private_service_consumed_within_its_application_is_allowed(seed: PolicySnapshot) -> None:
    # orders-api → orders-db is in the seed already; consume it once more from orders-web.
    snapshot = _consume(seed, Consumption("APP0001", "orders-web", "APP0001", "orders-db"))

    assert violations(snapshot) == []


def test_a_public_service_consumed_from_another_application_is_allowed(seed: PolicySnapshot) -> None:
    # backoffice-client → orders-web, public, is in the seed.
    assert ("APP0002", "backoffice-client", "APP0001", "orders-web") in [
        (c.consumer_app, c.consumer, c.service_app, c.service) for c in seed.consumptions
    ]
    assert violations(seed) == []


def test_a_host_in_no_zone_is_named_with_its_component(seed: PolicySnapshot) -> None:
    snapshot = replace(seed, zones=(Zone("dc", ("10.60.16.0/20",)),))

    problems = violations(snapshot)

    assert len(problems) == 1
    assert "corp-host" in problems[0]
    assert "APP0002-backoffice-client" in problems[0]
    assert "no zone" in problems[0]


def test_a_component_split_across_zones_is_named(seed: PolicySnapshot) -> None:
    split = Component("APP0001", "orders-api", (Host("api-01", "10.60.22.10"), Host("api-03", "10.60.10.30")))
    snapshot = replace(seed, components=(seed.components[0], split, *seed.components[2:]))

    problems = violations(snapshot)

    assert len(problems) == 1
    for word in ("APP0001-orders-api", "corp", "dc"):
        assert word in problems[0]


def test_a_consumption_of_a_missing_service_is_named(seed: PolicySnapshot) -> None:
    snapshot = _consume(seed, Consumption("APP0001", "orders-web", "APP0001", "orders-cache"))

    problems = violations(snapshot)

    assert len(problems) == 1
    assert "APP0001-orders-cache" in problems[0]
    assert "APP0001-orders-web" in problems[0]


def test_overlapping_zones_are_named(seed: PolicySnapshot) -> None:
    # 10.60.16.0/24 is inside dc and holds no host, so only the overlap is wrong.
    snapshot = replace(seed, zones=(*seed.zones, Zone("mgmt", ("10.60.16.0/24",))))

    problems = violations(snapshot)

    assert len(problems) == 1
    for word in ("dc", "mgmt", "overlap"):
        assert word in problems[0]


def test_a_port_range_that_runs_backwards_is_named(seed: PolicySnapshot) -> None:
    backwards = Service("APP0001", "orders-api", "orders-api", "tcp", 9000, 8080)
    snapshot = replace(seed, services=(seed.services[0], backwards, seed.services[2]))

    problems = violations(snapshot)

    assert len(problems) == 1
    for word in ("APP0001-orders-api", "9000", "8080"):
        assert word in problems[0]


def test_a_component_with_no_hosts_is_no_violation(seed: PolicySnapshot) -> None:
    snapshot = replace(seed, components=(*seed.components, Component("APP0001", "orders-cache", ())))

    assert violations(snapshot) == []


def test_every_problem_is_reported_not_just_the_first(seed: PolicySnapshot) -> None:
    snapshot = _consume(seed, Consumption("APP0002", "backoffice-client", "APP0001", "orders-db"))
    snapshot = _consume(snapshot, Consumption("APP0001", "orders-web", "APP0001", "orders-cache"))
    snapshot = replace(snapshot, zones=(*snapshot.zones, Zone("mgmt", ("10.60.16.0/24",))))

    assert len(violations(snapshot)) == 3


def test_the_guard_needs_no_infrahub() -> None:
    import ast
    from pathlib import Path

    import app_policy.compile
    import app_policy.guard

    for module in (app_policy.compile, app_policy.guard):
        tree = ast.parse(Path(str(module.__file__)).read_text())
        imported = {
            name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for name in ([a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""])
        }
        assert not {n for n in imported if n.startswith("infrahub")}, module.__name__
