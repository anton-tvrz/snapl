# Implementation Plan: App Policy — Application Intent on Policy Boundaries

**Branch**: `019-app-policy` | **Date**: 2026-12-16 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `/specs/019-app-policy/spec.md`

## Summary

Add a third use case, `app_policy`, and with it a second **target class**: policy boundaries (Linux hosts and a Linux firewall running nftables), beside network devices (SR Linux). App owners model applications, components, services and consumptions in Infrahub; an **Infrahub generator** in this repository compiles them, with the organisation's segmentation standard, into `PolicyRule` objects that can be seen in the UI and in proposed-change diffs. snapl reads those rules into `DesiredState`, renders one nftables table per boundary, deploys it over SSH, collects it back with `nft -j`, and diffs it on paths named after the policy model, so drift names the service, the consumer and the boundary.

The closed loop is unchanged in shape. What is new, block by block:

1. **Intent**: `Cmdb` and `Policy` schema files replace the `business_intent.yml` stubs; the store builds `policy_rules`, `address_groups` and `boundary_kind` for boundary devices.
2. **Compile (in Infrahub)**: `infrahub/` repository: `compile_rules` (pure), the generator, the guard check.
3. **Executor**: `NftExecutor` (renderer + SSH), `PlatformExecutor`, and one new ABC method, `update_groups`.
4. **Collector**: `NftCollector`, `PlatformCollector`.
5. **Observability**: nine field-map kinds under `/policy/...`.
6. **Orchestrator**: an nftables adapter and a platform → adapter map; `PlanReconcile`/`ReconcileBoundary`; `InventorySync` and its schedule; the deploy guard for undesired config on boundaries; telemetry restricted to streaming platforms.
7. **Presentation**: `snapl reconcile` previews and confirms on boundaries (`--yes`); `snapl deploy` explains `undesired_config_present`.
8. **Lab**: `containerlab/app_policy.yml`, two local images (app-host, fw with FRR), host keys recorded at deploy.
9. **Governance**: ADR-0006 and constitution 3.0.0 land first.

## Technical Context

**Language/Version**: Python 3.12+
**Primary Dependencies**: existing workspace (pydantic>=2.5, jinja2>=3.1, pygnmi>=0.8, infrahub-sdk, temporalio). **New: `asyncssh>=2.14`** in snapl-executor and snapl-collector (research R15). The `infrahub/` repository uses `infrahub-sdk`'s generator and check base classes, already a dependency.
**Storage**: Infrahub for intent (new `Cmdb*`, `Policy*` kinds, generator-owned `PolicyRule`); the SQLite audit log unchanged. Lab SSH key and known_hosts under `.snapl/` (gitignored).
**Testing**: pytest with `unit`, `integration`, `live`, `e2e`. Unit tests use captured `nft -j` and Infrahub fixtures. The `infrahub/` package is importable in tests via `pythonpath` in the pytest config. e2e drives User Stories 1 to 4 on the live lab with traffic checks.
**Target Platform**: macOS on Apple Silicon with OrbStack; containerlab dockerized; SR Linux 26.3.1; Alpine and FRR images built locally for arm64.
**Project Type**: uv workspace library packages (the six NAF blocks), an Infrahub repository folder, invoke tasks, a containerlab topology.
**Performance Goals**: an inventory change reaches every affected boundary within one interval (default 2 min, ≤ 5 min, FR-023); a scan of the 6-device use case runs in the same order of time as a site_edge scan; dcfabric and site_edge scans not measurably slower (adapter dispatch is a dict lookup).
**Constraints**:
- Everything runs on the laptop, offline after images are pulled or built (constitution "no cloud-only dependencies"); the Infrahub repository is a local path, not GitHub (R1).
- Workflows and models never name a vendor or platform; only the worker bootstrap does (Principles V, VI).
- Removal of hand-made config on a boundary only after a preview and confirmation (Principle VIII.5, FR-028); the schedule only touches snapl-provenance group members (FR-022).
- dcfabric and site_edge unchanged (FR-031, SC-010).
- Every boundary shape from a live capture (Principle III, SC-011).
**Scale/Scope**: 7 lab nodes (1 SR Linux, 1 firewall, 5 hosts incl. the spare); 2 applications, 4 components, 3 services, 3 consumptions, 2 zones, 2 standard rows, 4 compiled rules.

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-checked after Phase 1 design below.*

| Principle | Status | Evidence |
| --- | --- | --- |
| I. NAF Alignment | PASS | New code sits in its owning block: schemas, seed, store (Intent); nft renderer + SSH apply, router (Executor); SSH collect, router (Collector); field map (Observability); adapter, workflows, schedule (Orchestrator, adapter is the ADR-0004 deviation already recorded); CLI (Presentation). The `infrahub/` repository is code Infrahub runs, outside the six packages, like `containerlab/`. No new dependency arrows. |
| II. SDD | PASS | Spec and clarifications precede this plan; tasks follow it. |
| III. TDD | PASS | Every source file below has its test listed first. Device and SoT shapes come from captures N1 to N8 before seam code. `compile_rules` and `violations` are pure and tested on plain data. |
| IV. Modularity | PASS | No new package. Each block stays unit-testable; routers take their implementations by injection. |
| V. Contract-First | PASS (one ABC change) | `Executor.update_groups` is added to `abc.py` with its contract before any implementation (contracts §1). Everything else is additive. |
| VI. Single Vendor, Named Seams | **VIOLATION, justified** | A second target class (nftables over SSH) is exactly what Principle VI forbids today. Justified in Complexity Tracking; ADR-0006 and constitution 3.0.0 redefine the principle before any code (FR-033, R14). Vendor detail stays in named seams: nft renderer and template, nft adapter, field-map path templates, bootstrap registration. |
| VII. Simplicity | PASS (notes) | Two routers and one ABC method are the minimum to dispatch per device and to change membership without replacing rules. No speculative abstraction: two platforms, both real. SSH helpers are duplicated (one per block), not shared. |
| VIII. Intent-First Correctness | PASS (with amendment) | VIII.1: hand-made exceptions are drift. VIII.2: report-only drift schedule; no scheduled remediation of boundaries (FR-029). VIII.3: traffic checks. VIII.4: rendering is byte-identical, apply idempotent. VIII.5: removal of hand-made config only via a previewed, confirmed reconcile; deploy refuses when hand-made config is present (R10); the schedule never removes what snapl did not write (R9). The spec 013 FR-012 exception is recorded in ADR-0006. |

**Gate result**: PASS with one justified violation (VI), resolved by the amendment that is the first PR.

## Project Structure

### Documentation (this feature)

```text
specs/019-app-policy/
├── spec.md               # Specification (clarified 2026-12-16)
├── plan.md               # This file
├── research.md           # Phase 0: R1–R15, spikes S1–S4
├── data-model.md         # Phase 1: SoT kinds, compile rules, intent models, field map, workflow state, seed
├── quickstart.md         # Phase 1: how it is run once built
├── contracts/
│   └── app-policy.md     # Phase 1: contract deltas and their pinning tests
├── checklists/
│   └── requirements.md
└── tasks.md              # Phase 2: /speckit-tasks (not created yet)
```

### Source Code (repository root)

New (N) and changed (C). Tests are written first.

```text
dev/adr/0006-policy-boundaries-target-class.md          N  R14
.specify/memory/constitution.md                         C  3.0.0: Principle VI, VIII.5 note, stack, use cases

infrahub/                                               N  Infrahub repository (R1)
├── .infrahub.yml                                       N  generator, check, query (contracts §9)
└── app_policy/
    ├── snapshot.gql                                    N
    ├── compile.py                                      N  compile_rules (pure)
    ├── guard.py                                        N  violations (pure) + AppPolicyGuard
    └── generator.py                                    N  AppPolicyRules (thin adapter)

packages/intent/snapl_intent/
├── models.py                                           C  PolicyRuleIntent, AddressGroup; DesiredState fields
├── schemas/business_intent.yml                         D  replaced (FR-009)
├── schemas/cmdb.yml                                    N
├── schemas/app_policy.yml                              N
├── schemas/network_device.yml                          C  roles server, firewall
├── infrahub/schema.py                                  C  readiness covers new kinds
├── infrahub/seed.py                                    C  cmdb + policy sections, groups for the generator target
├── infrahub/store.py                                   C  boundary desired state from PolicyRule + hosts (R7)
└── seed/app_policy/topology.yml                        N  R12 / data-model §6

packages/executor/snapl_executor/
├── abc.py                                              C  update_groups
├── routing.py                                          N  PlatformExecutor
├── gnmi/executor.py                                    C  update_groups → not supported
├── nft/__init__.py, nft/ssh.py                         N
├── nft/renderer.py                                     N
├── nft/executor.py                                     N  apply (atomic replace), dry_run, update_groups, refuses remove
└── templates/app_policy/ruleset.nft.j2                 N

packages/collector/snapl_collector/
├── routing.py                                          N  PlatformCollector
└── nft/__init__.py, nft/ssh.py, nft/collector.py       N

packages/observability/snapl_observability/structural/
└── diff.py                                             C  policy_rule, address_group, posture, management, base, routing (protected),
                                                           foreign_rule, foreign_member, foreign_table

packages/orchestrator/snapl_orchestrator/
├── adapters/__init__.py                                C  drift_paths(platform), normalize(platform, data)
├── adapters/nftables.py                                N  normalize_nftables_state
├── activities/collector.py, activities/observability.py  C  use the platform map
├── activities/executor.py                              C  update_groups activity
├── models.py                                           C  ReconcilePlan, ReconcileBoundary*, InventorySyncResult, reasons
├── workflows/deploy_intent.py                          C  boundary guard: undesired_config_present
├── workflows/reconcile_boundary.py                     N  PlanReconcile, ReconcileBoundary
├── workflows/inventory_sync.py                         N  InventorySync (schedule-only)
├── schedules.py                                        C  inventory-sync-<use case> schedule
├── telemetry/runner.py                                 C  streaming platforms only
└── worker/run.py                                       C  routers, new workflows and activities, SSH env

packages/presentation/snapl_presentation/
├── cli.py                                              C  reconcile preview/confirm/--yes on boundaries; deploy reason
└── render.py                                           C  reconcile preview; undesired_config_present

containerlab/
├── app_policy.yml                                      N  R12
├── app_policy/fw-01-frr.conf                           N  lab plumbing
├── images/app-host/Dockerfile                          N  R6
├── images/fw/Dockerfile                                N  R6
└── README.md                                           C  app_policy section

tasks/
├── dev.py                                              C  LABS += app_policy; lab-images; key pair + ssh-keyscan at deploy
└── demo.py                                             C  register infrahub/ repo; inventory schedule; demo.traffic; demo.inventory

dev/scripts/capture_nft_state.py                        N  capture tool for N1–N6
dev/knowledge/host-resource-registry.md                 C  172.20.23.0/24 / clab-snapl-app-policy
development/docker-compose.yml                          C  bind-mount the checkout read-only at /remote/snapl (R1)
docs/demo-scenarios.md                                  C  app_policy scenario + limitations (FR-036)
pyproject.toml / package pyproject files                C  asyncssh; pytest pythonpath for infrahub/

tests/unit/
├── test_infrahub_repo/test_compile.py, test_guard.py, test_manifest.py          N
├── test_intent/test_models.py, test_schema.py, test_seed.py, test_store.py      C
├── test_intent/test_app_policy_seed.py                                          N
├── test_executor/test_routing.py, test_nft_renderer.py, test_nft_executor.py    N
├── test_executor/test_executor.py                                               C  gnmi update_groups
├── test_collector/test_routing.py, test_nft_collector.py                        N
├── test_observability/test_diff.py                                              C
├── test_orchestrator/adapters/test_nftables.py, test_adapters.py                N
├── test_orchestrator/fixtures/nft_*.json                                        N  captured (N1–N6) + README provenance
├── test_orchestrator/test_render_diff_contract.py                               C  app_policy case
├── test_orchestrator/test_deploy_intent.py                                      C  boundary guard
├── test_orchestrator/test_reconcile_boundary.py, test_inventory_sync.py         N
├── test_orchestrator/test_removal_never_scheduled.py                            C  R11 assertions
├── test_orchestrator/test_worker_run.py, test_telemetry_runner.py               C
├── test_presentation/test_cli.py, test_render.py                                C
├── test_containerlab/test_app_policy_topology.py                                N  registry guard, images, nodes
└── test_tasks/                                                                  C  lab-images, key + keyscan, repo registration

tests/e2e/test_app_policy.py                                                     N  US1–US4 arcs with traffic checks
```

**Structure Decision**: No new package. The new target class is one subfolder per block (`nft/`), mirroring `gnmi/`, plus one router per block. The compile step lives in `infrahub/`, the folder Infrahub reads, kept pure so it is tested like the packages.

## Build Order

Each step is Red → Green → Refactor. Steps 1 and 8 need the live lab or the dev stack; the others run offline against their output.

0. **Amendment.** ADR-0006 and constitution 3.0.0 (R14). Docs only; the maintainer merges it before any code.
1. **Spikes and captures (live).** S1 (Infrahub generator + check on a local-path repository, on a branch, in a proposed change) on the dev stack. S2/S3/S4 on a throwaway `app_policy` lab: images build on arm64, FRR peers with dc-leaf, `nft -f` atomic replace, comments on rules and set elements survive `nft -j`. Captures N1 to N6 committed as fixtures with provenance. **S1 and S4 can change the plan** (Risks).
2. **Compile.** `test_compile.py`, `test_guard.py` → `compile.py`, `guard.py`. Pure, on plain data from data-model §6.
3. **Intent models.** `test_models.py` → `models.py`. Existing suites pass unmodified.
4. **Diff.** `test_diff.py` → `diff.py`: the nine kinds against normalized shapes; dcfabric and site_edge reports unchanged.
5. **Adapter.** `test_nftables.py`, `test_adapters.py` → `adapters/nftables.py`, `adapters/__init__.py`; activities use the map.
6. **Executor and collector.** `test_nft_renderer.py` → renderer + template (expected text per seed boundary); `test_nft_executor.py`, `test_nft_collector.py` (SSH faked at the `nft/ssh.py` seam) → executors, collectors; `abc.py` + `GnmiExecutor.update_groups`; routers. Then `test_render_diff_contract.py`'s `app_policy` case closes the loop offline.
7. **Orchestrator and CLI.** Deploy guard; `PlanReconcile`/`ReconcileBoundary`; `InventorySync` and its schedule; telemetry filter; bootstrap; CLI and render. All on Temporal's test environment, with the memory notes on time-skipping caveats applied (`start_local` where close or cancel behaviour matters).
8. **SoT, repository, lab (live).** `cmdb.yml`, `app_policy.yml`, roles; seed; store (fixtures shaped from capture N7); generator wiring (`generator.py`, `.infrahub.yml`, `test_manifest.py`); repository registration in `demo.up`; lab topology, images, tasks, registry entry.
9. **Live arcs (live).** `demo.up --use-case app_policy`; quickstart §2 to §6; dcfabric and site_edge regression scans (N8); the e2e test asserts US1 to US4 with traffic checks.
10. **Docs.** Demo scenario and limitations (FR-036); AGENTS.md and CLAUDE.md "Recent Changes" at ship time, as previous specs did.

Suggested PRs, each closing its own issue, boundary PRs with live evidence:

- (a) ADR-0006 + constitution 3.0.0 (docs)
- (b) spikes S1 to S4 report + captured fixtures (live)
- (c) compile + guard, pure (offline)
- (d) models, diff, adapter, renderer, executors, collectors, routers, `update_groups` (offline, against (b))
- (e) workflows, schedule, deploy guard, telemetry filter, CLI (offline)
- (f) SoT schemas, seed, store, generator wiring, repository registration (live: dev stack)
- (g) lab, images, tasks, e2e, docs (live)

(c) to (e) suit overnight runs once (b) has landed the fixtures.

## Live Evidence Required (Principle III)

None run yet. No lab, Docker, Infrahub or Temporal was touched while writing this plan.

| Capture | Gates | Where |
| --- | --- | --- |
| N1 `nft -j list ruleset` on a fresh app-host and on fw (factory state) | adapter's empty case; foreign tables the image ships with (protected or not) | app_policy lab |
| N2 ruleset after a deploy of each seed boundary | renderer accepted; comments on rules and elements round-trip (S2, S4) | app_policy lab |
| N3 accept inserted by hand inside `inet snapl` on db-01 and on fw-01 | US2 fixtures (foreign_rule) | app_policy lab |
| N4 `orders-db` rule's port range widened by hand; input policy flipped to accept | US2 fixtures (policy_rule mismatch, posture) | app_policy lab |
| N5 member added by hand to a set; a foreign table added | FR-022 / FR-026 fixtures | app_policy lab |
| N6 `update_groups` add + delete with provenance, hand member untouched | R9, S4 | app_policy lab |
| N7 Infrahub query results for the snapshot and for `PolicyRule`s after a generator run; proposed-change diff | store mapper; S1 | dev stack |
| N8 full dcfabric and site_edge scans after the change | SC-010 | both labs |
| N9 traffic matrix before, during, after each arc | SC-002, SC-003, SC-006, SC-007 | app_policy lab |
| N10 host key mismatch after a node is recreated without re-scan | FR-038 | app_policy lab |

## Risks

| Risk | Effect | Mitigation |
| --- | --- | --- |
| S1: generators do not run on proposed-change branches with a local-path repository | no diff before merge (FR-012) | try a read-write repository from the bind mount; then the GitHub URL; last resort: escalate (fallback is the snapl-side compiler the maintainer rejected) |
| S4: nft set-element comments not supported or not shown in JSON | no on-device provenance for FR-022 | record last-deployed membership per boundary in the audit trail and compare against it (R9 alternative) |
| Generator latency exceeds the inventory interval | membership lags policy | inventory sync reads hosts directly (not generated rules) for membership; S1 measures generator time |
| FRR image or nft inside containers fails on arm64 / OrbStack | lab cannot build | S3 first; Alpine `frr` package as alternative base |
| Host default-deny cuts the lab's own checks (socat listeners, ping) | false traffic failures | traffic checks use only service ports; management via eth0 is protected |
| A rule added by hand with a forged `snapl|` comment | deploy replaces it without preview | documented limitation (R10); still reported as drift |
| Deleting `business_intent.yml` breaks something that loads it | schema provisioning fails | nothing reads the stubs (grep: only `test_schema.py:58` and the schemas README); both updated in the same PR |
| Temporal id reuse policy lets a second write start after the first completes mid-plan | stale write | the confirmed reconcile re-checks the fingerprint inside the locked workflow, not before it (R10, R11) |
| asyncssh adds CI surface (bandit, mypy) | CI noise | key-only, host-key-checked usage; bandit config untouched |

## Post-Design Constitution Re-Check

| Principle | Status | Notes |
| --- | --- | --- |
| I. NAF Alignment | PASS | Design adds no cross-block behaviour imports; the routers live inside their own blocks. |
| II. SDD | PASS | Research, data model, contracts, quickstart precede tasks. |
| III. TDD | PASS | Test file mapped to every source file; captures before seam code; e2e for the live arcs. |
| IV. Modularity | PASS | No circular dependencies; no new package. |
| V. Contract-First | PASS | One ABC method, defined in contracts §1 with its behaviour for every implementation. |
| VI. Single Vendor, Named Seams | PASS after amendment | ADR-0006 / 3.0.0 in PR (a). Models (`PolicyRuleIntent`, `AddressGroup`, `boundary_kind`) and workflows name no platform; platform strings appear only in the bootstrap and the adapter map. |
| VII. Simplicity | PASS | No generic policy engine; four compiled rules; duplicated SSH helpers instead of a shared client. |
| VIII. Intent-First Correctness | PASS | Every drift path has a response (report; previewed reconcile; no scheduled remediation). Provenance on the device separates intent changes from hand-made config. |

## Agent Context Update

`.specify/scripts/bash/update-agent-context.sh claude` was run and **reverted**: it deleted seven hand-written "Recent Changes" entries (specs 015 to 002) and rewrote "Active Technologies" with a parsed line. `CLAUDE.md` is unchanged on this branch, as it was for spec 008. The hand-written "Recent Changes" entry for 019, naming asyncssh, nftables and the Infrahub repository, is written at ship time, as for specs 010 to 016.

## Complexity Tracking

| Violation | Why Needed | Simpler Alternative Rejected Because |
| --- | --- | --- |
| Principle VI: a second target class (nftables over SSH) | Host micro-segmentation and a stateful firewall are the policy boundaries the maintainer's audience runs; SR Linux has neither. Only open stand-ins run on the laptop (arm64). | SR Linux ACLs only: stateless, and not what "host-based and firewall policy" means to the audience; kept as the next slice instead. A second vendor of network device: does not give host or firewall policy. |
| New ABC method `Executor.update_groups` | The inventory schedule must change membership without replacing rules, or it would remove hand-made config automatically (VIII.5) | Full replace on schedule (violates VIII.5); a side channel outside the Executor (bypasses the contract and the routers) |
| New dependency `asyncssh` | nftables has no gNMI; SSH is how hosts and Linux firewalls are configured | `docker exec` (lab-only, rejected in the design session); Paramiko (blocking, needs threads in async code) |
