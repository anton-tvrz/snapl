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

## `nft_*.json` (spec 019)

`nft -j list ruleset` from the app_policy lab, captured over SSH by `dev/scripts/capture_nft_state.py`. What each one shows, and why: `specs/019-app-policy/spikes.md` (N1 to N6).

- `nft_corp-host_factory.json`: corp-host (172.20.23.31), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-17; no hand change
- `nft_web-01_factory.json`: web-01 (172.20.23.41), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-17; no hand change
- `nft_fw-01_factory.json`: fw-01 (172.20.23.11), nft 1.1.3, image `snapl/fw:d430e9cdf94e`, captured 2026-12-17; no hand change
- `nft_db-01_converged.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `table inet snapl {}; delete table inet snapl; table inet snapl {; set APP0001-orders-api { type ipv4_addr; flags interval; elements = { 10.60.22.10 comment "snapl" } }; set APP0001-orders-db { type ipv4_addr; flags interval; elements = { 10.60.23.10 comment "snapl" } }; chain input {; type filter hook input priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; iifname "lo" accept comment "snapl|base|loopback"; iifname "eth0" accept comment "snapl|management"; ip saddr @APP0001-orders-api ip daddr @APP0001-orders-db tcp dport 5432-5432 accept comment "snapl|APP0001-orders-db|APP0001-orders-api"; }; }`
- `nft_db-01_converged-reapply.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `table inet snapl {}; delete table inet snapl; table inet snapl {; set APP0001-orders-api { type ipv4_addr; flags interval; elements = { 10.60.22.10 comment "snapl" } }; set APP0001-orders-db { type ipv4_addr; flags interval; elements = { 10.60.23.10 comment "snapl" } }; chain input {; type filter hook input priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; iifname "lo" accept comment "snapl|base|loopback"; iifname "eth0" accept comment "snapl|management"; ip saddr @APP0001-orders-api ip daddr @APP0001-orders-db tcp dport 5432-5432 accept comment "snapl|APP0001-orders-db|APP0001-orders-api"; }; }`
- `nft_fw-01_converged.json`: fw-01 (172.20.23.11), nft 1.1.3, image `snapl/fw:d430e9cdf94e`, captured 2026-12-19; after `table inet snapl {}; delete table inet snapl; table inet snapl {; set APP0002-backoffice-client { type ipv4_addr; flags interval; elements = { 10.60.10.10 comment "snapl" } }; set APP0001-orders-web { type ipv4_addr; flags interval; elements = { 10.60.21.10 comment "snapl" } }; chain input {; type filter hook input priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; iifname "lo" accept comment "snapl|base|loopback"; iifname "eth0" accept comment "snapl|management"; ip saddr 10.60.1.0 tcp dport 179 accept comment "snapl|routing|10.60.1.0"; }; chain forward {; type filter hook forward priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; ip saddr @APP0002-backoffice-client ip daddr @APP0001-orders-web tcp dport 443-443 accept comment "snapl|APP0001-orders-web|APP0002-backoffice-client"; }; }`
- `nft_fw-01_converged-reapply.json`: fw-01 (172.20.23.11), nft 1.1.3, image `snapl/fw:d430e9cdf94e`, captured 2026-12-19; after `table inet snapl {}; delete table inet snapl; table inet snapl {; set APP0002-backoffice-client { type ipv4_addr; flags interval; elements = { 10.60.10.10 comment "snapl" } }; set APP0001-orders-web { type ipv4_addr; flags interval; elements = { 10.60.21.10 comment "snapl" } }; chain input {; type filter hook input priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; iifname "lo" accept comment "snapl|base|loopback"; iifname "eth0" accept comment "snapl|management"; ip saddr 10.60.1.0 tcp dport 179 accept comment "snapl|routing|10.60.1.0"; }; chain forward {; type filter hook forward priority filter; policy drop;; ct state established,related accept comment "snapl|base|established"; ip saddr @APP0002-backoffice-client ip daddr @APP0001-orders-web tcp dport 443-443 accept comment "snapl|APP0001-orders-web|APP0002-backoffice-client"; }; }`
- `nft_db-01_group-update.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; a member `10.60.24.10` added by hand first, then in one `nft -f`: `add element inet snapl APP0001-orders-api { 10.60.22.11 comment "snapl" }; delete element inet snapl APP0001-orders-api { 10.60.22.10 }`
- `nft_db-01_hand-accept.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `insert rule inet snapl input ip saddr 10.60.21.10 tcp dport 5432 accept`
- `nft_fw-01_hand-accept.json`: fw-01 (172.20.23.11), nft 1.1.3, image `snapl/fw:d430e9cdf94e`, captured 2026-12-19; after `insert rule inet snapl forward ip saddr 10.60.10.10 ip daddr 10.60.23.10 tcp dport 5432 accept`
- `nft_db-01_widened-port.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `replace rule inet snapl input handle 7 ip saddr @APP0001-orders-api ip daddr @APP0001-orders-db tcp dport 5432-5440 accept comment "snapl|APP0001-orders-db|APP0001-orders-api"`
- `nft_db-01_posture-accept.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `chain inet snapl input { policy accept; }`
- `nft_db-01_hand-member.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `add element inet snapl APP0001-orders-api { 10.60.24.10 }`
- `nft_db-01_foreign-table.json`: db-01 (172.20.23.43), nft 1.1.5, image `snapl/app-host:07962216abed`, captured 2026-12-19; after `table inet handmade {; chain input {; type filter hook input priority filter - 10; policy accept;; tcp dport 5432 accept; }; }`
