# Quickstart: Site Edge — A Segmentation Rule as Intent

**Feature**: 008-site-edge
**Date**: 2026-10-28, updated 2026-12-05 to the commands as built (PR H)

> **Built, and pending the live run (PR I).** Every command below exists. The `sr_cli` hand changes were run on SR Linux 26.3.1 while taking captures C3 to C6 (`captures.md`), and are written here as they worked. The `snapl` steps are what the e2e arcs run (`tests/e2e/test_site_edge_arc.py`), not yet run end to end on the lab.
>
> `snapl deploy`, `reconcile` and `remove` find a device by name within one use case, `dcfabric` unless told otherwise, so every site edge command names `--use-case site_edge`.

## Prerequisites

- `uv sync --all-groups`
- The dev stack and a worker, as for dcfabric (see `docs/demo-scenarios.md`, "One-time setup")
- Lab credentials: `admin` / `NokiaSrl1!` <!-- pragma: allowlist secret -->

## Unit tests (no infrastructure)

```bash
uv run invoke test-unit
uv run pytest tests/unit/test_observability/test_diff.py tests/unit/test_orchestrator/test_render_diff_contract.py -m unit -v
```

## Bring up the site_edge lab and Source of Truth

```bash
uv run invoke demo.up --use-case site_edge   # deps -> site_edge lab -> provision + seed -> schedule -> preflight
uv run invoke orchestrator.start             # own terminal
```

The preflight must list `site-edge-01` (`172.20.22.11`) and `carrier-a` (`172.20.22.21`) as reachable on gNMI. The site_edge lab runs on its own management network (`172.20.22.0/24`), so it can run alongside dcfabric, and its seed is additive: it changes no dcfabric record (capture C7). On a Source of Truth that has not been provisioned since the ACL schema landed, run `uv run invoke demo.seed --use-case site_edge` once: until then the store reads every device with no ACLs and logs a warning. `demo.up` also creates the use case's report-only drift schedule (spec 009). The worker streams telemetry for both use cases (FR-019): `snapl status --use-case site_edge` shows both devices healthy once converged.

## Demo arc: a deny rule removed by hand (User Story 2)

```bash
# 1. Converge first — never induce drift on an unconverged lab
snapl deploy site-edge-01 --use-case site_edge
snapl deploy carrier-a --use-case site_edge
snapl scan --use-case site_edge                 # expect: clean, exit 0

# 2. Someone removes the deny by hand (syntax run on the lab, captures.md C3)
docker exec clab-site-edge-site-edge-01 sr_cli -ec \
  'delete / acl acl-filter ot-ingress type ipv4 entry 20'

# 3. snapl sees it
snapl scan --use-case site_edge                 # expect: site-edge-01 drifted, exit 2
#    .../acl-filter[name=ot-ingress][type=ipv4]/entry[sequence-id=20]/action  desired=drop  actual=None
#    (and source_prefix, destination_prefix and description, each against None)

# 4. Heal and confirm
snapl reconcile site-edge-01 --use-case site_edge --yes
snapl scan --use-case site_edge                 # expect: clean, exit 0
```

## Other hand changes (User Stories 3 and 4)

Run each from a converged lab.

| Change (`sr_cli -ec '...'`, run on the lab: captures.md C3 to C6) | Expected scan | After `snapl reconcile site-edge-01 --use-case site_edge --yes` |
| --- | --- | --- |
| `set / acl acl-filter ot-ingress type ipv4 entry 20 action accept` | `entry 20 / action` desired `drop`, actual `accept` | clean |
| `set / acl acl-filter ot-ingress type ipv4 entry 10 match ipv4 destination-ip prefix 10.50.0.0/16` | `entry 10 / destination_prefix` both values | clean |
| `delete / acl interface ethernet-1/3.0` | binding on `ethernet-1/3.0` missing | clean |
| `set / acl acl-filter ot-ingress type ipv4 entry 5 action accept`, then its `match ipv4 source-ip prefix` and `destination-ip prefix` (`0.0.0.0/0`) in the same candidate | `entry 5` reported **undesired** | **still reported**: reconcile never deletes, and its result lists the paths it left. Remove it below. |
| `set / acl interface ethernet-1/2.0 interface-ref interface ethernet-1/2`, `… interface-ref subinterface 0` and `… input acl-filter ot-ingress type ipv4`, in one candidate | binding on `ethernet-1/2.0` reported **undesired** | **still reported**. Remove it below. |

## Removing an inserted permit (User Story 4, FR-016)

```bash
snapl remove site-edge-01 --use-case site_edge           # preview: one delete per undesired entry or binding, nothing written
snapl remove site-edge-01 --use-case site_edge --apply   # confirm; one Set, then a verifying scan
snapl scan --use-case site_edge                 # expect: clean, exit 0; entries 10 and 20 and the OT binding untouched
```

## Traffic checks (User Story 5, SC-008)

```bash
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.10.10   # historian: delivered
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # wan-host: blocked
uv run invoke test-e2e --select site_edge_traffic                # the whole sequence, recorded under .snapl/test-runs/
```

The e2e test repeats the blocked check with the deny removed by hand (delivered), after reconcile (blocked), with a permit inserted (delivered) and after `snapl remove --apply` (blocked). Each outcome is a property in the run's `junit.xml`. A finalizer writes the seeded rule back by hand whichever step fails.

## The e2e arcs (PR I runs them)

```bash
uv run invoke test-e2e --select site_edge        # both site edge files: the arcs (US1 to US4) and the traffic test
uv run invoke test-e2e --select demo_arc         # dcfabric's arc alone, with SC-005's "0 items, none under /acl"
uv run invoke test-e2e                           # everything: needs both labs up
```

Start the site edge arcs from a freshly deployed lab (`uv run invoke dev.lab-deploy --use-case site_edge`): config left from earlier hand changes would read as drift.

## Regression check on dcfabric (SC-005)

```bash
uv run invoke demo.up                           # dcfabric (default)
snapl scan --use-case dcfabric                  # expect: 6 clean, 0 items — ACL collection adds nothing
```

## Capturing fixtures (implementers)

```bash
export SRLINUX_PASSWORD='NokiaSrl1!'  # pragma: allowlist secret
uv run python dev/scripts/capture_srlinux_acl_state.py --node 172.20.22.11 --case applied
# cases: baseline | applied | deny-deleted | permit-inserted | action-flipped | action-flipped-applied | binding-removed | binding-moved
```

Each run writes `tests/unit/test_orchestrator/fixtures/srlinux_v26_3_1_acl_<case>.json`. Record its provenance in that directory's README. The PR body states which captures were run and what was observed (Principle III).
