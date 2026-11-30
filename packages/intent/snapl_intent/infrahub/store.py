"""Infrahub-backed implementation of :class:`IntentStore`.

Phase 3 (US1) ships ``get_desired_state``. Later phases append
``provision_schema``, ``seed``, ``get_schema`` and ``delete_device`` to this
class. Keeping all store methods in one class keeps the boundary between the
Intent contract and the Infrahub SDK in a single place.

The class accepts an injected client in the constructor; production callers
typically create one via :func:`snapl_intent.infrahub.client.build_client` or
:func:`client_session`, while tests pass a mock.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from uuid import UUID

from infrahub_sdk.exceptions import SchemaNotFoundError

from snapl_intent.abc import IntentStore
from snapl_intent.exceptions import (
    IntentAttributionError,
    IntentDeletionError,
    IntentNotFoundError,
    IntentSchemaError,
)
from snapl_intent.infrahub.schema import SchemaLoader, discover_schema_batches
from snapl_intent.infrahub.sdk_errors import sdk_errors_as_domain_errors
from snapl_intent.infrahub.seed import SeedIngester
from snapl_intent.models import (
    AclBinding,
    AclEntry,
    BGPSession,
    DeleteResult,
    DesiredState,
    Device,
    Interface,
    ProvisionResult,
    RoutingPolicy,
    Schema,
    SeedResult,
)

# Root of the packaged schema YAML tree — resolved once at import time so
# callers don't need to know where the files live on disk.
_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
_SCHEMAS_ROOT = _PACKAGE_ROOT / "schemas"
_SEED_ROOT = _PACKAGE_ROOT / "seed"


# The Infrahub kind representing our Device. The base schema-library uses
# ``DcimDevice``; project-specific extensions layer on top without changing
# the kind.
DEVICE_KIND = "DcimDevice"

# Child kinds carrying a device's config intent. Live device nodes expose no
# usable interface/session peers, so desired state is assembled from
# child-side queries filtered by ``device__ids`` (#33).
INTERFACE_KIND = "InterfacePhysical"
SESSION_KIND = "RoutingBGPSession"
POLICY_KIND = "RoutingPolicy"
# Spec 008: a list hangs off its device; its entries hang off the list.
ACL_KIND = "SecurityAccessList"
ACL_ENTRY_KIND = "SecurityAccessListEntry"

# Schema namespaces declared in the packaged YAML tree. ``get_schema`` uses
# this set to filter out Infrahub built-ins (Core*, Builtin*, Profile*) from
# the provisioned kind list.
_PROJECT_NAMESPACES: tuple[str, ...] = (
    "Dcim",
    "Interface",
    "Ipam",
    "Location",
    "Organization",
    "Routing",
    "Business",
    "Security",
)


logger = logging.getLogger(__name__)


def _is_project_kind(kind: str) -> bool:
    return any(kind.startswith(ns) for ns in _PROJECT_NAMESPACES)


def _value(node: Any, attr: str, default: Any = None) -> Any:
    """Read a scalar attribute off an SDK node safely.

    Infrahub SDK attributes expose their scalar as ``.value``. Mocks in tests
    follow the same shape via :class:`types.SimpleNamespace`.
    """
    obj = getattr(node, attr, None)
    if obj is None:
        return default
    return getattr(obj, "value", default)


def _peers(node: Any, attr: str) -> list[Any]:
    """Read a cardinality-many relation off an SDK node."""
    obj = getattr(node, attr, None)
    if obj is None:
        return []
    peers = getattr(obj, "peers", None)
    return list(peers) if peers is not None else []


def _resolve_peer(rel: Any) -> Any | None:
    """Resolve a ``RelatedNode``-like relation object to its peer node, or None.

    The live SDK's ``.peer`` is a property that *raises* when the relation is
    unset or the peer isn't in the SDK store — degrade to None rather than let
    it propagate. Used for both cardinality-one relations and the individual
    peers of a cardinality-many relation (#45).
    """
    if rel is None:
        return None
    try:
        return rel.peer
    except Exception:
        return None


def _peer_node(node: Any, attr: str) -> Any | None:
    """Resolve a cardinality-one relation's peer node, or None."""
    return _resolve_peer(getattr(node, attr, None))


def _peer_id(node: Any, attr: str) -> str | None:
    """Read the id of the peer on a cardinality-one relation.

    Prefer the relation's own ``id``: the live SDK fills it from the query
    response, so it survives the store miss that makes ``.peer`` raise (#46).
    Fall back to the resolved peer for relation objects exposing only ``.peer``.

    Stringify the id: some SDK nodes expose ``id`` as a ``uuid.UUID`` object
    rather than a string, and the grouping keys (``str(node.id)``) assume
    str — a raw UUID silently drops the child from its device group (#48).
    """
    rel = getattr(node, attr, None)
    peer_id = getattr(rel, "id", None)
    if peer_id is None:
        peer_id = getattr(_resolve_peer(rel), "id", None)
    return str(peer_id) if peer_id is not None else None


def _peer_value(node: Any, rel_attr: str, value_attr: str, default: Any = None) -> Any:
    """Read a scalar attribute off a cardinality-one relation's peer."""
    peer = _peer_node(node, rel_attr)
    if peer is None:
        return default
    return _value(peer, value_attr, default=default)


def _split_cidr(raw: Any) -> tuple[str | None, int | None]:
    """Split a CIDR value (str or ipaddress object) into (address, prefixlen)."""
    if not raw:
        return None, None
    text = str(raw)
    address, _, prefix = text.partition("/")
    return address or None, int(prefix) if prefix.isdigit() else None


def _select_interface_ip(
    candidates: list[tuple[str, int | None]],
) -> tuple[str | None, int | None]:
    """Pick a deterministic address from an interface's ``ip_addresses``.

    A dual-stack interface exposes both an IPv4 and an IPv6 peer, and SDK
    relation order isn't stable — taking the first truthy address flips the
    rendered config and drift comparison between runs. Prefer IPv4 (no ``:``),
    falling back to the first candidate (#48).
    """
    for address, prefix in candidates:
        if ":" not in address:
            return address, prefix
    return candidates[0] if candidates else (None, None)


# SoT ``status`` values under which a child's config is admin-enabled (#47).
_ENABLED_STATUSES = frozenset({"active", "provisioning", "maintenance", "outage"})


def _status_enabled(node: Any) -> bool:
    """Map a child node's SoT ``status`` to admin enablement.

    One rule for every child kind. ``status`` tracks lifecycle, not admin
    state, so lifecycle and operational annotations keep the config enabled:
    rendering a ``provisioning`` link admin-shutdown takes it down exactly
    when it is first pushed, and the observer then flags it as drift.

    InterfacePhysical (``DcimInterface.status``, schemas/base/dcim.yml):
        active, provisioning, maintenance, outage, None -> enabled
        free, disabled, deleted                         -> disabled
    RoutingBGPSession (``RoutingProtocol.status``, schemas/extensions/routing.yml):
        active, None                                    -> enabled
        disabled, deleted                               -> disabled

    No status means the SoT has no opinion, so the config stays enabled. Any
    other value is disabled: an unrecognised lifecycle state is not
    confirmed live.
    """
    status = _value(node, "status")
    return status is None or status in _ENABLED_STATUSES


def _policy_names(state: DesiredState) -> set[str]:
    """Every routing policy a state's sessions name, for import or export."""
    return {name for session in state.bgp_sessions for name in (session.import_policy, session.export_policy) if name}


def _text(raw: Any) -> str | None:
    """An IPNetwork value as text: the SDK may hand back an ``ipaddress`` object."""
    return None if raw is None or raw == "" else str(raw)


def _group_by_device(
    nodes: list[Any], device_ids: list[str], *, kind: str, parent: str = "device"
) -> dict[str, list[Any]]:
    """Group children from a ``<parent>__ids`` query onto the queried parents.

    Query membership attributes a child, not peer resolution: with one device
    queried, every child returned is that device's. Across several devices the
    ``device`` relation's id picks the parent. A child naming no queried
    device can't be placed, and leaving it out would read as live-only config
    downstream, which reconcile could remove (#46), so refuse instead.
    """
    queried = set(device_ids)
    grouped: dict[str, list[Any]] = {}
    unattributed: list[str] = []
    for node in nodes:
        device_ref = device_ids[0] if len(device_ids) == 1 else _peer_id(node, parent)
        if device_ref in queried:
            grouped.setdefault(device_ref, []).append(node)
        else:
            unattributed.append(str(node.id))
    if unattributed:
        raise IntentAttributionError(
            f"{len(unattributed)} {kind} node(s) name no queried device: {', '.join(unattributed)}"
        )
    return grouped


class InfrahubIntentStore(IntentStore):
    """Concrete :class:`IntentStore` backed by Infrahub."""

    def __init__(self, *, client: Any, branch: str = "main") -> None:
        """Construct a store.

        Args:
            client: An :class:`infrahub_sdk.InfrahubClient` (or compatible mock).
            branch: Default Infrahub branch for queries.
        """
        self._client = client
        self._default_branch = branch

    # ------------------------------------------------------------------ US1

    @property
    def client(self):
        """The underlying Infrahub SDK client.

        Exposed so callers that need to interrogate the *instance* rather
        than the data — the identity check in #107, for example — do not
        have to reach into a private attribute.
        """
        return self._client

    async def get_desired_state(
        self,
        *,
        device_id: UUID | None = None,
        use_case: str | None = None,
        role: str | None = None,
        name: str | None = None,
        branch: str | None = None,
    ) -> list[DesiredState]:
        filters: dict[str, Any] = {}
        if device_id is not None:
            filters["ids"] = [str(device_id)]
        if use_case is not None:
            filters["use_case__value"] = use_case
        if role is not None:
            filters["role__value"] = role
        if name is not None:
            filters["name__value"] = name

        resolved_branch = branch or self._default_branch
        device_nodes = await self._filters(kind=DEVICE_KIND, branch=resolved_branch, **filters)
        if not device_nodes:
            return []

        # Live device nodes carry no usable interface/session peers, so the
        # config intent is queried from the child side in two batch calls
        # and grouped back onto the devices (#33).
        device_ids = [str(node.id) for node in device_nodes]
        relation_kwargs: dict[str, Any] = {
            "branch": resolved_branch,
            "device__ids": device_ids,
            "prefetch_relationships": True,
            "populate_store": True,
        }
        # Independent round-trips, so they overlap (#49).
        iface_nodes, session_nodes, acl_nodes = await asyncio.gather(
            self._filters(kind=INTERFACE_KIND, **relation_kwargs),
            self._filters(kind=SESSION_KIND, **relation_kwargs),
            self._acl_lists(relation_kwargs),
        )

        ifaces_by_device = _group_by_device(iface_nodes, device_ids, kind=INTERFACE_KIND)
        sessions_by_device = _group_by_device(session_nodes, device_ids, kind=SESSION_KIND)
        acls_by_device = _group_by_device(acl_nodes, device_ids, kind=ACL_KIND)
        entries_by_acl = await self._acl_entries(acl_nodes, branch=resolved_branch)
        acl_names = {str(acl.id): _value(acl, "name") for acl in acl_nodes}

        states: list[DesiredState] = []
        for node in device_nodes:
            device = self._node_to_device(node)
            node_id = str(node.id)
            states.append(
                DesiredState(
                    device=device,
                    interfaces=[
                        self._node_to_interface(iface, device_id=device.id)
                        for iface in ifaces_by_device.get(node_id, [])
                    ],
                    bgp_sessions=[
                        self._node_to_bgp_session(session, device_id=device.id)
                        for session in sessions_by_device.get(node_id, [])
                    ],
                    acl_entries=sorted(
                        (
                            self._node_to_acl_entry(entry, device_id=device.id, acl_name=_value(acl, "name"))
                            for acl in acls_by_device.get(node_id, [])
                            for entry in entries_by_acl.get(str(acl.id), [])
                        ),
                        key=lambda e: (e.acl_name, e.sequence),
                    ),
                    acl_bindings=self._bindings(ifaces_by_device.get(node_id, []), device.id, acl_names),
                )
            )
        await self._attach_policies(states, branch=resolved_branch)
        return states

    async def _acl_lists(self, relation_kwargs: dict[str, Any]) -> list[Any]:
        """The queried devices' access lists, or none on an SoT not yet given their kind.

        A stack that runs this code before re-provisioning has no ACL kinds, so
        no ACL intent can exist there. Reading that as "no lists" keeps every
        other use case's reads working until ``invoke demo.seed`` provisions it.
        """
        try:
            return list(await self._client.filters(kind=ACL_KIND, **relation_kwargs) or [])
        except SchemaNotFoundError:
            logger.warning(
                "%s is not in the Source of Truth's schema: reading no access lists. "
                "Provision the schema (uv run invoke demo.seed) to hold ACL intent.",
                ACL_KIND,
            )
            return []
        except Exception:
            # Every other failure takes the store's one translation path (#62).
            with sdk_errors_as_domain_errors():
                raise

    async def _acl_entries(self, acl_nodes: list[Any], *, branch: str) -> dict[str, list[Any]]:
        """Read every list's entries in one call, grouped by list id (spec 008).

        No list, no read: a use case without ACLs costs nothing more.
        """
        if not acl_nodes:
            return {}
        acl_ids = [str(acl.id) for acl in acl_nodes]
        entries = await self._filters(
            kind=ACL_ENTRY_KIND,
            branch=branch,
            access_list__ids=acl_ids,
            prefetch_relationships=True,
            populate_store=True,
        )
        return _group_by_device(entries, acl_ids, kind=ACL_ENTRY_KIND, parent="access_list")

    @staticmethod
    def _bindings(ifaces: list[Any], device_id: UUID, acl_names: dict[str, str]) -> list[AclBinding]:
        """An interface's ``ingress_acl`` is the binding; the list's name comes from this read's lists."""
        bindings: list[AclBinding] = []
        for iface in ifaces:
            acl_id = _peer_id(iface, "ingress_acl")
            if not acl_id:
                continue
            name = acl_names.get(acl_id) or _peer_value(iface, "ingress_acl", "name")
            if name:
                bindings.append(
                    AclBinding(device_id=device_id, interface=_value(iface, "name", default=""), acl_name=name)
                )
        return sorted(bindings, key=lambda b: b.interface)

    @staticmethod
    def _node_to_acl_entry(node: Any, *, device_id: UUID, acl_name: str) -> AclEntry:
        return AclEntry(
            id=UUID(str(node.id)),
            device_id=device_id,
            acl_name=acl_name,
            sequence=_value(node, "sequence"),
            action=_value(node, "action"),
            source_prefix=_text(_value(node, "source_prefix")),
            destination_prefix=_text(_value(node, "destination_prefix")),
            description=_value(node, "description"),
        )

    async def _attach_policies(self, states: list[DesiredState], *, branch: str) -> None:
        """Give each state the routing policies its sessions name (#317).

        One read for every device. A name with no policy behind it is left out
        rather than raised here, where it would fail every device's read: the
        renderer refuses the one device whose session names it.
        """
        names = sorted({name for state in states for name in _policy_names(state)})
        if not names:
            return
        nodes = await self._filters(kind=POLICY_KIND, branch=branch, name__values=names)
        policies = {policy.name: policy for policy in map(self._node_to_policy, nodes)}
        for state in states:
            state.routing_policies = [policies[name] for name in sorted(_policy_names(state)) if name in policies]

    async def _filters(self, **kwargs: Any) -> list[Any]:
        """Call ``client.filters`` translating SDK failures to domain errors."""
        with sdk_errors_as_domain_errors():
            return list(await self._client.filters(**kwargs) or [])

    # ------------------------------------------------------------------ Phase stubs
    # These raise NotImplementedError until later tasks add them, but they
    # satisfy the ABC so the class is instantiable in Phase 3 unit tests.

    async def get_schema(self, use_case: str) -> Schema:
        # One schema serves every use case (``use_case`` is a text attribute on
        # the device), so there is no per-use-case schema to be missing. Whether
        # seed data ships for a use case says nothing about its schema (#68).
        with sdk_errors_as_domain_errors():
            registry = await self._client.schema.all(branch=self._default_branch)

        project_kinds = sorted(k for k in (registry or {}) if _is_project_kind(k))
        if not project_kinds:
            raise IntentSchemaError(f"No schema provisioned for use case {use_case!r} — run provision_schema first")

        batches = discover_schema_batches(_SCHEMAS_ROOT)
        source_files = sorted(path.name for batch in batches for path in batch)

        return Schema(
            use_case=use_case,
            version=self._schema_hash(),
            entities=project_kinds,
            source_files=source_files,
        )

    def _schema_hash(self) -> str:
        """The hash of the branch's live schema, as the SDK holds it after ``schema.all``.

        This is the schema's revision: it changes when the schema does (#68).
        ``"unknown"`` when the SDK's cache carries none.
        """
        cache = getattr(self._client.schema, "cache", None)
        entry = cache.get(self._default_branch) if isinstance(cache, dict) else None
        value = getattr(entry, "hash", None)
        return value if isinstance(value, str) and value else "unknown"

    async def provision_schema(self, use_case: str) -> ProvisionResult:
        loader = SchemaLoader(
            client=self._client,
            schemas_root=_SCHEMAS_ROOT,
            use_case=use_case,
            branch=self._default_branch,
        )
        return await loader.load()

    async def seed(
        self,
        use_case: str,
        *,
        data_path: Path | None = None,
        branch: str | None = None,
    ) -> SeedResult:
        resolved_path = data_path or (_SEED_ROOT / use_case / "topology.yml")
        ingester = SeedIngester(client=self._client)
        return await ingester.seed(
            use_case=use_case,
            data_path=resolved_path,
            branch=branch or self._default_branch,
        )

    async def delete_device(self, device_id: UUID) -> DeleteResult:
        nodes = await self._filters(kind=DEVICE_KIND, ids=[str(device_id)], prefetch_relationships=True)

        if not nodes:
            raise IntentNotFoundError(f"Device {device_id} not found")

        node = nodes[0]
        device_name = _value(node, "name", default="unknown")
        interfaces = _peers(node, "interfaces")
        bgp_sessions = _peers(node, "bgp_sessions")
        records_removed = 1 + len(interfaces) + len(bgp_sessions)

        try:
            await node.delete()
        except Exception as exc:
            raise IntentDeletionError(f"Failed to delete device {device_name!r}: {exc}") from exc

        return DeleteResult(
            device_id=device_id,
            device_name=device_name,
            records_removed=records_removed,
        )

    # ------------------------------------------------------------------ mapping helpers

    def _node_to_device(self, node: Any) -> Device:
        # Schema attribute is ``management_ip`` (IPHost — the live SDK yields
        # an ipaddress interface object, mocks a CIDR string); the Device
        # contract wants a bare address usable as router-id, loopback, or
        # dial target, so stringify and strip the /prefix.
        management_ip = _value(node, "management_ip", default="") or ""
        return Device(
            id=UUID(str(node.id)),
            name=_value(node, "name"),
            management_address=_split_cidr(management_ip)[0] or "",
            role=_value(node, "role", default=""),
            use_case=_value(node, "use_case", default=""),
            platform=_value(node, "platform"),
            description=_value(node, "description"),
            lab_node_name=_value(node, "lab_node_name"),
        )

    def _node_to_interface(self, node: Any, *, device_id: UUID) -> Interface:
        # Live InterfacePhysical shape: the IP lives on the ``ip_addresses``
        # relation (IpamIPAddress peer with a CIDR ``address``); enablement is
        # the ``status`` attribute. There are no ip_address/prefix_length/
        # enabled scalars (#33). ``device_id`` is the device the node was
        # grouped under, not its re-resolved ``device`` peer (#46).
        ip_candidates: list[tuple[str, int | None]] = []
        for ip_rel in _peers(node, "ip_addresses"):
            ip_peer = _resolve_peer(ip_rel)
            address, prefix = _split_cidr(_value(ip_peer, "address"))
            if address:
                ip_candidates.append((address, prefix))
        ip_address, prefix_length = _select_interface_ip(ip_candidates)
        return Interface(
            id=UUID(str(node.id)),
            device_id=device_id,
            name=_value(node, "name", default=""),
            description=_value(node, "description"),
            ip_address=ip_address,
            prefix_length=prefix_length,
            enabled=_status_enabled(node),
            speed=_value(node, "speed"),
            mtu=_value(node, "mtu"),
            peer_device=_value(node, "peer_device"),
            peer_interface=_value(node, "peer_interface"),
        )

    def _node_to_bgp_session(self, node: Any, *, device_id: UUID) -> BGPSession:
        # Live RoutingBGPSession shape: ASNs and endpoint IPs are relations
        # (local_as/remote_as → RoutingAutonomousSystem, remote_ip →
        # IpamIPAddress), and the policy attributes are plural (#33).
        # ``device_id`` is the device the node was grouped under (#46).
        peer_address, _prefix = _split_cidr(_peer_value(node, "remote_ip", "address"))
        return BGPSession(
            id=UUID(str(node.id)),
            device_id=device_id,
            local_asn=_peer_value(node, "local_as", "asn", default=0) or 0,
            peer_address=peer_address or "",
            peer_asn=_peer_value(node, "remote_as", "asn", default=0) or 0,
            peer_group=_peer_value(node, "peer_group", "name"),
            address_family=_value(node, "address_family", default="ipv4_unicast"),
            # The seed names the policies on the peer group; a session's own wins (#317).
            export_policy=_value(node, "export_policies") or _peer_value(node, "peer_group", "export_policies"),
            import_policy=_value(node, "import_policies") or _peer_value(node, "peer_group", "import_policies"),
            enabled=_status_enabled(node),
        )

    def _node_to_policy(self, node: Any) -> RoutingPolicy:
        return RoutingPolicy(
            name=_value(node, "name"),
            description=_value(node, "description"),
            accept_prefixes=list(_value(node, "accept_prefixes") or []),
            default_action=_value(node, "default_action", default="reject") or "reject",
        )
