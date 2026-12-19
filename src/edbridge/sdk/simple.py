"""Developer-friendly declarative base class and decorators for ED-Bridge plugins.

``SimplePlugin`` sits directly on top of the published ``BridgePlugin`` v1.0 contract:
authors write plain decorated methods (``@poller``, ``@sink``, ``@enricher``,
``@ingestor``, ``@formatter``) and ``SimplePlugin`` automatically:

- Builds a validated ``PluginManifest`` (including ``PluginProvides``) at class
  definition time so ``require_manifest=True`` and ``edbridge verify-plugin --strict``
  pass without duplicated capability declarations.
- Wraps each decorated method into a strict ``TargetPoller``, ``EventSink``,
  ``ContextProvider``, ``EventIngestor``, or ``MessageFormatter`` ABC subclass.
- Collects JSON Schema Draft 2020-12 configuration schemas attached to decorators.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from edbridge.core.events import (
    DeliveryReceipt,
    DestinationCategory,
    InternalEvent,
    OutboundMessage,
)
from edbridge.core.interfaces import (
    PLUGIN_API_VERSION,
    BridgePlugin,
    ContextProvider,
    EventIngestor,
    EventSink,
    MessageFormatter,
    TargetPoller,
)
from edbridge.core.manifest import (
    DestinationFormatSpec,
    PluginManifest,
    PluginProvides,
    PluginRequires,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.targets import Target

_CAP_ATTR = "_edbridge_capability_spec"


@dataclass(frozen=True)
class _CapabilitySpec:
    kind: str  # poller | sink | provider | ingestor | formatter
    name: str
    schema: dict[str, Any] | None = None
    category: DestinationCategory = DestinationCategory.MESSAGING
    context_key: str | None = None
    format_spec: DestinationFormatSpec | None = None


def _attach_spec(fn: Callable[..., Any], spec: _CapabilitySpec) -> Callable[..., Any]:
    setattr(fn, _CAP_ATTR, spec)
    return fn


def poller(
    target_type: str,
    *,
    schema: dict[str, Any] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a method as a ``TargetPoller`` for ``target_type``.

    Method signature: ``async def fetch(self, target: Target) -> list[InternalEvent]``
    (optionally accepting ``force: bool = False``). Sync functions are also supported.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _attach_spec(fn, _CapabilitySpec(kind="poller", name=target_type, schema=schema))

    return decorator


def sink(
    destination_type: str,
    *,
    category: DestinationCategory = DestinationCategory.MESSAGING,
    schema: dict[str, Any] | None = None,
    format_spec: DestinationFormatSpec | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a method as an ``EventSink`` for ``destination_type``.

    Method signature: ``async def send(self, message, destination_id, settings)``
    (optionally accepting ``events``). May return a ``DeliveryReceipt`` or a ``bool``.
    Pass ``format_spec=DestinationFormatSpec(...)`` to publish destination limits & guidelines.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _attach_spec(
            fn,
            _CapabilitySpec(
                kind="sink",
                name=destination_type,
                schema=schema,
                category=category,
                format_spec=format_spec,
            ),
        )

    return decorator


def enricher(
    name: str,
    *,
    context_key: str | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a method as a ``ContextProvider`` enricher.

    Method signature: ``async def enrich(self, event: InternalEvent) -> dict | InternalEvent``.
    Returning a ``dict`` automatically attaches it under ``event.context[context_key or name]``.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _attach_spec(
            fn,
            _CapabilitySpec(kind="provider", name=name, context_key=context_key or name),
        )

    return decorator


def ingestor(
    source_type: str,
    *,
    schema: dict[str, Any] | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a method as an ``EventIngestor`` for HTTP realtime ingress."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _attach_spec(fn, _CapabilitySpec(kind="ingestor", name=source_type, schema=schema))

    return decorator


def formatter(name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a synchronous method as a ``MessageFormatter``.

    Method signature: ``def format(self, event: InternalEvent) -> OutboundMessage | list[...]``.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        return _attach_spec(fn, _CapabilitySpec(kind="formatter", name=name))

    return decorator


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _accepts_kwarg(fn: Callable[..., Any], param_name: str) -> bool:
    sig = inspect.signature(fn)
    for p in sig.parameters.values():
        if p.name == param_name or p.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


class _MethodPoller(TargetPoller):
    def __init__(self, plugin: SimplePlugin, method: Callable[..., Any]) -> None:
        self._plugin = plugin
        self._method = method
        self._wants_force = _accepts_kwarg(method, "force")

    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        if self._wants_force:
            res = await _maybe_await(self._method(self._plugin, target, force=force))
        else:
            res = await _maybe_await(self._method(self._plugin, target))
        if res is None:
            return []
        if isinstance(res, InternalEvent):
            return [res]
        return list(res)


class _MethodSink(EventSink):
    def __init__(
        self,
        plugin: SimplePlugin,
        method: Callable[..., Any],
        category: DestinationCategory,
    ) -> None:
        self._plugin = plugin
        self._method = method
        self.category = category
        self._wants_events = _accepts_kwarg(method, "events")

    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        if self._wants_events:
            res = await _maybe_await(
                self._method(self._plugin, message, destination_id, settings, events=events)
            )
        else:
            res = await _maybe_await(self._method(self._plugin, message, destination_id, settings))
        if isinstance(res, DeliveryReceipt):
            return res
        return DeliveryReceipt(destination_id=destination_id, success=bool(res))


class _MethodProvider(ContextProvider):
    def __init__(
        self,
        plugin: SimplePlugin,
        method: Callable[..., Any],
        context_key: str,
    ) -> None:
        self._plugin = plugin
        self._method = method
        self._context_key = context_key

    async def enrich(self, event: InternalEvent) -> InternalEvent:
        res = await _maybe_await(self._method(self._plugin, event))
        if isinstance(res, InternalEvent):
            return res
        if isinstance(res, dict):
            ctx = dict(event.context)
            ctx[self._context_key] = res
            return event.model_copy(update={"context": ctx})
        return event


class _MethodIngestor(EventIngestor):
    def __init__(self, plugin: SimplePlugin, method: Callable[..., Any]) -> None:
        self._plugin = plugin
        self._method = method

    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        res = await _maybe_await(self._method(self._plugin, payload, target))
        return dict(res) if isinstance(res, dict) else {"ok": True, "result": res}


class _MethodFormatter(MessageFormatter):
    def __init__(self, plugin: SimplePlugin, method: Callable[..., Any]) -> None:
        self._plugin = plugin
        self._method = method

    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        res = self._method(self._plugin, event)
        if res is None:
            return []
        if isinstance(res, OutboundMessage):
            return [res]
        return list(res)


class SimplePlugin(BridgePlugin):
    """Low-boilerplate base class implementing the full ``BridgePlugin`` v1.0 contract.

    Subclass ``SimplePlugin``, declare metadata attributes (``plugin_id``, ``name``,
    ``version``, ``description``, ``default_permissions``), and decorate capability
    methods with ``@poller``, ``@sink``, ``@enricher``, ``@ingestor``, or ``@formatter``.
    """

    plugin_id: str = ""
    name: str = ""
    version: str = "0.1.0"
    api_version: str = PLUGIN_API_VERSION
    description: str = ""
    author: str = ""
    license: str = "MIT"
    homepage: str = ""
    repository: str = ""
    tags: tuple[str, ...] | list[str] = ()
    group: str = ""
    min_core_version: str = "0.1.0"
    default_permissions: tuple[Permission, ...] = ()
    optional_permissions: tuple[Permission, ...] = ()
    plugin_schema: dict[str, Any] | None = None
    requires: PluginRequires | None = None

    _capability_methods: tuple[tuple[str, _CapabilitySpec], ...] = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        pid = getattr(cls, "plugin_id", "")
        if not isinstance(pid, str) or not pid.strip():
            return

        # Collect decorated methods across MRO (subclass overrides base)
        collected: dict[str, _CapabilitySpec] = {}
        for base in reversed(cls.__mro__):
            for attr_name, attr_val in vars(base).items():
                spec = getattr(attr_val, _CAP_ATTR, None)
                if isinstance(spec, _CapabilitySpec):
                    collected[attr_name] = spec
        cls._capability_methods = tuple(collected.items())

        # Auto-generate PluginManifest unless subclass explicitly declared one
        if "manifest" not in cls.__dict__ or cls.__dict__["manifest"] is None:
            provides = PluginProvides(
                pollers=[s.name for _, s in cls._capability_methods if s.kind == "poller"],
                sinks=[s.name for _, s in cls._capability_methods if s.kind == "sink"],
                providers=[s.name for _, s in cls._capability_methods if s.kind == "provider"],
                ingestors=[s.name for _, s in cls._capability_methods if s.kind == "ingestor"],
                formatters=[s.name for _, s in cls._capability_methods if s.kind == "formatter"],
            )
            dest_formats = {
                s.name: s.format_spec
                for _, s in cls._capability_methods
                if s.kind == "sink" and s.format_spec is not None
            }
            display_name = cls.name or pid.replace("_", " ").title()
            doc_first = (cls.__doc__ or "").strip().splitlines()[0] if cls.__doc__ else ""
            desc = cls.description or doc_first or f"{display_name} plugin"
            cls.manifest = PluginManifest(
                plugin_id=pid,
                name=display_name,
                version=cls.version,
                api_version=cls.api_version,
                description=desc,
                author=cls.author,
                license=cls.license,
                homepage=cls.homepage,
                repository=cls.repository,
                tags=list(cls.tags),
                group=cls.group,
                min_core_version=cls.min_core_version,
                required_permissions=list(cls.default_permissions),
                optional_permissions=list(cls.optional_permissions),
                provides=provides,
                requires=cls.requires or PluginRequires(),
                destination_formats=dest_formats,
            )

    def __init__(self) -> None:
        self.ctx: PluginContext | None = None
        self.settings: dict[str, Any] = {}

    async def initialize(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self.settings = dict(ctx.settings)
        await self.on_initialize(ctx)

    async def on_initialize(self, ctx: PluginContext) -> None:
        """Optional hook called during initialize() after self.ctx is stored."""

    def register(self, registry: PluginRegistry) -> None:
        cls = type(self)
        for attr_name, spec in cls._capability_methods:
            raw_fn = getattr(cls, attr_name)
            if spec.kind == "poller":
                registry.register_poller(spec.name, _MethodPoller(self, raw_fn))
            elif spec.kind == "sink":
                registry.register_sink(spec.name, _MethodSink(self, raw_fn, spec.category))
            elif spec.kind == "provider":
                registry.register_provider(
                    spec.name,
                    _MethodProvider(self, raw_fn, spec.context_key or spec.name),
                )
            elif spec.kind == "ingestor":
                registry.register_ingestor(spec.name, _MethodIngestor(self, raw_fn))
            elif spec.kind == "formatter":
                registry.register_formatter(spec.name, _MethodFormatter(self, raw_fn))

    def config_schemas(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.plugin_schema:
            out["plugin"] = self.plugin_schema
        targets: dict[str, Any] = {}
        destinations: dict[str, Any] = {}
        for _, spec in type(self)._capability_methods:
            if not spec.schema:
                continue
            if spec.kind in ("poller", "ingestor"):
                targets[spec.name] = spec.schema
            elif spec.kind == "sink":
                schema = dict(spec.schema)
                schema.setdefault("x-category", spec.category.value)
                destinations[spec.name] = schema
        if targets:
            out["targets"] = targets
        if destinations:
            out["destinations"] = destinations
        return out
