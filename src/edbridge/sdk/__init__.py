"""Official Public Plugin SDK for ED-Bridge (Plugin Interface API v1.0).

Third-party and open-source plugin authors MUST import base classes, manifest types,
events, traits, and permissions from ``edbridge.sdk`` rather than internal
``edbridge.core.*`` modules. Everything exported in ``__all__`` follows semantic
versioning anchored to ``PLUGIN_API_VERSION``.
"""

from __future__ import annotations

from edbridge.core.events import (
    DeliveryReceipt,
    DestinationCategory,
    InternalEvent,
    MessageAction,
    MessageField,
    MessageMedia,
    OutboundMessage,
    TriggerMode,
)
from edbridge.core.extensions import (
    ExtensionDestinationPreset,
    ExtensionField,
    ExtensionFlag,
    ExtensionGroupPreset,
    ExtensionManifest,
    ExtensionPluginSpec,
    ExtensionTargetPreset,
)
from edbridge.core.interfaces import (
    PLUGIN_API_VERSION,
    SUPPORTED_PLUGIN_API_MAJORS,
    BridgePlugin,
    ContextProvider,
    EventFilter,
    EventIngestor,
    EventSink,
    EventSource,
    MessageFormatter,
    MutationSink,
    TargetPoller,
)
from edbridge.core.manifest import (
    AlignmentReport,
    DestinationFormatSpec,
    PluginAlignmentError,
    PluginManifest,
    PluginProvides,
    PluginRequires,
    evaluate_message_against_format,
    export_manifest_json_schema,
)
from edbridge.core.permissions import Permission, PluginContext
from edbridge.core.registry import PluginRegistry
from edbridge.core.rpc_host import SubprocessPluginProxy
from edbridge.core.schema import (
    ActorTrait,
    InventoryTrait,
    LocationTrait,
    ProgressTrait,
    QuantityTrait,
    SourceRecord,
    StatusTrait,
    SyncMutation,
    TickTrait,
    TraitSet,
    TypeDescriptor,
)
from edbridge.core.security import (
    HEADER_NONCE,
    HEADER_SESSION,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    HEADER_WEBHOOK_ID,
    HEADER_WEBHOOK_SIGNATURE,
    HEADER_WEBHOOK_TIMESTAMP,
    PublisherSignatureBundle,
    RegistrySigner,
    SessionKeyManager,
    SignalSecurityError,
    TrustedPluginRecord,
    build_signed_ingest_headers,
    build_standard_webhook_headers,
    compute_ingest_signature,
    compute_public_key_id,
    compute_standard_webhook_signature,
    generate_publisher_keypair,
    hash_manifest,
    hash_plugin_code,
    sign_plugin_as_publisher,
    verify_publisher_signature,
)
from edbridge.core.targets import Target, TargetRegistry
from edbridge.sdk.simple import (
    SimplePlugin,
    enricher,
    formatter,
    ingestor,
    poller,
    sink,
)

__all__ = [
    # Interface Version
    "PLUGIN_API_VERSION",
    "SUPPORTED_PLUGIN_API_MAJORS",
    # Required Plugin Base & Capability ABCs
    "BridgePlugin",
    "SimplePlugin",
    "poller",
    "sink",
    "enricher",
    "ingestor",
    "formatter",
    "EventSource",
    "EventIngestor",
    "TargetPoller",
    "ContextProvider",
    "EventFilter",
    "MessageFormatter",
    "EventSink",
    "MutationSink",
    "PluginRegistry",
    # Manifest & Alignment Contract
    "DestinationFormatSpec",
    "PluginManifest",
    "PluginProvides",
    "PluginRequires",
    "AlignmentReport",
    "PluginAlignmentError",
    "evaluate_message_against_format",
    "export_manifest_json_schema",
    # Signed Registry, Ed25519 Publisher Signing, Standard Webhooks & Isolation
    "RegistrySigner",
    "TrustedPluginRecord",
    "PublisherSignatureBundle",
    "generate_publisher_keypair",
    "compute_public_key_id",
    "sign_plugin_as_publisher",
    "verify_publisher_signature",
    "SessionKeyManager",
    "SignalSecurityError",
    "SubprocessPluginProxy",
    "hash_plugin_code",
    "hash_manifest",
    "compute_ingest_signature",
    "build_signed_ingest_headers",
    "compute_standard_webhook_signature",
    "build_standard_webhook_headers",
    "HEADER_SESSION",
    "HEADER_TIMESTAMP",
    "HEADER_NONCE",
    "HEADER_SIGNATURE",
    "HEADER_WEBHOOK_ID",
    "HEADER_WEBHOOK_TIMESTAMP",
    "HEADER_WEBHOOK_SIGNATURE",
    # Scoped Runtime Context & Permissions
    "PluginContext",
    "Permission",
    # Events & Outbound Messages
    "InternalEvent",
    "OutboundMessage",
    "MessageField",
    "MessageMedia",
    "MessageAction",
    "DeliveryReceipt",
    "TriggerMode",
    "DestinationCategory",
    # Targets
    "Target",
    "TargetRegistry",
    # Schema & Core Traits
    "TypeDescriptor",
    "TraitSet",
    "ActorTrait",
    "LocationTrait",
    "ProgressTrait",
    "InventoryTrait",
    "QuantityTrait",
    "StatusTrait",
    "TickTrait",
    "SourceRecord",
    "SyncMutation",
    # Extension Packaging Manifests
    "ExtensionManifest",
    "ExtensionPluginSpec",
    "ExtensionField",
    "ExtensionFlag",
    "ExtensionTargetPreset",
    "ExtensionDestinationPreset",
    "ExtensionGroupPreset",
]
