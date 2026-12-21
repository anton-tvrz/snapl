# Data Model: App Policy

**Feature**: 019-app-policy | **Date**: 2026-12-16 | **Research**: [research.md](research.md)

Five layers, each with the tests that pin it. Field names are snake_case on the Python side, as in every existing model.

## 1. Source of Truth kinds (Infrahub)

`schemas/business_intent.yml` is deleted (FR-009). Two project-owned files replace it, loaded in Batch 3 with the rest of the project schemas.

### `schemas/cmdb.yml`: the inventory area (FR-001)

| Kind | Attribute / relationship | Type | Rules |
| --- | --- | --- | --- |
| `CmdbApplication` | `app_id` | Text | unique; pattern `^APP\d{4}$`; human-friendly id |
| | `name` | Text | human-friendly; not unique; never rendered (FR-010) |
| | `components` | Component, many | `CmdbComponent` |
| `CmdbComponent` | `name` | Text | unique per application: `uniqueness_constraints: [[application, name__value]]` |
| | `application` | Parent, one | `CmdbApplication` |
| | `hosts` | Generic, many | `DcimDevice` (role `server`) |
| | display label | | `<app_id>-<name>`, e.g. `APP0001-orders-api` |

Hosts are `DcimDevice` with `use_case: app_policy`, role `server`, platform `Linux nftables`, and one `InterfacePhysical` (`eth1`) whose IP is the host's address (research R3).

### `schemas/app_policy.yml`: the policy area (FR-002)

| Kind | Attribute / relationship | Type | Rules |
| --- | --- | --- | --- |
| `PolicyService` | `name` | Text | unique per application (via `component.application`) |
| | `component` | Parent, one | `CmdbComponent`, the provider |
| | `protocol` | Dropdown | `tcp`, `udp` |
| | `port_min`, `port_max` | Number | 1 to 65535; `port_min <= port_max` (check) |
| | `visibility` | Dropdown | `private` (default), `public` |
| `PolicyConsumption` | `consumer` | one | `CmdbComponent` |
| | `service` | one | `PolicyService` |
| | | | unique `[consumer, service]`. Room for `status` later (FR-006), not added now |
| `PolicyZone` | `name` | Text | unique |
| | `prefixes` | List | IPv4 networks; zones must not overlap (check) |
| `PolicyFirewallSide` | `firewall` | one | `DcimDevice` (role `firewall`) |
| | `zone` | one | `PolicyZone` |
| | `interface` | Text | the firewall's interface facing that zone |
| | `routing_peer` | IPv4 address, optional | the BGP neighbour the firewall reaches through this side; renders the routing allowance (FR-018) |
| `PolicyStandardRow` | `consumer_zone`, `provider_zone` | one each | `PolicyZone`; unique pair |
| | `enforce_at` | List | subset of `host`, `firewall` |
| `PolicyRule` | `service` | one | `PolicyService` |
| *(generator-owned)* | `boundary_kind` | Dropdown | `host`, `firewall` |
| | `boundary` | one, optional | `DcimDevice` (the firewall); empty for `host` |
| | `consumers` | many | `CmdbComponent` |
| | `destination_group`, `source_group` | Text | `APP0001-orders-api`, `APP0001-orders-api-consumers` |
| | `protocol`, `port_min`, `port_max` | | copied from the service |

`network_device.yml` gains device roles `server` and `firewall` (base choices stop at `tor`; the spec 008 R20 pattern).

**Tests**: `test_schema.py` (files discovered, `business_intent.yml` gone, readiness polls the new kinds), `test_seed.py` (ordering: applications → components → devices → services → consumptions → zones → firewall sides → standard), `test_app_policy_seed.py` (the seed matches research R12).

## 2. Compile (generator), a pure function

`infrahub/app_policy/compile.py`:

```text
compile_rules(snapshot: PolicySnapshot) -> list[RuleSpec]

PolicySnapshot: services, consumptions, components (app_id, name, host addresses), zones, firewall sides, standard rows
RuleSpec: service_key, boundary_kind, boundary (firewall name | None), consumer_groups (sorted),
          destination_group, source_group, protocol, port_min, port_max
```

Rules, in order:

1. A component's zone is the zone holding its hosts' addresses. Hosts of one component in two zones, or in none, fail the check (FR-014); `compile_rules` never sees them.
2. For each service, for each consumption: look up the standard row `(consumer zone, provider zone)` and collect its `enforce_at` kinds.
3. `host` kind: one `RuleSpec` per service with `boundary_kind=host`, holding every consumer whose row includes `host`.
4. `firewall` kind: for each firewall with sides on both the consumer zone and the provider zone, one `RuleSpec` per (service, firewall) holding only the consumers whose row includes `firewall` and whose traffic crosses that firewall (FR-011).
5. A published service with no consumers still yields its `host` rule with no consumer groups (spec Edge Cases).
6. Names: `destination_group = f"{app_id}-{component}"`, `source_group = f"{app_id}-{service}-consumers"`, `consumer_groups` are `f"{app_id}-{component}"` of each consumer.

**Tests** (`tests/unit/test_infrahub_repo/test_compile.py`): every rule of User Stories 1 and 5; a service consumed from both zones; empty provider; self-consumption; changing one standard row moves exactly the expected rules (US5-AS3).

**Check** (`infrahub/app_policy/guard.py`, pure `violations(snapshot) -> list[str]`): private consumed across applications (US6), host in no zone, component split across zones, consumption of a missing service, overlapping zones, `port_min > port_max`. Tests in `test_guard.py`.

## 3. Intent models (`snapl_intent.models`), additive

```python
class PolicyRuleIntent(BaseModel):
    service: str            # "APP0001-orders-api"
    consumer_group: str     # "APP0001-orders-web"
    destination_group: str  # "APP0001-orders-api"
    protocol: Literal["tcp", "udp"]
    port_min: int = Field(ge=1, le=65535)
    port_max: int = Field(ge=1, le=65535)

class AddressGroup(BaseModel):
    name: str
    members: list[str]      # IPv4 host addresses, sorted, unique

class DesiredState(BaseModel):
    ...                                                  # unchanged fields
    boundary_kind: Literal["host", "firewall"] | None = None
    policy_rules: list[PolicyRuleIntent] = Field(default_factory=list)
    address_groups: list[AddressGroup] = Field(default_factory=list)
    routing_peers: list[str] = Field(default_factory=list)  # firewall only: BGP peers, sorted, unique
```

A `PolicyRule` with n consumer groups becomes n `PolicyRuleIntent`s (the flattening of research R4). `address_groups` holds every group referenced by this device's rules: consumer groups and destination groups. `routing_peers` holds the `routing_peer` of each of a firewall's sides that has one; it is empty for hosts.

**Tests**: `test_models.py` (defaults keep every existing fixture valid; port bounds), `test_store.py` (host-class rule lands on each host of the provider component and nowhere else; firewall rule lands on its boundary; members resolved from host interfaces; dcfabric and site_edge states unchanged).

## 4. Normalized device state and the field map (Observability)

The adapter (`adapters/nftables.py`) turns `nft -j list ruleset` into flat path-keyed dicts (research R5). `ENTITY_FIELD_MAP` additions:

| Kind | `path_template` | `key_fields` | `fields` | Notes |
| --- | --- | --- | --- | --- |
| `policy_rule` | `/policy/rule[service={service}][consumer={consumer_group}]` | `service`, `consumer_group` | `protocol`, `port_min`, `port_max`, `destination_group`, `action` | `action` desired is always `accept` |
| `address_group` | `/policy/group[name={name}]` | `name` | `members` | members compared as a sorted list |
| `posture` | `/policy/posture[chain={chain}]` | `chain` | `policy` | desired `drop` for `input` (host, firewall) and `forward` (firewall) |
| `management` | `/policy/management` | none | `present` | `protected`: never undesired, never removed |
| `base` | `/policy/base[chain={chain}][rule={rule}]` | `chain`, `rule` | `present` | `protected`; `rule` is `established` (each base chain) or `loopback` (`input`) |
| `routing` | `/policy/routing[peer={peer}]` | `peer` | `present` | `protected`; desired from `routing_peers`, firewall only. A peer gone from intent leaves with the next deploy's replace, never by reconcile |
| `foreign_rule` | `/policy/foreign-rule[handle={handle}]` | `handle` | `text` | undesired pass only |
| `foreign_member` | `/policy/group[name={name}]/member[address={address}]` | `name`, `address` | `provenance` | undesired pass only; members without `comment "snapl"` |
| `foreign_table` | `/policy/foreign-table[family={family}][name={name}]` | `family`, `name` | `present` | undesired pass only; never in a reconcile plan |

Drift items on `policy_rule` therefore read `/policy/rule[service=APP0001-orders-db][consumer=APP0001-orders-api] port_max: desired 5432, actual 5440`: service, consumer and (from the report's device) boundary (FR-025).

**Tests**: `test_diff.py` (each kind forward and reverse; protected management, base and routing; a dcfabric and a site_edge report unchanged), `adapters/test_nftables.py` (normalization of captured `nft -j` fixtures: converged, hand-added accept on fw-01, widened port on db-01, posture flipped, hand-added member, foreign table).

## 5. Workflow state

### Reconcile plan (research R10)

```text
ReconcilePlan: device_id, device_name, removes: list[DriftItem], restores: list[DriftItem],
               fingerprint: str, protected_skipped: list[str]
ReconcileBoundaryRequest: device_id, fingerprint
ReconcileBoundaryResult: device_id, reason (ok | plan_changed | write_in_flight | apply_failed | verify_failed),
                         detail, verification: DriftStatus | None
```

```mermaid
stateDiagram-v2
  [*] --> Planned: PlanReconcile (read-only)
  Planned --> Confirmed: operator confirms (--yes or prompt)
  Planned --> [*]: declined / non-interactive without --yes
  Confirmed --> Refused: lock held (write_in_flight)
  Confirmed --> Refused: fresh fingerprint differs (plan_changed)
  Confirmed --> Applied: full replace sent
  Applied --> Verified: scan clean
  Applied --> Failed: scan still drifted (verify_failed)
```

### Inventory sync (research R9)

```text
InventorySyncResult: per device: action (deployed_new | groups_updated | unchanged | skipped_busy | errored), detail
```

Per boundary: no `inet snapl` table → full deploy; groups differ in snapl-provenance members only → `update_groups`; otherwise unchanged. Busy (lock held) → skipped. It never computes or sends a rule change.

### Audit

Deploys and confirmed reconciles record as today, plus a `policy_removed` step payload listing removed `(service, consumer_group)` pairs (FR-020). Inventory sync records nothing in snapl's audit trail (FR-022 as clarified): Infrahub's object history of `CmdbComponent.hosts` is the record.

## 6. Seed (`seed/app_policy/topology.yml`)

| Application | `app_id` | Component | Hosts | Services published |
| --- | --- | --- | --- | --- |
| Orders | APP0001 | `orders-web` | web-01 | `orders-web` tcp/443 **public** |
| | | `orders-api` | api-01 | `orders-api` tcp/8080 private |
| | | `orders-db` | db-01 | `orders-db` tcp/5432 private |
| Backoffice | APP0002 | `backoffice-client` | corp-host | none |

Consumptions: `orders-web → orders-api`, `orders-api → orders-db`, `backoffice-client → orders-web`.

Zones `corp` 10.60.10.0/24, `dc` 10.60.16.0/20; fw-01 sides `corp` (eth1) and `dc` (eth2, `routing_peer` 10.60.1.0, dc-leaf). Standard: `dc→dc: [host]`, `corp→dc: [firewall, host]`.

Compiled (expected, pinned by `test_compile.py`):

| Rule | Boundary | Consumers |
| --- | --- | --- |
| `APP0001-orders-web` tcp/443 | host (web-01) | `APP0002-backoffice-client` |
| `APP0001-orders-web` tcp/443 | firewall fw-01 | `APP0002-backoffice-client` |
| `APP0001-orders-api` tcp/8080 | host (api-01) | `APP0001-orders-web` |
| `APP0001-orders-db` tcp/5432 | host (db-01) | `APP0001-orders-api` |
