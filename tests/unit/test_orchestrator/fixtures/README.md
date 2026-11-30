# Orchestrator test fixtures

## `srlinux_spine01_collected.json`

Real `GnmiCollector.collect(device, DRIFT_PATHS)` output captured from a live
dcfabric lab node (`clab-dcfabric-spine-01`, Nokia SR Linux, `ghcr.io/nokia/srlinux:latest` as it
stood on 2026-07-10, before the lab image was pinned in #122), after applying a representative spine config via the real
`GnmiExecutor` (two fabric interfaces with /31 IPs, one eBGP underlay neighbor).

It is the exact shape the collector produces in production — keyed by the
requested gNMI paths (`/interface`, `/network-instance[name=default]/protocols/bgp`,
`/system`) with raw SR Linux `json_ietf` values (module-prefixed container keys,
`admin-state`, `subinterface[].ipv4.address[].ip-prefix`, etc.).

Volumetric, adapter-irrelevant subtrees were pruned to keep the fixture small
(per-interface `statistics`/`traffic-rate`, the full `/system` feature tree);
every field the adapter reads is preserved verbatim as the device returned it.
Regenerate with `dev/scripts/capture_srlinux_state.py` against a running lab.

## `srlinux_v26_3_1_description_only_port.json`

Real `GnmiCollector.collect(device, ["/interface"])` output from `clab-dcfabric-spine-01` on
SR Linux **v26.3.1** (`ghcr.io/nokia/srlinux:26.3.1`), captured 2026-10-28 for #122. It contains two ports:

- `ethernet-1/7`, given only `description hand-added-by-operator` by hand. The device reports `mtu: 9232`
  on it although nobody set one: its default, added once a port carries any config.
- `ethernet-1/8`, untouched, for contrast. It reports no mtu.

Only the same volumetric subtrees as above were pruned (`statistics`, `traffic-rate`, ...); every field the
adapter reads is verbatim. It pins the rule that a device-default value does not read as hand-added config.

## `srlinux_v26_3_1_acl_*.json` (spec 008, captures C1 to C6)

Real `GnmiCollector.collect(device, ["/acl"])` output from SR Linux **v26.3.1-410** (`ghcr.io/nokia/srlinux:26.3.1`,
chassis 7220 IXR-D2), captured on 2026-11-30 by `dev/scripts/capture_srlinux_acl_state.py` for #419. Only `statistics`
subtrees were pruned. Everything else is verbatim, including the factory `cpm` filters (ipv4 and ipv6, 106 entries
between them), `policers`, `datapath-programming` (a commit timestamp) and each entry's `tcam-entries` (TCAM usage,
fixed by the config, not by traffic). `specs/008-site-edge/captures.md` says what each one settled.

The rule was configured by hand on `site-edge-01` with `dev/scripts/site_edge_capture.cli`, never by snapl. Each case
after `applied` started from the rule as that file writes it, re-applied by deleting the filter and both bindings and
setting them again in one commit.

| Fixture | Node | Hand change before the GET |
| --- | --- | --- |
| `…_acl_dcfabric_leaf_baseline.json` | dcfabric `leaf-01` (172.20.21.13), as the lab runs it | none: a fabric node's factory `/acl` |
| `…_acl_baseline.json` | `site-edge-01` (172.20.22.11), freshly deployed | none: identical to the leaf's apart from the `datapath-programming` timestamp |
| `…_acl_applied.json` | `site-edge-01` | the site-edge-01 block of `site_edge_capture.cli`: filter `ot-ingress` (entries 10 and 20) bound on input to `ethernet-1/3.0` |
| `…_acl_deny-deleted.json` | `site-edge-01` | `delete / acl acl-filter ot-ingress type ipv4 entry 20` |
| `…_acl_permit-inserted.json` | `site-edge-01` | entry 5: description `temporary vendor access`, source and destination `0.0.0.0/0`, action `accept` (four `set` lines, one commit) |
| `…_acl_action-flipped.json` | `site-edge-01` | `set / acl acl-filter ot-ingress type ipv4 entry 20 action accept` |
| `…_acl_action-flipped-applied.json` | `site-edge-01` | after the flip, a gNMI Set `update` at `/` of entry 20 with action `drop`, as `GnmiExecutor` sends a merge |
| `…_acl_binding-removed.json` | `site-edge-01` | `delete / acl interface ethernet-1/3.0` |
| `…_acl_binding-moved.json` | `site-edge-01` | `ot-ingress` also bound on input to `ethernet-1/2.0` (three `set` lines, one commit); the OT binding stays |
