# ADR-0006: Policy Boundaries as a Second Target Class

## Status

Accepted with constitution 3.0.0 (#431). Amended 2026-12-22 with constitution 3.1.0 (see Amendment). Nothing it allows is built yet: spec 019 PRs B to I build it (#429). Until spec 019's live run, policy boundaries are specified, not demonstrated, and snapl claims nothing about them.

## Date

2026-12-16

## Context

snapl configures one kind of target: SR Linux network devices over gNMI. Principle VI makes that a rule ("single vendor"), and spec 008 put the first security control under intent within it: an ACL on an SR Linux interface, written per device, in device terms.

Spec 019 (`app_policy`, #429) lifts security policy to the level where it is decided. Application owners publish services and consume each other's in the Source of Truth; an Infrahub generator compiles them, with the organisation's segmentation standard, into rules for the policy boundaries that standard requires. A design session on 2026-12-16 settled which boundaries:

- **Host micro-segmentation**: a firewall on every application host.
- **A stateful network firewall** between zones.

These are what the audience for the demo runs at work, and SR Linux is neither. The lab must run on the maintainer's laptop (Apple Silicon, containerlab in OrbStack). Commercial firewall and micro-segmentation products ship x86 VM images or run as SaaS, so none of them can run there. The session chose open stand-ins with the same model: **nftables on Linux hosts**, and **a Linux node running nftables as a stateful firewall**, both configured over SSH.

Four rules in the constitution or in shipped specs stand in the way:

1. **Principle VI** allows one vendor and names gNMI as the device interface.
2. **Principle VIII.5** makes removing undesired config "never automatic, always preceded by `dry_run()`". snapl owns one nftables table per boundary and replaces it whole (spec 019 research R4), so a reconcile there removes what someone added by hand inside it.
3. **Spec 013 FR-012** says no schedule removes anything. Spec 019's inventory schedule keeps group membership in line with the inventory, which removes a departed host's address (spec 019 FR-021, FR-022).
4. **The Technology Stack** lists neither SSH, nftables nor Infrahub generators.

## Decision

### 1. Principle VI: one implementation per target class

snapl has **target classes**, each with exactly one implementation:

| Target class | Implementation | Interface |
| --- | --- | --- |
| Network devices | Nokia SR Linux in containerlab | gNMI |
| Policy boundaries (host and firewall policy) | Linux nftables in containerlab | SSH |

- **A second target class is not a second vendor.** snapl stays single-vendor for network devices, and says so. "Multi-vendor" is still claimed only once a second vendor *of the same class* runs the full loop in the lab (ADR-0004's open question is unchanged).
- **A target class is claimed only once it runs the full loop in the lab.** Policy boundaries meet that at spec 019's live run (PR I), not before.
- **The named seams gain**: the nftables executor and collector, the nftables ruleset template, the nftables collect-to-diff adapter, the field map's `/policy/...` kinds, and the platform registration in the worker bootstrap, the one place that maps a device's platform to its implementation.
- **Workflows and models still never name a vendor or a platform.** Dispatch is on `Device.platform`, through a router in each of the Executor and Collector blocks (spec 019 research R8).

### 2. Principle VIII.5 on a policy boundary: the previewed reconcile is the removal path

On a policy boundary, removing config intent does not hold happens only through a reconcile that **first shows every removal and restore and writes nothing until the operator confirms** (spec 019 FR-028), and that re-checks its preview before writing (FR-037). It is the boundary's counterpart of `snapl remove`, which keeps covering network devices. Two guards keep it the only path:

- `snapl deploy` refuses on a boundary that holds rules or group members without snapl's provenance mark, and names the reconcile (spec 019 research R10).
- Scheduled remediation never applies to policy boundaries (FR-029).

A boundary's management allowance joins the protected set: never reported as undesired, never removed.

The Amendment adds one more removal path, for rules snapl itself wrote, and two more entries to the protected set.

### 3. An exception to spec 013 FR-012, scoped to group membership

The inventory schedule may change a boundary's address-group membership, including removing a member, **only for members snapl itself wrote** (each carries snapl's provenance mark on the device). It never removes a member snapl did not write, and never changes rules, posture or the management allowance (spec 019 FR-022). Nothing else may remove anything on a schedule.

### 4. Technology Stack

- **asyncssh** in `snapl-executor` and `snapl-collector`: key-only login, host keys recorded when the lab comes up, connection refused on a mismatch (spec 019 FR-038).
- **nftables** on policy boundaries.
- **Infrahub generators and checks**, run by Infrahub's task worker from this repository's `infrahub_repo/` folder, read from the local checkout (no network dependency at run time).
- **FRR**, in the lab only, as the firewall node's routing; snapl does not manage it.

### 5. Use Cases

"App Policy" joins the list after Site Edge, marked specified and not built.

### Diagram

```mermaid
flowchart LR
    SoT["Infrahub<br/>apps, services, consumptions,<br/>standard → PolicyRule (generator)"] --> O["Orchestrator workflows<br/>(name no platform)"]
    O --> PE["PlatformExecutor / PlatformCollector<br/>dispatch on Device.platform"]
    PE -->|"Nokia SR Linux"| G["gNMI<br/>network devices"]
    PE -->|"Linux nftables"| N["SSH + nft<br/>policy boundaries"]
```

## Alternatives Considered

- **SR Linux ACLs as the only boundary.** Stays inside today's Principle VI, but they are stateless and are not what "host-based and firewall policy" means to the audience. Kept as spec 019's next slice.
- **A second network-device vendor.** Gives neither host nor firewall policy, and no second vendor runs on the laptop.
- **`docker exec` instead of SSH.** Works only in a lab; rejected in the design session as making the demo look fake.
- **Reconcile that never removes on boundaries**, as on SR Linux, with `snapl remove` extended to nftables. Rejected in spec 019's clarification: the owned-table replace is the natural nftables model, and a previewed reconcile keeps VIII.5.
- **A full replace on the inventory schedule.** Simpler, but it would remove hand-made config automatically, against VIII.5.

## Consequences

### Positive

- snapl can show the closed loop on the security controls its audience runs, with drift named by application, service and consumer.
- The seams model generalises without a speculative abstraction: two platforms, both real, dispatched in one place.
- The removal rules stay strict: one previewed path per target class, and a schedule that only undoes its own writes.

### Negative

- A second interface (SSH) and its key management, and a new dependency in two packages.
- Infrahub runs code from this repository, so the generator's correctness is now part of the Source of Truth's behaviour; it is kept pure and unit-tested (spec 019 research R1).
- Principle VI is longer, and "single-vendor" now needs its qualifier ("for network devices") wherever it is claimed.
- A rule added by hand with a forged provenance mark is reported as drift, but a deploy replaces it without a preview (spec 019 research R10, a documented limitation).

## Amendment, 2026-12-22 (constitution 3.1.0)

Spec 019's spikes and readiness reviews found three places where the text above did not match the design.

1. **A deploy may remove snapl's own dropped rules.** When a consumer stops consuming a service, the operator's deploy must take the rule off the boundary (spec 019 US3, FR-019). `snapl deploy` replaces snapl's table whole, so it does that without a preview, which VIII.5 did not allow. The removal was already reviewed: it is the intent change. This covers only rules carrying snapl's provenance mark. Anything else on the boundary still stops the deploy and needs the previewed, confirmed reconcile. The deploy records which service and consumer pairs it removed. Rejected: a preview on every boundary deploy, which would ask the operator to confirm the change they had just approved.
2. **The protected set is three things, not one**: the management allowance, the base rules (established and loopback traffic), and a firewall's allowance for its BGP peers (spec 019 FR-018, #440). Losing any of them cuts snapl or the network off from the boundary. A deploy or reconcile renders them again. When intent drops a BGP peer, its allowance goes with it.
3. **The folder is `infrahub_repo/`.** Infrahub's own Python package is called `infrahub` and shadows a folder of that name (spike S1). The code merged in #437 is still in `infrahub/`; spec 019 PR F renames it.

Two gaps are accepted and listed as known limitations in spec 019: a hand-made rule that copies both snapl's mark and the exact shape of one of its rules is replaced without a preview, and so is a hand change made between a deploy's check and its write.
