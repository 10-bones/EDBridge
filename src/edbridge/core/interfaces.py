"""Abstract Base Classes for all ED-Bridge plugins and access interfaces."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from edbridge.core.events import DeliveryReceipt, InternalEvent, OutboundMessage
from edbridge.core.permissions import InterfaceContext, Permission, PluginContext

PLUGIN_API_VERSION = "1.0"
SUPPORTED_PLUGIN_API_MAJORS = frozenset({1})

if TYPE_CHECKING:
    from edbridge.core.manifest import DestinationFormatSpec, PluginManifest
    from edbridge.core.registry import PluginRegistry
    from edbridge.core.schema import SyncMutation
    from edbridge.core.targets import Target


class BridgePlugin(ABC):
    """Top-level plugin unit registering one or more bridge capabilities."""

    plugin_id: str
    version: str = "0.1.0"
    api_version: str = PLUGIN_API_VERSION
    description: str = ""
    default_permissions: tuple[Permission, ...] = ()
    manifest: PluginManifest | None = None

    def get_manifest(self) -> PluginManifest:
        """Return the validated PluginManifest for this plugin."""
        if self.manifest is not None:
            return self.manifest
        from edbridge.core.manifest import PluginManifest

        return PluginManifest(
            plugin_id=self.plugin_id,
            name=self.plugin_id.replace("_", " ").title(),
            version=self.version,
            api_version=self.api_version,
            description=self.description,
            optional_permissions=list(self.default_permissions),
        )

    @abstractmethod
    async def initialize(self, ctx: PluginContext) -> None:
        """Store scoped context and prepare internal state/clients."""

    @abstractmethod
    def register(self, registry: PluginRegistry) -> None:
        """Register sources, pollers, providers, filters, formatters, or sinks."""

    async def start(self) -> None:
        """Start background watchers or spawn initial Core timers."""

    async def stop(self) -> None:
        """Gracefully close clients and release resources."""

    async def health_check(self) -> dict[str, Any]:
        """Return a status dict (e.g. {'ok': True, 'detail': ...})."""
        return {"ok": True}

    def config_schemas(self) -> dict[str, Any]:
        """Return optional JSON Schemas for plugin, target, and destination settings.

        Shape: ``{"plugin": {...}, "targets": {"type": {...}}, "destinations": {"type": {...}}}``.
        """
        return {}

    async def handle_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Optional domain-specific action callable via the plugins actions endpoint."""
        raise KeyError(f"Plugin '{self.plugin_id}' has no action '{action}'")

    def default_targets(self) -> list[Target]:
        """Return auto-enabled default data sources when the user hasn't added one explicitly."""
        return []

    def data_source_status(self) -> dict[str, Any] | None:
        """Return readiness summary for the simplified Data Sources tab (None if not a source)."""
        return None

    def active_context(self) -> dict[str, Any] | None:
        """Return live context this plugin currently knows (e.g. an active game session)."""
        return None

    def bootstrap_config(self) -> dict[str, Any] | None:
        """Return this plugin's entry for a freshly generated config.yaml (None to omit).

        Shape: ``{"enabled": bool, "permissions": [...], "settings": {...}}``.
        """
        return None

    def setup_contributions(self, answers: dict[str, Any]) -> dict[str, Any]:
        """Contribute config produced by the first-run setup wizard.

        ``answers`` holds the raw wizard form values. Return any of
        ``{"targets": {...}, "destinations": {...}, "env": {...}}``.
        """
        return {}

    def match_analyzed_target(self, probe: dict[str, Any]) -> dict[str, Any] | None:
        """Inspect a Target API Analyzer probe and return a suggested config if recognized.

        Returned dict shape (optional): ``{"kind": "target"|"destination", "type": "<plugin.type>",
        "label": "...", "confidence": "high"|"medium", "reason": "...",
        "suggested_id": "...", "suggested_settings": {...}}``.
        """
        return None


class EventSource(ABC):
    """Push/stream producer attached to one or more registered targets."""

    @abstractmethod
    async def start(self) -> None:
        """Begin listening and publishing InternalEvents via ctx.bus."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop listening."""


class EventIngestor(ABC):
    """Accepts batches of external events forwarded by the HTTP ingest interface."""

    @abstractmethod
    async def ingest(self, payload: dict[str, Any], *, target: Target) -> dict[str, Any]:
        """Validate, deduplicate, and publish ingested events for a target."""


class TargetPoller(ABC):
    """On-demand / scheduled fetcher for a registered target."""

    @abstractmethod
    async def poll(self, target: Target, *, force: bool = False) -> list[InternalEvent]:
        """Fetch current state for target and return zero or more InternalEvents."""


class ContextProvider(ABC):
    """Enriches an InternalEvent with additional context."""

    # Opt-in flag indicating this provider performs no external network I/O
    # and mutates no shared server/plugin state, so it may run in strict dry-run mode.
    preview_safe: bool = False

    @abstractmethod
    async def enrich(self, event: InternalEvent) -> InternalEvent:
        """Return the event with enrichment attached under event.context."""


class EventFilter(ABC):
    """Custom predicate filter for routes."""

    @abstractmethod
    def matches(self, event: InternalEvent, *, config: dict[str, Any]) -> bool:
        """Return True if the event should continue through the pipeline."""


class MessageFormatter(ABC):
    """Converts one or more InternalEvents into destination-agnostic OutboundMessages."""

    @abstractmethod
    def format_event(self, event: InternalEvent) -> list[OutboundMessage]:
        """Format a single InternalEvent."""

    def format_batch(self, events: list[InternalEvent]) -> list[OutboundMessage]:
        """Format a batch of InternalEvents (defaults to per-event formatting)."""
        messages: list[OutboundMessage] = []
        for event in events:
            messages.extend(self.format_event(event))
        return messages


class EventSink(ABC):
    """Destination publisher that delivers an OutboundMessage (or records events)."""

    @abstractmethod
    async def send(
        self,
        message: OutboundMessage,
        *,
        destination_id: str,
        settings: dict[str, Any],
        events: list[InternalEvent] | None = None,
    ) -> DeliveryReceipt:
        """Deliver a formatted message (or underlying events for recorder sinks)."""

    async def query_format_spec(
        self,
        settings: dict[str, Any] | None = None,
    ) -> DestinationFormatSpec | None:
        """Optional live probe returning destination server format requirements.

        Called when a plugin omits ``manifest.destination_formats`` for this sink
        or when a user explicitly queries a configured destination server's limits.
        """
        _ = settings
        return None


class MutationSink(ABC):
    """Write-back sink accepting typed SyncMutation commands (no stub chat messages)."""

    @abstractmethod
    async def apply_mutations(
        self,
        mutations: list[SyncMutation],
        *,
        destination_id: str,
        settings: dict[str, Any],
    ) -> DeliveryReceipt:
        """Apply one or more SyncMutations to an upstream server."""


class AccessInterface(ABC):
    """External control surface (CLI, HTTP, Web UI, future Discord App)."""

    interface_id: str

    @abstractmethod
    async def start(self, ctx: InterfaceContext) -> None:
        """Start serving the access interface."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop serving the access interface."""
