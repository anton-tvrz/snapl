# Research: App Policy — Application Intent on Policy Boundaries

**Feature**: 019-app-policy | **Date**: 2026-12-16 | **Spec**: [spec.md](spec.md)

Decisions taken while planning, each with its rationale and the alternatives rejected. Read against `main` at `b7518c0` (spec 008 PRs F and G merged). Nothing here was run against a live lab; the spikes (S1 to S4) are the first slice of work and each can change the plan.

---

## R1. Compile step: Infrahub Generators and Checks from a repository in this repo

**Decision**: An `infrahub/` folder at the repository root holds `.infrahub.yml`, one generator definition (`app_policy_rules`) and one check definition (`app_policy_guard`), with their GraphQL queries. Infrahub's task worker (already in `development/docker-compose.yml`, `task-worker`) runs them. The repository is registered with Infrahub as a **local path** under the task worker's `/remote` volume, bind-mounted from the checkout, so nothing depends on GitHub at run time.

- The generator's target group is `app_policy_services` (a standard group of every `PolicyService`). Per target it queries the service, its consumptions, the provider and consumer components with their hosts' addresses, the zones and the standard, and writes `PolicyRule` objects. Objects it no longer produces are deleted by the generator framework's tracking.
- The check runs on every proposed change and fails on: a private service consumed across applications, a host whose address is in no zone, a consumption of a missing service (spec FR-014).
- The compile logic itself is a **pure function** in the generator module (`compile_rules(snapshot) -> list[RuleSpec]`), tested with pytest on plain data. The generator class is a thin adapter: query result in, `compile_rules`, objects out.

**Rationale**: The maintainer wants the compiled rules visible in Infrahub and in proposed-change diffs (spec Clarifications). Generators are Infrahub's mechanism for exactly this, and the compose stack already runs the worker they need. A local path keeps the constitution's "no cloud-only dependencies". A pure compile function keeps TDD cheap.

**Alternatives**: Compiling in snapl at read time (rejected by the maintainer: rules invisible in Infrahub). A Temporal workflow writing derived objects back (two writers to the SoT, and no proposed-change diff). Registering the GitHub URL (network dependency at run time; kept as the fallback if S1 shows local paths cannot track branches).

**Spike S1 (plan-changing)**: On the dev stack, register `infrahub/` as a repository from `/remote/snapl`; create a branch, add a consumption, open a proposed change. Confirm: (a) the generator runs on the branch and its objects appear in the diff; (b) the check runs and can fail the change; (c) removed consumptions delete their generated objects; (d) whether a read-only repository suffices or a read-write one is needed; (e) how long a generator run takes on the seed (it bounds the inventory interval, R9). If (a) fails, escalate: the fallback is the snapl-side compiler with `snapl policy show`, which the maintainer rejected once.

**S1 outcome (2026-12-17, [spikes.md](spikes.md#s1-an-infrahub-generator-and-check-from-this-checkout-t027))**: (a), (b), (d), (e) as planned: a read-only local-path repository is enough, generated objects appear in the proposed-change diff, a check fails the change with its message, and a run takes about 11 s. Four corrections to the decision above, for PR F:

- `.infrahub.yml` sits at the **repository root**, not in the folder: Infrahub reads no other place.
- The folder is renamed from `infrahub/` (suggested `infrahub_repo/`): Infrahub imports `<folder>/app_policy/generator.py` as `<folder>.app_policy.generator`, and `infrahub.…` resolves to Infrahub's own package. Modules inside import each other relatively.
- The generator runs on **one anchor target** with one query for the whole policy area, not one target per service. The SDK deletes what a run stops producing only within that run's target, and only when the run produces something; a deleted or rule-less per-service target leaves its rules behind. A whole-area run always produces every service's host rule, so a removed consumption's firewall rule is deleted (US3, FR-013). PR F picks the anchor object.
- Register the repository on `main`: a read-only repository imports its definitions into the branch it is created on. The proposed-change pipeline does not re-run when the branch changes; the operator re-runs it (UI or `CoreProposedChangeRunCheck`).

---

## R2. Generated rule shape: one `PolicyRule` per service per boundary

**Decision**: `PolicyRule` (namespace `Policy`) has: `service` (→ `PolicyService`), `boundary_kind` (`host` | `firewall`), `boundary` (→ `DcimDevice`, the firewall; null for the host class, where placement is "every host of the provider component"), `consumers` (→ many `CmdbComponent`), and read-only display attributes the generator fills: `destination_group` (`APP0001-orders-api`), `source_group` (`APP0001-orders-api-consumers`), `protocol`, `port_min`, `port_max`. Its human-friendly id is `boundary__name/service`.

**Rationale**: It is the shape the maintainer described: one rule per service, consumers pile up in the source. Storing the display names makes the Infrahub UI and the proposed-change diff readable without joins. The host class is one rule per service, not one per host, because every host of the provider component carries the same rule; the store expands it per host (R7).

**Alternatives**: One rule per consumption (diff shows rule churn on every consumer change, and contradicts the maintainer's model). One rule per host (n× noise in the UI).

---

## R3. Inventory and policy schema: `Cmdb` and `Policy` namespaces, hosts are devices

**Decision**:

- `CmdbApplication` (`app_id` unique, e.g. `APP0001`; `name` human-friendly), `CmdbComponent` (`name` unique per application; `hosts` → many `DcimDevice`).
- `PolicyService` (`name` unique per application, `component`, `protocol` tcp|udp, `port_min`, `port_max`, `visibility` private|public default private), `PolicyConsumption` (`consumer` → `CmdbComponent`, `service` → `PolicyService`; a `status` attribute is **not** added yet, FR-006 only requires the room, which a later additive attribute gives), `PolicyZone` (`name`, `prefixes` as a list of IPv4 networks), `PolicyFirewallSide` (firewall device, zone, interface), `PolicyStandardRow` (`consumer_zone`, `provider_zone`, `enforce_at`: list of `host`/`firewall`), `PolicyRule` (R2, generator-owned).
- **Hosts are `DcimDevice`s** in use case `app_policy`, role `server`, with one data interface whose IP is their address. `CmdbComponent.hosts` points at them. The firewall is a `DcimDevice` with role `firewall`. Both roles are added to the project-owned `network_device.yml` (the 008 R20 pattern: base choices end at `tor`).
- `schemas/business_intent.yml` is deleted (FR-009) and replaced by `schemas/cmdb.yml` and `schemas/app_policy.yml`; `test_schema.py:58` changes with it.

**Rationale**: A host must be a device anyway: snapl dials it, deploys to it, scans it. A separate `CmdbHost` would duplicate name and address and need a sync between the two. "Inventory area" (FR-001) is then the `Cmdb` kinds plus the `server` devices; only inventory changes write them.

**Alternatives**: `CmdbHost` mirroring `DcimDevice` (two records per host). Zones as `IpamPrefix` relationships (heavier; a zone is a short list of prefixes in this feature).

---

## R4. Enforcement mechanism: one nftables table snapl owns, replaced atomically

**Decision**: snapl owns `table inet snapl` on each boundary. A deploy sends one `nft -f -` script over SSH that **adds, deletes and redefines the table in one transaction** (`table inet snapl {}` / `delete table inet snapl` / `table inet snapl { ... }`), which nftables applies atomically. Layout:

- one named set per address group that any rule on this boundary uses, `type ipv4_addr; flags interval`, named after the group (`APP0001-orders-api`); every element carries `comment "snapl"` (R9);
- **host**: chain `input` (hook input, policy drop): the base rules, the management allowance, then one rule per (service, consumer group): `ip saddr @<consumer group> <proto> dport <min-max> accept comment "snapl|<service>|<consumer group>"`;
- **firewall**: chain `forward` (hook forward, policy drop) with the same shape plus `ip daddr @<provider group>`; chain `input` with the base rules, the management allowance and the routing allowance only;
- the **management allowance** (protected set, FR-018): `iifname "eth0" accept comment "snapl|management"`; eth0 is containerlab's management interface on every Linux node;
- the **base rules** (protected): `ct state established,related accept comment "snapl|base|established"` first in each base chain, and `iifname "lo" accept comment "snapl|base|loopback"` in `input`;
- the **routing allowance** (firewall only, protected, FR-018): `ip saddr <peer> tcp dport 179 accept comment "snapl|routing|<peer>"` for each BGP peer on the firewall's zone sides.

Nested `<service>-consumers` groups are flattened here: one nft rule per consumer group, because nft sets cannot contain sets. The nesting stays in Infrahub and in the drift names.

**Rationale**: Whole-table replace is the native nftables idiom and gives FR-019 for free. Rule comments make every rule self-describing: drift can name service and consumer straight from the device, and a rule without a `snapl|` comment is by definition not from intent.

**Alternatives**: iptables (legacy, no atomic table replace, no JSON output). One nft rule per service with an anonymous set of consumer addresses (loses the group names on the device and the per-consumer drift name).

**Spike S2**: an arm64 image with `nft` and `sshd` (R6); `nft -j list ruleset` round-trips comments on rules and on set elements; the add/delete/define idiom is accepted in one `nft -f`.

**S2 outcome (2026-12-17, [spikes.md](spikes.md#s2-and-n2-the-ruleset-of-contracts-5-t022))**: as planned. The replace is one kernel transaction, a re-apply is identical except the table handle, comments round-trip, and hyphenated set names are accepted. Two changes for PR E: the base rules (`ct state established,related accept`, `iifname "lo" accept`) get a comment (for example `snapl|base`) and are protected like `snapl|management`, because a rule without a `snapl|` comment must mean "not from intent"; and whether a firewall's protected set allows its BGP peer (today only fw-01's outbound session survives `policy drop`) is a product call. Every node also ships with Docker's `ip nat` table, which is never foreign.

**Decided 2026-12-19**: both changes adopted, as the base rules and the routing allowance above. On the lab, with fw-01 made passive so only dc-leaf opens the session, BGP stayed `Active` under the old ruleset and came up under the new one ([spikes.md](spikes.md#decided-2026-12-19-base-rules-and-the-routing-allowance)).

---

## R5. Collection and normalization: `nft -j`, flattened to snapl paths

**Decision**: The collector runs `nft -j list ruleset` over SSH and returns it as `CollectResult.data["ruleset"]`. A new adapter, `adapters/nftables.py` (beside `srlinux.py`), normalizes it into the diff's flat path-keyed form with generic, vendor-free paths:

| Path | Fields | Source |
| --- | --- | --- |
| `/policy/rule[service={service}][consumer={consumer}]` | `protocol`, `port_min`, `port_max`, `destination_group`, `action` | rules with a `snapl|` comment |
| `/policy/group[name={name}]` | `members` (sorted list) | named sets in `inet snapl` |
| `/policy/posture[chain={chain}]` | `policy` | base chains in `inet snapl` |
| `/policy/management` | `present` | the `snapl|management` rule (protected) |
| `/policy/base[chain={chain}][rule={rule}]` | `present` | the `snapl|base|<rule>` rules (protected) |
| `/policy/routing[peer={peer}]` | `present` | the `snapl|routing|<peer>` rules, firewall only (protected) |
| `/policy/foreign-rule[handle={handle}]` | `text` | rules in `inet snapl` without a `snapl|` comment |
| `/policy/foreign-table[family={family}][name={name}]` | `present` | any table other than `inet snapl` |

`ENTITY_FIELD_MAP` gains `policy_rule`, `address_group`, `posture`; the two `foreign-*` kinds exist only on the reverse (undesired) pass. Set members are compared as one sorted-list field, and a member present without `comment "snapl"` is additionally reported as an undesired `/policy/group[name=…]/member[address=…]` item (FR-022, FR-026).

**Rationale**: The diff already compares flat dicts keyed by path strings and names nothing vendor-specific outside its field map (diff.py docstring). Paths named after the policy model give drift items that read in business terms (FR-025, SC-004) in the CLI and dashboard with no presentation change (FR-035).

**Alternatives**: Diffing nft text (fragile ordering, no structure). Comparing generated `PolicyRule` objects against the device directly in Observability (bypasses `DesiredState`, two diff engines).

---

## R6. Lab images: two small local builds, arm64

**Decision**: `containerlab/images/app-host/Dockerfile` (Alpine; `nftables`, `openssh-server`, `socat`, `curl`) and `containerlab/images/fw/Dockerfile` (FRR's official multi-arch image as base, plus `nftables` and `openssh-server`, `net.ipv4.ip_forward=1`). `invoke dev.lab-images` builds them locally, tagged `snapl/app-host:<sha>` and `snapl/fw:<sha>`; `dev.lab-deploy --use-case app_policy` builds them if missing. No registry push.

**Rationale**: `network-multitool` (used by site_edge) ships neither nft nor sshd. Building locally keeps the lab offline-capable and the images reviewable in the repo.

**Spike S3**: both images build and run on Apple Silicon under OrbStack; FRR peers eBGP with SR Linux 26.3.1; `nft` works inside the container (needs `NET_ADMIN`, which containerlab grants to `linux` nodes).

---

## R7. Desired state for a boundary

**Decision**: `DesiredState` gains three additive fields with empty defaults, generic names:

- `policy_rules: list[PolicyRuleIntent]`: one per (service, consumer group) placed on this device: `service`, `consumer_group`, `destination_group`, `protocol`, `port_min`, `port_max`;
- `address_groups: list[AddressGroup]`: `name`, `members` (sorted IPv4 addresses), every group a rule on this device references;
- `boundary_kind: Literal["host", "firewall"] | None`: None for network devices.

`InfrahubStore.get_desired_state` builds them for `app_policy` devices from `PolicyRule` objects: a host-class rule lands on a device when the device is a host of the rule's provider component; a firewall rule lands on its `boundary`. Group members come from the components' hosts' data-interface addresses at read time (FR-016). Existing use cases get the empty defaults, so their render, diff and tests are unchanged (SC-010).

**Rationale**: The workflows already move `DesiredState` through deploy, scan and reconcile. Additive fields keep every existing contract (Principle V) and every dcfabric and site_edge fixture.

---

## R8. Choosing the implementation per device: a platform router in each block

**Decision**: `snapl_executor/routing.py` adds `PlatformExecutor(by_platform: dict[str, Executor])`, itself an `Executor`, which forwards each call to the executor registered for `desired.device.platform` (and fails the result, not raises, for an unknown platform). `snapl_collector/routing.py` adds `PlatformCollector` the same way. The worker bootstrap registers `"Nokia SR Linux" → GnmiExecutor/GnmiCollector` and `"Linux nftables" → NftExecutor/NftCollector`. The adapter choice in `collect_drift_state` and `detect_drift` is made the same way: `adapters/__init__.py` maps platform to `(drift_paths, normalize)`.

New concrete implementations: `snapl_executor/nft/` (renderer + SSH apply) and `snapl_collector/nft/` (SSH `nft -j`). Each package keeps its own tiny SSH helper rather than sharing one (Principle VII; the gNMI client is already duplicated the same way).

**Rationale**: Workflows and models still never name a vendor (Principle VI); only the bootstrap names implementations (Principle V). Dispatch on the existing `Device.platform` needs no model change.

**Alternatives**: A second worker per target class (two task queues, the CLI would have to choose). Branching inside workflows (workflows would name platforms).

---

## R9. Group membership by schedule, without removing what intent never held

**Decision**: A new `Executor.update_groups(desired) -> ApplyResult` contract method: bring only `address_groups` in line with `desired`, in one transaction: add missing members (`comment "snapl"`), delete members that carry `comment "snapl"` and are not desired, **never** touch members without the comment, rules, chains or posture. `GnmiExecutor.update_groups` returns `success=False` ("not supported on this platform"). A new `InventorySyncWorkflow`, started only by a per-use-case Temporal schedule `inventory-sync-app_policy` (interval default 2 min, `SNAPL_INVENTORY_INTERVAL`, ≤ 5 min per FR-023), for each boundary device: if the device has no `inet snapl` table, run the full deploy (new host, FR-021); else call `update_groups`. Each per-device step runs under the per-boundary lock (R11) and skips a busy boundary.

**Rationale**: The `snapl` element comment is the provenance FR-022 needs, held on the device itself, so no "last deployed" state is stored anywhere. The schedule never removes a hand-added member: it has no comment. Membership-only writes leave hand-added rules alone, which keeps Principle VIII.5 (only an operator, after a preview, removes them).

**Alternatives**: Full replace on schedule (silently deletes hand-added rules: violates VIII.5). Recording the last-deployed membership in the audit log (state outside the device that can disagree with it).

**Spike S4**: nft set-element comments survive `nft -j list ruleset` and `add element`/`delete element` with comments in one `nft -f`.

**S4 outcome (2026-12-17)**: as planned. A commented element reads back as `{"elem": {"val": …, "comment": "snapl"}}`, an element without a comment as a bare address string; add and delete in one `nft -f` leave a hand-added member alone.

---

## R10. Reconcile on a policy boundary: preview, confirm, re-check

**Decision**: Two new workflows mirror spec 013's pair:

- `PlanReconcileWorkflow(device_id) -> ReconcilePlan`: intent, collect, diff; the plan lists `removes` (everything inside `inet snapl` that intent does not hold: rules, foreign rules, set members) and `restores` (missing or mismatched items), plus a `fingerprint` = hash of (rendered desired script, normalized collected state). Never writes.
- `ReconcileBoundaryWorkflow(request: {device_id, fingerprint})`: under the boundary lock, re-plans, refuses with `plan_changed` if the fingerprint differs (FR-037), otherwise applies the full replace (R4) and verifies with a scan.

Because the full replace rewrites the whole `inet snapl` table, it **does** remove hand-added members inside snapl's sets too. The preview therefore lists them under `removes`; the schedule never removes them (R9), the confirmed reconcile does. Foreign tables are never in a plan (FR-026).

`snapl reconcile` on a use case or device list partitions by platform: network devices reconcile as today; policy boundaries go through plan → preview → confirm (`--yes` for non-interactive; without it and without a TTY, nothing is written, FR-028).

**Deploy on a boundary that carries hand-made config**: `DeployIntent` on a policy boundary first collects; if the boundary has undesired items without the `snapl` provenance (foreign rules or members in `inet snapl`), the deploy stops with `undesired_config_present` and names `snapl reconcile <device>`. Rules and members that carry snapl's provenance but are no longer in intent (a consumption was removed) are replaced freely: removing them is the intent change itself.

**Rationale**: Principle VIII.5 makes removing undesired config destructive: never automatic, always after a dry run. Without the deploy guard, `snapl deploy` would be an unpreviewed path to the same removal. The provenance comment separates "intent changed" from "someone added this by hand".

**Known limitation**: a rule added by hand *with* a forged `snapl|…` comment is still drift (its service/consumer pair is not in intent) but a deploy would replace it without a preview. Documented in the demo limitations.

**Alternatives**: Reconcile never removes, like SR Linux (rejected in the clarify session). Plain replace (violates VIII.5).

---

## R11. One write per boundary: the deploy workflow id is the lock

**Decision**: Every write to a policy boundary (deploy, confirmed reconcile, inventory update) runs as a workflow with id `deploy-intent-{device_id}`, the id `DeployIntent` already uses and spec 013's `deploy_in_flight` already checks. Temporal refuses a second start of a running id; the inventory workflow treats that refusal as "busy, skip until next interval" (FR-037); the CLI reports it as "a write to <device> is already running".

**Rationale**: It reuses the existing mutual-exclusion point instead of adding a lock service.

---

## R12. Lab: `app_policy` on its own management network

**Decision**: `containerlab/app_policy.yml`, lab name `app-policy`, network `clab-snapl-app-policy` on `172.20.23.0/24` (free per `dev/knowledge/host-resource-registry.md`; registered in the same PR). Data plane `10.60.0.0/16`:

| Node | Kind / image | Data address | Notes |
| --- | --- | --- | --- |
| `corp-host` | linux / app-host | 10.60.10.10/24 | gateway fw-01 .1 |
| `fw-01` | linux / fw | 10.60.10.1/24, 10.60.1.1/31 | FRR AS 65311, eBGP to dc-leaf; corp zone side, dc zone side |
| `dc-leaf` | nokia_srlinux 26.3.1 | 10.60.1.0/31; .1 on each host port | AS 65310; routed host ports |
| `web-01` | linux / app-host | 10.60.21.10/24 | `orders-web` |
| `api-01` | linux / app-host | 10.60.22.10/24 | `orders-api` |
| `db-01` | linux / app-host | 10.60.23.10/24 | `orders-db` |
| `api-02` | linux / app-host | 10.60.24.10/24 | spare, not in the seed's inventory (US4) |

Zones: `corp` = 10.60.10.0/24; `dc` = 10.60.16.0/20. Each dc host gets its own routed /24 on dc-leaf, so dc-to-dc traffic is routed by dc-leaf and never crosses fw-01 (enforced at hosts only, as the standard says). Providers listen with `socat` on their service ports (lab `exec`), and the traffic checks connect with `nc -z -w 2`. Host addresses, routes and listeners are lab plumbing; fw-01's FRR config is a static file in `containerlab/app_policy/` (FR-030).

Application identifiers in the seed: `orders` = `APP0001`, `backoffice` = `APP0002`.

---

## R13. Telemetry and health

**Decision**: The telemetry runner streams only devices whose platform has a streaming collector; the worker passes the set of streaming platforms (`{"Nokia SR Linux"}`) to `TelemetryRunner`. `dc-leaf` is streamed and judged as any SR Linux device (its eBGP session to fw-01 included). Hosts and fw-01 are skipped (FR-034).

---

## R14. Constitution amendment and ADR-0006

**Decision**: ADR-0006 "Policy boundaries as a second target class" and constitution 3.0.0 (Principle VI redefined: major bump) land in the first PR, before any code (FR-033):

- Principle VI: "single implementation per target class": network devices = SR Linux over gNMI; policy boundaries = Linux nftables over SSH. Named seams gain the nft renderer, the nft adapter and the platform routers' registration in the bootstrap.
- Principle VIII.5 note: on a policy boundary, the confirmed reconcile (after its preview) is the removal path, alongside `snapl remove`.
- Spec 013 FR-012 exception: the inventory schedule may remove group members that carry snapl's provenance, nothing else.
- Technology Stack: Infrahub generators and checks; `asyncssh`; nftables; FRR in the lab only.
- Use Cases: "App Policy" added after Site Edge.

---

## R15. New dependency: asyncssh

**Decision**: `asyncssh>=2.14` in `snapl-executor` and `snapl-collector`. Key-only auth from `SNAPL_SSH_KEY` (path) and `SNAPL_SSH_USER`; `known_hosts` from `SNAPL_SSH_KNOWN_HOSTS` (default `.snapl/app_policy_known_hosts`), written by `dev.lab-deploy --use-case app_policy` with `ssh-keyscan` against each policy node right after deploy (FR-038). A host-key mismatch is a failed result, reported as errored, never a retry with relaxed checking. The lab's key pair is generated into `.snapl/` (gitignored) on first deploy and its public key is mounted into every app-host and fw node.

**Rationale**: asyncio-native, matches the async executor and collector contracts; Paramiko would need threads.

**Alternatives**: `docker exec` (lab-only, rejected in the design session). Paramiko (blocking).
