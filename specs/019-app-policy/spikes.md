# Spikes and Captures: App Policy

**Feature**: 019-app-policy | **Date**: 2026-12-17 | **Tasks**: T020 to T031 (PR C) | **Research**: [research.md](research.md)

Run on the Mac (Apple Silicon, OrbStack) against the `app-policy` lab deployed by PR B, and the dev stack. Raw output: `.snapl/lab/2026-12-17/spec019/` in the main checkout (git-ignored). Fixtures: `tests/unit/test_orchestrator/fixtures/nft_*.json`, one provenance line each in that folder's README.

| Spike | Outcome |
| --- | --- |
| S1: generator and check on a proposed-change branch, local-path repository | (a), (b), (d), (e) as planned; **three plan changes** (layout, module name, generator target); (c) only with one whole-area target |
| S2: one-transaction replace, idempotent re-apply, comments round-trip | as planned, with two plan changes for PR E (below), both adopted 2026-12-19 |
| S3: FRR on fw-01 peers eBGP with SR Linux; images run under OrbStack | as planned |
| S4: set-element comments in `nft -j`; add and delete in one `nft -f` | as planned |

## S3: the lab routes (T020)

dc-leaf configured by hand for the spike only (interfaces e1-1 to e1-5 in `default`, eBGP AS 65310, an accept-all policy `spike-019-all`); T030 redeploys the lab to remove it.

- The session to fw-01 (AS 65311) is `established` on both sides. fw-01 learns the four dc host /24s; dc-leaf learns `10.60.10.0/24`.
- With no nft config anywhere: corp-host → web-01 ping 0% loss, path `10.60.10.1 → 10.60.1.0 → 10.60.21.10`, tcp/443 open; web-01 → db-01 tcp/5432 open.
- Lab plumbing note: `vtysh` on fw-01 warns that `/etc/frr/vtysh.conf` is missing and reports a processing failure on `frr.conf`; bgpd runs the config regardless.

## N1: factory rulesets (T021)

corp-host, web-01 (nft 1.1.5) and fw-01 (nft 1.1.3) each ship with one table, `ip nat`: Docker's embedded DNS (`DOCKER_OUTPUT`, `DOCKER_POSTROUTING`, and the `OUTPUT`/`POSTROUTING` nat hooks, six rules for `127.0.0.11:53`). **For PR E**: `ip nat` is on every node from the start, so the adapter must treat it as known and never report it as a `foreign_table`.

## S2 and N2: the ruleset of contracts §5 (T022)

db-01 (host) and fw-01 (firewall) given the expected ruleset of data-model §6 with the `table inet snapl {}` / `delete table` / redefine idiom, each applied twice.

- **Accepted as written**, set names with hyphens included (`APP0001-orders-api`).
- **One transaction**: a script whose second command fails in the kernel (`delete table inet snapl` then `delete table inet nosuchtable`) changes nothing; `inet snapl` survives with the same handles. A syntax error is refused before anything is sent.
- **Idempotent**: the second apply yields the same JSON **except the table handle**, which changes on every replace (6 → 7). Rule handles are per table and repeat (4 to 7). The adapter must never compare a table handle.
- **Comments round-trip**: rule comments `snapl|management`, `snapl|APP0001-orders-db|APP0001-orders-api`; set elements as `{"elem": {"val": "10.60.22.10", "comment": "snapl"}}`.
- **Ports**: `tcp dport 5432-5432` reads back as the scalar `5432`; a real range as `{"range": [5432, 5440]}`. The adapter normalizes both to (min, max).
- **Traffic, db-01**: api-01 → 5432 delivered; web-01, corp-host, api-02 blocked. **fw-01**: corp-host → web-01:443 delivered; corp-host → api-01:8080 and db-01:5432 blocked; web-01 → api-01:8080 delivered (dc-to-dc never reaches fw-01).
- **Plan change 1, base rules need a comment.** `ct state established,related accept` and `iifname "lo" accept` carry no comment, so they read exactly like a hand-added rule (N3). Contracts §5 says "a rule without a `snapl|` comment is by definition not from intent". PR E's template should comment them (for example `snapl|base`) and the field map treat them as protected, like `snapl|management`.
- **Plan change 2 (question), a firewall's routing protocol.** fw-01's `input` keeps only the management allowance. BGP to dc-leaf survives a `clear bgp *` because fw-01 opens the session (local port ephemeral, remote 179), so replies are `established`; a session opened by dc-leaf would be dropped. Either the protected set on a firewall gains `tcp dport 179` from its BGP peer, or this is documented as a lab property. A product call for PR E.

## S4 and N6: group membership without touching hand-added members (T023)

On db-01, a member added by hand first (`10.60.24.10`, no comment), then in one `nft -f`: `add element … { 10.60.22.11 comment "snapl" }` and `delete element … { 10.60.22.10 }`. Result: `[{"elem": {"val": "10.60.22.11", "comment": "snapl"}}, "10.60.24.10"]`. The commented member was replaced, the hand-added one survived, and **an element without a comment is a bare string** in JSON: that shape is the `foreign_member` signal (data-model §4).

## N3 to N5: hand-made changes (T024 to T026)

| Fixture | Change | Notes |
| --- | --- | --- |
| `nft_db-01_hand-accept` | `insert rule inet snapl input ip saddr 10.60.21.10 tcp dport 5432 accept` | no comment; web-01 → db-01:5432 delivered |
| `nft_fw-01_hand-accept` | `insert rule inet snapl forward ip saddr 10.60.10.10 ip daddr 10.60.23.10 tcp dport 5432 accept` | corp-host → db-01:5432 **still blocked** by db-01's host rule (US2 AS6) |
| `nft_db-01_widened-port` | the orders-db rule replaced with `5432-5440`, comment kept | the drift is in a commented rule |
| `nft_db-01_posture-accept` | `chain inet snapl input { policy accept; }` | |
| `nft_db-01_hand-member` | `add element inet snapl APP0001-orders-api { 10.60.24.10 }` | bare string beside the commented member |
| `nft_db-01_foreign-table` | `table inet handmade` with `tcp dport 5432 accept` at `priority filter - 10` | web-01 → db-01:5432 **still blocked** |

A hand-made table cannot widen access: its accept ends only its own chain, and snapl's drop on the same hook still applies. It can narrow access. So the only hand-made widening is inside `inet snapl`, which is what reconcile removes (US2).

## Decided 2026-12-19: base rules and the routing allowance

Both S2 plan changes were adopted (#440). Raw output: `.snapl/lab/2026-12-19/spec019/` in the main checkout.

- **Base rules** carry `snapl|base|established` (first in every base chain) and `snapl|base|loopback` (in `input`), and are protected. A rule without a `snapl|` comment now always means "not from intent".
- **Routing allowance.** A firewall's `input` holds `ip saddr <peer> tcp dport 179 accept comment "snapl|routing|<peer>"` for each BGP peer, protected like management. App policy owns the data plane (`forward` on a firewall, service rules on a host); management (eth0) and the control plane (BGP) are the protected set. The peer comes from the Source of Truth as `PolicyFirewallSide.routing_peer` (data-model §1), because snapl does not read FRR's config.
- **Proof on the lab.** dc-leaf given the S3 BGP config again, and fw-01 set to `neighbor 10.60.1.0 passive`, so only dc-leaf can open the session. Under the old ruleset, after `clear bgp *`, the session stayed `Active` for 60 s (`bgp-old-template.txt`). After the new ruleset was applied it was established within 45 s (`bgp-new-template.txt`). Passive was then removed; the session re-established.
- **Captures re-taken.** The nine db-01 and fw-01 fixtures (N2 to N6) were captured again with the amended template and the same hand changes, so PR E's tests read what it renders. Handles are unchanged (the orders-db rule is still handle 7). The factory captures (N1) and the traffic notes above, from 2026-12-17, still hold: comments do not change matching.

## S1: an Infrahub generator and check from this checkout (T027)

Infrahub 1.8.1, SDK 1.19.0 (worker and snapl alike). The checkout is bind-mounted read-only at `/remote/snapl` in `server` and `task-worker` (development/docker-compose.yml, kept for PR F). A throwaway git branch `spike-019-s1` held a root `.infrahub.yml`, one generator (one `SpikeRule` per enabled `SpikeService`, targets group `spike_services`, parameter `name: name__value`) and one check (fails on a port above 9000). A throwaway schema and data lived on the Infrahub branch `spike-019-s1` only; the proposed change `spike-019-s1 → main` was never merged; all of it was deleted afterwards.

- **Repository**: a `CoreReadOnlyRepository` with `location: /remote/snapl`, `ref: spike-019-s1`, created on the Infrahub branch, imported its queries, generator and check **into that branch only** in 11 s. No safe.directory or ownership problem reading the bind-mounted `.git`. A read-only repository imports into the branch it is created on, so PR F registers it on `main`: branches made later inherit the definitions.
- **(a) as planned.** On opening the proposed change, the generator validator ran (queued → completed in about 11 s for three targets) and the three rules appeared on the branch. After a diff refresh they are in the proposed change's diff as `ADDED SpikeRule` beside the inputs: FR-012 holds.
- **(b) as planned.** With a service at port 9999 the check validator concludes `failure` with the message `service gamma uses port 9999, above 9000 (spike guard)`.
- **Re-runs are not automatic.** Changing data on the branch did not re-run the pipeline within 35 s; "run check" (`CoreProposedChangeRunCheck`, the UI's re-run) did, and re-ran the generator too. quickstart.md should say so.
- **(c) plan change 3: one whole-area target.** The SDK deletes what a generator run no longer produces only when that run produces at least one object (`infrahub_sdk/query_groups.py`, `update_group`: `if not members: return`), and only within that target's tracking group. Observed: a disabled service's rule survived its re-run (the run produced nothing); a deleted service's rule, tracking group and generator instance all survived (no run at all). So PR F runs the generator on **one anchor target** with one query for the whole policy area: every run produces the full rule set (at least one host rule per service), and any rule it stops producing is deleted (US3, FR-013). Per-service targets would leave stale rules.
- **(d) as planned.** A read-only repository suffices; nothing needs Infrahub to write to git.
- **(e)** about 11 s per proposed-change generator run on three targets, well inside the 2-minute inventory interval (research R9).
- **Plan change 4, the config is at the repository root.** Infrahub reads only `<repo root>/.infrahub.yml` (or `.yaml`) (`infrahub/git/integrator.py`), so `infrahub/.infrahub.yml` (research R1, contracts §9) is never found. PR F puts `.infrahub.yml` at the root of snapl, with `file_path`s into the folder.
- **Plan change 5, the folder cannot be called `infrahub`.** Infrahub imports `<folder>/app_policy/generator.py` as module `<folder>.app_policy.generator` with only the repo root on `sys.path`. With PR D's folder name that is `infrahub.app_policy.generator`, which resolves to Infrahub's own package: `ModuleImportError: No module named 'infrahub.app_policy'` (reproduced with the worker's own `import_module`; `spike_repo/spike/generator.py` imports fine). PR F renames `infrahub/` (suggested `infrahub_repo/`, matching `tests/unit/test_infrahub_repo/`) and makes `guard.py` import `compile` relatively, since `app_policy` is not on Infrahub's path.
- **Stack note**: during the spike the Prefect task manager (`snapl-task-manager-1`, up 4 weeks, no memory limit, restart policy `no`) was OOM-killed while the restarted worker's flows ran, and Infrahub's repository connectivity RPC failed until it was started again. Started by hand; healthy since.

## Repository config as accepted (T028)

SDK 1.19.0 `InfrahubRepositoryConfig` (`infrahub_sdk/schema/repository.py`), the shape contracts §9 should use:

```yaml
queries:
  - name: <query name>            # matches the query's own name
    file_path: <path from repo root>.gql
generator_definitions:
  - name: <definition name>
    file_path: <path from repo root>.py
    query: <query name>
    targets: <CoreStandardGroup name>
    class_name: <class>            # default "Generator"
    parameters: {<query variable>: <attribute path on the target, e.g. name__value>}
    # optional: convert_query_response, execute_in_proposed_change, execute_after_merge
check_definitions:
  - name: <definition name>
    file_path: <path from repo root>.py
    class_name: <class>            # default "Check"
    # optional: targets, parameters
```

Base classes: `infrahub_sdk.generator.InfrahubGenerator` with `async def generate(self, data: dict) -> None`, creating objects through `self.client` (tracked; `save(allow_upsert=True)`); `infrahub_sdk.checks.InfrahubCheck` with a `query = "<query name>"` class attribute and `def validate(self, data: dict) -> None`, failing through `self.log_error(message=...)`. Query variables are supplied from `parameters`, one value per target.
