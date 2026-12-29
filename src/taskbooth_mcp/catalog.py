"""Canonical skill catalog served as SKILL.md resources and prompts."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _skills_root() -> Path:
    here = Path(__file__).resolve()
    for candidate in (here.parents[2] / "skills", Path.cwd() / "skills"):
        if candidate.is_dir():
            return candidate
    return here.parents[2] / "skills"


def _skill_dirs() -> list[Path]:
    root = _skills_root()
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if (path / "SKILL.md").is_file())


def _parse_skill(path: Path) -> dict[str, Any]:
    text = (path / "SKILL.md").read_text(encoding="utf-8")
    title = path.name
    summary = ""
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].splitlines():
                if line.startswith("name:"):
                    title = line.split(":", 1)[1].strip() or title
                elif line.startswith("description:"):
                    summary = line.split(":", 1)[1].strip()
            body = parts[2].strip()
    steps = [line[2:].strip() for line in body.splitlines() if line.startswith("- ")]
    return {
        "id": path.name,
        "title": title.replace("-", " ").title() if title == path.name else title,
        "summary": summary,
        "steps": steps,
        "body": body,
        "uri": f"skill://{path.name}/SKILL.md",
    }


def get_skill(skill_id: str) -> dict[str, Any]:
    wanted = (skill_id or "").strip()
    for path in _skill_dirs():
        if path.name == wanted:
            row = _parse_skill(path)
            return {"success": True, **{k: row[k] for k in ("id", "title", "summary", "steps", "body", "uri")}}
    raise LookupError(f"No skill named {wanted}")


def skill_objects() -> list[Any]:
    from fastmcp.skills import Skill

    return [Skill.from_directory(path) for path in _skill_dirs()]
