# Contracts: App Policy

**Feature**: 019-app-policy | **Date**: 2026-12-16

Every contract this feature adds or changes, and the test that pins it. Additive unless marked **changed**.

## 1. Executor ABC: **changed** (one new abstract method)

```python
@abstractmethod
async def update_groups(self, desired: DesiredState) -> ApplyResult:
    """Bring only the device's address-group membership in line with ``desired`` (spec 019 FR-021, FR-022).

    Adds members ``desired`` holds and the device lacks; deletes members that carry snapl's
    provenance and ``desired`` no longer holds; never touches members without that provenance,
    rules, chains, posture or the management allowance. One transaction on the device.
    An implementation whose platform has no address groups returns success=False with error set.

    Raises:
        ValueError: desired is None (programming error).
    """
```

| Implementation | Behaviour | Pinned by |
| --- | --- | --- |
| `GnmiExecutor` | `success=False`, error `"update_groups is not supported on this platform"`; never dials | `test_executor.py` |
| `NftExecutor` | one `nft -f -` with `add element` / `delete element`; refuses if `inet snapl` is absent (caller deploys instead) | `test_nft_executor.py` |
| `PlatformExecutor` | forwards by `desired.device.platform` | `test_routing.py` |

Both nft implementations run `nft` as `sudo -n nft ...` over SSH as `SNAPL_SSH_USER`: the lab's user may run `/usr/sbin/nft` as root and nothing else (PR B, `containerlab/images/common/sudoers`).

Every other ABC method keeps its contract. For `NftExecutor`: `apply` is the atomic full replace (research R4); `dry_run` renders the script without connecting; `dry_run_remove` and `remove` refuse every path (`snapl remove` does not cover policy boundaries in this feature; the confirmed reconcile is the removal path).

## 2. Collector: no ABC change

`NftCollector.collect(device, paths)` ignores `paths` beyond validating it is non-empty and returns `data={"ruleset": <nft -j list ruleset>}`. `get_running_config` is the same call. `collect_batch` is concurrent. `stream_telemetry` raises `TelemetryStreamError("no telemetry on this platform")` immediately; the runner never calls it (research R13). Pinned by `test_nft_collector.py`, `test_routing.py`.

## 3. Platform routing (new, in Executor and Collector)

```python
PlatformExecutor(by_platform: Mapping[str, Executor])   # is an Executor
PlatformCollector(by_platform: Mapping[str, Collector]) # is a Collector
```

- Unknown platform: a failed result (`success=False`, error names the platform), never an exception (the Executor error contract).
- `apply_batch` / `collect_batch` group by platform and merge per-device results in input order.
- Registration happens only in `worker/run.py` (`"Nokia SR Linux"`, `"Linux nftables"`).

## 4. Orchestrator adapters: platform → (paths, normalize)

`snapl_orchestrator/adapters/__init__.py`:

```python
def drift_paths(platform: str | None) -> tuple[str, ...]
def normalize(platform: str | None, data: dict[str, Any]) -> dict[str, Any]
```

`None` and `"Nokia SR Linux"` map to today's `DRIFT_PATHS` / `normalize_srlinux_state` (no behaviour change for dcfabric and site_edge). `"Linux nftables"` maps to `("ruleset",)` / `normalize_nftables_state`. `collect_drift_state` and `detect_drift` call these instead of importing `srlinux` directly. Pinned by `test_adapters.py` and the existing `test_render_diff_contract.py`, parametrized with an `app_policy` case.

## 5. nftables ruleset on a boundary (device contract)

The renderer (`snapl_executor/nft/renderer.py`, template `templates/app_policy/ruleset.nft.j2`) produces, for a host:

```nft
table inet snapl {}
delete table inet snapl
table inet snapl {
  set APP0001-orders-web { type ipv4_addr; flags interval; elements = { 10.60.21.10 comment "snapl" } }
  set APP0001-orders-api { type ipv4_addr; flags interval; elements = { 10.60.22.10 comment "snapl" } }
  chain input {
    type filter hook input priority filter; policy drop;
    ct state established,related accept comment "snapl|base|established"
    iifname "lo" accept comment "snapl|base|loopback"
    iifname "eth0" accept comment "snapl|management"
    ip saddr @APP0001-orders-web ip daddr @APP0001-orders-api tcp dport 8080-8080 accept comment "snapl|APP0001-orders-api|APP0001-orders-web"
  }
}
```

A firewall adds `chain forward` (hook forward, policy drop), starting with `snapl|base|established`, then the rules. Its `input` keeps only the base rules, the management allowance and, for each routing peer (data-model §3), `ip saddr <peer> tcp dport 179 accept comment "snapl|routing|<peer>"`. Rule comment grammar: `snapl|<service>|<consumer group>`; the protected rules are `snapl|management`, `snapl|base|established`, `snapl|base|loopback` and `snapl|routing|<peer>`. A service key always starts `APP`, so it never reads as `base` or `routing`. Element comment: `snapl`. Byte-identical rendering for identical intent (idempotency, FR-019). Pinned by `test_nft_renderer.py` against the expected text of each seed boundary, and by capture N2 (research S2) for acceptance by the device.

## 6. DesiredState: additive

`boundary_kind`, `policy_rules`, `address_groups` (data-model §3). All default empty; every existing fixture and model test stays valid. Pinned by `test_models.py`.

## 7. Workflows (new)

| Workflow | Input → Output | Writes | Started by |
| --- | --- | --- | --- |
| `PlanReconcileWorkflow` | `device_id` → `ReconcilePlan` | never | `snapl reconcile` (policy boundaries) |
| `ReconcileBoundaryWorkflow` | `ReconcileBoundaryRequest` → `ReconcileBoundaryResult` | full replace, after fingerprint re-check | `snapl reconcile` after confirmation |
| `InventorySyncWorkflow` | `use_case` → `InventorySyncResult` | `update_groups`, or full deploy for a new host | Temporal schedule `inventory-sync-<use case>` only |

Workflow ids: every write to a boundary runs as `deploy-intent-{device_id}` (research R11). `InventorySyncWorkflow` starts a per-device child with that id and maps "already started" to `skipped_busy`. `test_removal_never_scheduled.py` gains: no schedule starts `ReconcileBoundaryWorkflow`; `InventorySyncWorkflow` never calls `apply_config` on a device that already has `inet snapl` and never calls `remove_config`.

`DeployIntentWorkflow` **changed** for policy boundaries only: after intent, it collects and refuses with reason `undesired_config_present` when the boundary holds rules or members without snapl provenance, naming `snapl reconcile <device>` (research R10). Network devices: unchanged. Pinned by `test_deploy_intent.py`.

## 8. CLI

| Command | Change |
| --- | --- |
| `snapl reconcile [--use-case U \| <device>...] [--yes]` | Policy boundaries: plan → print preview (removes, restores) → prompt; `--yes` confirms; no TTY and no `--yes` → prints the preview, writes nothing, exit code `not_confirmed`. Network devices: unchanged. |
| `snapl deploy` | On `undesired_config_present`: prints the reason and `snapl reconcile <device>`; exit code non-zero. |
| `snapl scan`, `snapl status`, `snapl dashboard` | No change in code; drift paths carry service and consumer (FR-035). |

Pinned by `test_cli.py` and `test_render.py`.

## 9. Infrahub repository (`.infrahub.yml` at the repository root)

Confirmed against Infrahub 1.8.1 / SDK 1.19.0 by spike S1 (T028, [spikes.md](../spikes.md)). Paths are from the repository root; the folder is not `infrahub/` (Infrahub's own package name shadows it).

```yaml
generator_definitions:
  - name: app_policy_rules
    file_path: infrahub_repo/app_policy/generator.py
    class_name: AppPolicyRules
    query: app_policy_snapshot
    targets: app_policy_area            # CoreStandardGroup holding ONE anchor object (chosen in PR F)
    parameters: {}                      # the query reads the whole policy area
    convert_query_response: false
check_definitions:
  - name: app_policy_guard
    file_path: infrahub_repo/app_policy/guard.py
    class_name: AppPolicyGuard          # its query is the class attribute `query = "app_policy_snapshot"`
queries:
  - name: app_policy_snapshot
    file_path: infrahub_repo/app_policy/snapshot.gql
```

Pinned by `test_infrahub_repo_manifest.py` (files exist, classes import, query names match) and by `test_compile.py` / `test_guard.py`.

## 10. Environment

| Variable | Used by | Default |
| --- | --- | --- |
| `SNAPL_SSH_USER` | NftExecutor, NftCollector | `snapl` |
| `SNAPL_SSH_KEY` | NftExecutor, NftCollector | `.snapl/app_policy_id_ed25519` |
| `SNAPL_SSH_KNOWN_HOSTS` | NftExecutor, NftCollector | `.snapl/app_policy_known_hosts` |
| `SNAPL_INVENTORY_INTERVAL` | `demo.up` schedule creation | `2m` (must be ≤ 5m, FR-023) |
