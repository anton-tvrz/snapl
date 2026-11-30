"""3-batch schema provisioning against Infrahub.

Schema YAML files live under ``packages/intent/snapl_intent/schemas/`` and are
loaded in three dependency-ordered batches:

    Batch 0 — base/        (dcim, ipam, location, organization)
    Batch 1 — extensions/  (routing_bgp, vrf, ...)
    Batch 2 — project-specific YAMLs directly under schemas/

Each batch must fully land in Infrahub before the next is loaded, because
extensions reference base types and project extensions reference both.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import yaml

from snapl_intent.exceptions import IntentConnectionError, IntentSchemaError
from snapl_intent.models import ProvisionResult

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

BATCH_BASE = 0
BATCH_EXTENSIONS = 1
BATCH_PROJECT = 2

# Bounds for the post-load schema-readiness poll. Infrahub applies a loaded
# schema asynchronously (its task-worker registers the kinds/attributes after
# ``schema.load`` returns), so seeding immediately would race that registration
# and the SDK would silently drop unknown attributes from create payloads (#87).
_READINESS_TIMEOUT_S = 30.0
_READINESS_INTERVAL_S = 0.5

_BATCH_DIRS = {
    BATCH_BASE: "base",
    BATCH_EXTENSIONS: "extensions",
}


def discover_schema_batches(schemas_root: Path) -> list[list[Path]]:
    """Return the three dependency-ordered batches of schema files.

    Returns a list of 3 lists: ``[base_files, extension_files, project_files]``.
    Project-specific files live directly under ``schemas_root``; subdirectory
    files belong to base or extensions.
    """
    if not schemas_root.is_dir():
        raise IntentSchemaError(f"Schemas directory does not exist: {schemas_root}")

    base = sorted((schemas_root / _BATCH_DIRS[BATCH_BASE]).glob("*.yml"))
    extensions = sorted((schemas_root / _BATCH_DIRS[BATCH_EXTENSIONS]).glob("*.yml"))
    project = sorted(p for p in schemas_root.glob("*.yml") if p.is_file())

    return [base, extensions, project]


def collect_extension_attributes(schemas: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    """Map each extended kind to the attribute names our YAML adds to it.

    Project schema files extend existing kinds via ``extensions.nodes[].kind``
    with new ``attributes`` (e.g. ``DcimDevice`` gains ``use_case`` and
    ``lab_node_name``). These are exactly the attributes Infrahub registers
    asynchronously and the SDK silently drops from create payloads if seeding
    races ahead (#87) — so they are what the readiness poll waits on. Extension
    target kinds always surface in ``schema.all`` (they extend live kinds), so
    requiring them carries no false-timeout risk from abstract generics.
    """
    expected: dict[str, set[str]] = {}
    for schema in schemas:
        nodes = ((schema or {}).get("extensions") or {}).get("nodes") or []
        for node in nodes:
            kind = node.get("kind")
            if not kind:
                continue
            names = {a["name"] for a in (node.get("attributes") or []) if a.get("name")}
            if names:
                expected.setdefault(kind, set()).update(names)
    return expected


def _names(items: Iterable[dict[str, Any]] | None) -> set[str]:
    return {item["name"] for item in (items or []) if item.get("name")}


def collect_expected_schema(batches: Iterable[Iterable[dict[str, Any]]]) -> dict[str, set[str]]:
    """Map each kind the readiness poll waits for to the names it must expose.

    ``batches`` holds the parsed schema files, batch by batch, in the order
    ``discover_schema_batches`` returns them. Three things race registration
    after ``schema.load`` (#87, spec 008 R5):

    - the attributes any file's ``extensions`` add to a kind (#87);
    - the relationships the project batch's ``extensions`` add (``ingress_acl``);
    - every node the project batch declares, a kind nothing could see before
      this load, with its attributes and relationships.

    Base and extension nodes are not waited on as kinds, and the relationships
    earlier batches add to generics are not either: they predate any seed.
    """
    batches = [list(batch) for batch in batches]
    project = batches[BATCH_PROJECT] if len(batches) > BATCH_PROJECT else []
    expected = collect_extension_attributes(schema for batch in batches for schema in batch)
    for schema in project:
        for node in ((schema or {}).get("extensions") or {}).get("nodes") or []:
            kind = node.get("kind")
            names = _names(node.get("relationships"))
            if kind and names:
                expected.setdefault(kind, set()).update(names)
    for schema in project:
        for node in (schema or {}).get("nodes") or []:
            if node.get("namespace") and node.get("name"):
                kind = f"{node['namespace']}{node['name']}"
                expected.setdefault(kind, set()).update(
                    _names(node.get("attributes")) | _names(node.get("relationships"))
                )
    return expected


def _live_names(schema_node: Any) -> set[str]:
    """Attribute and relationship names a live schema node (``NodeSchemaAPI``) exposes."""
    fields = list(getattr(schema_node, "attributes", None) or []) + list(
        getattr(schema_node, "relationships", None) or []
    )
    return {name for name in (getattr(f, "name", None) for f in fields) if name}


def _unsatisfied_schema(
    registry: Any,
    expected: dict[str, set[str]],
) -> dict[str, set[str]]:
    """Return the expected kind→names not yet visible in the live registry."""
    registry = registry or {}
    missing: dict[str, set[str]] = {}
    for kind, attrs in expected.items():
        live = _live_names(registry.get(kind)) if hasattr(registry, "get") else set()
        absent = attrs - live
        if absent:
            missing[kind] = absent
    return missing


def _extract_errors(response: Any) -> str | None:
    """Return a concatenated error string from an SDK response, or ``None``."""
    errors = response.get("errors") if isinstance(response, dict) else getattr(response, "errors", None)

    if not errors:
        return None

    if isinstance(errors, list):
        return "; ".join((e.get("message") or str(e)) if isinstance(e, dict) else str(e) for e in errors)
    if isinstance(errors, dict):
        parts = []
        for key, value in errors.items():
            if isinstance(value, list):
                parts.append(f"{key}: " + "; ".join(str(v) for v in value))
            else:
                parts.append(f"{key}: {value}")
        return "; ".join(parts)
    return str(errors)


def _schema_updated(response: Any) -> bool:
    """Whether one ``schema.load`` call changed the schema (#68).

    The SDK's response compares the schema hash before and after the load. A
    response that doesn't say (an older SDK, a bare dict) counts as changed:
    not knowing must not read as "nothing changed".
    """
    updated = getattr(response, "schema_updated", None)
    return updated if isinstance(updated, bool) else True


class SchemaLoader:
    """Load schema YAML files into Infrahub in dependency order."""

    def __init__(
        self,
        *,
        client: Any,
        schemas_root: Path,
        use_case: str = "dcfabric",
        branch: str | None = None,
        readiness_timeout: float = _READINESS_TIMEOUT_S,
        readiness_interval: float = _READINESS_INTERVAL_S,
    ) -> None:
        self._client = client
        self._schemas_root = schemas_root
        self._use_case = use_case
        self._branch = branch
        self._readiness_timeout = readiness_timeout
        self._readiness_interval = readiness_interval

    async def load(self) -> ProvisionResult:
        batches = discover_schema_batches(self._schemas_root)
        total_loaded = 0
        changed = False
        parsed: list[list[dict[str, Any]]] = []

        for batch in batches:
            schemas = [self._parse_yaml(path) for path in batch]
            parsed.append(schemas)
            if not batch:
                continue
            try:
                response = await self._client.schema.load(
                    schemas=schemas,
                    branch=self._branch,
                )
            except (OSError, TimeoutError) as exc:
                raise IntentConnectionError(f"Infrahub unreachable: {exc}") from exc

            error_text = _extract_errors(response)
            if error_text:
                raise IntentSchemaError(f"Schema validation failed: {error_text}")

            total_loaded += len(batch)
            changed = changed or _schema_updated(response)

        # Infrahub applies the schema asynchronously; block until what we just
        # loaded is visible (new kinds, and what extensions add to old ones) so
        # a following seed doesn't race registration and silently drop it (#87).
        await self._await_schema_ready(collect_expected_schema(parsed))

        return ProvisionResult(
            use_case=self._use_case,
            schemas_loaded=total_loaded,
            changed=changed,
        )

    async def _await_schema_ready(self, expected: dict[str, set[str]]) -> None:
        """Poll the live schema until every expected kind exposes its attributes and relationships.

        Uses ``refresh=True`` so each poll re-fetches from the server (bypassing
        the SDK's cached schema, which is the thing lagging) and leaves the SDK
        cache current for the subsequent seed. Bounded — raises on timeout.
        """
        if not expected:
            return

        deadline = time.monotonic() + self._readiness_timeout
        missing: dict[str, set[str]] = {}
        while True:
            try:
                registry = await self._client.schema.all(branch=self._branch, refresh=True)
            except (OSError, TimeoutError) as exc:
                raise IntentConnectionError(f"Infrahub unreachable: {exc}") from exc

            missing = _unsatisfied_schema(registry, expected)
            if not missing:
                return
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(self._readiness_interval)

        detail = "; ".join(f"{kind}: {', '.join(sorted(attrs))}" for kind, attrs in sorted(missing.items()))
        raise IntentSchemaError(f"Schema not ready after {self._readiness_timeout}s — not registered: {detail}")

    def _parse_yaml(self, path: Path) -> dict[str, Any]:
        try:
            data = yaml.safe_load(path.read_text())
        except yaml.YAMLError as exc:
            raise IntentSchemaError(f"Malformed schema YAML {path}: {exc}") from exc
        return data or {}
