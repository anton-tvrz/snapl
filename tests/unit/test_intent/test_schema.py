"""Unit tests for the 3-batch schema provisioning logic.

Covers discovery, ordering, idempotent load, and translation of SDK errors.
Tests run against a mock client — no Infrahub required.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

if TYPE_CHECKING:
    from pathlib import Path

import pytest

from snapl_intent.exceptions import IntentConnectionError, IntentSchemaError
from snapl_intent.infrahub.schema import (
    BATCH_BASE,
    BATCH_EXTENSIONS,
    BATCH_PROJECT,
    SchemaLoader,
    discover_schema_batches,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


class TestDiscoverSchemaBatches:
    def test_discovers_three_batches_in_order(self, intent_package_root: Path):
        batches = discover_schema_batches(intent_package_root / "schemas")

        assert len(batches) == 3
        base, extensions, project = batches

        assert all(p.parent.name == "base" for p in base), base
        assert all(p.parent.name == "extensions" for p in extensions), extensions
        assert all(p.parent.name == "schemas" for p in project), project

    def test_base_batch_contains_expected_files(self, intent_package_root: Path):
        base = discover_schema_batches(intent_package_root / "schemas")[BATCH_BASE]
        names = {p.name for p in base}

        assert names == {"dcim.yml", "ipam.yml", "location.yml", "organization.yml"}

    def test_project_batch_contains_expected_files(self, intent_package_root: Path):
        project = discover_schema_batches(intent_package_root / "schemas")[BATCH_PROJECT]
        names = {p.name for p in project}

        # Project-specific Batch 3 — excludes README.md and non-yml files.
        assert "network_device.yml" in names
        assert "network_interface.yml" in names
        assert "business_intent.yml" in names
        assert "network_acl.yml" in names  # spec 008: the ACL lives in one Batch 3 file (R4)
        assert all(p.suffix == ".yml" for p in project)

    def test_batches_are_lexicographically_sorted(self, intent_package_root: Path):
        base = discover_schema_batches(intent_package_root / "schemas")[BATCH_BASE]
        assert [p.name for p in base] == sorted(p.name for p in base)

    def test_missing_directory_raises(self, tmp_path: Path):
        with pytest.raises(IntentSchemaError):
            discover_schema_batches(tmp_path / "does-not-exist")


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


class TestSchemaLoader:
    def _make_client(self, *, registry: dict | None = None) -> MagicMock:
        from tests.conftest import ready_schema_registry

        client = MagicMock()
        client.schema = MagicMock()
        client.schema.load = AsyncMock(return_value={"errors": []})
        # Post-load readiness poll (#87) — default to a fully-registered schema.
        client.schema.all = AsyncMock(
            return_value=ready_schema_registry() if registry is None else registry,
        )
        return client

    async def test_load_calls_client_three_times_in_order(self, intent_package_root: Path):
        client = self._make_client()
        loader = SchemaLoader(client=client, schemas_root=intent_package_root / "schemas")

        result = await loader.load()

        # One call per non-empty batch.
        assert client.schema.load.await_count == 3
        # Batches sized as expected.
        assert result.schemas_loaded >= 7  # 4 base + 3 extensions + >=3 project

    async def test_load_aggregates_schema_count(self, intent_package_root: Path):
        client = self._make_client()
        loader = SchemaLoader(client=client, schemas_root=intent_package_root / "schemas")

        result = await loader.load()

        assert result.use_case == "dcfabric"
        assert result.schemas_loaded == 4 + 3 + 4  # base + extensions + project

    async def test_load_raises_schema_error_on_validation_failure(self, intent_package_root: Path):
        client = self._make_client()
        client.schema.load.return_value = {"errors": [{"message": "bad kind"}]}
        loader = SchemaLoader(client=client, schemas_root=intent_package_root / "schemas")

        with pytest.raises(IntentSchemaError) as exc_info:
            await loader.load()

        assert "bad kind" in str(exc_info.value)

    async def test_load_translates_connection_error(self, intent_package_root: Path):
        client = self._make_client()
        client.schema.load.side_effect = OSError("connection refused")
        loader = SchemaLoader(client=client, schemas_root=intent_package_root / "schemas")

        with pytest.raises(IntentConnectionError):
            await loader.load()

    async def test_load_idempotent_reports_no_change(self, intent_package_root: Path):
        client = self._make_client()
        # Infrahub reports no diff — our wrapper should still succeed without
        # an exception being raised.
        client.schema.load.return_value = {"errors": []}
        loader = SchemaLoader(client=client, schemas_root=intent_package_root / "schemas")

        first = await loader.load()
        second = await loader.load()

        assert first.schemas_loaded == second.schemas_loaded
        assert client.schema.load.await_count == 6  # 3 batches x 2 invocations


class TestProvisionReportsWhetherAnythingChanged:
    """``changed`` was always True (#68). Infrahub's load response carries the
    schema hash before and after, and the SDK exposes that as ``schema_updated``."""

    def _client(self, *responses) -> MagicMock:
        from tests.conftest import ready_schema_registry

        client = MagicMock()
        client.schema = MagicMock()
        client.schema.load = AsyncMock(side_effect=list(responses))
        client.schema.all = AsyncMock(return_value=ready_schema_registry())
        return client

    @staticmethod
    def _response(*, updated: bool):
        from infrahub_sdk.schema import SchemaLoadResponse

        return SchemaLoadResponse(hash="new" if updated else "same", previous_hash="same")

    async def test_no_batch_changed_the_schema(self, intent_package_root: Path):
        client = self._client(*[self._response(updated=False)] * 3)

        result = await SchemaLoader(client=client, schemas_root=intent_package_root / "schemas").load()

        assert result.changed is False

    async def test_one_batch_changed_the_schema(self, intent_package_root: Path):
        client = self._client(
            self._response(updated=False), self._response(updated=True), self._response(updated=False)
        )

        result = await SchemaLoader(client=client, schemas_root=intent_package_root / "schemas").load()

        assert result.changed is True

    async def test_a_response_that_does_not_say_is_reported_as_changed(self, intent_package_root: Path):
        """Not knowing must not read as "nothing changed": a caller may skip a re-seed on that."""
        client = self._client(*[{"errors": []}] * 3)

        result = await SchemaLoader(client=client, schemas_root=intent_package_root / "schemas").load()

        assert result.changed is True


class TestSchemaReadiness:
    """After loading, the loader must block until Infrahub has actually
    registered the extension attributes — otherwise a following seed races the
    async schema apply and the SDK silently drops unknown attributes (#87)."""

    def _make_client(self, *, all_side_effect=None, all_return=None) -> MagicMock:
        client = MagicMock()
        client.schema = MagicMock()
        client.schema.load = AsyncMock(return_value={"errors": []})
        if all_side_effect is not None:
            client.schema.all = AsyncMock(side_effect=all_side_effect)
        else:
            client.schema.all = AsyncMock(return_value=all_return)
        return client

    async def test_load_polls_until_extension_attributes_registered(self, intent_package_root: Path):
        from tests.conftest import ready_schema_registry

        # First poll: schema not yet applied (empty). Second: fully registered.
        client = self._make_client(all_side_effect=[{}, ready_schema_registry()])
        loader = SchemaLoader(
            client=client,
            schemas_root=intent_package_root / "schemas",
            readiness_interval=0,
        )

        result = await loader.load()

        assert result.schemas_loaded == 4 + 3 + 4
        assert client.schema.all.await_count == 2
        # Each poll must force a server refresh — the SDK's cached schema is the
        # thing lagging, so a cache read would loop forever.
        for call in client.schema.all.await_args_list:
            assert call.kwargs.get("refresh") is True

    async def test_load_raises_when_schema_never_becomes_ready(self, intent_package_root: Path):
        client = self._make_client(all_return={})  # schema never registers
        loader = SchemaLoader(
            client=client,
            schemas_root=intent_package_root / "schemas",
            readiness_timeout=0.05,
            readiness_interval=0.01,
        )

        with pytest.raises(IntentSchemaError, match="not ready"):
            await loader.load()

    async def test_load_without_extension_attributes_skips_the_poll(self, tmp_path: Path):
        # A schemas tree with no extension attributes has nothing to wait on.
        (tmp_path / "base").mkdir()
        (tmp_path / "extensions").mkdir()
        (tmp_path / "empty.yml").write_text("nodes: []\n")
        client = self._make_client(all_side_effect=[{}])
        loader = SchemaLoader(client=client, schemas_root=tmp_path)

        await loader.load()

        client.schema.all.assert_not_awaited()


class TestCollectExtensionAttributes:
    def test_collects_project_extension_attributes(self, intent_package_root: Path):
        import yaml

        from snapl_intent.infrahub.schema import collect_extension_attributes, discover_schema_batches

        parsed = [
            yaml.safe_load(p.read_text()) or {}
            for batch in discover_schema_batches(intent_package_root / "schemas")
            for p in batch
        ]
        expected = collect_extension_attributes(parsed)

        # The exact silently-dropped attributes from #87.
        assert "use_case" in expected["DcimDevice"]
        assert "lab_node_name" in expected["DcimDevice"]


class TestReadinessCoversNewKindsAndRelationships:
    """Spec 008 R5: a brand-new kind, or a relationship an extension adds, races
    registration just as an extension attribute does (#87), so the poll waits
    for those too."""

    def _expected(self, intent_package_root: Path) -> dict[str, set[str]]:
        import yaml

        from snapl_intent.infrahub.schema import collect_expected_schema

        batches = discover_schema_batches(intent_package_root / "schemas")
        parsed = [[yaml.safe_load(p.read_text()) or {} for p in batch] for batch in batches]
        return collect_expected_schema(parsed)

    def test_the_acl_kinds_and_the_binding_are_expected(self, intent_package_root: Path):
        expected = self._expected(intent_package_root)

        assert {"name", "description", "device"} <= expected["SecurityAccessList"]
        assert {"sequence", "action", "source_prefix", "destination_prefix", "description", "access_list"} <= expected[
            "SecurityAccessListEntry"
        ]
        assert "ingress_acl" in expected["InterfacePhysical"]
        assert "access_lists" in expected["DcimDevice"]
        # What #87 was about is still waited on.
        assert {"use_case", "lab_node_name"} <= expected["DcimDevice"]

    def test_only_project_nodes_are_waited_on_as_new_kinds(self, intent_package_root: Path):
        """Base and extension kinds were there before this load ran, and the
        relationships earlier batches add to generics predate any seed."""
        expected = self._expected(intent_package_root)
        assert "DcimDeviceType" not in expected
        assert "RoutingPolicy" not in expected
        assert "DcimGenericDevice" not in expected

    def _client(self, registries: list) -> MagicMock:
        client = MagicMock()
        client.schema = MagicMock()
        client.schema.load = AsyncMock(return_value={"errors": []})
        client.schema.all = AsyncMock(side_effect=registries)
        return client

    async def test_the_poll_waits_for_a_new_kind(self, intent_package_root: Path):
        from tests.conftest import ready_schema_registry

        not_yet = ready_schema_registry()
        del not_yet["SecurityAccessList"]
        client = self._client([not_yet, ready_schema_registry()])

        await SchemaLoader(client=client, schemas_root=intent_package_root / "schemas", readiness_interval=0).load()

        assert client.schema.all.await_count == 2

    async def test_a_relationship_registered_as_one_satisfies_the_poll(self, intent_package_root: Path):
        """The live registry lists relationships apart from attributes."""
        from types import SimpleNamespace

        from tests.conftest import ready_schema_registry

        registry = ready_schema_registry()
        iface = registry["InterfacePhysical"]
        registry["InterfacePhysical"] = SimpleNamespace(
            kind="InterfacePhysical",
            attributes=[a for a in iface.attributes if a.name != "ingress_acl"],
            relationships=[SimpleNamespace(name="ingress_acl")],
        )
        client = self._client([registry])

        await SchemaLoader(client=client, schemas_root=intent_package_root / "schemas", readiness_interval=0).load()

        assert client.schema.all.await_count == 1

    async def test_a_timeout_names_the_missing_kind_and_relationship(self, intent_package_root: Path):
        from types import SimpleNamespace

        from tests.conftest import ready_schema_registry

        registry = ready_schema_registry()
        del registry["SecurityAccessListEntry"]
        iface = registry["InterfacePhysical"]
        registry["InterfacePhysical"] = SimpleNamespace(
            kind="InterfacePhysical", attributes=[a for a in iface.attributes if a.name != "ingress_acl"]
        )
        client = MagicMock()
        client.schema = MagicMock()
        client.schema.load = AsyncMock(return_value={"errors": []})
        client.schema.all = AsyncMock(return_value=registry)
        loader = SchemaLoader(
            client=client,
            schemas_root=intent_package_root / "schemas",
            readiness_timeout=0.05,
            readiness_interval=0.01,
        )

        with pytest.raises(IntentSchemaError) as caught:
            await loader.load()

        message = str(caught.value)
        assert "SecurityAccessListEntry" in message
        assert "ingress_acl" in message


# ---------------------------------------------------------------------------
# Batch indices
# ---------------------------------------------------------------------------


def test_batch_indices_are_sequential():
    assert BATCH_BASE == 0
    assert BATCH_EXTENSIONS == 1
    assert BATCH_PROJECT == 2
