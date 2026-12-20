"""Open-standards plugin scaffolder generating drop-in + PEP 621 packages."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]*$")

PluginKind = Literal["source", "sink", "enricher", "full"]


def _pascal_case(slug: str) -> str:
    return "".join(part.capitalize() for part in slug.split("_") if part)


def _render_plugin_py(
    *,
    slug: str,
    class_name: str,
    display_name: str,
    kind: PluginKind,
    author: str,
    description: str,
    license_id: str,
) -> str:
    imports = ["Permission", "SimplePlugin"]
    perms = ["Permission.STATE_READ"]
    methods: list[str] = []

    if kind in ("source", "full"):
        imports.extend(["InternalEvent", "Target", "poller"])
        perms.append("Permission.EVENT_PUBLISH")
        methods.append(
            f'''    @poller(
        "{slug}.feed",
        schema={{
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {{
                "endpoint": {{
                    "type": "string",
                    "title": "Endpoint URL",
                    "description": "Remote endpoint to poll.",
                }},
            }},
        }},
    )
    async def fetch(self, target: Target) -> list[InternalEvent]:
        """Poll the configured target and emit normalized InternalEvents."""
        return [
            InternalEvent(
                event_type="{slug}.update",
                source_id=self.plugin_id,
                target_id=target.target_id,
                data={{"status": "ok", "endpoint": target.settings.get("endpoint", "")}},
            )
        ]'''
        )

    if kind in ("enricher", "full"):
        if "InternalEvent" not in imports:
            imports.append("InternalEvent")
        imports.append("enricher")
        methods.append(
            f'''    @enricher("{slug}.context")
    async def enrich(self, event: InternalEvent) -> dict[str, Any]:
        """Attach extra context to matching events."""
        return {{"enriched_by": self.plugin_id, "event_type": event.event_type}}'''
        )

    if kind == "full":
        imports.extend(["OutboundMessage", "formatter"])
        methods.append(
            f'''    @formatter("{slug}.summary")
    def format_summary(self, event: InternalEvent) -> OutboundMessage:
        """Convert an InternalEvent into a destination-agnostic OutboundMessage."""
        return OutboundMessage(
            title=f"{display_name}: {{event.event_type}}",
            description=str(event.data),
        )'''
        )

    if kind in ("sink", "full"):
        if "OutboundMessage" not in imports:
            imports.append("OutboundMessage")
        imports.extend(
            ["DeliveryReceipt", "DestinationCategory", "DestinationFormatSpec", "sink"]
        )
        methods.append(
            f'''    @sink(
        "{slug}.destination",
        category=DestinationCategory.AUTOMATION,
        format_spec=DestinationFormatSpec(
            display_name="{display_name}",
            markup="commonmark",
            preview_style="embed",
            max_title_chars=256,
            max_body_chars=4000,
            max_total_chars=4096,
            recommended_body_chars=1500,
            max_fields=25,
            supports_links=True,
            notes="Declare the target server's real character limits and markup capabilities.",
        ),
        schema={{
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {{
                "webhook_url": {{
                    "type": "string",
                    "title": "Webhook URL",
                    "format": "uri",
                }},
            }},
        }},
    )
    async def deliver(
        self,
        message: OutboundMessage,
        destination_id: str,
        settings: dict[str, Any],
    ) -> DeliveryReceipt:
        """Deliver an OutboundMessage to the configured destination."""
        _ = (message, settings)
        return DeliveryReceipt(destination_id=destination_id, success=True)'''
        )

    unique_imports = sorted(set(imports))
    unique_perms = list(dict.fromkeys(perms))
    typing_line = "from typing import Any\n\n" if kind in ("sink", "enricher", "full") else ""
    import_block = ",\n    ".join(unique_imports)
    perm_block = ", ".join(unique_perms)
    methods_block = "\n\n".join(methods)

    return f'''"""{display_name} — ED-Bridge community plugin (Plugin Interface API v1.0)."""

from __future__ import annotations

{typing_line}from edbridge.sdk import (
    {import_block},
)


class {class_name}(SimplePlugin):
    """{description}"""

    plugin_id = "{slug}"
    name = "{display_name}"
    version = "0.1.0"
    description = "{description}"
    author = "{author}"
    license = "{license_id}"
    tags = ("community", "{kind}")
    default_permissions = ({perm_block},)

{methods_block}
'''


def _render_pyproject(
    *,
    slug: str,
    class_name: str,
    author: str,
    description: str,
    license_id: str,
) -> str:
    pkg_name = f"edbridge-plugin-{slug.replace('_', '-')}"
    import_pkg = f"edbridge_plugin_{slug}"
    author_line = f'authors = [{{ name = "{author}" }}]\n' if author else ""
    return f'''[build-system]
requires = ["hatchling>=1.24"]
build-backend = "hatchling.build"

[project]
name = "{pkg_name}"
version = "0.1.0"
description = "{description}"
readme = "README.md"
license = "{license_id}"
requires-python = ">=3.11"
{author_line}dependencies = ["edbridge>=0.1.0"]

[project.entry-points."edbridge.plugins"]
{slug} = "{import_pkg}.plugin:{class_name}"

[tool.hatch.build.targets.wheel]
packages = ["{import_pkg}"]

[tool.hatch.build.targets.wheel.force-include]
"plugin.py" = "{import_pkg}/plugin.py"
'''


def _render_test_py(*, slug: str, class_name: str) -> str:
    return f'''"""Contract conformance test for the {slug} plugin."""

from __future__ import annotations

from pathlib import Path

import pytest

from edbridge.sdk.testing import load_plugin_from_spec, verify_plugin_contract


@pytest.mark.asyncio
async def test_{slug}_conforms_to_public_sdk() -> None:
    plugin_file = Path(__file__).resolve().parents[1] / "plugin.py"
    cls = load_plugin_from_spec(str(plugin_file))
    assert cls.__name__ == "{class_name}"
    result = await verify_plugin_contract(cls, require_manifest=True, allow_warnings=False)
    assert result.ok, f"Contract errors: {{result.errors}} warnings: {{result.warnings}}"
'''


def _render_readme(*, slug: str, display_name: str, description: str) -> str:
    return f"""# {display_name}

{description}

## Quickstart

1. Verify the plugin against the public ED-Bridge Plugin SDK v1.0:
   ```bash
   edbridge verify-plugin plugins/{slug}/plugin.py --strict
   ```
2. Sign & trust this plugin in your local ED-Bridge installation:
   ```bash
   edbridge trust-plugin plugins/{slug}/plugin.py
   ```
3. Run the generated unit test:
   ```bash
   pytest plugins/{slug}/tests
   ```
"""


def scaffold_plugin(
    slug: str,
    *,
    kind: PluginKind = "source",
    out_dir: Path = Path("plugins"),
    author: str = "Community",
    description: str = "",
    license_id: str = "MIT",
) -> dict[str, Path]:
    """Generate a drop-in + PEP 621 compliant ED-Bridge plugin folder."""
    if not _SLUG_RE.match(slug):
        raise ValueError(
            f"Invalid plugin slug '{slug}': must be lowercase alphanumeric/underscore "
            "starting with a letter (e.g. 'weather_alerts')"
        )

    plugin_dir = out_dir / slug
    if plugin_dir.exists():
        raise FileExistsError(f"Plugin directory already exists: {plugin_dir}")

    display_name = slug.replace("_", " ").title()
    class_name = f"{_pascal_case(slug)}Plugin"
    desc = description.strip() or f"{display_name} integration plugin for ED-Bridge."

    plugin_dir.mkdir(parents=True, exist_ok=False)
    pkg_dir = plugin_dir / f"edbridge_plugin_{slug}"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    tests_dir = plugin_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)

    pkg_init = pkg_dir / "__init__.py"
    plugin_py = plugin_dir / "plugin.py"
    pyproject_toml = plugin_dir / "pyproject.toml"
    test_py = tests_dir / f"test_{slug}.py"
    readme_md = plugin_dir / "README.md"

    pkg_init.write_text(
        f'"""Namespaced package wrapper for the {display_name} ED-Bridge plugin."""\n',
        encoding="utf-8",
    )

    plugin_py.write_text(
        _render_plugin_py(
            slug=slug,
            class_name=class_name,
            display_name=display_name,
            kind=kind,
            author=author,
            description=desc,
            license_id=license_id,
        ),
        encoding="utf-8",
    )
    pyproject_toml.write_text(
        _render_pyproject(
            slug=slug,
            class_name=class_name,
            author=author,
            description=desc,
            license_id=license_id,
        ),
        encoding="utf-8",
    )
    test_py.write_text(_render_test_py(slug=slug, class_name=class_name), encoding="utf-8")
    readme_md.write_text(
        _render_readme(slug=slug, display_name=display_name, description=desc),
        encoding="utf-8",
    )

    return {
        "dir": plugin_dir,
        "plugin": plugin_py,
        "pyproject": pyproject_toml,
        "test": test_py,
        "readme": readme_md,
    }
