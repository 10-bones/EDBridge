"""Plugin manifest metadata and registration-time alignment validation."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from edbridge.core.permissions import Permission

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_API_VER_RE = re.compile(r"^(\d+)\.(\d+)$")


def parse_api_version(version: str) -> tuple[int, int]:
    """Parse a plugin interface API version string (MAJOR.MINOR) into a tuple."""
    m = _API_VER_RE.match(version.strip())
    if not m:
        raise ValueError(f"Invalid api_version '{version}' (expected 'MAJOR.MINOR', e.g. '1.0')")
    return int(m.group(1)), int(m.group(2))


def parse_semver(version: str) -> tuple[int, int, int]:
    """Parse a semantic version string into a (major, minor, patch) tuple."""
    m = _SEMVER_RE.match(version.strip())
    if not m:
        raise ValueError(f"Invalid semantic version: '{version}'")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


class PluginAlignmentError(RuntimeError):
    """Raised when a plugin fails required registration-time alignment checks."""

    def __init__(self, plugin_id: str, errors: list[str]) -> None:
        self.plugin_id = plugin_id
        self.errors = errors
        super().__init__(f"Plugin '{plugin_id}' alignment failed: {'; '.join(errors)}")


class PluginProvides(BaseModel):
    """Capabilities and data subtypes a plugin promises to register."""

    sources: list[str] = Field(default_factory=list)
    ingestors: list[str] = Field(default_factory=list)
    pollers: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)
    formatters: list[str] = Field(default_factory=list)
    sinks: list[str] = Field(default_factory=list)
    mutation_sinks: list[str] = Field(default_factory=list)
    types: list[str] = Field(default_factory=list)

    def is_declared(self) -> bool:
        return any(
            getattr(self, field_name)
            for field_name in (
                "sources",
                "ingestors",
                "pollers",
                "providers",
                "filters",
                "formatters",
                "sinks",
                "mutation_sinks",
                "types",
            )
        )


class PluginRequires(BaseModel):
    """External plugins, data types, traits, or config keys required by a plugin."""

    plugins: list[str] = Field(default_factory=list)
    types: list[str] = Field(default_factory=list)
    traits: list[str] = Field(default_factory=list)
    config_keys: list[str] = Field(default_factory=list)
    secrets: list[str] = Field(default_factory=list)


class PluginManifest(BaseModel):
    """Required metadata describing a plugin and its registration contract."""

    plugin_id: str
    name: str
    version: str = "0.1.0"
    api_version: str = "1.0"
    description: str = ""
    long_description: str = ""
    author: str = ""
    license: str = "MIT"
    homepage: str = ""
    repository: str = ""
    tags: list[str] = Field(default_factory=list)
    group: str = ""  # Optional UI family (e.g. a game/platform) for grouping related plugins
    min_core_version: str = "0.1.0"
    required_permissions: list[Permission] = Field(default_factory=list)
    optional_permissions: list[Permission] = Field(default_factory=list)
    provides: PluginProvides = Field(default_factory=PluginProvides)
    requires: PluginRequires = Field(default_factory=PluginRequires)

    @field_validator("plugin_id")
    @classmethod
    def _check_slug(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(
                f"plugin_id '{value}' must be lowercase alphanumeric/underscore "
                "starting with a letter"
            )
        return value

    @field_validator("version", "min_core_version")
    @classmethod
    def _check_semver(cls, value: str) -> str:
        parse_semver(value)
        return value

    @field_validator("api_version")
    @classmethod
    def _check_api_version(cls, value: str) -> str:
        parse_api_version(value)
        return value


class AlignmentReport(BaseModel):
    """Structured outcome of validating a plugin's manifest at registration time."""

    plugin_id: str
    ok: bool = True
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    registered: dict[str, list[str]] = Field(default_factory=dict)
    missing_optional_permissions: list[str] = Field(default_factory=list)

    def add_error(self, message: str) -> None:
        self.errors.append(message)
        self.ok = False

    def add_warning(self, message: str) -> None:
        self.warnings.append(message)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def export_contract_json_schema(
    kind: Literal["manifest", "event", "message"] = "manifest",
) -> dict[str, Any]:
    """Export a public ED-Bridge contract as a JSON Schema Draft 2020-12 document."""
    from edbridge.core.events import InternalEvent, OutboundMessage

    if kind == "manifest":
        schema = PluginManifest.model_json_schema()
        schema["$id"] = "https://edbridge.dev/schemas/plugin-manifest/v1.0.json"
    elif kind == "event":
        schema = InternalEvent.model_json_schema()
        schema["$id"] = "https://edbridge.dev/schemas/internal-event/v1.0.json"
    elif kind == "message":
        schema = OutboundMessage.model_json_schema()
        schema["$id"] = "https://edbridge.dev/schemas/outbound-message/v1.0.json"
    else:
        raise ValueError(f"Unknown contract schema kind '{kind}'")
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    return schema


def export_manifest_json_schema() -> dict[str, Any]:
    """Export the PluginManifest specification as a JSON Schema Draft 2020-12 document."""
    return export_contract_json_schema("manifest")
