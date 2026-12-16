# Quickstart: App Policy

**Feature**: 019-app-policy | How the feature is run once built. Commands follow the existing `invoke` and `snapl` conventions; none of this has run yet.

## 1. Bring it up

```bash
uv run invoke dev.deps                                  # Infrahub (with task worker), Temporal, Prometheus
uv run invoke demo.up --use-case app_policy             # builds lab images, deploys the lab, records host keys,
                                                        # provisions + seeds, registers infrahub/ as a repository,
                                                        # creates the report-only drift schedule and inventory-sync schedule
uv run invoke orchestrator.start                        # worker (SR Linux + nftables registered)
```

`demo.up` writes `.snapl/app_policy_id_ed25519` and `.snapl/app_policy_known_hosts` on first run.

## 2. User Story 1: publish, consume, deploy

1. In Infrahub, open the `app_policy_rules` generator's output: four `PolicyRule`s (data-model §6).
2. Deploy and scan:

```bash
uv run snapl deploy --use-case app_policy
uv run snapl scan --use-case app_policy                 # 5 boundaries (corp-host, fw-01, web-01, api-01, db-01) + dc-leaf clean
uv run invoke demo.traffic --use-case app_policy        # expected matrix: allowed pairs delivered, the rest blocked
```

To see a proposed change: create a branch in Infrahub, add a consumption (`backoffice-client → orders-api`), open a proposed change. The diff shows the `PolicyRule` changes; the `app_policy_guard` check passes. Close it without merging.

## 3. User Story 2: the bypass

The bypass that gets through: `orders-web` has no consumption of `orders-db`, so web-01 → db-01:5432 is blocked at db-01 (dc→dc is enforced at the host only).

```bash
docker exec clab-app-policy-db-01 nft insert rule inet snapl input ip saddr 10.60.21.10 tcp dport 5432 accept
uv run invoke demo.traffic --use-case app_policy        # web-01 → db-01:5432 now delivered
uv run snapl scan --use-case app_policy                 # db-01 drifted: /policy/foreign-rule[handle=…] undesired
uv run snapl reconcile db-01                            # preview: 1 remove, 0 restores → confirm
uv run snapl scan --use-case app_policy                 # clean
uv run invoke demo.traffic --use-case app_policy        # blocked again
```

The firewall bypass: the same insert on fw-01's `forward` chain for corp-host → db-01:5432 is reported as drift on fw-01 and removed by `snapl reconcile fw-01`, but the traffic check stays blocked throughout, because db-01's host rules still drop it. That is the second layer doing its job, and the demo says so.

The weakening variant: widen the `orders-db` rule's port range on db-01; the scan names `/policy/rule[service=APP0001-orders-db][consumer=APP0001-orders-api] port_max`.

## 4. User Story 3: a consumer stops consuming

On an Infrahub branch delete `backoffice-client → orders-web`; the proposed change shows the consumer group leaving the `orders-web` rule on fw-01 and web-01. Merge, then:

```bash
uv run snapl deploy --use-case app_policy
uv run invoke demo.traffic --use-case app_policy        # backoffice-client → orders-web:443 blocked
```

## 5. User Story 4: inventory

```bash
uv run invoke demo.inventory --use-case app_policy --add api-02 --component APP0001/orders-api
# wait one inventory interval (default 2 min)
uv run invoke demo.traffic --use-case app_policy        # api-02 → db-01:5432 delivered; orders-web → api-02:8080 delivered
uv run invoke demo.inventory --use-case app_policy --remove api-02 --component APP0001/orders-api
```

`demo.inventory` is a convenience over the Infrahub API; the same change made in the Infrahub UI has the same effect.

## 6. User Story 6: a private service across applications

On a branch add `backoffice-client → orders-db`, open a proposed change: the `app_policy_guard` check fails with `orders-db is private to APP0001 (Orders)`; no `PolicyRule` is produced.

## Known limitations (to carry into `docs/demo-scenarios.md`, FR-036)

- Stand-ins: nftables on Linux hosts and a Linux firewall; "the same model as" commercial products, not "works with" them.
- Inbound only on hosts; IPv4 only; one port range per service.
- A rule added by hand with a forged `snapl|…` comment is reported, but a deploy replaces it without a preview (research R10).
- No health for policy boundaries; no new dashboard views.
