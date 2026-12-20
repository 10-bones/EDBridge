"""Internal & authorized plugin/pack Skills Library for the AI Orchestrator.

Skills use standard ``SKILL.md`` files (YAML frontmatter + Markdown playbook).
Core ships domain-agnostic built-in skills under ``edbridge/ai/builtin_skills/``.
Authorized plugins and Bridge Packs can register namespaced domain-specific
skills (``<source_id>:<skill_id>``) subject to strict cryptographic trust and
namespace isolation rules:

- Tampered plugins or packs can NEVER register skills.
- In default ``skill_trust_mode="verified"``, only built-in, installed wheel
  entry-point, or cryptographically verified (Ed25519 ``publisher_signed`` or
  local HMAC ``signed``) plugins/packs can contribute skills.
- External skills can NEVER overwrite or shadow an internal ``builtin`` skill.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from edbridge.core.auth import Role, parse_role

logger = logging.getLogger(__name__)

BUILTIN_SKILLS_DIR = Path(__file__).resolve().parent / "builtin_skills"

_SKILL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,95}$")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}")

_ROLE_RANK: dict[Role, int] = {
    Role.MEMBER: 1,
    Role.COMMANDER: 1,
    Role.OPERATOR: 2,
    Role.ADMIN: 3,
}


def _role_allows(actual_role: Role | str, min_role: Role | str) -> bool:
    actual = actual_role if isinstance(actual_role, Role) else parse_role(str(actual_role))
    needed = min_role if isinstance(min_role, Role) else parse_role(str(min_role))
    return _ROLE_RANK.get(actual, 0) >= _ROLE_RANK.get(needed, 99)


@dataclass(frozen=True)
class SkillDocument:
    """Validated AI skill entry stored in the Skills Library."""

    skill_id: str
    name: str
    description: str
    instructions: str
    tags: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()
    min_role: Literal["member", "operator", "admin"] = "member"
    source_kind: Literal["builtin", "pack", "plugin"] = "builtin"
    source_id: str = "core"
    trust_status: str = "builtin"
    source_path: str = ""
    sha256: str = ""

    def to_summary(self, *, disabled: bool = False) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "required_tools": list(self.required_tools),
            "min_role": self.min_role,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "trust_status": self.trust_status,
            "sha256": self.sha256,
            "enabled": not disabled,
        }

    def to_detail(self, *, disabled: bool = False) -> dict[str, Any]:
        return {
            **self.to_summary(disabled=disabled),
            "instructions": self.instructions,
        }


@dataclass(frozen=True)
class RejectedSkillRecord:
    """Audit record when a plugin or pack skill is blocked from registration."""

    skill_id: str
    source_kind: Literal["pack", "plugin"]
    source_id: str
    trust_status: str
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "trust_status": self.trust_status,
            "reason": self.reason,
        }


def parse_skill_markdown(
    raw_text: str,
    *,
    fallback_id: str = "",
    fallback_name: str = "",
    fallback_description: str = "",
    fallback_tags: Iterable[str] = (),
    fallback_min_role: str = "member",
) -> dict[str, Any]:
    """Parse a ``SKILL.md`` document (optional YAML frontmatter + Markdown instructions)."""
    text = (raw_text or "").replace("\r\n", "\n")
    meta: dict[str, Any] = {}
    body = text.strip()

    if text.startswith("---\n") or text.strip().startswith("---\n"):
        stripped = text.lstrip("\ufeff")
        if stripped.startswith("---\n"):
            rest = stripped[4:]
            end_idx = rest.find("\n---")
            if end_idx != -1:
                fm_raw = rest[:end_idx]
                after = rest[end_idx + 4 :]
                if after.startswith("\n"):
                    after = after[1:]
                parsed_fm = yaml.safe_load(fm_raw)
                if parsed_fm is not None:
                    if not isinstance(parsed_fm, dict):
                        raise ValueError("SKILL.md YAML frontmatter must be a mapping")
                    meta = parsed_fm
                body = after.strip()

    if not body:
        raise ValueError("SKILL.md must contain non-empty Markdown instructions")

    raw_id = str(meta.get("skill_id") or meta.get("id") or fallback_id).strip().lower()
    if not raw_id or not _SKILL_ID_RE.match(raw_id):
        raise ValueError(
            f"Invalid skill_id '{raw_id}' (must match ^[a-z0-9][a-z0-9_.:-]{{0,95}}$)"
        )

    name = str(meta.get("name") or fallback_name or raw_id.replace("-", " ").title()).strip()
    description = str(meta.get("description") or fallback_description).strip()
    if not description:
        first_line = next(
            (ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()),
            name,
        )
        description = first_line[:220]

    raw_tags = meta.get("tags") if meta.get("tags") is not None else list(fallback_tags)
    if isinstance(raw_tags, str):
        tags = tuple(t.strip().lower() for t in raw_tags.split(",") if t.strip())
    elif isinstance(raw_tags, list):
        tags = tuple(str(t).strip().lower() for t in raw_tags if str(t).strip())
    else:
        tags = ()

    raw_tools = meta.get("required_tools") or []
    required_tools = (
        tuple(str(t).strip() for t in raw_tools if str(t).strip())
        if isinstance(raw_tools, list)
        else ()
    )

    min_role_raw = str(meta.get("min_role") or fallback_min_role or "member").strip().lower()
    if min_role_raw not in ("member", "operator", "admin"):
        raise ValueError(
            f"Invalid skill min_role '{min_role_raw}' (use member, operator, or admin)"
        )

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "skill_id": raw_id,
        "name": name,
        "description": description,
        "instructions": body,
        "tags": tags,
        "required_tools": required_tools,
        "min_role": min_role_raw,
        "sha256": digest,
    }


def is_skill_source_authorized(
    source_kind: Literal["builtin", "pack", "plugin"],
    trust_status: str,
    *,
    pack_source: str = "",
    skill_trust_mode: Literal["verified", "all_enabled"] = "verified",
) -> tuple[bool, str]:
    """Determine whether a skill contributor is authorized to update the Skills Library."""
    if source_kind == "builtin":
        return True, "Internal core skill"

    status = (trust_status or "unsigned").strip().lower()
    if status == "tampered":
        return False, "Blocked: source failed cryptographic integrity verification (tampered)"

    if skill_trust_mode == "all_enabled":
        return True, f"Authorized under ai.skill_trust_mode=all_enabled ({status})"

    # Default strict "verified" gate
    if source_kind == "pack":
        if status == "publisher_signed":
            return True, "Authorized via Ed25519 publisher signature"
        if pack_source in ("entrypoint", "explicit"):
            return True, f"Authorized installed {pack_source} Bridge Pack"
        return (
            False,
            f"Unauthorized directory pack skill ({status}): sign the pack with "
            "'edbridge sign-pack' and pin its key with 'edbridge trust-key', "
            "or set ai.skill_trust_mode='all_enabled'",
        )

    if source_kind == "plugin":
        if status in ("builtin", "publisher_signed", "signed"):
            return True, f"Authorized plugin ({status})"
        return (
            False,
            f"Unauthorized plugin skill ({status}): verify with 'edbridge trust-key' "
            "or 'edbridge trust-plugin', or set ai.skill_trust_mode='all_enabled'",
        )

    return False, f"Unknown skill source_kind '{source_kind}'"


class SkillRegistry:
    """Internal Skills Library supporting built-in and authorized plugin/pack skills."""

    def __init__(self, *, builtin_dir: Path | None = None) -> None:
        self._builtin_dir = builtin_dir or BUILTIN_SKILLS_DIR
        self._skills: dict[str, SkillDocument] = {}
        self._rejected: list[RejectedSkillRecord] = []
        self._load_builtin_skills()

    def _load_builtin_skills(self) -> None:
        if not self._builtin_dir.is_dir():
            return
        for child in sorted(self._builtin_dir.iterdir()):
            skill_file = child / "SKILL.md" if child.is_dir() else None
            if skill_file is None or not skill_file.is_file():
                continue
            try:
                raw = skill_file.read_text(encoding="utf-8")
                parsed = parse_skill_markdown(raw, fallback_id=child.name)
                doc = SkillDocument(
                    skill_id=parsed["skill_id"],
                    name=parsed["name"],
                    description=parsed["description"],
                    instructions=parsed["instructions"],
                    tags=parsed["tags"],
                    required_tools=parsed["required_tools"],
                    min_role=parsed["min_role"],
                    source_kind="builtin",
                    source_id="core",
                    trust_status="builtin",
                    source_path=str(skill_file),
                    sha256=parsed["sha256"],
                )
                self._skills[doc.skill_id] = doc
            except Exception as exc:
                logger.warning("Failed loading built-in skill '%s': %s", skill_file, exc)

    def clear_external(self) -> None:
        """Remove all plugin/pack-contributed skills while preserving internal Core skills."""
        self._skills = {
            sid: doc for sid, doc in self._skills.items() if doc.source_kind == "builtin"
        }
        self._rejected.clear()

    def register_external_skill(
        self,
        *,
        source_kind: Literal["pack", "plugin"],
        source_id: str,
        trust_status: str,
        raw_markdown: str,
        local_skill_id: str = "",
        fallback_name: str = "",
        fallback_description: str = "",
        fallback_tags: Iterable[str] = (),
        fallback_min_role: str = "member",
        source_path: str = "",
        pack_source: str = "",
        skill_trust_mode: Literal["verified", "all_enabled"] = "verified",
    ) -> SkillDocument | None:
        """Validate, authorize, namespace, and register a plugin or Bridge Pack skill."""
        ok_auth, auth_reason = is_skill_source_authorized(
            source_kind,
            trust_status,
            pack_source=pack_source,
            skill_trust_mode=skill_trust_mode,
        )
        tentative_id = (
            f"{source_id}:{local_skill_id}"
            if local_skill_id and not local_skill_id.startswith(f"{source_id}:")
            else (local_skill_id or source_id)
        )
        if not ok_auth:
            self._rejected.append(
                RejectedSkillRecord(
                    skill_id=tentative_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    trust_status=trust_status,
                    reason=auth_reason,
                )
            )
            logger.info(
                "Blocked %s skill '%s' from '%s': %s",
                source_kind,
                tentative_id,
                source_id,
                auth_reason,
            )
            return None

        try:
            parsed = parse_skill_markdown(
                raw_markdown,
                fallback_id=local_skill_id,
                fallback_name=fallback_name,
                fallback_description=fallback_description,
                fallback_tags=fallback_tags,
                fallback_min_role=fallback_min_role,
            )
        except Exception as exc:
            self._rejected.append(
                RejectedSkillRecord(
                    skill_id=tentative_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    trust_status=trust_status,
                    reason=f"Invalid SKILL.md: {exc}",
                )
            )
            logger.warning(
                "Skipping invalid skill '%s' from %s '%s': %s",
                tentative_id,
                source_kind,
                source_id,
                exc,
            )
            return None

        raw_sid = parsed["skill_id"]
        # External skills are ALWAYS namespaced under their owning plugin/pack ID
        namespaced_id = raw_sid if raw_sid.startswith(f"{source_id}:") else f"{source_id}:{raw_sid}"

        existing = self._skills.get(namespaced_id)
        if existing is not None and existing.source_kind == "builtin":
            self._rejected.append(
                RejectedSkillRecord(
                    skill_id=namespaced_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    trust_status=trust_status,
                    reason="Cannot overwrite an internal built-in core skill",
                )
            )
            return None

        doc = SkillDocument(
            skill_id=namespaced_id,
            name=parsed["name"],
            description=parsed["description"],
            instructions=parsed["instructions"],
            tags=parsed["tags"],
            required_tools=parsed["required_tools"],
            min_role=parsed["min_role"],
            source_kind=source_kind,
            source_id=source_id,
            trust_status=trust_status,
            source_path=source_path,
            sha256=parsed["sha256"],
        )
        self._skills[doc.skill_id] = doc
        return doc

    @property
    def rejected(self) -> list[RejectedSkillRecord]:
        return list(self._rejected)

    def all_skills(self) -> list[SkillDocument]:
        return sorted(
            self._skills.values(),
            key=lambda s: (0 if s.source_kind == "builtin" else 1, s.skill_id),
        )

    def list_skills(
        self,
        *,
        user_role: Role | str | None = None,
        disabled_skills: Iterable[str] = (),
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        disabled_set = set(disabled_skills)
        out: list[dict[str, Any]] = []
        for doc in self.all_skills():
            is_disabled = doc.skill_id in disabled_set
            if is_disabled and not include_disabled:
                continue
            if user_role is not None and not _role_allows(user_role, doc.min_role):
                continue
            out.append(doc.to_summary(disabled=is_disabled))
        return out

    def get_skill(
        self,
        skill_id: str,
        *,
        user_role: Role | str | None = None,
        disabled_skills: Iterable[str] = (),
        allow_disabled: bool = False,
    ) -> SkillDocument | None:
        doc = self._skills.get(skill_id)
        if doc is None:
            return None
        if not allow_disabled and doc.skill_id in set(disabled_skills):
            return None
        if user_role is not None and not _role_allows(user_role, doc.min_role):
            return None
        return doc

    def match_skills(
        self,
        prompt: str,
        *,
        user_role: Role | str,
        disabled_skills: Iterable[str] = (),
        max_results: int = 2,
    ) -> list[SkillDocument]:
        """Select up to ``max_results`` relevant skills for progressive prompt injection."""
        if max_results <= 0 or not prompt.strip():
            return []
        disabled_set = set(disabled_skills)
        prompt_lower = prompt.lower()
        prompt_tokens = set(_WORD_RE.findall(prompt_lower))
        if not prompt_tokens:
            return []

        scored: list[tuple[int, SkillDocument]] = []
        for doc in self.all_skills():
            if doc.skill_id in disabled_set:
                continue
            if not _role_allows(user_role, doc.min_role):
                continue
            score = 0
            if doc.skill_id.lower() in prompt_lower:
                score += 6
            for tag in doc.tags:
                if tag in prompt_tokens or (len(tag) >= 4 and tag in prompt_lower):
                    score += 3
            name_tokens = set(_WORD_RE.findall(doc.name.lower()))
            desc_tokens = set(_WORD_RE.findall(doc.description.lower()))
            score += len(prompt_tokens & name_tokens) * 2
            score += min(3, len(prompt_tokens & desc_tokens))
            if score >= 3:
                scored.append((score, doc))

        scored.sort(key=lambda pair: (-pair[0], pair[1].skill_id))
        return [doc for _, doc in scored[:max_results]]

    def render_skill_index(
        self,
        *,
        user_role: Role | str,
        disabled_skills: Iterable[str] = (),
    ) -> str:
        """Render a compact Skill Index suitable for small local model context windows."""
        items = self.list_skills(
            user_role=user_role,
            disabled_skills=disabled_skills,
            include_disabled=False,
        )
        if not items:
            return ""
        lines = [
            f"- `{item['skill_id']}` ({item['source_kind']}): {item['description']}"
            for item in items
        ]
        return "\n".join(lines)
