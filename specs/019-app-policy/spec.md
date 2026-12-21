# Feature Specification: App Policy — Application Intent on Policy Boundaries

**Feature Branch**: `019-app-policy`
**Created**: 2026-12-16
**Status**: Draft. Decisions settled in a design session on 2026-12-16 (Clarifications). Built after spec 008 ships; the site_edge post goes first and this feature gets its own.
**Input**: "Model application intent in the Source of Truth, abstracted from the infrastructure, and configure everything downstream." App owners publish services and consume each other's services; the organisation's segmentation standard decides which policy boundaries enforce each connection; snapl deploys the result to host firewalls and a network firewall, and reports drift in the application's terms.

## Context

Spec 008 made a security control part of intent for the first time: an access-control list, written per device by a network engineer. That is how most networks are still run. The people who know which traffic an application needs are its owners, but the rules are written by someone else, in device terms, on every device separately. When an application stops needing a connection, nobody removes the rule. When someone adds an exception by hand, nobody can say which application it undermines.

This feature lifts security policy to the level where it is decided:

- **An app owner publishes services.** A service is what a component of their application offers: a protocol, a port range and the group of hosts that serve it. Publishing a service opens nothing.
- **Another component consumes it.** Each consumption adds the consumer component's group to the service's rule. Removing the consumption takes it away again.
- **The organisation's architecture decides where it is enforced.** A segmentation standard, held as data, says which kinds of policy boundary must enforce traffic between two zones. Rules land only on those boundaries.
- **Inventory decides who is in each group.** Which hosts belong to which component is inventory data. When it changes, group membership changes on every boundary, and no rule changes.

This is the provider/consumer contract shape that data-centre policy controllers and host micro-segmentation products use, with nested object groups the way firewall managers present them. Nothing in the model names a device, an address or a vendor.

Two kinds of policy boundary enforce it in this feature: **the host firewall** on every application host (micro-segmentation) and **a stateful network firewall** between zones. Both run in the lab on a laptop.

## Clarifications

### Session 2026-12-16

- Q: What does this let snapl claim? → A: An abstract policy model for all use cases, not a third topology. The demo uses infrastructure people recognise: host-based policy and firewall policy.
- Q: Which policy model? → A: Provider/consumer. A provider's service is declared as a destination group plus a service, with no source. Each consuming component is added to the rule's source as a nested group named after the component. App owners must declare their services for others to consume them.
- Q: What runs the demo? → A: Only what runs on the maintainer's laptop in containerlab (Apple Silicon). Commercial firewall and micro-segmentation products are out, so open stand-ins with the same model are used: the host firewall on Linux hosts, and a Linux node as a stateful firewall.
- Q: Zero-trust network access as a boundary? → A: Descoped. No third boundary in the first cut. SR Linux access-control lists (spec 008) are the next slice.
- Q: What are "private" and "public" services? → A: Private: only components of the same application may consume it. Public: published for other applications in the organisation to consume. Public does not mean the internet. Egress to the internet is out of scope.
- Q: Where does the inventory live? → A: In the Source of Truth, in its own CMDB area, for this demo. A sync from an external CMDB can later write only to that area.
- Q: Where is policy compiled? → A: In the Source of Truth, by its generator mechanism, so the compiled rules can be seen there and in the diff of a proposed change before anything is merged.
- Q: How is the placement of rules decided? → A: Rules are configured only on the policy boundaries the organisation's segmentation standard requires. The standard is data.
- Q: Can a consumer stop consuming? → A: Yes. Removing a consumption removes its group from the rule on every boundary at the next deploy.
- Q: Approval of a consumption by the provider's owner? → A: Not now. The model must leave room for it.
- Q: Default posture? → A: Hosts deny inbound by default and leave outbound open. The firewall denies between zones by default and allows return traffic. Management access is always allowed.
- Q: Does a firewall's protected set cover its routing sessions? → A: Yes (2026-12-19). A firewall always accepts BGP from each of its peers, whichever side opens the session, and no policy can remove it. App policy owns the data plane only; a boundary's management and control plane are its protected set (FR-018).
- Q: Who owns the snapl rules on a boundary? → A: snapl owns one rule set per boundary and replaces it whole, so reconcile removes rules added inside it by hand. This needs a constitution amendment (FR-033).
- Q: How does reconcile on a policy boundary treat rules added by hand inside snapl's rule set? → A: It previews every removal and restore and writes only after the operator confirms; a `--yes` flag allows non-interactive use (FR-028).
- Q: How unique must names be? → A: An application has a unique identifier and a separate human-friendly name. Component and service names are unique within their application. Group names on boundaries are prefixed with the application identifier, e.g. `APP0042-api` and `APP0042-api-consumers` (FR-001, FR-003, FR-010).
- Q: How are membership changes made by the inventory schedule recorded? → A: Only in the Source of Truth's own change history of the inventory (who changed which host's component, and when). snapl adds no audit record for them (FR-022).
- Q: What happens when the inventory schedule and an operator's deploy or reconcile touch the same boundary at once? → A: One write per boundary at a time. A schedule run skips a busy boundary until the next interval; a confirmed reconcile re-checks its preview before writing and refuses if anything changed (FR-037).
- Q: How does snapl authenticate to the policy boundaries? → A: Key-based login with the private key from the worker's environment. Each boundary's host key is recorded when the lab comes up, and snapl refuses to connect on a mismatch (FR-038).

### What this feature lets snapl claim, and what it does not

| Claim | After this feature |
| --- | --- |
| Application owners declare services and consumptions in the Source of Truth, with no device, address or vendor in them | Yes |
| The compiled rules can be seen in the Source of Truth, and in a proposed change before it is merged | Yes |
| Rules land only on the boundaries the organisation's standard requires | Yes |
| A host joining or leaving a component changes group membership on every boundary with no rule change | Yes |
| An exception added by hand on a host or the firewall is reported as drift, and reconcile removes it after a preview | Yes |
| A hand-made weakening of a compiled rule is reported naming the service, the consumer and the boundary | Yes |
| The rules block traffic in the lab | Yes: traffic checks before a bypass, with it, after the repair, and after a consumption is removed |
| Works with a commercial micro-segmentation product, firewall manager or CMDB | No. The model is the same shape; adapters for them are not built |
| Egress, internet-facing services, zero-trust access, approval workflow | No |

## User Scenarios & Testing *(mandatory)*

### User Story 1: An App Owner Publishes a Service and Another App Consumes It (Priority: P1)

The owner of the `orders` application publishes `orders-web` on tcp/443 as public, `orders-api` on tcp/8080 and `orders-db` on tcp/5432 as private. They record that `orders-web` consumes `orders-api` and `orders-api` consumes `orders-db`. The owner of `backoffice` records that `backoffice-client` consumes `orders-web`. Each change is made on a branch of the Source of Truth. The proposed change shows the rules each boundary will get. After the merge, the operator deploys the use case. Traffic flows only where a consumption allows it, and a scan reads clean.

**Why this priority**: Nothing else exists without it. It proves the whole path once: model, compile, place, deploy, collect, compare.

**Independent Test**: Seed the app_policy use case, deploy it on the lab, scan it, and run the traffic checks.

**Acceptance Scenarios**:

1. **Given** the seeded apps, services, consumptions and standard, **When** the change is proposed in the Source of Truth, **Then** the proposed change lists every compiled rule per boundary, each naming its service and its nested consumer groups.
2. **Given** the merged change, **When** the operator deploys the use case, **Then** every boundary gets its rules, the deploy's verification reports no drift, and a scan reports every boundary clean.
3. **Given** the deployed lab, **When** `backoffice-client` connects to `orders-web` on tcp/443, **Then** it is delivered; **When** it connects to `orders-db` on tcp/5432, **Then** it is not.
4. **Given** the deployed lab, **When** `orders-web` connects to `orders-db` on tcp/5432, **Then** it is not delivered: there is no consumption, even inside one application.
5. **Given** the same intent deployed twice, **When** the second deploy completes, **Then** no boundary's state has changed (Principle VIII.4).

---

### User Story 2: An Exception Added by Hand Is Drift, and Reconcile Removes It (Priority: P1)

Someone adds an "accept" by hand on `db-01` to let `web-01` reach the database, which `orders-web` has no consumption for. From their side it works. Or they add one on the firewall for a corporate host to reach the database; that one is reported the same way, but the traffic stays blocked because `db-01`'s own rules still drop it (two layers, as the standard intends). The next scan reports the boundary as drifted and shows the rule as not coming from any service. A compiled rule that is weakened by hand, for example a widened port range, is reported naming its service, its consumer and the boundary. The operator reconciles. A preview lists what will be removed and restored, the operator confirms, and the following scan is clean. The bypass no longer works.

**Why this priority**: It is the demo moment and snapl's strongest property (Principle VIII.1) on the kind of control people recognise.

**Independent Test**: From a converged lab, add an accept on `fw-01` and on `db-01` by hand, scan, reconcile with confirmation, scan again, and repeat the traffic check at each step.

**Acceptance Scenarios**:

1. **Given** a converged lab, **When** an accept for `corp-host` to `db-01` tcp/5432 is added by hand inside snapl's rule set on `fw-01`, **Then** the scan reports `fw-01` drifted and marks the rule undesired, not attributed to any service.
2. **Given** a converged lab, **When** the port range of the compiled `orders-db` rule on `db-01` is widened by hand, **Then** the scan names service `orders-db`, its consumer `orders-api`, boundary `db-01`, and the changed field with both values.
3. **Given** either drift, **When** the operator reconciles, **Then** a preview lists each rule to be removed and each to be restored, nothing is written before the operator confirms, and after confirmation the boundary matches intent.
4. **Given** the reconciled lab, **When** the use case is scanned and the traffic check repeated, **Then** every boundary is clean and the `web-01` to `db-01` tcp/5432 traffic, delivered during the bypass, is blocked again.
6. **Given** a firewall-only bypass for `corp-host` to `db-01` tcp/5432, **When** the traffic check runs before, during and after it, **Then** the traffic is blocked every time, because `db-01`'s host rules still drop it.
5. **Given** the drift in scenario 1, **When** the scan completes, **Then** nothing has been written to any boundary.

---

### User Story 3: A Consumer Stops Consuming (Priority: P2)

`backoffice` no longer needs `orders-web`. Its owner deletes the consumption on a branch. The proposed change shows the `backoffice-client` group leaving the `orders-web` rule on the firewall and on `web-01`. After the merge and a deploy, the traffic is blocked and the audit trail records the removal, naming the consumer and the service.

**Why this priority**: Rules that outlive their need are how real rule bases rot. P2 because it reuses User Story 1's path in reverse.

**Independent Test**: From a converged lab, delete the consumption, deploy, scan and repeat the traffic check.

**Acceptance Scenarios**:

1. **Given** a converged lab, **When** the consumption is deleted and the change is proposed, **Then** the proposed change shows the consumer group removed from the service's rule on each boundary it was placed on, and nothing else changed.
2. **Given** the merged change, **When** the operator deploys, **Then** each affected boundary no longer admits `backoffice-client` to `orders-web`, and the scan is clean.
3. **Given** the deployed removal, **When** the traffic check runs, **Then** `backoffice-client` to `orders-web` tcp/443 is not delivered.
4. **Given** the deployed removal, **When** the audit trail is read, **Then** it records the removal naming consumer `backoffice-client` and service `orders-web`.

---

### User Story 4: Inventory Changes Group Membership, Not Rules (Priority: P2)

A second host, `api-02`, already running in the lab, is added to the `orders-api` component in the inventory. Nobody touches policy. Within one inventory interval, every boundary that uses the `orders-api` group has `api-02` in it: `db-01` admits it to tcp/5432 as a consumer of `orders-db`, and `api-02` gets its own host rule set, admitting `orders-web` to tcp/8080. No rule on any existing boundary is added, removed or changed. When `api-02` is removed from the component again, its address leaves the groups and its traffic stops.

**Why this priority**: It is the separation that makes the model work at scale: owners write policy once, inventory keeps it current. P2 because the demo can be given without it, but the claim "abstracted from the infrastructure" cannot.

**Independent Test**: From a converged lab, add a host to a component in the inventory, wait one inventory interval, inspect the boundaries and run the traffic check; then remove it and repeat.

**Acceptance Scenarios**:

1. **Given** a converged lab, **When** a host is added to a component in the inventory, **Then** within one inventory interval every boundary whose rules use that component's group has the host's address in that group, the new host has its own boundary rule set, and no rule on any existing boundary has changed.
2. **Given** the added host, **When** it connects to a service its component consumes, **Then** it is delivered.
3. **Given** the added host, **When** it is removed from the component in the inventory, **Then** within one inventory interval its address is gone from that group on every boundary, and its traffic is no longer delivered.
4. **Given** an address added to a group by hand on a boundary, **When** the inventory interval runs, **Then** the address is left in place and reported as drift; the inventory schedule never removes what intent never held.

---

### User Story 5: Placement Follows the Organisation's Standard (Priority: P2)

The architect's segmentation standard says traffic inside the dc zone is enforced at the host, and traffic from corp to dc at the firewall and the host. `orders-web` consuming `orders-api` lands only on `api-01`. `backoffice-client` consuming `orders-web` lands on `fw-01` and on `web-01`. When the architect changes the standard, the proposed change shows the rules moving, and nothing is placed on a boundary the standard does not require.

**Why this priority**: Where a rule is enforced is an architectural decision, and the organisation must be able to state and review it. P2 because the first two stories already place rules; this one makes the placement visible and changeable.

**Independent Test**: Inspect the compiled rules per boundary for each consumption; change one row of the standard on a branch and inspect the proposed change.

**Acceptance Scenarios**:

1. **Given** the seeded standard, **When** the rules are compiled, **Then** a same-zone consumption is placed on the provider's hosts only, and a corp-to-dc consumption on the firewall and the provider's hosts.
2. **Given** a service consumed from both zones, **When** the rules are compiled, **Then** the firewall's rule for it holds only the consumer groups whose traffic crosses the firewall.
3. **Given** a change to one row of the standard on a branch, **When** the change is proposed, **Then** the proposed change shows exactly the rules that move, and no others.

---

### User Story 6: A Private Service Cannot Be Consumed by Another App (Priority: P3)

The owner of `backoffice` tries to consume `orders-db`, which is private to `orders`. The proposed change fails its check with a message naming the service, its visibility and the owning application. Nothing is compiled or deployed.

**Why this priority**: It is what makes "private" mean something. P3 because the demo path never needs it to fail.

**Independent Test**: On a branch, add a consumption of a private service from another application's component and propose the change.

**Acceptance Scenarios**:

1. **Given** a consumption of `orders-db` by `backoffice-client` on a branch, **When** the change is proposed, **Then** its check fails, naming `orders-db`, "private" and application `orders`.
2. **Given** the failed check, **When** the operator reads the compiled rules on that branch, **Then** none were produced for the refused consumption.
3. **Given** `orders-api` consuming `orders-db` (same application), **When** the change is proposed, **Then** the check passes.

---

### Edge Cases

- **A published service with no consumers** keeps its rule on each boundary with an empty source. It matches nothing. Removing the last consumer leaves the service published.
- **A component with no hosts.** As a provider, its rule has an empty destination group and matches nothing. As a consumer, its nested group is empty. Neither is an error.
- **Same component name in two applications** (both have `api`) is allowed. Their groups differ by application identifier and never collide on a boundary.
- **A host in two components** is a member of both groups and gets the union of their access. That is reported nowhere as a problem.
- **A host whose address is in no zone** cannot be placed. The proposed change's check fails, naming the host and its component.
- **Self-consumption.** A component may consume its own service (cluster peers). Same zone, so it is placed on its hosts only.
- **Overlapping services.** Two services of one component with overlapping port ranges are both compiled; each rule is identified by its service, never by its ports.
- **A compiled rule edited by hand in the Source of Truth.** It does not survive the next generator run, and snapl reads only generated rules. A person changes policy by changing services and consumptions.
- **Rules added outside snapl's rule set on a boundary** (another table made by hand) are reported as undesired on that boundary. They are never removed by snapl in this feature.
- **The default posture changed by hand** (a boundary's inbound default flipped to accept) is drift on that boundary, named as the posture, and reconcile restores it.
- **Management and routing access.** No policy, standard or reconcile can remove the allowance for management traffic, or a firewall's allowance for its BGP peers. They are the boundary's protected set.
- **A boundary that cannot be reached** is reported as errored on a scan, like any device. The others are still evaluated.
- **A boundary whose host key changed** since lab-up is reported as errored and is neither read nor written (FR-038).
- **A host removed from the inventory entirely** is no longer a boundary snapl manages. Its rule set is left as it was, and its address leaves every group within one inventory interval.
- **The inventory and a policy change land in the same interval.** The inventory schedule changes group membership only. A policy change still waits for an operator deploy.
- **The inventory changes while a reconcile preview is open.** The confirmed reconcile finds its preview stale and refuses; the operator previews again (FR-037).
- **A consumption of a service that is later deleted** is refused by the check until the consumption is removed too.

## Requirements *(mandatory)*

### Functional Requirements

**Model**

- **FR-001**: The Source of Truth MUST hold an inventory area with applications, their components, and hosts with their addresses and the component each belongs to. Each application has a unique identifier and a separate human-friendly name; component names are unique within their application. Policy authors read it; only inventory changes write it.
- **FR-002**: The Source of Truth MUST hold a policy area, separate from the inventory area, with services, consumptions, zones, policy boundaries and the segmentation standard.
- **FR-003**: A service MUST belong to one component and carry a protocol, a port range and a visibility, private or public. Private is the default. A component MAY publish several services. Service names are unique within their application.
- **FR-004**: A consumption MUST link one consumer component to one service. Every allowed connection needs one, including connections between components of the same application.
- **FR-005**: A consumption of a private service by a component of another application MUST be refused before it is compiled (User Story 6).
- **FR-006**: The model MUST leave room for an approval state on a consumption without a schema redesign. No approval is enforced in this feature.
- **FR-007**: A zone MUST be a set of address prefixes. A policy boundary MUST be either the host class (every application host) or a named network firewall with the zones on each of its sides.
- **FR-008**: The segmentation standard MUST state, for each ordered pair of zones (consumer zone, provider zone), the kinds of boundary that must enforce traffic between them.
- **FR-009**: The placeholder business-intent types from spec 001 MUST be replaced by this feature's types. Nothing reads them today.

**Compile**

- **FR-010**: The Source of Truth MUST compile services, consumptions, inventory and the standard into policy rules, one per service per boundary it is placed on. Each rule names its service, its destination group (the providing component) and its source: a group named `<service>-consumers` that holds each consumer component's group, nested and named after the component. Every group name on a boundary is prefixed with its application's identifier (`<app id>-<component>`, `<app id>-<service>-consumers`), so names are unique across the organisation and trace back to the application. Changing an application's human-friendly name changes nothing on any boundary.
- **FR-011**: A rule MUST be placed only on the boundaries the standard requires for its consumers' zones and its provider's zone. On a network firewall, a rule's source MUST hold only the consumer groups whose traffic crosses that firewall.
- **FR-012**: Compiled rules MUST be visible in the Source of Truth and in the diff of a proposed change before it is merged.
- **FR-013**: Compiled rules MUST be owned by the compile step. A hand edit to one does not survive the next compile.
- **FR-014**: The proposed change MUST fail its check, with a message naming the cause, for a private service consumed across applications, a host with no zone, and a consumption of a missing service.

**Deploy**

- **FR-015**: The System MUST render each boundary's compiled rules, its group memberships, its default posture and its management allowance into one rule set that snapl owns on that boundary, and deploy it through the existing deploy path.
- **FR-016**: Boundaries MUST see groups, never individual addresses inside rules. Group membership is resolved from the inventory at render time.
- **FR-017**: Host boundaries MUST deny inbound traffic by default and leave outbound open. The firewall MUST deny traffic between zones by default and allow return traffic of allowed connections.
- **FR-018**: Every boundary MUST always allow management traffic from the snapl worker and the lab's management network. A network firewall MUST also always accept BGP from each routing peer recorded on its zone sides. These allowances, with the rules that keep return traffic and loopback working, are the boundary's protected set and no policy can remove them.
- **FR-019**: Deploying MUST replace snapl's rule set on a boundary whole, so a rule, group member or consumer the intent no longer holds is gone after the deploy. Deploying the same intent twice MUST leave the boundary unchanged (Principle VIII.4).
- **FR-020**: The audit trail MUST record each deploy's removals of consumer groups and rules, naming the consumer and the service.
- **FR-038**: snapl MUST log in to policy boundaries with a key, never a password; the private key comes from the worker's environment. Each boundary's host key MUST be recorded when the lab comes up, and snapl MUST refuse to read from or write to a boundary whose host key does not match, reporting it as errored.

**Inventory**

- **FR-021**: A change to inventory (a host joining or leaving a component, or its address changing) MUST reach every boundary that uses the affected groups within one inventory interval, with no operator action. A host new to the inventory MUST get its own boundary rule set in the same interval.
- **FR-022**: On a boundary that already has snapl's rule set, the inventory schedule MUST change group membership only: never rules, posture or management allowance. It MUST NOT remove a group member that intent never held. A member added by hand is left in place and reported. The record of a membership change is the Source of Truth's own change history of the inventory; snapl adds no audit record for it.
- **FR-023**: The inventory interval MUST be configurable, with a default no longer than 5 minutes.

**Detect and reconcile**

- **FR-024**: A scan MUST compare every managed fact of snapl's rule set on each boundary against intent: each rule's service, source groups, destination group, protocol, port range and action; each group's members; the default posture; the management allowance. Each difference is a drift item.
- **FR-025**: A drift item on a compiled rule MUST name the service, the consumer group where one is involved, and the boundary.
- **FR-026**: A rule or group member present in snapl's rule set but absent from intent MUST be reported as undesired, using spec 007's contract, and marked as not coming from any service. Rules outside snapl's rule set on a boundary MUST be reported as undesired and never removed.
- **FR-027**: Scans MUST NOT write to any boundary.
- **FR-028**: Reconcile on a boundary MUST first show a preview of every rule and member it will remove and restore, and MUST write nothing until the operator confirms (Principle VIII.5). A `--yes` flag MUST allow confirming non-interactively; without it, a non-interactive reconcile writes nothing.
- **FR-029**: Scheduled remediation (spec 009) MUST NOT apply to policy boundaries. A report-only schedule MUST be available for the use case as for any other.
- **FR-037**: At most one write (deploy, reconcile or inventory update) MUST run against a boundary at a time. An inventory run that finds a boundary busy MUST skip it and pick it up at the next interval. A confirmed reconcile MUST re-check that its preview still holds before writing, and MUST refuse, writing nothing and saying why, if the boundary or intent changed since the preview.

**Lab and use case**

- **FR-030**: The System MUST provide an `app_policy` use case and lab: `corp-host` behind the firewall `fw-01`, which reaches the SR Linux leaf `dc-leaf` over eBGP, which is the gateway for `web-01`, `api-01`, `db-01` and a spare host `api-02` that the seed's inventory does not hold (User Story 4). `dc-leaf`'s interfaces and eBGP come from intent. `fw-01`'s routing is fixed lab configuration that snapl does not manage; its policy is managed by snapl.
- **FR-031**: The app_policy lab MUST be able to run beside the dcfabric and site_edge labs without sharing their management networks, addresses or ASNs. dcfabric and site_edge intent and behaviour MUST be unchanged.
- **FR-032**: The seed MUST hold the apps, components, hosts, services, consumptions, zones, boundaries and standard of User Stories 1 and 5 as intent data, not in templates, lab config or code.

**Governance, health and presentation**

- **FR-033**: A constitution amendment MUST land before this feature's code. It covers: Principle VI as one implementation per target class (network device: SR Linux over gNMI; host and firewall: the host firewall over SSH); the exception to spec 013 FR-013 that reconcile on a policy boundary removes rules inside snapl's rule set, after a preview (FR-028); the exception to spec 013 FR-012 that the inventory schedule changes group membership (FR-022); and the Source of Truth's compile step and the SSH dependency added to the stack.
- **FR-034**: Device telemetry (spec 016) MUST stream `dc-leaf` and skip the policy boundaries, which have no telemetry interface in this feature.
- **FR-035**: `snapl status --use-case app_policy` and `snapl dashboard --use-case app_policy` MUST show the use case with the existing views. Drift on a boundary shows the service and consumer it names. No view is added.
- **FR-036**: The demo documentation MUST include an app_policy scenario that runs User Stories 1 to 3 with `snapl` commands and the Source of Truth's proposed changes, and states what is and is not claimed, in the constitution's "claim only what is demonstrated" terms.

### Key Entities

- **Application**: An organisation's application, for example `orders`. Inventory data. Identified by a unique application identifier, with a separate human-friendly name. Owns components.
- **Component**: A part of an application with its own hosts, for example `orders-api`. Inventory data. Its name is unique within its application. Its group of hosts is named `<app id>-<component>` and is the unit every rule refers to.
- **Host**: A workload with an address, a member of one or more components. Inventory data. Its zone follows from its address.
- **Service**: What a component offers: protocol, port range and visibility (private or public). Policy data, owned by the providing application's owner.
- **Consumption**: A consumer component's use of a service. Policy data, owned by the consuming application's owner. Room for an approval state later.
- **Zone**: A named set of address prefixes, for example `corp` and `dc`.
- **Policy Boundary**: Where rules are enforced: the host class, or a named network firewall with its zones.
- **Segmentation Standard**: The organisation's rule for which kinds of boundary enforce traffic from one zone to another.
- **Policy Rule**: A compiled rule on one boundary for one service: destination group, `<app id>-<service>-consumers` source with nested consumer groups, protocol, port range. Owned by the compile step, never edited by people.
- **Protected Set**: The management allowance on every boundary, never reported as undesired and never removed.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: On a freshly deployed app_policy lab, deploying intent and then scanning reads clean: 0 drifted boundaries and 0 drift items.
- **SC-002**: Every consumption in the seed is delivered and every pair without one is blocked, in 100% of traffic checks on a converged lab.
- **SC-003**: An accept added by hand on `fw-01` or `db-01` is reported on the next scan in 100% of runs. After one confirmed reconcile, the next scan is clean, and the traffic the `db-01` bypass let through is blocked again. The whole arc takes no more than 4 operator steps (the hand-made change, scan, reconcile, scan).
- **SC-004**: A drift item on a compiled rule names its service, consumer and boundary, so a reader can tell which application's access was changed without reading device rules.
- **SC-005**: An app owner adds or removes a consumption with one change in the Source of Truth and sees, before merging, every boundary it will touch.
- **SC-006**: After a consumption is removed and deployed, its traffic is blocked on the next check, and no rule for it remains on any boundary.
- **SC-007**: A host added to or removed from a component reaches every affected boundary within one inventory interval, with 0 rules changed and no operator action.
- **SC-008**: No compiled rule is placed on a boundary the standard does not require, across every consumption in the seed.
- **SC-009**: A scan writes nothing to any boundary, and a reconcile writes nothing before confirmation.
- **SC-010**: A converged dcfabric fabric and a converged site_edge still scan clean, with 0 drift items, after this feature lands.
- **SC-011**: Every new boundary shape (a boundary's collected rule set, the Source of Truth's response for policy entities and compiled rules) is pinned by a fixture captured from the live lab, not written by hand.

## Assumptions

- **Sequencing.** Spec 008 ships first. This feature reuses its undesired-config path and `snapl remove` conventions, and does not change site_edge.
- **Stand-ins, honestly named.** The host firewall on Linux hosts stands in for host micro-segmentation agents, which program the same mechanism. A Linux node with a stateful host firewall stands in for a network firewall. The documentation says "the same model", never "works with" a product.
- **One SR Linux device.** `dc-leaf` keeps the network part of the loop (gNMI, health, eBGP from intent). The firewall's routing is lab plumbing (FR-030), so the claim stays inside what is modelled.
- **IPv4, one protocol and one port range per service.** A service that needs two port ranges is two services. IPv6 is out of scope.
- **Inbound only on hosts.** Outbound enforcement on hosts is the consumer side of the same rule and is the natural next slice. It needs no model change.
- **Reconcile is previewed and confirmed on policy boundaries.** Replacing snapl's rule set removes hand-added rules inside it, which Principle VIII.5 treats as destructive, so reconcile previews and asks first (FR-028), and scheduled remediation does not apply (FR-029). Operator deploys of a policy change are not previewed beyond the proposed change in the Source of Truth.
- **Inventory flows automatically; policy does not.** Group membership follows the inventory on a schedule (FR-021). Rules change only when an operator deploys a merged policy change.
- **Credentials.** The SSH private key for the policy boundaries comes from the worker's environment, like the gNMI credentials, and is never stored in the Source of Truth or the repository. Host keys are recorded at lab-up (FR-038); a redeployed lab records new ones.
- **The compile step runs in the Source of Truth.** Its code lives in this repository and is tested like the rest. Whether it runs on proposed-change branches from a read-only repository registration is the first spike (Dependencies).
- **The CMDB lives in the Source of Truth for this demo.** A sync from an external CMDB is a later adapter that writes only the inventory area.

## Dependencies

- **Spec 008**: the site_edge use case. Ships first; its undesired-config handling and demo conventions are reused.
- **Spec 007**: undesired-config detection (FR-026).
- **Spec 013**: `snapl remove` conventions, and FR-012/FR-013, which FR-033 amends.
- **Spec 009**: the drift schedule (FR-029) and the scheduling the inventory interval reuses (FR-021).
- **Spec 016**: device telemetry, which skips the policy boundaries (FR-034).
- **Spike 1**: the Source of Truth's compile step and checks run on proposed-change branches with this repository registered, read-only or read-write.
- **Spike 2**: a Linux host image with the host firewall and an SSH server that runs on arm64.
- **Spike 3**: the firewall node's routing daemon runs on arm64 in the lab and peers with SR Linux.

## Out of Scope

- Zero-trust network access, egress and internet-facing services.
- SR Linux access-control lists as a policy boundary (the next slice), and Kubernetes network policy.
- Approval of consumptions by the provider's owner (FR-006 leaves room).
- Adapters for commercial micro-segmentation products, firewall managers or CMDBs.
- Outbound enforcement on hosts, IPv6, and services with several port ranges.
- New dashboard views, and health for the policy boundaries.
- Scheduled remediation of policy boundaries, and removal of rules outside snapl's rule set.
- Audit records in snapl for membership changes made by the inventory schedule (the Source of Truth's change history is the record).
- Any change to dcfabric's or site_edge's intent, templates or lab.
