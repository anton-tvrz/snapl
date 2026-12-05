# snapl — Agent Knowledge Map

> This file is the entry point for AI coding agents working on this project.
> It provides a comprehensive map of the codebase, conventions, and development workflow.

## What Is This Project?

**snapl** is a network automation prototype that runs a closed intent → deploy → verify → drift → reconcile loop against a real Nokia SR Linux fabric, built as the Network Automation Forum (NAF) Framework's six building blocks, each an independent Python package. It uses:

- **Infrahub** (OpsMill) — Graph-based Source of Truth (SoT) for network inventory and intended state
- **Temporal** — Durable workflow orchestration engine for auditable automation workflows
- **Containerlab** — Nokia SR Linux virtual network labs running locally via Docker/OrbStack
- **Prometheus** — metrics store in the dev stack. It scrapes the worker (Temporal SDK metrics, gNMI call timing) and the dashboard (source health). Data under `.snapl/prometheus/` survives `demo.reset`.
- **GitHub Spec Kit** — Spec-Driven Development methodology governing all implementation

**NAF Loop:** Intent (desired state) -> Executor (deploy) -> Collector (verify) -> Observability (detect drift) -> Orchestrator (coordinate) -> back to Executor

**Use Cases:** Datacenter fabric (`dcfabric`) and site edge (`site_edge`, spec 008, #117) are implemented; site edge is pending its live run (spec 008 PR I) until `specs/008-site-edge/evidence.md` records it. SD-WAN and WAN backbone are roadmap, not started. Don't add seed data, templates or schema for a use case without a spec.

**Claims:** Say only what the lab demonstrates. snapl is single-vendor (SR Linux) and not production-grade. See the constitution's Vision and Principle VI before writing README or docs text.

## Repository Structure

```
snapl/
├── .specify/                   # Spec Kit tooling
│   ├── memory/constitution.md  # Project constitution (governing document)
│   ├── scripts/                # Automation scripts
│   └── templates/              # Spec/plan/task templates
│
├── specs/                      # Feature specifications (one directory per spec)
│
├── packages/                   # NAF building block packages (uv workspace)
│   ├── intent/                 # snapl-intent: SoT, desired state, schemas
│   │   └── snapl_intent/
│   ├── executor/               # snapl-executor: config deployment (gNMI, Jinja2)
│   │   └── snapl_executor/
│   ├── collector/              # snapl-collector: live data retrieval
│   │   └── snapl_collector/
│   ├── observability/          # snapl-observability: drift, audit
│   │   └── snapl_observability/
│   ├── orchestrator/           # snapl-orchestrator: Temporal workflows
│   │   └── snapl_orchestrator/
│   └── presentation/           # snapl-presentation: CLI / API
│       ├── snapl_presentation/
│       └── ui/                 # the dashboard's designed UI (spec 011): React, Vite, TypeScript; Node to build only
│
├── tests/                      # Centralized test suite
│   ├── conftest.py             # Shared fixtures
│   ├── unit/                   # Unit tests per package
│   ├── integration/            # Integration tests
│   └── e2e/                    # End-to-end tests
│
├── containerlab/               # Lab topologies per use case
├── development/                # Docker Compose dev stack (Infrahub, Temporal, Prometheus)
├── changelog/                  # Towncrier changelog fragments
├── tasks/                      # Invoke task runner modules
│
├── dev/                        # Developer documentation (Context Nuggets)
│   ├── adr/                    # Architecture Decision Records
│   ├── commands/               # Reusable AI agent commands
│   ├── guidelines/             # Coding standards and conventions
│   ├── guides/                 # Step-by-step procedures
│   ├── knowledge/              # Architecture explanations
│   ├── prompts/                # Prompt templates
│   └── skills/                 # AI agent skills
│
├── .claude/skills/             # Spec Kit skills for Claude Code
├── pyproject.toml              # Root workspace config (uv + all tool configs)
├── .pre-commit-config.yaml     # Pre-commit hooks (ruff, detect-secrets, gitleaks)
└── .github/                    # CI/CD workflows, PR/issue templates
```

## Workspace Architecture

This is a **uv workspace monorepo** with six packages mapped to NAF building blocks:

| Package              | Import Path            | NAF Block      | Description                                       |
| -------------------- | ---------------------- | -------------- | ------------------------------------------------- |
| `snapl-intent`       | `snapl_intent`         | Intent         | SoT interaction, desired state models, schemas    |
| `snapl-executor`     | `snapl_executor`       | Executor       | Config deployment via gNMI, Jinja2 templates      |
| `snapl-collector`    | `snapl_collector`      | Collector      | Live network data retrieval, telemetry streams    |
| `snapl-observability`| `snapl_observability`  | Observability  | Drift detection, device health, audit logging     |
| `snapl-orchestrator` | `snapl_orchestrator`   | Orchestrator   | Temporal workflows + activities, gNMI call timing |
| `snapl-presentation` | `snapl_presentation`   | Presentation   | `snapl` CLI and the read-only `snapl dashboard`   |

**Dependency direction** (no circular deps):
```
presentation -> orchestrator -> {intent, executor, collector, observability}
observability -> {collector, intent}
executor -> intent
collector -> intent
```

Any package may import another block's models and exceptions. Known deviations are recorded in ADR-0004.

## Key Commands

```bash
# Setup
uv sync --all-groups                    # Install all dependencies

# Development
uv run invoke lint                      # Ruff lint check
uv run invoke format                    # Ruff format
uv run invoke scan                      # Security scan (bandit)

# Testing
uv run invoke test-unit                 # Run unit tests
uv run pytest tests/unit/ -m unit -v    # Direct pytest
uv run invoke test-e2e                  # Demo arc against the live stack (records the run)
uv run invoke test-integration          # Integration tests against the live stack (records the run)

# Operating
uv run invoke orchestrator.start        # Worker; serves metrics on 127.0.0.1:18091 (WORKER_METRICS_PORT=off disables)
uv run snapl dashboard                  # Local read-only dashboard + JSON API (spec 010), metrics charts (012), designed UI (011)
uv run snapl dashboard --archive <file> # The dashboard on a history.archive tarball, nothing running (011)
uv run snapl dashboard --snapshot <out> # One HTML file that opens offline (011)
uv run invoke history.archive           # One tarball: audit DB, metrics snapshot, lab runs, dashboard export
uv run invoke history.purge             # Delete the stored metrics only; refuses while Prometheus runs

# The dashboard's UI (packages/presentation/ui/, Node 22.12+ to build only)
uv run invoke dashboard.build           # npm ci, then build into snapl_presentation/dashboard/static/ui/
uv run invoke dashboard.test            # tsc, ESLint, the generated-types check, Vitest with coverage
uv run invoke dashboard.e2e             # the Playwright check against the fixture server
uv run invoke dashboard.types           # regenerate src/api/schema.d.ts from the OpenAPI snapshot

# Spec-Driven Development
/speckit-constitution                   # View/update constitution
/speckit-specify                        # Create specification
/speckit-plan                           # Create implementation plan
/speckit-tasks                          # Generate task breakdown
/speckit-implement                      # Execute implementation
/speckit-analyze                        # Cross-artifact consistency check
```

## Development Methodology

### Spec-Driven Development (SDD)
A spec (Specify -> Plan -> Tasks -> Implement) is required for a new block, a new capability, or a new kind of write to a device or the SoT. Fixes and refactors need an issue with a reproduction instead.
Constitution is at `.specify/memory/constitution.md`.

### Test-Driven Development (TDD)
Tests are written FIRST, then implementation. Red-Green-Refactor. 80% coverage minimum, as a regression net. The same holds for the dashboard's TypeScript (spec 011 FR-046): a unit with logic gets its Vitest test first, `foo.ts` next to `foo.test.ts`, and the UI's encoding rules are in `dev/skills/dashboard/SKILL.md`. PRs that touch a system boundary (Infrahub shapes, gNMI payloads, templates, drift diff, collect adapter) state what was run against the live lab and what was observed. Bugs found live add a captured real payload as a fixture.

### NAF Contract-First
Each NAF block exposes an abstract base class + Pydantic models as its public interface. The contract lives in each package's `abc.py`. Read it rather than relying on a summary. The Orchestrator composes blocks through these ABCs in Temporal workflows.

### Vendor seams
Vendor-specific code lives only in the gNMI block implementations, Jinja templates, the drift field map and the collect-to-diff adapter (`snapl_orchestrator/adapters/`). Workflows and models never name a vendor.

## Work Tracking

Issues live in `anton-tvrz/snapl`; the board is https://github.com/users/anton-tvrz/projects/4. The board's Auto-add workflow puts new issues and PRs on it. See `dev/guides/tracking-work.md` for the labeling convention, the sub-issue-per-PR pattern, and adding an older issue by hand.

## Conventions

- **Commits:** Conventional commits (`feat:`, `fix:`, `docs:`, etc.)
- **Branching:** Feature branches from `main`, PR to `main`
- **Changelog:** Towncrier fragments in `changelog/` (e.g., `42.added.md`)
- **Line length:** 120 characters
- **Python:** 3.12+, type hints on public functions
- **Formatting:** Ruff (double quotes, space indent, LF line endings)

## Lineage

snapl inherits patterns and code from [project-network-synapse-quattro](https://github.com/anton-tvrz/project-network-synapse-quattro), a network automation platform for Nokia SR Linux datacenter fabrics. Key elements ported:
- Infrahub SoT integration patterns
- Temporal workflow architecture
- Containerlab topologies
- gNMI deployment scripts
- TDD methodology and test fixtures
- CI/CD pipeline structure
- Context Nuggets documentation pattern
