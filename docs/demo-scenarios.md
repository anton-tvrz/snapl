# snapl Demo Scenarios

Repeatable, demo-ready walkthroughs of the closed NAF loop: **Intent → Deploy → Collect → Verify → Observe → Reconcile**, with a durable audit trail under everything.

Each scenario states its preconditions, the exact steps, what you should see, and what to put on screen in the Temporal Web UI. They are ordered as a narrative — run top to bottom for a full demo, or cherry-pick.

> **Only scenarios 5 and 8 work without the lab** — cancellation resolves before any device call has to succeed, and the audit log is read from SQLite. Every other scenario asserts a successful deploy or a real drift reading, including scenario 4, whose "1/2 succeeded" needs the one real device to actually reconcile. Bring the fabric up.

---

## One-time setup

```bash
# 1. Dependencies
uv sync --all-groups

# 2. Environment — the committed defaults work as-is
cp development/.env.example development/.env

# 3. Everything else: compose stack + SR Linux fabric + seeded SoT + preflight
uv run invoke demo.up
```

`demo.up` is `dev.deps` → `dev.lab-deploy` → `demo.seed` → `demo.check`. Each is
runnable on its own; all are idempotent, so re-run any of them freely. It ends
by printing a preflight report — do not start demoing until every line is `ok`:

```
Demo preflight:
  [ok] temporal reachable — localhost:18033
  [ok] source of truth reachable — http://localhost:18000
  [ok] 'dcfabric' seeded — 6 devices
  [ok] gnmi spine-01 — 172.20.21.11:57400
  ...
All 9 checks passed — ready to demo.
```

Start the worker in its own terminal (leave it visible — its log narrates every demo):

```bash
uv run invoke orchestrator.start
```

### Ports and credentials

Everything below assumes the **committed defaults**: Infrahub on `18000`, Temporal
on `18033` (Web UI `18034`), SR Linux gNMI on `57400` with `admin` / `NokiaSrl1!`.
Those are what a clean checkout gets, and `development/.env.example` sets them.

If you offset the host ports to run alongside another project's stack, set
`INFRAHUB_ADDRESS` and `TEMPORAL_HOST` in `development/.env` to match — the
worker and the demo tasks both read them, and `demo.check` will tell you if
they disagree with what is actually listening.

Device dial targets come from the SoT (`lab_node_name`, seeded as each node's
static `172.20.21.x` address) — nothing to configure, and nothing to patch by
hand. See `containerlab/README.md` for the addressing rationale.

Every scenario below is a `snapl` command. The CLI resolves device names, wires
the Temporal client correctly, and maps outcomes onto a uniform exit code:

| code | meaning |
| --- | --- |
| 0 | ran, found nothing wrong |
| 1 | operational error — unreachable dependency, bad input, failed workflow |
| 2 | ran fine, **found drift** |

Add `--json` to any command to get the same result as machine-readable stdout.

---

## Scenario 1 — Closed-loop deploy (happy path)

**Story:** "We declare intent in the Source of Truth; snapl makes it real and *proves* it took effect — deploy isn't done until the device's running config verifies clean."

```bash
snapl deploy spine-01
```

**Expect:** `True succeeded 0:00:0X`. The worker log shows the four activities in order: `fetch_desired_state → apply_config → collect_drift_state → detect_drift`.

**Temporal UI:** open the `deploy-intent-…` workflow → Event History. Every activity, retry, input and output payload is durably recorded — this history *is* the deploy receipt.

Then bring the remaining five devices up to intent, so the fabric starts the
next scenario clean:

```bash
snapl reconcile --use-case dcfabric --drifted --yes
```

**Expect:** `5/5 succeeded`. A freshly deployed lab boots on its startup config
and has never had intent pushed to it, so until this runs *every* device is
legitimately drifted and Scenario 2 would report `6 drifted` rather than the
one device you break by hand. Skip this only if the fabric is already
converged from an earlier run.

---

## Scenario 2 — Fabric-wide drift detection

**Story:** "Someone changes a device by hand. snapl doesn't just notice *that* something changed — it names the exact config paths."

1. Make an out-of-band change on one device:

```bash
docker exec clab-dcfabric-spine-01 sr_cli -ec \
  'set / interface ethernet-1/1 admin-state disable'
```

`sr_cli -ec` enters candidate mode, applies and commits in one shot. (Passing
`"enter candidate; ...; commit now"` as a single quoted argument does *not*
work — sr_cli parses it as one command and rejects it with `Unknown token
'interface'`.)

2. Scan the whole use case:

```bash
snapl scan --use-case dcfabric   # exits 2 when drift is found
```

**Expect:** `6 devices: 5 clean, 1 drifted, 0 errored`, and the offending path
named exactly:

```
spine-01 — drifted
path                                     desired  actual
  /interface[name=ethernet-1/1]/enabled  True     False
```

The drift is reported against the intent model's `enabled` field rather than
the device's native `admin-state` leaf — the diff is structural, against
desired state, not a config-text comparison.

**Temporal UI:** one ScanDrift workflow fanned out activities for all six devices in parallel.

---

## Scenario 3 — Self-healing (reconcile back to clean)

**Story:** "Detection without remediation is a dashboard. snapl closes the loop — and each repair is itself a full verified deploy."

```bash
snapl reconcile spine-01 --yes
# or, without naming names:
snapl reconcile --use-case dcfabric --drifted --yes
```

**Expect:** `1/1 succeeded, 0 failed, 0 skipped`. Re-run the Scenario 2 scan: `6 clean, 0 drifted` — the loop is closed.

**Temporal UI:** the Reconcile workflow spawned a **child** DeployIntent workflow per device — point out the parent/child link.

---

## Scenario 4 — A device vanishes from the SoT (skip, not fail)

**Story:** "Operational reality: the reconcile list can be stale. A device that no longer exists in the SoT is *skipped* with an audit note — not falsely reported as a failure." (Behaviour fixed in [#15](https://github.com/anton-tvrz/snapl/issues/15); hardened in [#66](https://github.com/anton-tvrz/snapl/issues/66).)

The CLI catches this one earlier than the workflow does — a name that is not in
the SoT is refused before any workflow starts:

```bash
snapl deploy ghost
# error: no device named 'ghost' in the Source of Truth
#   Known devices: leaf-01, leaf-02, leaf-03, leaf-04, spine-01, spine-02
```

That is the better operator experience, but it means the *workflow's* skip
semantics are no longer reachable from the CLI. They still matter for API
callers holding a stale device id, and they are covered by
`tests/unit/test_orchestrator/test_workflow_reconcile_devices.py`
(`test_missing_device_is_skipped`) — worth showing on screen if the question
comes up, alongside the duplicate-id and in-flight-collision cases hardened in
#66 and #35.

---

## Scenario 5 — Operator cancels an in-flight workflow

**Story:** "An operator can pull the cord at any time, and the audit log shows the cancellation as a first-class event — not a mystery gap." (Behaviour fixed in [#16](https://github.com/anton-tvrz/snapl/issues/16).)

```bash
snapl deploy leaf-02
# ...then Ctrl-C. The CLI says the workflow keeps running; cancel it for real
# from the Temporal Web UI, or leave it and watch it finish.
```

**Expect:** `False cancelled`, and Scenario 8's audit query for this workflow shows a `workflow_cancelled` event. (Cancelling a *Reconcile* propagates to its child deploys and re-raises — the workflow shows as Cancelled in the UI, with the audit event still recorded first.)

---

## Scenario 6 — Failure isolation in a scan

**Story:** "One broken device must not blind you to the other five."

1. Stop one node: `docker stop clab-dcfabric-leaf-04`
2. Run the Scenario 2 scan.

**Expect:** `6 devices: 5 clean, 0 drifted, 1 errored` — the unreachable device lands in `errored` with the collect failure message in its report; every other device was still evaluated.

3. Restore it: `docker start clab-dcfabric-leaf-04`

---

## Scenario 7 — Durability: kill the worker mid-flight

**Story:** "This is why the orchestrator is Temporal and not a script: the workflow survives the death of the thing executing it."

1. Start a deploy (Scenario 1) and immediately `Ctrl-C` the worker terminal.
2. The workflow in the Temporal UI stays **Running** — nothing is lost, it's waiting for a worker.
3. Restart: `uv run invoke orchestrator.start`.

**Expect:** the workflow resumes exactly where it stopped (already-completed activities are *not* re-executed — show the Event History) and runs to `succeeded`.

---

## Scenario 8 — The audit trail

**Story:** "Every demo above left a durable, queryable record — per workflow and per device, across workflow types."

```bash
snapl audit --workflow deploy-intent-<device-id>
snapl audit --device spine-01
```

**Expect:** the deploy reads as a story — `workflow_started`, four `activity_completed`, `workflow_terminated outcome=success`; the cancelled workflow from Scenario 5 ends in `workflow_cancelled` instead. The per-device query aggregates deploys, scans and reconciles that touched the device.

---

## Scenario 9 — The loop closes itself (scheduled scans, opt-in self-healing)

**Story:** "Nobody runs a scan. snapl watches the fabric on a schedule, reports
what drifted, and — only when an operator explicitly says so — heals it."

`demo.up` already created a report-only schedule. Shorten it for the stage, and
look at it:

```bash
snapl schedule create --every 1m      # changes only the interval
snapl schedule show
```

**Expect:** `response report`, `state active`, next runs one minute apart. In
the Temporal UI, **Schedules → drift-response-dcfabric** shows the same.

Break something by hand, then wait — do **not** run `snapl scan`:

```bash
docker exec clab-dcfabric-spine-01 sr_cli -ec 'set / interface ethernet-1/1 admin-state disable'
snapl schedule trigger                # or just wait a minute
snapl schedule show
```

**Expect:** a recent run reading `6 devices: 5 clean, 1 drifted, 0 errored   wrote: no`.
Report mode found it and wrote nothing. `snapl audit --device spine-01` shows
the scheduled scan's finding under workflow `drift-response-dcfabric-<time>-scan`,
and `snapl audit --workflow drift-response-dcfabric-<time>` shows the run's
`drift_response` summary, attributed to `schedule:drift-response-dcfabric`.

Now opt in to self-healing. The prompt says exactly what is being authorized:

```bash
snapl schedule mode remediate         # answer y
snapl schedule trigger --yes
snapl schedule show                   # wrote: 1 device (1 ok, 0 failed)
snapl scan                            # 6 clean — nobody ran reconcile
snapl audit --device spine-01         # drift_response decision=remediated, then the deploy
```

**Temporal UI:** the scheduled run has a child `ScanDrift` and a child
`ReconcileDevices`, which has the per-device `DeployIntent`.

A schedule reports undesired config and never removes it, in any mode. Add some, and watch it stay:

```bash
docker exec clab-dcfabric-spine-01 sr_cli -ec 'set / interface ethernet-1/7 description hand-added'
snapl schedule trigger --yes
snapl audit --device spine-01         # decision undesired_only — no DeployIntent started
```

The scan reports two items: the description, and `enabled: True`. Creating an interface entry also enables the port. Neither the schedule nor a reconcile removes them. An operator does, when you're done (Scenario 15):

```bash
snapl remove spine-01                 # the preview: one delete, the whole interface entry
snapl remove spine-01 --apply         # confirm, remove, verify
```

Pause before planned hand work, and switch back afterwards:

```bash
snapl schedule pause --reason "maintenance: spine-01 optics"
snapl schedule resume
snapl schedule mode report
snapl audit --workflow drift-response-dcfabric   # every policy change, with who made it
```

---

## Scenario 10 — Watch the loop (the dashboard)

**Story:** "Everything the CLI shows, on one page that keeps itself current."

```bash
uv run snapl dashboard            # http://127.0.0.1:18030, in its own terminal
```

Open the page, then run beats 1 to 3 of the demo arc in another terminal.

Build the page once with `uv run invoke dashboard.build` (Node 22.12 or later). Without it, the dashboard serves the plain page of spec 010, which shows the same facts as tables, and the points below read the same there.

**Point at:**
- The four numbers at the top: devices in sync, open drifts, the latest repair from scan to scan, and the runs of the last 24 hours with the failures named. Each one links to the panel with its detail. A number the page can't know is said in words, never shown as zero.
- The fabric: spines above leaves, with the links intent declares. Each device's drift state has its own shape and glyph, not just a colour. Select a device for its detail. With none selected, the ring next to it gives the share of devices in sync, and the devices that differ are listed below it, most paths first.
- Devices: each device's drift state and its direction. A few seconds after `snapl scan`, the device you changed by hand shows `undesired` or `missing`, with the exact paths and the command that fixes it: `snapl reconcile` for what is missing, `snapl remove` for what intent never asked for. The page shows the command to copy and never runs it. After a removal, the device's drawer shows the latest preview and the run list shows who confirmed the removal, what it deleted and whether the scan after agrees.
- Recent runs: the deploy, scan and reconcile appear as each finishes, with its trigger (`operator` or `schedule`) and a link to the Temporal Web UI.
- Schedule: the report-only schedule that `demo.up` created, its next run, and who paused it, if anyone did.
- Last 24 hours: a chart of scans, the most drifted devices, deploys and scheduled repairs per hour. Failures are hatched and repairs outlined, so nothing depends on colour. An hour with no scans is left empty, and "Show the table" gives every number.
- The source strip: stop the worker or Temporal, and the strip names what is down and what to run. Only the views that depend on that source change.

**Expect:** the page keeps loading whatever is down. `curl -s localhost:18030/api/v1/overview | jq` returns the data the page shows.

The dashboard is local and read-only, and has no authentication, so keep it on 127.0.0.1.

---

## Scenario 11 — How long did it take? (measured metrics)

**Story:** "Every deploy and scan leaves a timing behind, and the dashboard charts it."

Prometheus starts with the stack (`demo.up`). Keep the worker and `snapl dashboard` running, and open the dashboard's Metrics section with the range at 1 h. The range is a toolbar that stays on screen while the history and the metrics scroll. Each panel leads with its latest value, and a rate under one a second reads per minute.

```bash
uv run snapl deploy spine-01
uv run snapl scan
```

**Point at:**
- gNMI call duration: one line per device and operation. The deploy adds `configure` for spine-01, and the scan adds `collect` for every device. Prometheus scrapes the worker every 5 s and each line is a 95th percentile over at least a minute, so give it a minute to settle.
- Workflow duration: `DeployIntent` and `ScanDrift` end to end, gNMI calls included.
- Worker up: stop the worker and its strip turns red within a minute. Start it again and it turns green.
- Dashboard sources up: the strip records when each source stopped answering, so an outage stays visible after it ends. It only moves while the page is open, because the page's polling is what reads the sources.

**Expect:** `curl -s localhost:18091/metrics | grep snapl_gnmi_call_duration_count` prints the counters the gNMI panels are built from, one per device, operation and outcome.

The numbers come from a six-node lab on one machine. Quote them as that.

---

## Scenario 12 — Replay it, and take it with you

**Story:** "The drift you just repaired, scan by scan, and a file that shows it to someone without the lab."

Run beats 1 to 3 of the demo arc with the dashboard open (Scenario 10). Then:

**Point at:**
- Drift over time: one lane per device. The device you changed by hand shows its drifted scans, then in sync after the reconcile, which is marked `R` between them.
- The headline above the lanes: how long the drift lasted, from the scan that first saw it to the scan that first saw it gone, and that an operator's reconcile repaired it. It is a scan-to-scan time, not a detection time: name it that way.
- "As of": focus it and press ← to step back one scan. The fabric and the device's detail show that scan's state, and a banner says you are looking at a past time. "Return to now" leaves it.
- The loop: press "Loop" on the reconcile's deploy in the device's detail. Intent, Executor, Collector and Observability show done, with their times.

Then write the recording:

```bash
uv run snapl dashboard --snapshot demo.html --days 1
```

**Expect:** the command prints the file's size, the range it covers and what it holds. Open `demo.html` from disk, with no server running: the same fabric, lanes, replay and loop strip, under a banner that says it is a recording. It makes no request.

Read the file before you share it: it includes the error text and paths recorded from the devices as they were recorded.

---

## Scenario 13 — What did the loop do today?

**Story:** "Not just the last run: a day of the loop's work, counted."

Leave the schedule running in report mode for a few hours (Scenario 9), or run beats 1 to 3 of the demo arc. Then open the dashboard with the range at 24 h.

**Point at:**
- **The fabric history**, from the audit trail:
  - devices in sync and open drifts at each scan;
  - runs by trigger and outcome;
  - how long each repaired drift lasted, from scan to scan.
- **Drift by device**: for each device, how many drift episodes the range saw, how long it was drifted, and the most paths missing or undesired in one scan.
- **"What the loop did"** in Metrics: workflows completed by type, scan results by device and state, differing paths found by device and kind, and deploys ended by outcome and reason. A count's point is the events in its window. Read the latest value, and don't add points up.
- **The loop strip on the latest scan**: Intent, Collector and Observability done with their times, and Executor not reached. A scan recorded before spec 015 still says its steps are not recorded.

**Expect:** once the worker has run a scan since it was restarted, `curl -s localhost:18091/metrics | grep '^snapl_scan_results_total'` prints one counter per device and state.

These metrics describe the loop. The network itself is in Metrics' "The network" group and in Scenario 14.

---

## Scenario 14 — In sync, and still broken (device health)

**Story:** "Drift asks whether the device is configured the way intent says. Health asks whether the network is actually up. They are different questions, and one device can pass the first and fail the second."

Start from a converged, healthy fabric: `snapl status` ends with `fabric health   6 healthy, 0 unhealthy, 0 unknown`. Then break leaf-01's uplink to spine-01 on the device:

```bash
docker exec clab-dcfabric-leaf-01 sr_cli -ec 'set / interface ethernet-1/49 admin-state disable'
```

**Expect, within about 30 s:**
- `snapl status`: `4 healthy, 2 unhealthy (leaf-01, spine-01)`.
- The dashboard: both devices flagged. Open spine-01's drawer: `ethernet-1/1 down (expected up)` and `BGP 10.10.1.1 active (expected established)`. The interface and session rows in the drawer follow within about 25 s of the change by design; a downed BGP session showed in 6 to 13 s on the lab (#348).
- `snapl scan`: **only leaf-01** drifted, with `/interface[name=ethernet-1/49]/enabled True → False`.

**Point at:** spine-01. Nothing on it differs from intent, so it is in sync. Its link and its session are down all the same, so it is unhealthy. A config-only check would call it fine.

Then repair it:

```bash
snapl reconcile --drifted --yes
```

**Expect:** the scan is clean right away, and both flags clear about 45 s later, once the BGP session comes back. `snapl audit --device spine-01` shows each `health_changed` with its reasons.

Measured on the lab on 2026-11-20 (spec 016 evidence, item 4): flagged in 19 s, shown down in 24 s, cleared 48 s after the reconcile.

---

## Scenario 15 — Remove what intent never asked for

**Story:** "A reconcile puts back what intent says and never deletes. Config someone added by hand stays until an operator removes it, after a preview, with a scan to prove it's gone."

Pause the schedule so it doesn't race you, and start from a clean leaf-04. Then add three kinds of config intent doesn't hold:

```bash
snapl schedule pause --reason "demo: removal"
L() { docker exec clab-dcfabric-leaf-04 sr_cli -ec "$1"; }
L "info flat network-instance default protocols bgp group *"      # the group name to use below
L "set / interface ethernet-1/7 description demo-probe"
L "set / interface ethernet-1/7 admin-state enable"
L "set / network-instance default protocols bgp neighbor 192.0.2.0 peer-as 65099 peer-group underlay-ipv4@leaf-04"
L "set / interface ethernet-1/49 subinterface 0 ipv4 address 192.0.2.1/31"
snapl scan                            # leaf-04 drifted: undesired items for each
```

Preview it. This writes nothing, however often you run it:

```bash
snapl remove leaf-04; echo $?         # one delete per entity, and what each one answers; exit 2
```

**Point at:** each delete is the entity's own path, never `/` or a container above it. Removing the neighbour says its session goes down and its peer group stays. `mgmt0`, `system0` and routing policies are listed as refused, with the reason, if they show up.

Remove it:

```bash
snapl remove leaf-04 --apply          # the preview again, then: Remove 3 config entries from leaf-04?
snapl scan                            # leaf-04 clean
snapl audit --device leaf-04          # the removal: who confirmed it, what it deleted, verified
snapl schedule resume
```

**Expect:** `removed 3 entries from leaf-04; the verifying scan finds none of them`. All the deletes go in one gNMI Set, which the device applies whole or not at all. If the device changes between the preview and your answer, nothing is written and the new plan is shown. If a deploy to the device is running, nothing is written either.

A removal can leave config behind that the scan doesn't see: a peer group whose last neighbour it removed, and `ipv4 admin-state enable` on a subinterface whose extra address it removed. Neither carries traffic.

---

## Scenario 16 — A segmentation rule as intent

> **Pending the live run (spec 008 PR I).** Every command here exists and the e2e arcs run them (`tests/e2e/test_site_edge_arc.py`, `test_site_edge_traffic.py`), but the whole scenario has not yet run green on the lab. Until it has, don't claim it in a demo.

**Story:** "A manufacturing site keeps its OT segment off the WAN, except for the one historian server the plant floor reports to. That rule is a security control, and it lives in intent like any interface. Someone removes it by hand to troubleshoot, and snapl says so and puts it back. Someone adds a permit in front of it instead, and snapl reports that too, and an operator removes it."

The site edge is its own lab beside dcfabric: `site-edge-01`, a carrier router `carrier-a` behind its WAN port, and four hosts. The rule is the ACL `ot-ingress` on the OT port's ingress: entry 10 accepts OT to the historian subnet, entry 20 drops everything else.

```bash
uv run invoke demo.up --use-case site_edge      # the site_edge lab, schema + seed (additive), schedule, preflight
snapl schedule pause --use-case site_edge --reason "demo: site edge"
snapl deploy site-edge-01 --use-case site_edge
snapl deploy carrier-a --use-case site_edge
snapl scan --use-case site_edge                 # 2 clean
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.10.10   # historian: delivered
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # any other WAN host: blocked
```

`deploy`, `reconcile` and `remove` find a device within one use case (`dcfabric` unless told), so each site edge command names `--use-case site_edge`.

**The deny, deleted by hand:**

```bash
docker exec clab-site-edge-site-edge-01 sr_cli -ec 'delete / acl acl-filter ot-ingress type ipv4 entry 20'
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # now delivered: the rule is gone
snapl scan --use-case site_edge                 # site-edge-01 drifted: entry 20's action, prefixes and description, each desired against None
snapl reconcile site-edge-01 --use-case site_edge --yes
snapl scan --use-case site_edge                 # 2 clean
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # blocked again
```

**Point at:** the scan names the missing entry's own path and what intent wants there, and the ping proves the device enforces what the scan says.

**A permit, inserted ahead of the deny.** This is the bypass a careful insider would use: the deny is untouched, it just never matches.

```bash
docker exec -i clab-site-edge-site-edge-01 sr_cli <<'CLI'     # one candidate, as capture C4 did it
enter candidate
set / acl acl-filter ot-ingress type ipv4 entry 5 description "temporary vendor access"
set / acl acl-filter ot-ingress type ipv4 entry 5 match ipv4 source-ip prefix 0.0.0.0/0
set / acl acl-filter ot-ingress type ipv4 entry 5 match ipv4 destination-ip prefix 0.0.0.0/0
set / acl acl-filter ot-ingress type ipv4 entry 5 action accept
commit now
CLI
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # delivered
snapl scan --use-case site_edge                 # entry 5 reported undesired: on the device, not in intent
snapl reconcile site-edge-01 --use-case site_edge --yes   # succeeds, and says entry 5's paths remain
snapl remove site-edge-01 --use-case site_edge           # preview: one delete, entry 5; nothing written
snapl remove site-edge-01 --use-case site_edge --apply   # confirm; removed 1 entry, the verifying scan finds it gone
docker exec clab-site-edge-ot-host ping -c 3 -W 1 10.50.99.10   # blocked again
snapl schedule resume --use-case site_edge
```

**Point at:** reconcile is a merge, so it restores the rule but can't delete the permit, and it says so rather than claiming clean. `snapl remove` deletes that one entry and nothing else: entries 10 and 20 and the binding are untouched. The factory `cpm` filter every SR Linux device carries is protected: never reported, never removed. An ACL bound by hand to a second port is handled the same way: reported undesired, and `snapl remove` deletes the whole binding.

`uv run invoke test-e2e --select site_edge` runs all of this, the in-place weakenings too (the deny's action flipped to accept, the allowed prefix widened, the binding removed), and records each ping's outcome under `.snapl/test-runs/`.

**Limits to say out loud:**

- Only the action and the source and destination prefixes are compared. A match criterion snapl doesn't manage, added by hand (a protocol or a port on the deny), narrows the entry undetected.
- A prefix added by hand to a match intent leaves unset is reported, but reconcile can't take it away and removal deletes whole entries only. The seed spells "any" as `0.0.0.0/0` so that every weakening of the lab's rule can be healed.
- Bindings are compared on subinterface `.0` only, the one the templates render. A filter bound by hand to another subinterface isn't reported.
- The carrier is in intent so one config path builds the whole lab. A real site wouldn't manage its provider's router.
- The traffic check runs in the lab only.

---

## Suggested 10-minute demo arc

| # | beat | command | *min* |
| --- | --- | --- | --- |
| 1 | **Deploy** — establish the loop | `snapl deploy spine-01` | 2 |
| 2 | **Break it by hand, detect** — the "aha": exact paths named | `docker exec ... sr_cli`, then `snapl scan` | 2 |
| 3 | **Reconcile, rescan clean** — closed loop | `snapl reconcile --drifted --yes`, then `snapl scan` | 2 |
| 4 | **Kill the worker mid-deploy** — durability is the differentiator | `snapl deploy leaf-01`, Ctrl-C the worker | 2 |
| 5 | **Audit log** — everything you just did, from SQLite | `snapl audit --device spine-01` | 2 |

Keep the dashboard (Scenario 10) open on a second screen through the arc: each beat shows up on it within seconds.

Scenarios 4–6 are the Q&A reserve: "what if the SoT is stale / someone cancels / a device is down?"

**Variant — the loop closes itself.** Replace beat 3 with Scenario 9: show the
schedule finding the drift on its own in report mode, then
`snapl schedule mode remediate` and `snapl schedule trigger --yes` to heal it
without a reconcile command. Switch back to `report` before beat 4, or the
schedule will heal whatever the next beat breaks.

Worth showing the exit codes if the audience is technical — it is the thing that
makes the CLI scriptable rather than just pretty:

```bash
snapl scan; echo $?   # 0 clean, 2 drifted, 1 something broke
```

## Between rehearsals

```bash
uv run invoke demo.check     # is it still ready? (safe anytime, changes nothing)
uv run invoke demo.reset     # destroy lab + stack + volumes (.snapl/ stays: metrics, lab runs, archives)
uv run invoke demo.up        # rebuild from scratch
```

One thing resets on its own and will surprise you otherwise:

- **Temporal history survives a container restart** (#81) — it is persisted to
  SQLite on the `temporal_data` volume, so the Web UI keeps every workflow you
  ran. `demo.reset` does wipe it, along with every other volume, so a rehearsal
  that starts from `reset` starts with an empty UI.
- **Metrics survive `demo.reset`.** Prometheus keeps its data in
  `.snapl/prometheus/`, a host directory rather than a volume, so the charts
  still show earlier rehearsals. `uv run invoke history.purge` deletes them when
  you want an empty chart.
- **SR Linux nodes keep their pushed config** across a container restart, but
  not across `lab-destroy`. After a redeploy the fabric is unconfigured, so
  Scenario 1's deploy is doing real work again — which is what you want.

If a scenario misbehaves, run `demo.check` first: an unseeded SoT, a stopped
node, or a port mismatch all show up there as a named failing line.

## Known limitations to name before you are asked

- **Deploys and reconciles never delete** — apply is a merge-only gNMI update
  at `/`. Config that intent doesn't hold is flagged by a scan and stays until
  an operator removes it with `snapl remove` (Scenario 15). No schedule
  removes it, in any mode.
- **Removal covers whole entities only** — interfaces, their default
  network-instance bindings, BGP neighbours, extra IPv4 addresses, and IPv4
  ACL entries and bindings (Scenario 16). A field removed from intent on an
  entity intent still manages (a description, say) stays on the device.
  Routing policies are detected and refused, not removed.

Together these mean "we converge to intent" is true for additions and changes,
and for deletions only when an operator removes them. Say it before the
audience finds it.

- **Health checks interfaces and BGP sessions only**: a device is flagged for
  an interface intent expects up that is down, or an expected session that is
  not established. Routes, counters, CPU and memory are shown, never judged, and
  on the lab CPU and memory are the container host's, not a switch's. Health is
  never repaired automatically.
