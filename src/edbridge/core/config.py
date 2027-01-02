"""YAML + .env configuration loader with environment variable expansion."""

from __future__ import annotations

import ipaddress
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError, model_validator

from edbridge.core.permissions import Permission


def _is_env_ident_start(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "_"


def _is_env_ident_char(ch: str) -> bool:
    return _is_env_ident_start(ch) or ("0" <= ch <= "9")


class ConfigError(Exception):
    """Raised when configuration loading or validation fails."""


_MAX_SECRET_FILE_BYTES = 65_536
_HEADER_NAME_RE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)
_SECRET_CONFIG_KEYS = frozenset(
    {
        "api_key",
        "api_token",
        "ingest_token",
        "metrics_token",
        "webhook_url",
        "webhook_secret",
        "signing_secret",
        "client_secret",
        "private_key",
        "token",
        "bot_token",
        "password",
        "secret",
        "auth_token",
        "smtp_password",
        "app_token",
        "user_key",
        "access_token",
        "app_password",
    }
)
_SENSITIVE_HDR_MARKERS = (
    "authorization",
    "api-key",
    "apikey",
    "token",
    "secret",
    "cookie",
    "password",
    "auth",
    "rcc-key",
    "gotify-key",
)
_FORBIDDEN_AUDIT_SUFFIXES = frozenset(
    {".yaml", ".yml", ".env", ".db", ".sqlite", ".sqlite3", ".py", ".key", ".pem", ".sh", ".bat"}
)


def _allowed_secret_dirs() -> list[Path]:
    """Return OS-env-configured roots permitted for ${file:...} secret references."""
    raw = os.environ.get("EDBRIDGE_SECRET_DIRS", "").strip()
    if raw:
        parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
        return [Path(p).resolve() for p in parts]
    roots: list[Path] = [Path("/run/secrets").resolve()]
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
    if cred_dir:
        roots.append(Path(cred_dir).resolve())
    return roots


def _read_secret_file(path_str: str) -> str | None:
    raw_path = path_str.strip()
    if not raw_path:
        raise ConfigError("File secret reference '${file:...}' requires a non-empty path")
    p = Path(raw_path)
    try:
        resolved = p.resolve(strict=False)
    except OSError as exc:
        raise ConfigError(f"Invalid secret file path '{raw_path}': {exc}") from exc

    allowed_roots = _allowed_secret_dirs()
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise ConfigError(
            f"File secret '{raw_path}' is outside allowed secret directories "
            "(default: /run/secrets, $CREDENTIALS_DIRECTORY; override via EDBRIDGE_SECRET_DIRS)"
        )
    if not resolved.exists():
        return None
    if not resolved.is_file():
        raise ConfigError(f"File secret reference '{raw_path}' is not a regular file")
    try:
        with resolved.open("rb") as fh:
            data = fh.read(_MAX_SECRET_FILE_BYTES + 1)
    except OSError as exc:
        raise ConfigError(f"Failed reading secret file '{raw_path}': {exc}") from exc
    if len(data) > _MAX_SECRET_FILE_BYTES:
        raise ConfigError(
            f"File secret '{raw_path}' exceeds {_MAX_SECRET_FILE_BYTES} bytes limit"
        )
    try:
        return data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"File secret '{raw_path}' is not valid UTF-8 text") from exc


def expand_env_vars(
    raw: str,
    env: Mapping[str, str] | None = None,
    *,
    allow_file_refs: bool = True,
) -> str:
    """Expand ${VAR}, ${VAR:-default}, ${file:/path}, and ${file:/path:-default} in O(N)."""
    if "${" not in raw:
        return raw
    source = os.environ if env is None else env
    out: list[str] = []
    n = len(raw)
    pos = 0
    while pos < n:
        idx = raw.find("${", pos)
        if idx == -1:
            out.append(raw[pos:])
            break
        if idx > pos:
            out.append(raw[pos:idx])
        cur = idx + 2
        if raw.startswith("file:", cur):
            close = raw.find("}", cur + 5)
            if close == -1:
                out.append(raw[idx:])
                break
            if not allow_file_refs:
                raise ConfigError(
                    "File secret reference '${file:...}' is only permitted in secret fields"
                )
            body = raw[cur + 5 : close]
            if ":-" in body:
                file_path_str, default = body.split(":-", 1)
                has_default = True
            else:
                file_path_str, default = body, ""
                has_default = False
            secret_val = _read_secret_file(file_path_str)
            if secret_val is not None and secret_val != "":
                out.append(secret_val)
            elif has_default:
                out.append(default)
            else:
                raise ConfigError(f"Missing required secret file: '{file_path_str.strip()}'")
            pos = close + 1
            continue
        if cur >= n or not _is_env_ident_start(raw[cur]):
            out.append("${")
            pos = cur
            continue
        name_start = cur
        cur += 1
        while cur < n and _is_env_ident_char(raw[cur]):
            cur += 1
        name = raw[name_start:cur]
        if cur < n and raw[cur] == "}":
            value = source.get(name)
            if value is not None and value != "":
                out.append(value)
                pos = cur + 1
                continue
            raise ConfigError(f"Missing required environment variable: '{name}'")
        if cur + 1 < n and raw[cur : cur + 2] == ":-":
            close = raw.find("}", cur + 2)
            if close == -1:
                # No closing brace exists anywhere in the remaining suffix; emit literally in O(1).
                out.append(raw[idx:])
                break
            default = raw[cur + 2 : close]
            value = source.get(name)
            out.append(value if (value is not None and value != "") else default)
            pos = close + 1
            continue
        out.append("${")
        pos = idx + 2
    return "".join(out)


_FILE_REF_ALLOWED_SECTIONS = frozenset(
    {"interfaces", "ai", "plugins", "targets", "destinations"}
)


def _is_secret_field_for_file_ref(
    key: str | None, *, in_headers: bool, section: str | None
) -> bool:
    if section is not None and section not in _FILE_REF_ALLOWED_SECTIONS:
        return False
    if not key:
        return False
    lower = key.strip().lower()
    if lower in _SECRET_CONFIG_KEYS:
        return True
    if in_headers:
        return any(marker in lower for marker in _SENSITIVE_HDR_MARKERS)
    return False


def expand_env_tree(
    obj: Any,
    env: Mapping[str, str] | None = None,
    *,
    _key: str | None = None,
    _in_headers: bool = False,
    _section: str | None = None,
    _depth: int = 0,
) -> Any:
    """Recursively expand ${VAR} (and ${file:...} on secret fields in secret sections only)."""
    if isinstance(obj, str):
        return expand_env_vars(
            obj,
            env=env,
            allow_file_refs=_is_secret_field_for_file_ref(
                _key, in_headers=_in_headers, section=_section
            ),
        )
    if isinstance(obj, list):
        return [
            expand_env_tree(
                item,
                env=env,
                _key=_key,
                _in_headers=_in_headers,
                _section=_section,
                _depth=_depth + 1,
            )
            for item in obj
        ]
    if isinstance(obj, dict):
        return {
            k: expand_env_tree(
                v,
                env=env,
                _key=str(k),
                _in_headers=_in_headers or str(k).lower() in ("headers", "extra_headers"),
                _section=str(k).lower() if _depth == 0 else _section,
                _depth=_depth + 1,
            )
            for k, v in obj.items()
        }
    return obj


class OutboundNetworkPolicy(BaseModel):
    """Outbound SSRF & network security policy for distributed operators and plugins."""

    allow_private_networks: bool | None = None
    block_link_local: bool = True
    require_https_for_remote: bool = False
    allowed_hosts: list[str] = Field(default_factory=list)
    blocked_hosts: list[str] = Field(default_factory=list)
    allowed_schemes: list[Literal["http", "https"]] = Field(
        default_factory=lambda: ["http", "https"]
    )
    max_redirects: int = 5


DEFAULT_OFFICIAL_PACK_CATALOG_URL = (
    "https://github.com/10-bones/EDBridge/releases/latest/download/pack-index.json"
)
DEFAULT_CORE_RELEASE_URL = "https://api.github.com/repos/10-bones/EDBridge/releases/latest"


class AppSettings(BaseModel):
    name: str = "ed-bridge"
    database_path: str = "data/edbridge.db"
    log_level: str = "INFO"
    plugins_dir: str = "plugins"
    packs_dir: str = "packs"
    pack_catalog_urls: list[str] = Field(
        default_factory=lambda: [DEFAULT_OFFICIAL_PACK_CATALOG_URL]
    )
    update_check_enabled: bool = False
    update_check_interval_hours: int = 24
    core_release_check_url: str = DEFAULT_CORE_RELEASE_URL
    plugin_trust_mode: Literal["warn", "strict"] = "warn"
    require_signed_bus: bool = True
    security_audit_log_path: str = ""
    network: OutboundNetworkPolicy = Field(default_factory=OutboundNetworkPolicy)
    branding: dict[str, str] = Field(default_factory=dict)
    vocabulary: dict[str, str] = Field(default_factory=dict)
    bus_max_concurrency: int = 16
    bus_handler_timeout_seconds: float = 30.0
    delivery_retry_enabled: bool = True
    delivery_retry_max_attempts: int = 4
    delivery_retry_backoff_seconds: list[int] = Field(default_factory=lambda: [30, 120, 600])

    @model_validator(mode="after")
    def _validate_app_settings(self) -> AppSettings:
        if not (1 <= int(self.update_check_interval_hours) <= 168):
            raise ValueError("app.update_check_interval_hours must be between 1 and 168")
        cleaned_core_url = (self.core_release_check_url or "").strip()
        if cleaned_core_url:
            parsed = urlparse(cleaned_core_url)
            if (parsed.scheme or "").lower() not in {"http", "https"} or not parsed.netloc:
                raise ValueError(
                    f"Invalid app.core_release_check_url '{cleaned_core_url}': "
                    "must be a valid http:// or https:// URL"
                )
        self.core_release_check_url = cleaned_core_url
        cleaned_audit = (self.security_audit_log_path or "").strip()
        if cleaned_audit:
            if any(ch in cleaned_audit for ch in ("\x00", "\n", "\r")):
                raise ValueError("app.security_audit_log_path contains invalid control characters")
            audit_p = Path(cleaned_audit)
            if audit_p.suffix.lower() in _FORBIDDEN_AUDIT_SUFFIXES or audit_p.name == ".env":
                raise ValueError(
                    f"Invalid app.security_audit_log_path '{cleaned_audit}': "
                    "must point to a log/JSONL file, not a config, secret, or database file"
                )
        self.security_audit_log_path = cleaned_audit
        return self


class HttpInterfaceConfig(BaseModel):
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8765
    ui_enabled: bool = True
    api_token: str = ""
    auth_mode: Literal["local", "remote"] = "local"
    require_tls_for_remote_ingest: bool = True
    trusted_proxies: list[str] = Field(default_factory=list)
    metrics_enabled: bool = False
    metrics_token: str = ""
    trusted_proxy_auth_enabled: bool = False
    trusted_proxy_user_header: str = "Remote-User"
    trusted_proxy_groups_header: str = "Remote-Groups"
    trusted_proxy_admin_groups: list[str] = Field(default_factory=list)
    trusted_proxy_operator_groups: list[str] = Field(default_factory=list)
    trusted_proxy_default_role: Literal["none", "member", "operator"] = "none"

    @model_validator(mode="after")
    def _validate_trusted_proxies(self) -> HttpInterfaceConfig:
        cleaned: list[str] = []
        for entry in self.trusted_proxies:
            raw = entry.strip()
            if not raw:
                continue
            try:
                ipaddress.ip_network(raw, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid trusted_proxies IP/CIDR entry '{raw}': {exc}"
                ) from exc
            cleaned.append(raw)
        self.trusted_proxies = cleaned
        for field_name in ("trusted_proxy_user_header", "trusted_proxy_groups_header"):
            hdr = str(getattr(self, field_name) or "").strip()
            if not hdr or any(ch not in _HEADER_NAME_RE_CHARS for ch in hdr):
                raise ValueError(f"Invalid HTTP header name for {field_name}: '{hdr}'")
            setattr(self, field_name, hdr)
        self.trusted_proxy_admin_groups = [
            g.strip() for g in self.trusted_proxy_admin_groups if str(g).strip()
        ]
        self.trusted_proxy_operator_groups = [
            g.strip() for g in self.trusted_proxy_operator_groups if str(g).strip()
        ]
        return self


class DiscordAppInterfaceConfig(BaseModel):
    """Optional Discord App / Bot Access Interface (slash commands & buttons)."""

    enabled: bool = False
    mode: Literal["gateway", "http"] = "gateway"
    application_id: str = ""
    public_key: str = ""
    bot_token: str = ""
    api_base_url: str = "https://discord.com/api/v10"
    guild_ids: list[str] = Field(default_factory=list)
    admin_role_ids: list[str] = Field(default_factory=list)
    role_routes: dict[str, list[str]] = Field(default_factory=dict)
    allow_all_routes_for_roles: bool = False
    register_commands_on_start: bool = True
    command_name: str = "edbridge"


class InterfacesConfig(BaseModel):
    http: HttpInterfaceConfig = Field(default_factory=HttpInterfaceConfig)
    discord_app: DiscordAppInterfaceConfig = Field(default_factory=DiscordAppInterfaceConfig)


class AiConfig(BaseModel):
    """Optional local or account-based AI model acting as Assistant and/or Orchestrator."""

    enabled: bool = False
    provider: Literal["ollama", "openai_compatible", "openai", "gemini", "anthropic"] = "ollama"
    model: str = "llama3.2"
    base_url: str = ""
    api_key: str = ""
    mode: Literal["disabled", "assistant", "orchestrator_confirm", "orchestrator_auto"] = (
        "orchestrator_confirm"
    )
    allowed_actions: list[str] = Field(
        default_factory=lambda: [
            "trigger_route",
            "pause_route",
            "resume_route",
            "retry_delivery",
            "reconcile_delivery",
            "save_template",
            "save_route",
        ]
    )
    system_prompt: str = ""
    temperature: float = 0.2
    max_tokens: int = 1536
    timeout_seconds: float = 60.0
    max_tool_rounds: int = 5
    max_auto_skills: int = 2
    skill_trust_mode: Literal["verified", "all_enabled"] = "verified"
    disabled_skills: list[str] = Field(default_factory=list)
    allow_local_endpoint: bool = True
    extra_headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_ai(self) -> AiConfig:
        if self.timeout_seconds < 2.0:
            raise ValueError("AI 'timeout_seconds' must be >= 2.0")
        if not (0.0 <= self.temperature <= 2.0):
            raise ValueError("AI 'temperature' must be between 0.0 and 2.0")
        if self.max_tokens < 64:
            raise ValueError("AI 'max_tokens' must be >= 64")
        if self.max_tool_rounds < 0 or self.max_tool_rounds > 12:
            raise ValueError("AI 'max_tool_rounds' must be between 0 and 12")
        if self.max_auto_skills < 0 or self.max_auto_skills > 8:
            raise ValueError("AI 'max_auto_skills' must be between 0 and 8")
        return self


class PluginEntryConfig(BaseModel):
    enabled: bool = True
    isolation: Literal["in_process", "subprocess", "remote"] = "in_process"
    spec: str = ""
    command: list[str] = Field(default_factory=list)
    endpoint: str = ""
    webhook_secret: str = ""
    timeout_seconds: float = 15.0
    permissions: list[Permission] | None = None
    settings: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_isolation(self) -> PluginEntryConfig:
        if self.timeout_seconds < 1.0:
            raise ValueError("Plugin 'timeout_seconds' must be >= 1.0")
        if self.enabled and self.isolation == "remote" and not self.endpoint.strip():
            raise ValueError("Remote plugins (isolation='remote') must specify 'endpoint'")
        return self


class TargetEntryConfig(BaseModel):
    plugin: str
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


class DestinationEntryConfig(BaseModel):
    plugin: str
    enabled: bool = True
    category: str = ""
    settings: dict[str, Any] = Field(default_factory=dict)


class DestinationGroupConfig(BaseModel):
    """Reusable bundle of destination IDs (e.g. personal_alerts, public_social)."""

    name: str = ""
    description: str = ""
    category: str = "messaging"
    destinations: list[str] = Field(default_factory=list)


class CampaignConfig(BaseModel):
    """Top-level grouping of sources, cards, routes, and destinations running together."""

    name: str = ""
    description: str = ""
    domain: str = "general"
    color: str = "#f0883e"
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    enrichers: list[str] = Field(default_factory=list)
    destinations: list[str] = Field(default_factory=list)
    destination_groups: list[str] = Field(default_factory=list)
    templates: list[str] = Field(default_factory=list)
    routes: list[str] = Field(default_factory=list)
    variables: dict[str, Any] = Field(default_factory=dict)


class RouteFilterConfig(BaseModel):
    event_types: list[str] = Field(default_factory=list)
    has_traits: list[str] = Field(default_factory=list)
    extends_type: str | None = None
    target_tags: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class RouteEntryConfig(BaseModel):
    mode: Literal["event_driven", "timed", "manual"] = "event_driven"
    enabled: bool = True
    action: Literal["poll", "digest"] = "poll"
    cron: str | None = None
    interval_seconds: float | None = None
    timezone: str = "UTC"
    debounce_seconds: float = 0.0
    only_if_changed: bool = False
    targets: list[str] = Field(default_factory=list)
    poll_targets: list[str] = Field(default_factory=list)
    filters: RouteFilterConfig = Field(default_factory=RouteFilterConfig)
    custom_filters: list[str] = Field(default_factory=list)
    enrichers: list[str] = Field(default_factory=list)
    formatter: str
    destinations: list[str] = Field(default_factory=list)
    destination_groups: list[str] = Field(default_factory=list)
    campaign_id: str | None = None
    post_mode: Literal["create", "update_or_create"] = "create"
    update_key: str | None = None
    is_recorder: bool = False

    @model_validator(mode="after")
    def _validate_schedule(self) -> RouteEntryConfig:
        if self.mode == "timed" and not self.cron and self.interval_seconds is None:
            raise ValueError("Timed routes must specify either 'cron' or 'interval_seconds'")
        if self.cron and self.interval_seconds is not None:
            raise ValueError("Specify only one of 'cron' or 'interval_seconds'")
        if self.interval_seconds is not None and (
            not math.isfinite(self.interval_seconds) or self.interval_seconds <= 0
        ):
            raise ValueError("'interval_seconds' must be a finite number > 0")
        if self.cron:
            from croniter import croniter

            if not croniter.is_valid(self.cron):
                raise ValueError(f"Invalid cron expression: {self.cron!r}")
        if self.timezone:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
                raise ValueError(f"Invalid timezone '{self.timezone}'") from exc
        if not math.isfinite(self.debounce_seconds) or self.debounce_seconds < 0:
            raise ValueError("'debounce_seconds' must be a finite number >= 0")
        return self


class BridgeConfig(BaseModel):
    app: AppSettings = Field(default_factory=AppSettings)
    interfaces: InterfacesConfig = Field(default_factory=InterfacesConfig)
    ai: AiConfig = Field(default_factory=AiConfig)
    plugins: dict[str, PluginEntryConfig] = Field(default_factory=dict)
    targets: dict[str, TargetEntryConfig] = Field(default_factory=dict)
    destinations: dict[str, DestinationEntryConfig] = Field(default_factory=dict)
    destination_groups: dict[str, DestinationGroupConfig] = Field(default_factory=dict)
    campaigns: dict[str, CampaignConfig] = Field(default_factory=dict)
    templates: dict[str, dict[str, Any]] = Field(default_factory=dict)
    routes: dict[str, RouteEntryConfig] = Field(default_factory=dict)

    def has_configured_proxy_sso_admin(self) -> bool:
        """Return True when fail-closed reverse-proxy SSO admin groups are configured."""
        http_cfg = self.interfaces.http
        return bool(
            http_cfg.trusted_proxy_auth_enabled
            and http_cfg.trusted_proxies
            and http_cfg.trusted_proxy_admin_groups
        )

    def effective_network_policy(self) -> OutboundNetworkPolicy:
        """Resolve mode-aware outbound network defaults (private LAN blocked in remote mode)."""
        pol = self.app.network
        if pol.allow_private_networks is not None:
            return pol
        allow_private = self.interfaces.http.auth_mode != "remote"
        return pol.model_copy(update={"allow_private_networks": allow_private})

    def resolve_destinations(
        self, dest_ids: list[str], group_ids: list[str] | None = None
    ) -> list[str]:
        """Expand destination IDs and bundle IDs into a deduplicated ordered list."""
        seen: set[str] = set()
        out: list[str] = []
        for did in dest_ids:
            if did and did not in seen:
                seen.add(did)
                out.append(did)
        for gid in group_ids or ():
            grp = self.destination_groups.get(gid)
            if grp is None:
                continue
            for did in grp.destinations:
                if did and did not in seen:
                    seen.add(did)
                    out.append(did)
        return out


def load_config(
    path: str | Path,
    *,
    env_file: str | Path | None = None,
) -> BridgeConfig:
    """Load, expand environment variables, and validate a BridgeConfig YAML file."""
    config_path = Path(path)
    if env_file is not None:
        load_dotenv(env_file, override=False)
    else:
        default_env = config_path.parent / ".env"
        if default_env.exists():
            load_dotenv(default_env, override=False)

    if not config_path.exists():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        raw_text = config_path.read_text(encoding="utf-8")
        parsed = yaml.safe_load(raw_text) or {}
    except Exception as exc:
        raise ConfigError(f"Failed to read/parse configuration '{config_path}': {exc}") from exc

    if not isinstance(parsed, dict):
        raise ConfigError(f"Configuration root in '{config_path}' must be a YAML mapping")

    data = expand_env_tree(parsed)

    try:
        return BridgeConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in '{config_path}':\n{exc}") from exc
