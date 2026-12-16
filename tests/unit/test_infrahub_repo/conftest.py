"""The seed snapshot of spec 019 data-model §6, as plain data.

Both the compile tests and the guard tests start from it and change one thing.
"""

from __future__ import annotations

import pytest

from app_policy.compile import (
    Application,
    Component,
    Consumption,
    FirewallSide,
    Host,
    PolicySnapshot,
    Service,
    StandardRow,
    Zone,
)


def seed_snapshot() -> PolicySnapshot:
    return PolicySnapshot(
        applications=(Application("APP0001", "Orders"), Application("APP0002", "Backoffice")),
        components=(
            Component("APP0001", "orders-web", (Host("web-01", "10.60.21.10"),)),
            Component("APP0001", "orders-api", (Host("api-01", "10.60.22.10"),)),
            Component("APP0001", "orders-db", (Host("db-01", "10.60.23.10"),)),
            Component("APP0002", "backoffice-client", (Host("corp-host", "10.60.10.10"),)),
        ),
        services=(
            Service("APP0001", "orders-web", "orders-web", "tcp", 443, 443, "public"),
            Service("APP0001", "orders-api", "orders-api", "tcp", 8080, 8080),
            Service("APP0001", "orders-db", "orders-db", "tcp", 5432, 5432),
        ),
        consumptions=(
            Consumption("APP0001", "orders-web", "APP0001", "orders-api"),
            Consumption("APP0001", "orders-api", "APP0001", "orders-db"),
            Consumption("APP0002", "backoffice-client", "APP0001", "orders-web"),
        ),
        zones=(Zone("corp", ("10.60.10.0/24",)), Zone("dc", ("10.60.16.0/20",))),
        firewall_sides=(FirewallSide("fw-01", "corp", "eth1"), FirewallSide("fw-01", "dc", "eth2")),
        standard=(StandardRow("dc", "dc", ("host",)), StandardRow("corp", "dc", ("firewall", "host"))),
    )


@pytest.fixture
def seed() -> PolicySnapshot:
    return seed_snapshot()
