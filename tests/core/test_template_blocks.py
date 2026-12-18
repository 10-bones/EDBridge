"""Tests for safe #each, #if/#else, list/number filters, and preview test-send."""

from __future__ import annotations

from typing import Any

from edbridge.core.events import InternalEvent
from edbridge.core.templates import ReportTemplate, preview_template, render_template_str


def test_compact_round_pad_truncate_and_entries_filters() -> None:
    ctx: dict[str, Any] = {
        "pop": 22780871769,
        "cred": 1500000,
        "small": 4200,
        "ratio": 3.14159,
        "name": "Abraham Lincoln Station",
        "cmdrs": {"alice": 4200, "bob": 3300, "cara": 5100},
    }
    assert render_template_str("{{pop | compact}}", ctx) == "22.8B"
    assert render_template_str("{{cred | compact}}", ctx) == "1.5M"
    assert render_template_str("{{small | compact}}", ctx) == "4.2k"
    assert render_template_str("{{ratio | round:2}}", ctx) == "3.14"
    assert render_template_str("{{name | truncate:10 | pad:12}}", ctx) == "Abraham L…  "
    top = render_template_str(
        "{{#each cmdrs | sort_by:value:desc | limit:2}}\n{{index1}}. {{key}}={{value}}\n{{/each}}",
        ctx,
    )
    assert top == "1. cara=5100\n2. alice=4200"


def test_each_with_where_sort_limit_else_and_nested_if() -> None:
    ev = InternalEvent(
        event_type="ravencolonial.project.updated",
        source_id="rc",
        data={
            "project": {"buildName": "Alpha", "notes": "Priority!"},
            "shoppingList": [
                {"commodity": "steel", "netNeeded": 1500, "ready": False, "hasEnough": True},
                {"commodity": "titanium", "netNeeded": 800, "ready": False, "hasEnough": False},
                {"commodity": "oxygen", "netNeeded": 0, "ready": True, "hasEnough": True},
            ],
            "emptyList": [],
        },
    )
    tpl = ReportTemplate(
        template_id="shop",
        title="{{data.project.buildName}}",
        body=(
            "{{#each data.shoppingList | where:ready:false | sort_by:netNeeded:desc | limit:5}}\n"
            "- {{commodity}}: {{netNeeded}} {{#if hasEnough}}OK{{else}}LOW{{/if}}\n"
            "{{/each}}\n"
            "{{#each data.emptyList}}\n"
            "- {{this}}\n"
            "{{else}}\n"
            "NOTHING\n"
            "{{/each}}\n"
            "{{#if data.project.notes}}NOTE: {{data.project.notes}}{{/if}}"
        ),
    )
    out = preview_template(tpl, [ev])
    desc = out["previews"][0]["message"]["description"]
    assert "- steel: 1500 OK" in desc
    assert "- titanium: 800 LOW" in desc
    assert "oxygen" not in desc
    assert "NOTHING" in desc
    assert "NOTE: Priority!" in desc


def test_if_comparisons_not_and_inline_each() -> None:
    ctx = {"n": 10, "flag": False, "tags": ["a", "b", "c"], "status": "active"}
    assert render_template_str("{{#if n > 5}}big{{else}}small{{/if}}", ctx) == "big"
    assert render_template_str("{{#if n == 10}}ten{{/if}}", ctx) == "ten"
    assert render_template_str("{{#if not flag}}off{{/if}}", ctx) == "off"
    assert render_template_str("{{#if status == 'active'}}go{{/if}}", ctx) == "go"
    assert render_template_str("{{#each tags}}#{{this}} {{/each}}", ctx) == "#a #b #c "
