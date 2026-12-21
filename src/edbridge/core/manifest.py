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


class DestinationFormatSpec(BaseModel):
    """Published formatting capabilities, character limits, and creator guidelines for a sink.

    Required in ``PluginManifest.destination_formats`` for every ``EventSink`` capability.
    If omitted by a third-party plugin, the runtime falls back to querying
    ``EventSink.query_format_spec(settings)`` before using a conservative default.
    """

    display_name: str = ""
    markup: Literal[
        "commonmark", "discord_markdown", "html", "plain", "json", "slack_mrkdwn"
    ] = "commonmark"
    preview_style: Literal["embed", "email", "sms", "push", "json", "plain"] = "embed"
    max_title_chars: int | None = None
    max_body_chars: int | None = None
    max_total_chars: int | None = None
    recommended_body_chars: int | None = None
    segment_chars: int | None = None
    max_fields: int = 0
    max_field_name_chars: int | None = None
    max_field_value_chars: int | None = None
    max_footer_chars: int | None = None
    supports_color: bool = False
    supports_inline_fields: bool = False
    supports_links: bool = True
    supports_media: bool = False
    max_media_items: int = 0
    supports_update: bool = False
    supports_tags: bool = False
    supports_actions: bool = False
    max_actions: int = 0
    max_action_label_chars: int | None = None
    notes: str = ""
    source: Literal["manifest", "queried", "default"] = "manifest"


def default_destination_format(sink_type: str = "") -> DestinationFormatSpec:
    """Conservative fallback spec used only when a sink omits metadata and cannot be queried."""
    return DestinationFormatSpec(
        display_name=sink_type or "Generic Destination",
        markup="commonmark",
        preview_style="plain",
        max_title_chars=256,
        max_body_chars=4000,
        max_total_chars=4096,
        recommended_body_chars=1500,
        max_fields=10,
        supports_links=True,
        notes=(
            "Format limits were not declared by this destination plugin and could not be "
            "queried from the server; conservative defaults are shown."
        ),
        source="default",
    )


def evaluate_message_against_format(
    message: Any,
    spec: DestinationFormatSpec,
    *,
    rendered_body: str | None = None,
    rendered_plain: str | None = None,
) -> dict[str, Any]:
    """Check an OutboundMessage against a DestinationFormatSpec and compute fit diagnostics."""
    title = str(getattr(message, "title", "") or "")
    raw_body = str(getattr(message, "description", "") or "")
    body = rendered_body if rendered_body is not None else raw_body
    plain = rendered_plain if rendered_plain is not None else f"{title}\n\n{body}".strip()
    fields = list(getattr(message, "fields", None) or [])
    footer = str(getattr(message, "footer", "") or "")
    media = list(getattr(message, "media", None) or [])
    tags = list(getattr(message, "tags", None) or [])
    actions = list(getattr(message, "actions", None) or [])
    color = getattr(message, "color", None)
    post_mode = str(getattr(message, "post_mode", "create") or "create")

    title_chars = len(title)
    body_chars = len(plain) if spec.markup == "plain" else len(body)
    fields_chars = sum(len(str(f.name)) + len(str(f.value)) for f in fields)
    footer_chars = len(footer)
    total_chars = (
        len(plain)
        if spec.markup == "plain"
        else (title_chars + len(body) + fields_chars + footer_chars)
    )

    warnings: list[str] = []
    errors: list[str] = []
    adaptations: list[str] = []

    if spec.max_title_chars is not None:
        if spec.max_title_chars == 0 and title_chars > 0:
            adaptations.append("Title is prepended to the message body for this destination.")
        elif spec.max_title_chars > 0 and title_chars > spec.max_title_chars:
            errors.append(
                f"Title is {title_chars} chars (limit {spec.max_title_chars}, "
                f"+{title_chars - spec.max_title_chars} over)."
            )

    if spec.max_body_chars is not None and body_chars > spec.max_body_chars:
        errors.append(
            f"Body is {body_chars} chars (limit {spec.max_body_chars}, "
            f"+{body_chars - spec.max_body_chars} over)."
        )
    elif spec.recommended_body_chars is not None and body_chars > spec.recommended_body_chars:
        warnings.append(
            f"Body is {body_chars} chars (recommended ≤ {spec.recommended_body_chars} chars "
            "for comfortable reading / minimal splitting)."
        )

    if spec.max_total_chars is not None and total_chars > spec.max_total_chars:
        errors.append(
            f"Total rendered message is {total_chars} chars (limit {spec.max_total_chars}, "
            f"+{total_chars - spec.max_total_chars} over)."
        )

    if fields:
        if spec.max_fields == 0:
            adaptations.append(
                f"{len(fields)} card field(s) will be flattened into the message body."
            )
        elif len(fields) > spec.max_fields:
            errors.append(f"{len(fields)} fields defined (limit {spec.max_fields}).")
        for idx, fld in enumerate(fields, start=1):
            fname = str(fld.name)
            fval = str(fld.value)
            if spec.max_field_name_chars and len(fname) > spec.max_field_name_chars:
                errors.append(
                    f"Field #{idx} name is {len(fname)} chars (limit {spec.max_field_name_chars})."
                )
            if spec.max_field_value_chars and len(fval) > spec.max_field_value_chars:
                errors.append(
                    f"Field #{idx} value is {len(fval)} chars "
                    f"(limit {spec.max_field_value_chars})."
                )
        if not spec.supports_inline_fields and any(getattr(f, "inline", False) for f in fields):
            adaptations.append("Inline field columns are stacked vertically on this destination.")

    if spec.max_footer_chars is not None and footer_chars > spec.max_footer_chars:
        errors.append(
            f"Footer is {footer_chars} chars (limit {spec.max_footer_chars}, "
            f"+{footer_chars - spec.max_footer_chars} over)."
        )

    if media:
        if not spec.supports_media:
            warnings.append("Media attachments are not supported by this destination.")
        elif spec.max_media_items and len(media) > spec.max_media_items:
            warnings.append(
                f"{len(media)} media attachments provided (limit {spec.max_media_items})."
            )

    if color is not None and not spec.supports_color:
        adaptations.append("Accent color is ignored by this destination.")
    if tags and not spec.supports_tags:
        adaptations.append("Tags/hashtags are not supported natively by this destination.")
    if post_mode == "update_or_create" and not spec.supports_update:
        warnings.append(
            "Destination does not support in-place message updates (PATCH); "
            "each run sends a new message."
        )
    if actions:
        if not spec.supports_actions:
            adaptations.append(
                f"{len(actions)} interactive action button(s) are ignored by this destination."
            )
        else:
            if spec.max_actions and len(actions) > spec.max_actions:
                errors.append(
                    f"{len(actions)} action buttons defined (limit {spec.max_actions})."
                )
            seen_targets: set[tuple[str, str]] = set()
            for idx, act in enumerate(actions, start=1):
                alabel = str(getattr(act, "label", "") or "")
                akind = str(getattr(act, "action", "") or "")
                aref = str(getattr(act, "ref", "") or "").strip()
                if spec.max_action_label_chars and len(alabel) > spec.max_action_label_chars:
                    warnings.append(
                        f"Button #{idx} label is {len(alabel)} chars "
                        f"(truncated to {spec.max_action_label_chars})."
                    )
                if akind == "link":
                    lower = aref.lower()
                    if not (lower.startswith("http://") or lower.startswith("https://")):
                        errors.append(
                            f"Button #{idx} link URL must start with http:// or https://."
                        )
                elif akind in ("trigger_route", "fire_timer"):
                    if not aref:
                        errors.append(f"Button #{idx} is missing a target route/timer ID.")
                    else:
                        prefix = "edb:trigger:" if akind == "trigger_route" else "edb:timer:"
                        if len(prefix) + len(aref) > 100:
                            errors.append(
                                f"Button #{idx} target ID exceeds Discord's "
                                "100-char custom_id limit."
                            )
                        key = (akind, aref)
                        if key in seen_targets:
                            warnings.append(
                                f"Button #{idx} duplicates target '{aref}' "
                                "(disambiguated automatically on send)."
                            )
                        seen_targets.add(key)
    if spec.markup == "plain" and any(tok in raw_body for tok in ("**", "__", "~~", "```", "# ")):
        adaptations.append("Rich formatting markup is stripped to clean plain text on delivery.")

    segments: int | None = None
    if spec.segment_chars and spec.segment_chars > 0:
        segments = max(1, (total_chars + spec.segment_chars - 1) // spec.segment_chars)

    budget = spec.max_total_chars or spec.max_body_chars
    utilization_pct = round((total_chars / budget) * 100.0, 1) if budget and budget > 0 else None

    fitted_plain = plain
    if spec.max_total_chars and len(fitted_plain) > spec.max_total_chars:
        fitted_plain = fitted_plain[: max(0, spec.max_total_chars - 1)].rstrip() + "…"

    return {
        "ok": len(errors) == 0,
        "spec": spec.model_dump(mode="json"),
        "counts": {
            "title": title_chars,
            "body": body_chars,
            "fields": len(fields),
            "footer": footer_chars,
            "actions": len(actions),
            "total": total_chars,
            "segments": segments,
            "utilization_pct": utilization_pct,
        },
        "errors": errors,
        "warnings": warnings,
        "adaptations": adaptations,
        "fitted_plain": fitted_plain,
    }


class StudioTabSpec(BaseModel):
    """Optional Studio navigation tab contributed by a plugin."""

    tab_id: str
    label: str
    icon: str = "box"
    component: str = ""
    entry_asset: str = ""
    description: str = ""


class StudioSetupField(BaseModel):
    """Optional first-run Setup Wizard field contributed by a plugin."""

    key: str
    label: str
    secret: bool = False
    placeholder: str = ""
    help_text: str = ""


class StudioTargetAction(BaseModel):
    """Optional helper button shown in Data Sources when adding a specific target type."""

    target_type: str
    action: str
    label: str
    apply_field: str = ""
    response_key: str = ""
    not_found_message: str = ""


class StudioTemplatePreset(BaseModel):
    """Starter report template contributed by a plugin to the Report Builder."""

    preset_id: str
    label: str
    description: str = ""
    template: dict[str, Any] = Field(default_factory=dict)


class StudioSampleReplaySpec(BaseModel):
    """Optional plugin action that replays recent events into the Report Builder."""

    action: str
    label: str = "Replay Recent Events"
    default_payload: dict[str, Any] = Field(default_factory=dict)


class StudioEditorSpec(BaseModel):
    """Optional pluggable template editor extension contributed by a plugin."""

    editor_id: str
    label: str
    description: str = ""
    kind: Literal["iframe"] = "iframe"
    entry_asset: str = "editor.html"
    supports_formats: list[str] = Field(
        default_factory=lambda: ["commonmark", "discord_markdown", "plain"]
    )
    supports_single_line: bool = True
    supports_merge_pills: bool = True
    version: str = "1.0"


class PluginSkillSpec(BaseModel):
    """Optional AI skill contributed by an authorized plugin into the internal Skills Library."""

    skill_id: str
    name: str = ""
    description: str = ""
    file: str = ""  # Relative path to SKILL.md inside plugin package dir
    content: str = ""  # Optional inline SKILL.md markdown when file is omitted
    tags: list[str] = Field(default_factory=list)
    min_role: Literal["member", "operator", "admin"] = "member"


class PluginStudioConfig(BaseModel):
    """Declarative Web Studio UI contributions so core Studio stays 100% domain-agnostic."""

    tabs: list[StudioTabSpec] = Field(default_factory=list)
    setup_fields: list[StudioSetupField] = Field(default_factory=list)
    target_actions: list[StudioTargetAction] = Field(default_factory=list)
    template_presets: list[StudioTemplatePreset] = Field(default_factory=list)
    sample_replay: StudioSampleReplaySpec | None = None
    editors: list[StudioEditorSpec] = Field(default_factory=list)
    post_setup_hint: str = ""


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
    destination_formats: dict[str, DestinationFormatSpec] = Field(default_factory=dict)
    studio: PluginStudioConfig = Field(default_factory=PluginStudioConfig)
    skills: list[PluginSkillSpec] = Field(default_factory=list)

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
    kind: Literal["manifest", "event", "message", "pack", "pack-index"] = "manifest",
) -> dict[str, Any]:
    """Export a public ED-Bridge contract as a JSON Schema Draft 2020-12 document."""
    from edbridge.core.events import InternalEvent, OutboundMessage

    if kind == "pack":
        from edbridge.core.packs import export_pack_json_schema

        return export_pack_json_schema()
    if kind == "pack-index":
        from edbridge.core.pack_catalog import export_pack_index_json_schema

        return export_pack_index_json_schema()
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
