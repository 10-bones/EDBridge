"""Architecture guard tests ensuring core/ and interfaces/ remain plugin-agnostic."""

from __future__ import annotations

import re
from pathlib import Path

from edbridge.core.config_manager import DEFAULT_BOOTSTRAP_CONFIG, build_bootstrap_config
from edbridge.plugins import get_builtin_plugins

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src" / "edbridge"

_FORBIDDEN_IN_CORE = re.compile(
    r"\b("
    r"elite_dangerous|raven_colonial|inara|edsm|"
    r"ColonisationContribution|FSDJump|"
    r"RAVEN_COLONIAL_API_KEY|INARA_API_KEY|EDSM_API_KEY|"
    r"DISCORD_WEBHOOK_URL|ED_CMDR_NAME"
    r")\b"
)

_PLUGIN_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+edbridge\.plugins\.([a-z0-9_]+)")


def test_core_and_interfaces_have_no_domain_plugin_references() -> None:
    violations: list[str] = []
    for folder in (_SRC / "core", _SRC / "interfaces", _SRC / "ai"):
        for path in folder.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".md"}:
                continue
            if "static" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            for idx, line in enumerate(text.splitlines(), start=1):
                if m := _FORBIDDEN_IN_CORE.search(line):
                    rel = path.relative_to(_ROOT)
                    violations.append(f"{rel}:{idx} matched '{m.group(0)}'")
    assert not violations, "Domain plugin leak into core/interfaces/ai:\n" + "\n".join(violations)


def test_plugins_do_not_cross_import_each_other() -> None:
    plugins_dir = _SRC / "plugins"
    violations: list[str] = []
    for pkg in plugins_dir.iterdir():
        if not pkg.is_dir() or pkg.name.startswith("_"):
            continue
        for py in pkg.rglob("*.py"):
            for idx, line in enumerate(py.read_text(encoding="utf-8").splitlines(), start=1):
                if m := _PLUGIN_IMPORT_RE.match(line):
                    imported = m.group(1)
                    if imported != pkg.name:
                        rel = py.relative_to(_ROOT)
                        violations.append(f"{rel}:{idx} imports sibling plugin '{imported}'")
    assert not violations, "Cross-plugin imports forbidden:\n" + "\n".join(violations)


def test_core_plugins_package_contains_only_domain_agnostic_connectors() -> None:
    plugins_dir = _SRC / "plugins"
    pkg_names = {
        p.name for p in plugins_dir.iterdir() if p.is_dir() and not p.name.startswith("_")
    }
    assert pkg_names == {
        "discord",
        "email_smtp",
        "generic_webhook",
        "gotify",
        "http_json",
        "ntfy",
        "slack",
        "twilio_sms",
    }


def test_bootstrap_config_is_empty_in_core_and_populated_by_plugins() -> None:
    from edbridge_elite import get_plugins as get_elite_plugins

    assert DEFAULT_BOOTSTRAP_CONFIG["plugins"] == {}
    core_built = build_bootstrap_config(get_builtin_plugins())
    assert "discord" in core_built["plugins"]
    assert "http_json" in core_built["plugins"]
    assert "elite_dangerous" not in core_built["plugins"]
    assert "raven_colonial" not in core_built["plugins"]

    with_elite = build_bootstrap_config([*get_builtin_plugins(), *get_elite_plugins()])
    assert "elite_dangerous" in with_elite["plugins"]
    assert "raven_colonial" in with_elite["plugins"]
    assert "discord" in with_elite["plugins"]
    assert "inara" in with_elite["plugins"]
    assert "edsm" in with_elite["plugins"]


_FORBIDDEN_IN_WEB_CORE = re.compile(
    r"\b("
    r"raven_colonial|BuildsView|Fleet Carrier|SquadOps|squad\.local|EDMC|ED-BRIDGE"
    r")\b"
)


def test_web_studio_core_has_no_domain_specific_components_or_copy() -> None:
    web_src = _ROOT / "web" / "src"
    violations: list[str] = []
    for path in web_src.rglob("*"):
        if not path.is_file() or path.suffix not in {".ts", ".tsx"}:
            continue
        text = path.read_text(encoding="utf-8")
        for idx, line in enumerate(text.splitlines(), start=1):
            if m := _FORBIDDEN_IN_WEB_CORE.search(line):
                rel = path.relative_to(_ROOT)
                violations.append(f"{rel}:{idx} matched '{m.group(0)}'")
    assert not violations, "Domain-specific leak into Web Studio core:\n" + "\n".join(violations)
