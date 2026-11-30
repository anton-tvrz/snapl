# Spec 008: Live Captures C1 to C7 and C10

**Run**: 2026-11-30, 10:30 to 10:36 UTC, origin/main at `9ee8069`. The site_edge lab ran beside dcfabric: `site-edge-01` and `carrier-a` on SR Linux v26.3.1-410 (7220 IXR-D2), and the four network-multitool hosts. All eight routers answered gNMI.
**Answers**: research R1, R2, R9, R10 and R18's open questions, the capture list in R16, and the removal paths for C11 (contracts C-8). The fixtures are in `tests/unit/test_orchestrator/fixtures/`, listed in its README. Raw output, traffic logs and the scripts used are under `.snapl/lab/2026-11-30/spec008-captures/` in the maintainer's checkout.

## How

The rule was configured by hand with `dev/scripts/site_edge_capture.cli`, one candidate per router piped into `sr_cli`, and committed as written apart from one missing line (see C10). Each hand change ran from the rule as that file writes it. Each capture is a `GnmiCollector.collect(device, ["/acl"])` with `statistics` pruned. Traffic is `ping -c 3 -W 1` from a host over `docker exec`. `office-host`, whose port carries no ACL, is the control.

| Moment | ot-host → historian | ot-host → wan-host | office-host → both |
| --- | --- | --- | --- |
| rule applied | 3/3 | **0/3** | 3/3, 3/3 |
| entry 20 deleted (C3) | 3/3 | **3/3** | |
| entry 5 accept inserted (C4) | | **3/3** | |
| entry 20 flipped to accept (C5) | | **3/3** | |
| entry 20 merged back to drop (C5) | 3/3 | **0/3** | |
| OT binding removed (C6) | | **3/3** | |
| also bound on `ethernet-1/2.0` (C6) | | 0/3 | **0/3, 0/3** |

## C1: the factory baseline

**One factory filter, `cpm`, in the same `acl-filter` list as the rule, and no bindings under `/acl`.**

- A dcfabric leaf and a freshly deployed `site-edge-01` return the same `/acl`, apart from a commit timestamp under `datapath-programming`. Top-level keys: `acl-filter`, `datapath-programming`, `egress-mac-filtering`, `policers`. There is no `interface` list until something is bound.
- `acl-filter` holds `cpm` twice, `type ipv4` (50 entries) and `type ipv6` (56 entries). It is running config (`info acl` shows it), not state.
- `cpm` is applied outside `/acl`, at `system control-plane-traffic input acl acl-filter cpm type ipv4` (and `ipv6`).

**Decided (R9)**:
- `acl_entry` protects the filter name `cpm`. It shares the list, so it is not excluded by shape. Like `mgmt0`, it keeps the device reachable. Only its IPv4 half reaches the diff, since the adapter normalizes IPv4 filters only.
- `acl_binding` protects nothing. The only factory binding lives under `/system`, which the binding's path template never matches.
- **Design consequence for PR E**: `_is_protected` in `structural/diff.py` matches one-field keys only. `acl_entry`'s key is `(acl_name, sequence)`, so protecting `cpm` means matching the key's first field, the filter name. That is a small extension, not a new mechanism.
- On dcfabric, `/acl` holds only `cpm`, so with it protected, collecting `/acl` adds no drift there (SC-005).

## C2: the rule as SR Linux holds it

**R1's filter path is right. Its binding path is not: there is no `interfaces` container.**

- Entries: `/acl/acl-filter[name=ot-ingress][type=ipv4]/entry[sequence-id=N]`, as R1 recalled. Each has `description`, `match/ipv4/source-ip/prefix`, `match/ipv4/destination-ip/prefix` and `action`.
- Bindings: `/acl/interface[interface-id=ethernet-1/3.0]`, holding `interface-ref {interface: ethernet-1/3, subinterface: 0}` and `input/acl-filter[name=ot-ingress][type=ipv4]` (an empty object). R1 recalled `/acl/interfaces/interface[...]`. The CLI file had `acl interface` right.
- `action` comes back as `{"log": false, "drop": {}}` (or `accept`). `log` is a default the device adds: a config-only GET returns `{"drop": {}}`. The adapter names the case present and ignores `log`.
- `0.0.0.0/0` is kept as written, on both prefixes. R2's explicit "any" stands, so every in-place weakening is a value change.
- The filter also gains `subinterface-specific: disabled`, a device default.
- `ixr-d2` accepted the whole config in one commit.

## C10: does the dataplane enforce it? (decision gate)

**Yes.** With the rule applied, OT reaches the historian and not wan-host, while office reaches both. US5 stays in the first cut on `ixr-d2`.

- **Implicit default: accept.** With entry 20 deleted, OT reaches wan-host. The explicit deny is what blocks, so deleting it by hand really opens the path, which is the demo's US2.
- `ot-ingress` keeps no per-entry counters (`statistics-per-entry` is off; only `cpm` turns it on), so the drop is shown by traffic and the control, not by a counter.
- **eBGP needed one more line**: `network-instance default protocols bgp admin-state enable` on both routers. Without it the session stayed `active`. The CLI file now has it. snapl's `bgp.j2` already renders it, so no seam changes. With it, the session established and exchanged two prefixes each way.
- **Policy shape (R18)**:
  - Each side exports its own subnets: an exact-match prefix-set, a policy accepting it, default reject (`export-site`, `export-carrier`).
  - Each side imports everything: a policy with default accept and no statements (`accept-all`).
  - Both fit the existing `routing_policy` kind with no new field: `accept_prefixes` plus `default_action`, and `default_action: accept` with no prefixes.
  - The CLI file sets the policies on the BGP group, where snapl renders them per neighbour, and names the prefix-set apart from the policy. Neither changes the forwarding. PR F seeds them in snapl's shape.

## C3: entry 20 deleted

**The entry simply disappears from the GET.** Entry 10 and the binding are untouched. A drift item reads desired values against `None`.

## C4: an accept inserted at sequence 5

**A new list entry in the same filter, ahead of the deny.** With source and destination `0.0.0.0/0` it bypasses entry 20: OT reaches wan-host. It reads as an undesired `acl_entry`, keyed `(ot-ingress, 5)`.

## C5: action flipped, then merged back

**A merge heals it; R10's fallback is not needed.**

- `set … entry 20 action accept` replaces the case: the GET shows `{"log": false, "accept": {}}`, no `drop`.
- A gNMI Set `update` at `/` of `{"acl": {"acl-filter": [{"name": "ot-ingress", "type": "ipv4", "entry": [{entry 20 with "action": {"drop": {}}}]}]}}`, as `GnmiExecutor` sends a merge, was accepted. The GET then shows `drop` alone, never both cases, and OT is blocked from wan-host again.
- The `accept+drop` normalization stays as a guard, but this device does not produce it.

## C6: binding removed, and an extra binding

- `delete / acl interface ethernet-1/3.0` removes the whole binding entry. `interface` is then absent from `/acl`, the filter stays, and OT reaches wan-host.
- Binding `ot-ingress` on `ethernet-1/2.0` as well adds a second `acl/interface` entry beside the OT one, which is unchanged. It cuts office off from both subnets: office traffic matches only the final drop. An undesired binding is an outage, not just a finding.

## C7: the ACL in the Source of Truth (dev stack)

**Run**: 2026-11-30, PR F's branch against the dev-stack Infrahub already holding the dcfabric seed. Output is under `.snapl/lab/2026-11-30/spec008-c7/` in the maintainer's checkout.

**Additive, as planned.** `invoke demo.seed --use-case site_edge` provisioned `network_acl.yml` (`changed=True`, 11 schema files) and seeded 2 devices, 34 records. A second run changed nothing in the schema and created nothing (`devices_updated=2`, 34 records). dcfabric's desired state read the same before and after, apart from its two new ACL fields, which are empty.

- **Before provisioning**, the new store read failed every device with "Unable to find the schema 'SecurityAccessList'". The store now reads that as no lists and logs a warning (data-model §1).
- **IPNetwork** values come back as `ipaddress.IPv4Network`; `sequence` as `int`; `action` as `str`.
- **`ingress_acl`**: set, it carries the list's id and resolves its peer (`ot-ingress`). Unset, it has `id` None and `.peer` raises `ValueError`. The store fixtures follow both shapes.
- **Interface roles (R20)**: the live `InterfacePhysical.role` choices are the base list merged with the extension's (`upstream`, `peering`, `lag`, `cust`, `core` beside `fabric`, `loopback`, `management`, `access`), and `upstream` is stored. No `wan` choice is needed.
- Read back through the store and rendered through PR E's templates, site-edge-01's payload carries `ot-ingress` with both entries and the binding on `ethernet-1/3.0`, as C2 holds it; carrier-a's has no `acl`.

## C11 removal paths (recorded, nothing removed)

A config GET of each exact path found the entity, and a GET of `entry[sequence-id=6]` (absent) came back empty:

| Entity | Path |
| --- | --- |
| inserted entry (C4) | `/acl/acl-filter[name=ot-ingress][type=ipv4]/entry[sequence-id=5]` |
| extra binding (C6), whole entity | `/acl/interface[interface-id=ethernet-1/2.0]` |
| extra binding (C6), the filter reference only | `/acl/interface[interface-id=ethernet-1/2.0]/input/acl-filter[name=ot-ingress][type=ipv4]` |

**For PR G**: spec 013 FR-014 deletes whole entities, and C6 shows an operator's `delete` takes the whole `acl/interface` entry. So the binding's delete shape should be `/acl/interface[interface-id=K]`, not the filter reference that contracts C-8 named. Deleting only the reference would leave an `interface-ref` behind. C11 itself, the device's response to each delete, is below.

### C11: the deletes, sent

**Run**: 2026-11-30, PR G's branch against the site_edge lab with the rule applied as in C2. Output is under `.snapl/lab/2026-11-30/spec008-c11/` in the maintainer's checkout.

- Entry 5 (C4's values) and the `ethernet-1/2.0` binding (C6's) were put back with one gNMI Set `update` at `/`.
- `GnmiExecutor.remove`, built with the worker's protected set (`removal_protected_names()`), sent both paths as one Set of deletes. The guard admitted both. The device answered one `DELETE` per path (`tests/unit/test_executor/fixtures/remove_response_site_edge_01_acl_entry_and_binding.json`).
- A config GET afterwards matched the one before: `ot-ingress` holds entries 10 and 20, bound on `ethernet-1/3.0` only. Deleting the whole binding left no `interface-ref` behind.
- No traffic was sent; the traffic arc with `snapl remove` is T067 and T078.
