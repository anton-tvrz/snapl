# Tasks: App Policy — Application Intent on Policy Boundaries

**Input**: Design documents from `/specs/019-app-policy/`
**Prerequisites**: plan.md, spec.md, research.md, data-model.md, contracts/app-policy.md, quickstart.md

**Tests**: TDD is mandatory per CLAUDE.md and the constitution. Every phase lists its tests first. Each test is run and seen to fail for the expected reason before the code it covers is written.

**Organization**: Tasks are grouped by PR slice, each labelled with the user stories it serves: US1 publish/consume/deploy (P1), US2 hand-made exception and previewed reconcile (P1), US3 consumer stops consuming (P2), US4 inventory changes membership (P2), US5 placement follows the standard (P2), US6 private service guard (P3). US1 needs almost every layer, so it spans Phases 4 to 7; its live check runs in Phase 9 with the others. The story → task map is at the end.

**PR slicing** (each slice is one PR, in this order):
- **PR A**: Phase 1 (T001 to T005), ADR-0006 and constitution 3.0.0. Docs only. **Merged by the maintainer before any code** (FR-033).
- **PR B**: Phase 2 (T006 to T019), the app_policy lab, its images, keys and tooling. Offline, except image builds.
- **PR C**: Phase 3 (T020 to T031), spikes S1 to S4 and captures N1 to N6. **Needs the lab** and the dev stack, all of it.
- **PR D**: Phase 4 (T032 to T037), the compile step and the guard, pure. Offline. Independent of PR B and C.
- **PR E**: Phase 5 (T038 to T057), the policy boundary in the loop, offline: models, field map, adapter, renderer, executors, collectors, routers, `update_groups`. **Needs PR C.**
- **PR F**: Phase 6 (T058 to T071), the Source of Truth: schemas, seed, store, generator and check wiring, repository registration. **Needs PR C** (S1's result and N7).
- **PR G**: Phase 7 (T072 to T089), workflows and CLI: deploy guard, previewed reconcile, inventory sync and its schedule, telemetry filter, bootstrap. **Needs PR E.**
- **PR H**: Phase 8 (T090 to T097), e2e tests written and docs. Offline.
- **PR I**: Phase 9 (T098 to T108), the live run: every story on the lab, evidence, status. **Needs the lab**, all of it.

**Issues**: the umbrella is #429, `feat: spec 019 app_policy, application intent on policy boundaries` (T001). Each slice opens its own issue titled `feat(<block>): spec 019 PR <X>, <goal>`, part of the umbrella. Every PR `Refs #429` and `Closes #<its own issue>`; never write the closing keyword in prose. The umbrella stays open until PR I.

| PR | Changelog |
| --- | --- |
| A, C | `skip-changelog` label (docs, fixtures) |
| B, D, E, F, G, H | `changelog/<issue>.added.md` |
| I | `skip-changelog` label |

**The lab**: tasks marked **Needs the lab** are left unticked by an unattended run, listed under "Deferred to the lab" in the PR body, and the slice still merges (`dev/guides/overnight-runs.md`). PR C and PR I are lab-only.

**Needs PR C**: PRs E and F write seams against the shapes PR C captures. An unattended run reaching PR E or F while PR C's tasks are unticked must **stop and report**, as for a product decision. It must not write the nft template, the adapter, the store mapper or fixtures from data-model.md's provisional shapes. If S1 or S4 failed (research R1, R9), stop and report too: the plan changes.

**Needs PR A**: no code task (PR B onwards) starts before PR A is merged. An unattended run finding PR A open stops and reports.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies on incomplete tasks)
- **[Story]**: US1 to US6 from spec.md
- Exact file paths in every description

---

## Phase 1: Setup and Governance (PR A)

**Purpose**: the constitution allows a second target class before any code exists (FR-033, research R14).

- [x] T001 Point `.specify/feature.json` at `specs/019-app-policy` (done with the spec commit `567f65e`). Umbrella issue #429 opened and on the project board.
- [x] T002 Write dev/adr/0006-policy-boundaries-target-class.md from dev/adr/template.md: context (spec 019, the audience's host and firewall policy, laptop-only arm64 lab), decision (research R14's four points), consequences (Principle VI redefined; VIII.5 removal path on boundaries is the previewed reconcile; the spec 013 FR-012 exception for snapl-provenance group members; Infrahub generators and checks, asyncssh, nftables, FRR lab-only in the stack), alternatives (SR Linux ACLs only; docker exec; snapl-side compiler).
- [x] T003 Amend .specify/memory/constitution.md to 3.0.0 (major: Principle VI redefined):
  - Principle VI: "one implementation per target class": network devices are SR Linux over gNMI, policy boundaries are Linux nftables over SSH; named seams gain the nft renderer and template, the nft adapter and the platform registration in the worker bootstrap; workflows and models still never name a vendor or platform;
  - Principle VIII.5: on a policy boundary, removal of undesired config happens only through a previewed, confirmed reconcile;
  - Technology Stack: Infrahub generators and checks (from this repository), asyncssh, nftables; FRR in the lab only;
  - Use Cases: "App Policy" after "Site Edge";
  - version line `3.0.0`, Last Amended with ADR-0006.
- [x] T004 [P] Update the schemas README (packages/intent/snapl_intent/schemas/README.md) note about `business_intent.yml` to say spec 019 replaces it (the file itself goes in PR F).
- [x] T005 Open PR A with `skip-changelog`. **The maintainer merges it** (constitution Governance). Not merged by an agent.

**Checkpoint**: constitution 3.0.0 on `main`.

---

## Phase 2: The Lab and Its Tooling (PR B)

**Purpose**: the app_policy lab can be brought up beside dcfabric and site_edge, so PR C can spike and capture on it. Nothing here touches intent or a seam.

### Tests (write first, verify they fail)

- [x] T006 [P] Write tests/unit/test_containerlab/test_app_policy_topology.py, a sibling of test_site_edge_topology.py:
  - lab name `app-policy`, bridge `clab-snapl-app-policy`, subnet `172.20.23.0/24`; every node's mgmt pin inside it;
  - the /24 overlaps none of 172.20.20.0/24, 172.20.21.0/24, 172.20.22.0/24;
  - nodes and data addresses of research R12 (`corp-host`, `fw-01`, `dc-leaf`, `web-01`, `api-01`, `db-01`, `api-02`); `dc-leaf` uses the same pinned SR Linux image as containerlab/dcfabric.yml; `fw-01` and hosts use the local images `snapl/fw` and `snapl/app-host`;
  - links: corp-host–fw-01, fw-01–dc-leaf, dc-leaf to each dc host;
  - every linux node mounts the lab's public key for user `snapl`; providers start their `socat` listeners in `exec` (web-01 443, api-01 and api-02 8080, db-01 5432).
- [x] T007 [P] Extend tests/unit/test_containerlab/test_topology.py's registry guard (or its equivalent) so dev/knowledge/host-resource-registry.md must list `172.20.23.0/24` / `clab-snapl-app-policy`.
- [x] T008 [P] Write tests/unit/test_containerlab/test_lab_images.py: containerlab/images/app-host/Dockerfile and containerlab/images/fw/Dockerfile exist; base images are pinned by digest; app-host installs `nftables`, `openssh-server`, `socat`, `curl`; fw is FRR-based and installs `nftables` and `openssh-server`; both create user `snapl` with key-only SSH (`PasswordAuthentication no`).
- [x] T009 [P] Extend tests/unit/test_tasks/ (the dev tasks tests):
  - `LABS` has `app_policy` with prefix `clab-app-policy-` and topology containerlab/app_policy.yml;
  - `dev.lab-images` builds both images tagged with the Dockerfile's content hash, and skips a tag that exists;
  - `dev.lab-deploy --use-case app_policy` builds images first, generates `.snapl/app_policy_id_ed25519` once (never overwrites), and after deploy runs `ssh-keyscan` against every policy node's mgmt address into `.snapl/app_policy_known_hosts`, replacing that file whole;
  - `dev.lab-deploy` for dcfabric and site_edge is unchanged.
- [x] T010 [P] Write tests/unit/test_dev_scripts/test_capture_nft_state.py for dev/scripts/capture_nft_state.py: given a node and a label, it runs `nft -j list ruleset` over SSH with the lab key and known_hosts, and writes `tests/unit/test_orchestrator/fixtures/nft_<node>_<label>.json` plus a provenance line in the fixtures README. SSH faked at its one call.

### Implementation

- [x] T011 Write containerlab/images/app-host/Dockerfile and containerlab/images/fw/Dockerfile (research R6). fw enables `net.ipv4.ip_forward`.
- [x] T012 Write containerlab/app_policy.yml and containerlab/app_policy/fw-01-frr.conf (FRR AS 65311, eBGP to dc-leaf 10.60.1.0, announces 10.60.10.0/24). Host addresses, default routes and listeners via `exec`.
- [x] T013 Register `172.20.23.0/24` / `clab-snapl-app-policy` in dev/knowledge/host-resource-registry.md.
- [x] T014 In tasks/dev.py: `LABS["app_policy"]`; `lab_images` task; key generation and `ssh-keyscan` in `lab_deploy` for `app_policy` only. Add `.snapl/app_policy_*` to .gitignore if `.snapl/` is not already ignored.
- [x] T015 Write dev/scripts/capture_nft_state.py.
- [x] T016 Add an app_policy section to containerlab/README.md: nodes, addresses, key and known_hosts files, how to rebuild images.
- [x] T017 **Needs the lab** Build both images on the Mac (`uv run invoke dev.lab-images`) and record the build time and image sizes in the PR body (spike S3, first half).
- [x] T018 **Needs the lab** `uv run invoke dev.lab-deploy --use-case app_policy` beside a running dcfabric lab: all nodes up, known_hosts written, `ssh -i … snapl@<web-01>` works, `nft list ruleset` runs inside each linux node.
- [x] T019 Add the PR B changelog fragment.

**Checkpoint**: `uv run invoke test-unit` green; the lab deploys and every policy node is reachable over key-only SSH.

---

## Phase 3: Spikes and Captures (PR C) — Needs the lab

**Purpose**: settle the four facts the plan cannot settle from a desk (research S1 to S4), and capture every device shape PRs E and F are written against (plan, Live Evidence N1 to N7). Findings go into specs/019-app-policy/spikes.md as they land; raw output under `.snapl/lab/<date>/spec019/`.

- [x] T020 **Needs the lab** S3: FRR on fw-01 peers eBGP with dc-leaf. Configure dc-leaf by hand for the spike only (interfaces, eBGP AS 65310); record `show network-instance default protocols bgp neighbor` and `vtysh -c 'show bgp summary'`. Ping corp-host → web-01 with no nft config anywhere.
- [x] T021 **Needs the lab** N1: capture the factory `nft -j list ruleset` on corp-host, web-01 and fw-01 with T015's tool. Record which tables the images ship with: these decide whether `foreign_table` needs a protected entry (data-model §4).
- [x] T022 **Needs the lab** S2 + N2: hand-write the expected ruleset of contracts §5 for db-01 and for fw-01 (from data-model §6), apply it with `nft -f -` over SSH including the `table inet snapl {}` / `delete table` / redefine idiom, twice. Capture `nft -j list ruleset` after each. Confirm: one transaction; second apply identical; rule comments `snapl|…` round-trip; set element comments `snapl` round-trip (S4).
- [x] T023 **Needs the lab** S4: on db-01, in one `nft -f`, `add element` with `comment "snapl"` and `delete element` of a commented member; add a member by hand without a comment first and confirm it survives and shows no comment in JSON. Capture as N6. **If element comments are not supported or not shown in JSON, stop and report** (research R9 fallback is a plan change).
- [x] T024 **Needs the lab** N3: from N2's converged state, insert by hand `ip saddr 10.60.21.10 tcp dport 5432 accept` into db-01's `inet snapl input` and `ip saddr 10.60.10.10 ip daddr 10.60.23.10 tcp dport 5432 accept` into fw-01's `forward`. Capture both. Run the traffic checks: web-01 → db-01:5432 delivered; corp-host → db-01:5432 still blocked (spec US2 AS6).
- [x] T025 **Needs the lab** N4: widen db-01's `orders-db` rule to `5432-5440`; separately flip db-01's input policy to accept. Capture each.
- [x] T026 **Needs the lab** N5: add a member by hand to `APP0001-orders-api` on db-01; separately add a table `inet handmade` with one rule. Capture each.
- [x] T027 **Needs the dev stack** S1: on a scratch Infrahub branch with a throwaway two-kind schema (a "service" and a "rule"), register a minimal repository from `/remote/snapl` (bind-mount the checkout read-only at `/remote/snapl` in development/docker-compose.yml's `task-worker` and `server`), with one generator and one check. Confirm, and record with screenshots: (a) the generator runs on a branch and its objects appear in the proposed-change diff; (b) the check can fail the proposed change with a message; (c) deleting the input deletes the generated object; (d) read-only vs read-write repository; (e) generator run time. **If (a) fails with every repository form, stop and report** (research R1).
- [x] T028 **Needs the dev stack** Record the exact `.infrahub.yml` keys, base classes and query-variable shape the running Infrahub version accepts, in spikes.md (contracts §9 is provisional until this lands).
- [x] T029 Commit the fixtures `tests/unit/test_orchestrator/fixtures/nft_*.json` (N1 to N6) with provenance lines in the fixtures README (node, label, nft version, image tag, date).
- [x] T030 Revert the spike-only dc-leaf config by redeploying the lab. Keep the compose bind mount from T027 (PR F uses it), with a comment naming research R1.
- [x] T031 Write specs/019-app-policy/spikes.md: S1 to S4 outcome, each "as planned" or "plan change", and update research.md where an outcome differs. Open PR C with `skip-changelog`.

**Checkpoint**: every shape PRs E and F need is a committed fixture; S1 and S4 settled.

---

## Phase 4: Compile and Guard, Pure (PR D) — US1, US3, US5, US6

**Purpose**: the business logic of the feature, as two pure functions on plain data (data-model §2). Independent of the lab; can run before PR B and C.

### Tests (write first, verify they fail)

- [x] T032 [P] [US1] [US5] Write tests/unit/test_infrahub_repo/test_compile.py against `compile_rules(snapshot)`:
  - the seed snapshot (data-model §6) yields exactly the four rules of the "Compiled" table, with `destination_group`, `source_group` and sorted `consumer_groups` as named there;
  - US5: a same-zone consumption yields only a `host` rule; a corp→dc consumption yields `host` and one `firewall` rule on fw-01; a service consumed from both zones has a firewall rule holding only the corp consumer (FR-011);
  - US5 AS3: changing the `corp→dc` row to `[host]` removes exactly the fw-01 rule and nothing else;
  - a service with no consumers yields its host rule with no consumer groups;
  - self-consumption yields a host rule only;
  - US3: removing `backoffice-client → orders-web` leaves the `orders-web` host rule with no consumers and no fw-01 rule;
  - names use the application identifier, never the human-friendly name: renaming `Orders` changes no output (FR-010).
- [x] T033 [P] [US6] Write tests/unit/test_infrahub_repo/test_guard.py against `violations(snapshot)`:
  - `backoffice-client → orders-db` yields one message naming `orders-db`, `private` and `APP0001 (Orders)`; `orders-api → orders-db` yields none (US6 AS1, AS3);
  - a host whose address is in no zone, a component split across zones, a consumption of a missing service, overlapping zones, `port_min > port_max`: one message each, naming the object;
  - the seed snapshot yields none.
- [x] T034 [P] Configure pytest so `infrahub/` is importable in tests (`pythonpath` in the root pytest config), and add tests/unit/test_infrahub_repo/__init__.py. Coverage includes `infrahub/app_policy/`.

### Implementation

- [x] T035 [US1] [US5] Write infrahub/app_policy/compile.py: `PolicySnapshot` and `RuleSpec` as frozen dataclasses or pydantic models, and `compile_rules` per data-model §2 rules 1 to 6. No Infrahub imports.
- [x] T036 [US6] Write `violations` in infrahub/app_policy/guard.py. No Infrahub imports in the function; the check class comes in PR F.
- [x] T037 Add the PR D changelog fragment.

**Checkpoint**: the policy logic is proven on plain data; nothing else exists yet.

---

## Phase 5: The Policy Boundary in the Loop, Offline (PR E) — US1, US2, US3, US4

**Purpose**: snapl can render, apply, collect and diff a policy boundary against captured shapes, with no SoT and no new workflow. **Needs PR C.**

**Decided 2026-12-19 (#440, spikes.md)**: the base rules carry `snapl|base|established` and `snapl|base|loopback`, and a firewall's `input` holds `snapl|routing|<peer>` (tcp/179 from each BGP peer). Both are protected like `snapl|management`. The db-01 and fw-01 captures (N2 to N6) were re-taken with this template.

### Tests (write first, verify they fail)

- [ ] T038 [P] [US1] Extend tests/unit/test_intent/test_models.py: `PolicyRuleIntent` port bounds and `protocol` literal; `AddressGroup.members` sorted and unique; `DesiredState` defaults `boundary_kind=None`, empty `policy_rules`, `address_groups` and `routing_peers`; `routing_peers` sorted and unique IPv4; every existing dcfabric and site_edge fixture still validates.
- [ ] T039 [P] [US1] [US2] Extend tests/unit/test_observability/test_diff.py for the nine kinds of data-model §4:
  - converged normalized state (from N2) vs desired: zero items;
  - US2: a foreign rule (N3) is one undesired item at `/policy/foreign-rule[handle=…]`; a widened port (N4) is one mismatch at `/policy/rule[service=APP0001-orders-db][consumer=APP0001-orders-api]` field `port_max` with both values (FR-025); input policy accept (N4) is a mismatch on `/policy/posture[chain=input]`;
  - FR-022: a hand member (N5) yields a `members` mismatch on the group and an undesired `/policy/group[name=…]/member[address=…]`; a foreign table (N5) is undesired;
  - `/policy/management`, `/policy/base[…]` and `/policy/routing[…]` are protected: absent from desired comparison output when present, never undesired; a missing one is a mismatch that reconcile restores;
  - a dcfabric and a site_edge report are byte-identical before and after.
- [ ] T040 [P] [US1] [US2] Write tests/unit/test_orchestrator/adapters/test_nftables.py: `normalize_nftables_state` on N1 (empty `inet snapl` → no policy keys, foreign tables per N1), N2, N3, N4, N5; comment grammar `snapl|<service>|<consumer>` parsed into keys; `snapl|base|<rule>` and `snapl|routing|<peer>` parsed into the `base` and `routing` kinds, never into `foreign-rule`; rules without a `snapl|` comment become `foreign-rule` keyed by handle; set members sorted; members without `comment "snapl"` emitted as foreign members.
- [ ] T041 [P] Write tests/unit/test_orchestrator/adapters/test_adapters.py: `drift_paths(None)` and `drift_paths("Nokia SR Linux")` equal today's `DRIFT_PATHS`; `normalize("Nokia SR Linux", …)` is `normalize_srlinux_state`; `"Linux nftables"` maps to `("ruleset",)` and `normalize_nftables_state`; an unknown platform raises `ValueError` naming it.
- [ ] T042 [P] [US1] Write tests/unit/test_executor/test_nft_renderer.py: for each seed boundary (corp-host, web-01, api-01, db-01, fw-01), the rendered script equals an expected-text fixture written from N2 (contracts §5); identical intent renders byte-identical text (FR-019); a host has no `forward` chain; fw-01's `input` holds only the base rules, the management allowance and `snapl|routing|10.60.1.0`; a host has no routing allowance; group names, rule comments and element comments as contracts §5.
- [ ] T043 [P] [US1] [US4] Write tests/unit/test_executor/test_nft_executor.py with the SSH call faked at `snapl_executor/nft/ssh.py`:
  - `apply` sends the whole script on stdin to `nft -f -` in one call; a non-zero exit is `success=False` with stderr as error; host-key mismatch is `success=False` naming the device, with no retry (FR-038);
  - `dry_run` renders and never connects;
  - `update_groups` sends only `add element`/`delete element` lines; deletes only members carrying `comment "snapl"` as read from the device; never a `rule`, `chain` or `table` line; refuses when `inet snapl` is absent;
  - `dry_run_remove` and `remove` refuse every path.
- [ ] T044 [P] Extend tests/unit/test_executor/test_executor.py: `GnmiExecutor.update_groups` returns `success=False` with the "not supported on this platform" error and never dials.
- [ ] T045 [P] Write tests/unit/test_executor/test_routing.py: `PlatformExecutor` forwards each method by `device.platform`; unknown platform is a failed result, not an exception; `apply_batch` groups by platform and returns results in input order; it is an `Executor`.
- [ ] T046 [P] [US1] Write tests/unit/test_collector/test_nft_collector.py (SSH faked): `collect` returns `data={"ruleset": …}` from N2's JSON; empty `paths` raises `ValueError`; host-key mismatch and connection refused are `success=False`; `stream_telemetry` raises `TelemetryStreamError` on first iteration.
- [ ] T047 [P] Write tests/unit/test_collector/test_routing.py: `PlatformCollector` mirrors T045.
- [ ] T048 [US1] Extend tests/unit/test_orchestrator/test_render_diff_contract.py with an `app_policy` case: render db-01's desired state, apply the rendered script's effect as captured in N2, normalize, diff: zero items. Parametrized beside dcfabric and site_edge.

### Implementation

- [ ] T049 [US1] Add `PolicyRuleIntent`, `AddressGroup` and the four `DesiredState` fields to packages/intent/snapl_intent/models.py.
- [ ] T050 [US1] [US2] Add the nine kinds to `ENTITY_FIELD_MAP` in packages/observability/snapl_observability/structural/diff.py, with `management`, `base` and `routing` in the protected set and the three `foreign_*` kinds on the undesired pass only.
- [ ] T051 [US1] [US2] Write packages/orchestrator/snapl_orchestrator/adapters/nftables.py and the platform map in adapters/__init__.py; switch activities/collector.py and activities/observability.py to `drift_paths(device.platform)` and `normalize(device.platform, data)`.
- [ ] T052 [US1] Write packages/executor/snapl_executor/nft/renderer.py and templates/app_policy/ruleset.nft.j2.
- [ ] T053 [US1] [US4] Add `update_groups` to packages/executor/snapl_executor/abc.py with the contracts §1 docstring; implement it in gnmi/executor.py (not supported); write nft/ssh.py (asyncssh, key-only, `known_hosts` enforced, env per contracts §10) and nft/executor.py.
- [ ] T054 Write packages/executor/snapl_executor/routing.py.
- [ ] T055 [US1] Write packages/collector/snapl_collector/nft/ssh.py and nft/collector.py, and packages/collector/snapl_collector/routing.py.
- [ ] T056 Add `asyncssh>=2.14` to packages/executor/pyproject.toml and packages/collector/pyproject.toml; `uv lock`; run `uv run invoke lint` (mypy and bandit included, which CI runs and local lint may not).
- [ ] T057 Add the PR E changelog fragment.

**Checkpoint**: offline, a seed boundary renders, applies (faked), collects (fixture), normalizes and diffs clean; every N3 to N5 bypass is named correctly. dcfabric and site_edge output unchanged.

---

## Phase 6: The Source of Truth (PR F) — US1, US5, US6

**Purpose**: apps, services, consumptions, zones and the standard live in Infrahub; the generator and check run there; the store builds a boundary's desired state from generated rules. **Needs PR C** (S1, T028, and N7 captured here).

**From S1 (spikes.md, research R1)**: `.infrahub.yml` goes at the repository root; PR D's `infrahub/` folder is renamed (suggested `infrahub_repo/`, with `pythonpath`, the coverage sources and `guard.py`'s import following); the generator targets one anchor object, not every service.

### Tests (write first, verify they fail)

- [ ] T058 [P] Extend tests/unit/test_intent/test_schema.py: `business_intent.yml` is gone (replace the assertion at line 58), `cmdb.yml` and `app_policy.yml` are discovered in Batch 3; readiness polls `CmdbApplication`, `CmdbComponent`, `PolicyService`, `PolicyConsumption`, `PolicyZone`, `PolicyFirewallSide`, `PolicyStandardRow`, `PolicyRule`; device roles include `server` and `firewall`.
- [ ] T059 [P] [US1] Write tests/unit/test_intent/test_app_policy_seed.py: seed/app_policy/topology.yml matches research R12 and data-model §6 (applications and ids, components, hosts with eth1 addresses, services with visibility, consumptions, zones, firewall sides with fw-01's dc side `routing_peer` 10.60.1.0, standard rows); device addresses and ASNs collide with no other use case.
- [ ] T060 [P] Extend tests/unit/test_intent/test_seed.py: section order applications → components → devices → services → consumptions → zones → firewall sides → standard; every `PolicyService` is added to the `app_policy_services` group; seeding twice is idempotent.
- [ ] T061 [P] [US1] Extend tests/unit/test_intent/test_store.py with fixtures shaped from N7 (T066): a host-class `PolicyRule` lands on every host of its provider component and on no other device, flattened to one `PolicyRuleIntent` per consumer; a firewall rule lands on its `boundary` only; `address_groups` hold every referenced group with members from the hosts' eth1 addresses; `boundary_kind` set from the device role; a firewall's `routing_peers` from its sides' `routing_peer`, hosts' empty; dcfabric and site_edge desired states unchanged.
- [ ] T062 [P] [US6] Write tests/unit/test_infrahub_repo/test_manifest.py: `.infrahub.yml` names exist as files, its classes import, its query names match `.gql` files, and its keys match what T028 recorded.

### Implementation

- [ ] T063 Delete packages/intent/snapl_intent/schemas/business_intent.yml; write schemas/cmdb.yml and schemas/app_policy.yml per data-model §1; add roles `server`, `firewall` to schemas/network_device.yml; extend readiness in infrahub/schema.py.
- [ ] T064 [US1] Write seed/app_policy/topology.yml and the seed sections in infrahub/seed.py.
- [ ] T065 [US1] [US6] Write infrahub/.infrahub.yml, infrahub/app_policy/snapshot.gql, the generator class in infrahub/app_policy/generator.py (query result → `PolicySnapshot` → `compile_rules` → `PolicyRule` objects) and the check class in guard.py (→ `violations`), per T028's recorded shapes.
- [ ] T066 **Needs the dev stack** N7: provision, seed, register the repository, run the generator; capture the snapshot query result and the `PolicyRule` query result as tests/unit/test_intent/fixtures/app_policy_*.json with provenance. Open a proposed change adding `backoffice-client → orders-api` and record its diff (screenshot under the lab folder).
- [ ] T067 [US1] Map generated rules to desired state in infrahub/store.py (research R7).
- [ ] T068 [US1] In tasks/demo.py, for `app_policy`: register `infrahub/` as a repository from `/remote/snapl` after seeding (idempotent), wait for the first generator run, and fail with a clear message if the task worker is not running.
- [ ] T069 [P] Extend tests/unit/test_tasks/ for T068: registration is skipped when the repository exists; the wait times out with a message naming the generator.
- [ ] T070 **Needs the dev stack** US6 AS1: on a branch add `backoffice-client → orders-db`; the proposed change's check fails with the T033 message and no `PolicyRule` is produced. Screenshot.
- [ ] T071 Add the PR F changelog fragment.

**Checkpoint**: `invoke demo.seed --use-case app_policy` produces four `PolicyRule`s in Infrahub; the store returns each boundary's desired state.

---

## Phase 7: Workflows and CLI (PR G) — US1, US2, US3, US4

**Purpose**: the operator paths: deploy with its guard, previewed reconcile, inventory on a schedule, telemetry that skips boundaries. **Needs PR E.**

### Tests (write first, verify they fail)

- [ ] T072 [P] [US2] Extend tests/unit/test_orchestrator/test_deploy_intent.py: on a policy boundary, a collected state with any `foreign_rule` or `foreign_member` stops the deploy with `undesired_config_present`, nothing applied, the detail naming `snapl reconcile <device>`; snapl-provenance rules no longer in intent do not stop it (US3); network devices unchanged.
- [ ] T073 [P] [US2] Write tests/unit/test_orchestrator/test_reconcile_boundary.py:
  - `PlanReconcileWorkflow` never calls `apply_config`, `update_groups` or `remove_config`; `removes` holds every undesired item inside `inet snapl` (rules and members), never foreign tables or the management rule; `restores` holds missing and mismatched items; the fingerprint changes when the collected state or the rendered desired state changes, and only then;
  - `ReconcileBoundaryWorkflow` runs as `deploy-intent-{device_id}`; a second start while it runs is refused (`write_in_flight`); a fresh plan with a different fingerprint ends `plan_changed` with nothing applied (FR-037); otherwise one `apply_config`, then a verifying scan, `ok` when clean, `verify_failed` when not;
  - the audit trail records the steps and a `policy_removed` payload of removed `(service, consumer_group)` pairs (FR-020).
  Use `start_local` where cancel or close behaviour matters (memory: time-skipping caveats).
- [ ] T074 [P] [US4] Write tests/unit/test_orchestrator/test_inventory_sync.py:
  - a boundary with no `inet snapl` gets a full deploy (`deployed_new`, FR-021); one whose groups differ gets `update_groups` (`groups_updated`); otherwise `unchanged`;
  - a boundary whose `deploy-intent-{id}` is running is `skipped_busy` and retried next run (FR-037);
  - it never calls `apply_config` on a device that already has `inet snapl`, never calls `remove_config`, and records nothing in snapl's audit trail (FR-022 as clarified).
- [ ] T075 [P] Extend tests/unit/test_orchestrator/test_removal_never_scheduled.py: no schedule starts `ReconcileBoundaryWorkflow` or `PlanReconcileWorkflow`; the only workflow the inventory schedule starts is `InventorySyncWorkflow`.
- [ ] T076 [P] [US4] Extend the schedules tests (tests/unit/test_orchestrator/test_schedules.py or equivalent): `inventory-sync-app_policy` is created by `demo.up --use-case app_policy` with the interval from `SNAPL_INVENTORY_INTERVAL` (default 2 min); an interval above 5 min is refused (FR-023); no inventory schedule for dcfabric or site_edge; the drift schedule for app_policy is report-only and remediate is refused (FR-029).
- [ ] T077 [P] Extend tests/unit/test_orchestrator/test_telemetry_runner.py and test_worker_run.py: the runner skips devices whose platform is not in the streaming set (FR-034); the worker registers both platforms in the routers, the three new workflows and the `update_groups` activity; the env docstring lists the SSH variables.
- [ ] T078 [P] [US2] Extend tests/unit/test_presentation/test_cli.py:
  - `snapl reconcile db-01` on a boundary prints the preview and prompts; "n" writes nothing; "y" starts `ReconcileBoundaryWorkflow` with the plan's fingerprint;
  - `--yes` confirms without a prompt; no TTY and no `--yes` prints the preview, writes nothing, exits `not_confirmed` (FR-028);
  - a use-case reconcile partitions: network devices as today, boundaries through the preview;
  - `plan_changed` and `write_in_flight` print why and what to run next;
  - `snapl deploy` on `undesired_config_present` prints the reason and `snapl reconcile <device>` and exits non-zero.
- [ ] T079 [P] [US2] Extend tests/unit/test_presentation/test_render.py: the preview lists removes then restores, each with its path, and `--json` carries the plan.

### Implementation

- [ ] T080 Add `ReconcilePlan`, `ReconcileBoundaryRequest`, `ReconcileBoundaryResult`, `InventorySyncResult` and the new reasons (`undesired_config_present`, `plan_changed`, `write_in_flight`, `not_confirmed`) to packages/orchestrator/snapl_orchestrator/models.py.
- [ ] T081 [US4] Add the `update_groups` activity to activities/executor.py (recorded as a configure call, as `apply_config` is).
- [ ] T082 [US2] [US3] Add the boundary guard to workflows/deploy_intent.py (a workflow patch, so running histories replay).
- [ ] T083 [US2] Write workflows/reconcile_boundary.py.
- [ ] T084 [US4] Write workflows/inventory_sync.py and the `inventory-sync-<use case>` schedule in schedules.py; create it in tasks/demo.py for app_policy.
- [ ] T085 Restrict telemetry/runner.py to streaming platforms; wire routers, workflows, activities and SSH env in worker/run.py.
- [ ] T086 [US2] Add the preview and confirmation to packages/presentation/snapl_presentation/cli.py and render.py.
- [ ] T087 [US4] Add `demo.inventory` to tasks/demo.py (`--add/--remove <host> --component APP0001/orders-api`): creates or deletes the host device with its eth1 address if needed, and sets component membership via the Infrahub API. Test first in tests/unit/test_tasks/.
- [ ] T088 Add `demo.traffic` to tasks/demo.py: the matrix of data-model §6 plus the US2 pairs, `nc -z -w 2` over `docker exec`, printing delivered/blocked per pair and writing the run under `.snapl/test-runs/`. Test first in tests/unit/test_tasks/.
- [ ] T089 Add the PR G changelog fragment.

**Checkpoint**: offline, every operator path is tested; the worker starts with both target classes registered.

---

## Phase 8: Live Tests Written and Docs (PR H)

- [ ] T090 [P] [US1] Write tests/e2e/test_app_policy.py::test_publish_consume_deploy: deploy, scan clean (SC-001), traffic matrix (SC-002), deploy again unchanged (US1 AS5).
- [ ] T091 [P] [US2] In the same file, test_bypass_reconcile: the db-01 insert of T024, traffic delivered, scan names the foreign rule, `snapl reconcile db-01 --yes`, scan clean, traffic blocked (SC-003); the fw-01 insert, blocked throughout (US2 AS6); the widened port named by service and consumer (SC-004). Finalizer redeploys.
- [ ] T092 [P] [US3] test_consumer_stops: delete the consumption through the Infrahub API on main (the e2e cannot merge a proposed change), wait for the generator, deploy, traffic blocked, no rule for it on any boundary, audit `policy_removed` names it (SC-006). Finalizer restores the consumption.
- [ ] T093 [P] [US4] test_inventory_membership: `demo.inventory --add api-02`, wait one interval, api-02 → db-01:5432 delivered and web-01 → api-02:8080 delivered, rules on existing boundaries unchanged (SC-007); a member added by hand survives the interval and is reported; `--remove`, wait, traffic blocked.
- [ ] T094 [P] Extend tests/e2e/test_demo_arc.py (or its site_edge sibling) with dcfabric and site_edge scans clean after this feature (SC-010).
- [ ] T095 Add the app_policy scenario to docs/demo-scenarios.md: quickstart §2 to §6, and the known limitations of quickstart.md (FR-036), in "claim only what is demonstrated" terms.
- [ ] T096 Update quickstart.md to the commands as built; README's use cases to "dcfabric, site_edge and app_policy", marked "pending the live run" until T106.
- [ ] T097 Add the PR H changelog fragment.

---

## Phase 9: The Live Run (PR I) — Needs the lab

Each task's raw output goes under `.snapl/lab/<date>/spec019/`. Write each result into specs/019-app-policy/evidence.md as it lands. Pause the app_policy schedules around hand changes and resume after, as in spec 013's run.

- [ ] T098 **Needs the lab** [US1] `uv run invoke demo.up --use-case app_policy` with dcfabric up. Four `PolicyRule`s in Infrahub; deploy; scan clean (SC-001); `demo.traffic` matrix (SC-002); deploy again, unchanged (US1 AS5).
- [ ] T099 **Needs the lab** [US2] `uv run invoke test-e2e --select test_bypass_reconcile` (SC-003, SC-004, SC-009). Record the preview output and the scan lines.
- [ ] T100 **Needs the lab** [US3] `--select test_consumer_stops` (SC-006); also run US3 by hand through a proposed change in the UI and screenshot the diff (SC-005).
- [ ] T101 **Needs the lab** [US4] `--select test_inventory_membership` (SC-007); record the time from the inventory change to membership on db-01.
- [ ] T102 **Needs the lab** [US5] Change the `corp→dc` row to `[host]` on a branch; screenshot the proposed change showing only the fw-01 rule removed (US5 AS3, SC-008). Close it unmerged.
- [ ] T103 **Needs the lab** [US6] Repeat T070 on the full lab; screenshot.
- [ ] T104 **Needs the lab** N8 + N10: dcfabric and site_edge scans clean (SC-010); recreate web-01 without a re-scan and confirm scan and deploy report it errored for its host key (FR-038), then re-scan keys.
- [ ] T105 **Needs the lab** Dashboard and status: `snapl status --use-case app_policy` and `snapl dashboard --use-case app_policy` show drift named by service and consumer with no new view (FR-035); dc-leaf health present, boundaries absent from health (FR-034).
- [ ] T106 **Needs the lab** Mark spec.md "Shipped <date>" with "Met" pointers on SC-001 to SC-011. Drop "pending the live run". Add the CLAUDE.md "Recent Changes" entry by hand (not the agent-context script; plan, Agent Context Update) and the AGENTS.md use-case line.
- [ ] T107 **Needs the lab** Tick every task; close the umbrella issue #429 with PR I (`Closes #429` in PR I's body).
- [ ] T108 Save a memory note for anything the live run taught that the repo does not record (e.g. nft or Infrahub generator gotchas), linked to `snapl-spec-019-app-policy-decisions`.

---

## Dependencies & Execution Order

- **PR A** first, merged by the maintainer. Nothing else starts before it.
- **PR B** and **PR D** are independent of each other: B is the lab, D is pure logic. Either order; D is the first overnight-able code.
- **PR C** needs PR B (the lab and capture tool). Lab and dev stack only.
- **PR E** needs PR C's fixtures (N1 to N6) and S4's outcome.
- **PR F** needs PR C's S1 outcome and T028, and PR D (the generator calls `compile_rules`).
- **PR G** needs PR E (the executor method, the adapter, the kinds). It can go beside PR F.
- **PR H** needs E, F and G for the tests to be meaningful; it runs nothing live.
- **PR I** needs everything. Lab only.
- **Within each phase**: tests first and seen failing, then the implementation, then the checkpoint.

## Story → Task Map

| Story | Offline tasks | Live check |
| --- | --- | --- |
| US1 publish, consume, deploy (P1) | T032, T035, T038 to T043, T046, T048 to T055, T059, T061, T064, T065, T067, T068 | T098 |
| US2 hand-made exception, previewed reconcile (P1) | T039, T040, T050, T051, T072, T073, T078, T079, T082, T083, T086 | T099 |
| US3 consumer stops (P2) | T032, T072, T082, T092 | T100 |
| US4 inventory changes membership (P2) | T043, T053, T074, T076, T081, T084, T087, T093 | T101 |
| US5 placement follows the standard (P2) | T032, T035 | T102 |
| US6 private service guard (P3) | T033, T036, T062, T065, T070 | T103 |

## Parallel Opportunities

- PR B and PR D side by side.
- PR B: T006 to T010 are separate test files.
- PR E: T038 to T047 are separate test files; implementation follows the layers (model, field map, adapter, renderer, executor, collector, routers).
- PR F: T058 to T062.
- PR G: T072 to T079.
- PR H: T090 to T094.

## Implementation Strategy

1. **Maintainer**: PR A (ADR + constitution).
2. **Overnight-able**: PR D (pure compile and guard) and PR B (lab files and tasks, with T017 and T018 deferred to the lab).
3. **One lab session**: PR C. S1 and S4 first: they are the two outcomes that can change the plan. If either fails, stop and decide with the maintainer before PR E or F.
4. **Overnight-able again**: PR E, then PR G; PR F's offline tasks beside them (T066 and T070 deferred).
5. **One lab session**: PR I, the whole feature live, then the evidence, then the post.

**MVP**: US1 and US2 (PRs D, E, F, G plus T098 and T099) are the demo moment on their own: one declared service lands on host and firewall, and a hand-made bypass is named and removed after a preview. US3 to US6 make the claim complete.
