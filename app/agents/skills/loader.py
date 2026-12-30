"""Safe allowlisted ``SKILL.md`` parser and progressive-disclosure registry.

Why pure stdlib parsing (no ``PyYAML`` runtime dependency):
    ``SKILL.md`` frontmatter is intentionally restricted to flat ``name`` and
    ``description`` strings. Parsing this strict subset directly avoids adding
    a new dependency and blocks YAML anchors, tags, and arbitrary objects.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from agents.exceptions import AgentNotFoundError, AgentValidationError

DEFAULT_SKILLS_ROOT = Path(__file__).resolve().parent
SKILL_FILENAME = "SKILL.md"
MAX_SKILL_NAME_CHARS = 64
MAX_DESCRIPTION_CHARS = 300
MAX_SKILL_BODY_CHARS = 20_000

_ALLOWED_FRONTMATTER_KEYS = frozenset({"name", "description"})
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FRONTMATTER_KEY_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_-]*)\s*:\s*(.*)$")
_SKILL_NOT_FOUND_MESSAGE = "Roteiro de análise não encontrado ou indisponível."


class SkillLoadError(AgentValidationError):
    """Raised when a repository ``SKILL.md`` fails structural or safety validation."""

    error_code = "invalid_skill"


@dataclass(frozen=True, slots=True)
class SkillMetadata:
    """Compact index metadata injected into the static system prompt prefix."""

    name: str
    description: str


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    """Validated skill metadata plus full Markdown playbook loaded on demand."""

    metadata: SkillMetadata
    body: str

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def description(self) -> str:
        return self.metadata.description


def is_valid_skill_name(raw_name: str) -> bool:
    """Return True when ``raw_name`` is a safe lowercase kebab-case identifier."""

    if not isinstance(raw_name, str):
        return False
    if not raw_name or len(raw_name) > MAX_SKILL_NAME_CHARS:
        return False
    return bool(_SKILL_NAME_RE.fullmatch(raw_name))


def _unquote_scalar(raw_value: str) -> str:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        quote = value[0]
        inner = value[1:-1]
        if quote == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner.strip()
    return value


def _split_frontmatter(raw_text: str, *, source_label: str) -> tuple[str, str]:
    normalized = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        raise SkillLoadError(
            f"Skill '{source_label}' must begin with YAML frontmatter ('---')."
        )
    end_marker_idx = normalized.find("\n---\n", 4)
    if end_marker_idx == -1:
        raise SkillLoadError(
            f"Skill '{source_label}' is missing the closing frontmatter delimiter ('---')."
        )
    frontmatter = normalized[4:end_marker_idx]
    body = normalized[end_marker_idx + 5 :].strip()
    return frontmatter, body


def _parse_frontmatter(frontmatter: str, *, source_label: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line_no, raw_line in enumerate(frontmatter.split("\n"), start=2):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line[0].isspace():
            raise SkillLoadError(
                f"Skill '{source_label}' line {line_no}: nested/indented YAML is not allowed."
            )
        match = _FRONTMATTER_KEY_RE.match(stripped)
        if not match:
            raise SkillLoadError(
                f"Skill '{source_label}' line {line_no}: invalid frontmatter entry."
            )
        key, raw_value = match.group(1), match.group(2)
        if key not in _ALLOWED_FRONTMATTER_KEYS:
            raise SkillLoadError(
                f"Skill '{source_label}': unsupported frontmatter key '{key}'."
            )
        if key in parsed:
            raise SkillLoadError(
                f"Skill '{source_label}': duplicate frontmatter key '{key}'."
            )
        parsed[key] = _unquote_scalar(raw_value)
    return parsed


def parse_skill_markdown(
    raw_text: str,
    *,
    expected_name: str | None = None,
    source_label: str = SKILL_FILENAME,
) -> SkillDefinition:
    """Parse and strictly validate a ``SKILL.md`` document."""

    frontmatter_text, body = _split_frontmatter(raw_text, source_label=source_label)
    meta = _parse_frontmatter(frontmatter_text, source_label=source_label)

    name = meta.get("name", "")
    description = " ".join(meta.get("description", "").split())

    if not is_valid_skill_name(name):
        raise SkillLoadError(
            f"Skill '{source_label}': invalid skill name '{name}'."
        )
    if expected_name is not None and name != expected_name:
        raise SkillLoadError(
            f"Skill '{source_label}': frontmatter name '{name}' does not match folder '{expected_name}'."
        )
    if not description:
        raise SkillLoadError(
            f"Skill '{source_label}': description must be non-empty."
        )
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SkillLoadError(
            f"Skill '{source_label}': description exceeds {MAX_DESCRIPTION_CHARS} characters."
        )
    if not body:
        raise SkillLoadError(
            f"Skill '{source_label}': Markdown playbook body must be non-empty."
        )
    if len(body) > MAX_SKILL_BODY_CHARS:
        raise SkillLoadError(
            f"Skill '{source_label}': body exceeds {MAX_SKILL_BODY_CHARS} characters."
        )

    return SkillDefinition(
        metadata=SkillMetadata(name=name, description=description),
        body=body,
    )


def load_skills_registry(skills_root: Path | None = None) -> dict[str, SkillDefinition]:
    """Load and validate all ``<skill-name>/SKILL.md`` playbooks under ``skills_root``.

    Results are inserted in deterministic alphabetical order so static system
    prompt rendering stays stable across restarts and preserves prefix caching.
    """

    root = (skills_root if skills_root is not None else DEFAULT_SKILLS_ROOT).resolve()
    if not root.exists():
        return {}
    if not root.is_dir():
        raise SkillLoadError(f"Skills root is not a directory: {root}")

    registry: dict[str, SkillDefinition] = {}
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if not entry.is_dir():
            continue

        # Reject symlinks or folders escaping the repository skills root.
        resolved_dir = entry.resolve()
        if not resolved_dir.is_relative_to(root):
            raise SkillLoadError(
                f"Skill directory '{entry.name}' escapes the allowed skills root."
            )
        if not is_valid_skill_name(entry.name):
            raise SkillLoadError(
                f"Skill directory '{entry.name}' must use lowercase kebab-case."
            )

        skill_file = resolved_dir / SKILL_FILENAME
        if not skill_file.exists():
            continue
        resolved_file = skill_file.resolve()
        if not resolved_file.is_relative_to(root) or not resolved_file.is_file():
            raise SkillLoadError(
                f"Skill file '{skill_file}' escapes the allowed skills root."
            )

        raw_text = resolved_file.read_text(encoding="utf-8")
        definition = parse_skill_markdown(
            raw_text,
            expected_name=entry.name,
            source_label=f"{entry.name}/{SKILL_FILENAME}",
        )
        registry[definition.name] = definition

    return registry


@lru_cache(maxsize=1)
def get_default_skills_registry() -> dict[str, SkillDefinition]:
    """Return the cached allowlisted registry loaded from ``app/agents/skills/``."""

    return load_skills_registry(DEFAULT_SKILLS_ROOT)


def clear_skills_cache() -> None:
    """Clear the default in-memory skills cache (useful in tests)."""

    get_default_skills_registry.cache_clear()


def format_skills_index(
    skills: Mapping[str, SkillDefinition] | None = None,
) -> str:
    """Format compact, deterministically sorted ``<available_skills>`` metadata."""

    source = get_default_skills_registry() if skills is None else skills
    if not source:
        return ""
    lines = ["<available_skills>"]
    for name in sorted(source):
        description = source[name].description
        lines.append(f"- {name}: {description}")
    lines.append("</available_skills>")
    return "\n".join(lines)


def get_skill_body(
    skill_name: str,
    *,
    registry: Mapping[str, SkillDefinition] | None = None,
) -> SkillDefinition:
    """Fetch a validated skill from the allowlist or raise neutral ``AgentNotFoundError``."""

    cleaned = skill_name.strip() if isinstance(skill_name, str) else ""
    if not is_valid_skill_name(cleaned):
        raise AgentNotFoundError(_SKILL_NOT_FOUND_MESSAGE)

    source = get_default_skills_registry() if registry is None else registry
    skill = source.get(cleaned)
    if skill is None:
        raise AgentNotFoundError(_SKILL_NOT_FOUND_MESSAGE)
    return skill
