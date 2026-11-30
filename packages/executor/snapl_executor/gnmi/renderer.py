"""ConfigRenderer — Jinja2 template loading and rendering (T015).

Templates live under packages/executor/snapl_executor/templates/<use_case>/.
Each template renders one entity type; renderer merges them into one payload.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined, TemplateError, TemplateNotFound

if TYPE_CHECKING:
    from snapl_intent.models import AclEntry, DesiredState

_TEMPLATES_ROOT = Path(__file__).resolve().parent.parent / "templates"

_RENDER_ERROR_KEY = "_render_error"


def _select_router_id(desired: DesiredState) -> str:
    """BGP router-id for a device.

    The seed designates the loopback address as the router ID (lo0 carries a
    /32 that is *the* loopback actually configured since #82), and per the lab
    addressing decision management IPs are intent-only data that never needs to
    be live on the device — a poor router-id source. Prefer the loopback
    interface's address, falling back to ``management_address`` only when no
    loopback in intent carries an address (#83).
    """
    for iface in desired.interfaces:
        if iface.name.lower().startswith("lo") and iface.ip_address:
            return str(iface.ip_address)
    return str(desired.device.management_address)


@dataclass(frozen=True)
class _AclFilter:
    name: str
    entries: list[AclEntry]


def _check_acls(desired: DesiredState) -> list[_AclFilter]:
    """The ACL intent grouped by list, each in sequence order, once it is known to deploy.

    Each problem the device would answer with an opaque refusal of the whole
    Set is named here instead, before any Set (spec 008 contracts C-2, as #72).
    """
    by_name: dict[str, dict[int, AclEntry]] = {}
    for entry in desired.acl_entries:
        entries = by_name.setdefault(entry.acl_name, {})
        if entry.sequence in entries:
            raise TemplateError(f"ACL {entry.acl_name!r}: sequence {entry.sequence} appears twice")
        entries[entry.sequence] = entry
    interfaces = {iface.name for iface in desired.interfaces}
    for binding in desired.acl_bindings:
        if binding.acl_name not in by_name:
            raise TemplateError(f"binding on {binding.interface!r}: ACL {binding.acl_name!r} has no entries in intent")
        if binding.interface not in interfaces:
            raise TemplateError(
                f"binding of {binding.acl_name!r}: interface {binding.interface!r} is not in intent,"
                " so it has no subinterface to bind to"
            )
    return [_AclFilter(name, [entries[seq] for seq in sorted(entries)]) for name, entries in sorted(by_name.items())]


class ConfigRenderer:
    """Renders a DesiredState into a SR Linux YANG-modelled JSON payload."""

    def __init__(self, *, use_case: str) -> None:
        self.use_case = use_case
        template_dir = _TEMPLATES_ROOT / use_case
        if not template_dir.is_dir():
            raise FileNotFoundError(f"No templates found for use case {use_case!r}: {template_dir}")
        self._env = Environment(
            loader=FileSystemLoader(str(template_dir)),
            autoescape=False,
            undefined=StrictUndefined,
        )

    def render(self, desired: DesiredState) -> dict[str, Any]:
        """Render all templates and merge into one payload dict.

        Raises TemplateError if a template references a missing or undefined
        variable, or if an interface carries an IP address without a prefix
        length — interpolating a None prefix would produce an invalid
        ``ip-prefix`` the device rejects with an opaque error (#72).
        """
        for iface in desired.interfaces:
            if iface.ip_address and iface.prefix_length is None:
                raise TemplateError(f"interface {iface.name!r}: ip_address {iface.ip_address!r} has no prefix_length")
        # A neighbour naming a policy the device does not have makes it refuse
        # the whole SET; name the policy here instead (#317).
        held = {policy.name for policy in desired.routing_policies}
        for session in desired.bgp_sessions:
            for name in (session.export_policy, session.import_policy):
                if name and name not in held:
                    raise TemplateError(f"session to {session.peer_address}: policy {name!r} is not in intent")

        acl_filters = _check_acls(desired)

        ctx = {
            "device": desired.device,
            "interfaces": desired.interfaces,
            "sessions": desired.bgp_sessions,
            "policies": desired.routing_policies,
            "router_id": _select_router_id(desired),
            "acl_filters": acl_filters,
            "acl_bindings": sorted(desired.acl_bindings, key=lambda binding: binding.interface),
        }

        ifaces_raw: list[dict] = json.loads(self._env.get_template("interfaces.j2").render(**ctx))

        # Intent-first: no synthetic entities — the seeded lo0 is the loopback,
        # a hardcoded one collided with it and carried the wrong address (#78).
        payload: dict[str, Any] = {"interface": ifaces_raw}
        # An address is routed only once its subinterface belongs to a network
        # instance. interfaces.j2 puts each address on subinterface 0, so that is
        # the one that joins (#315). Without it the fabric's /31s are unreachable
        # and no session comes up.
        instance: dict[str, Any] = {"name": "default"}
        routed = [{"name": f"{iface.name}.0"} for iface in desired.interfaces if iface.ip_address]
        if routed:
            instance["interface"] = routed
        if desired.bgp_sessions:
            bgp_raw: dict = json.loads(self._env.get_template("bgp.j2").render(**ctx))
            instance["protocols"] = {"bgp": bgp_raw}
        if len(instance) > 1:
            payload["network-instance"] = [instance]
        if desired.routing_policies:
            payload["routing-policy"] = json.loads(self._env.get_template("routing_policy.j2").render(**ctx))
        if desired.acl_entries or desired.acl_bindings:
            payload["acl"] = json.loads(self._acl_template().render(**ctx))
        return payload

    def _acl_template(self) -> Any:
        try:
            return self._env.get_template("acl.j2")
        except TemplateNotFound as exc:
            raise TemplateError(
                f"use case {self.use_case!r} has ACL intent but no acl.j2 template to render it"
            ) from exc

    def render_safe(self, desired: DesiredState) -> dict[str, Any]:
        """Render without raising — returns {_render_error: msg} on failure."""
        try:
            return self.render(desired)
        except (TemplateError, json.JSONDecodeError) as exc:
            return {_RENDER_ERROR_KEY: str(exc)}


RENDER_ERROR_KEY = _RENDER_ERROR_KEY
