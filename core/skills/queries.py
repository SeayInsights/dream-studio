"""Skill registry queries — derived from packs.yaml and per-mode config.yml."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from config.skill_profiles import resolve_skill_model
from core.config.catalog import catalog_path, content_root

_SKILL_FM_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)


def _load_packs(source_root: Path) -> dict[str, Any]:
    root = content_root(source_root)
    if root is None:
        return {}
    packs_path = root / "packs.yaml"
    if not packs_path.is_file():
        return {}
    try:
        import yaml as _yaml

        data = _yaml.safe_load(packs_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def list_skills(
    *,
    pack_filter: str | None = None,
    source_root: Path,
    dream_studio_home: Path | None = None,  # noqa: ARG001 — kept for handler symmetry
) -> dict[str, Any]:
    """Return the list of all skills (pack:mode) with model preference and duration."""

    packs_data = _load_packs(source_root)
    packs = packs_data.get("packs", {})
    content_source = content_root(source_root)
    if content_source is None:
        return {"ok": True, "skills": []}

    skills: list[dict[str, Any]] = []
    for pack_name, pack_info in packs.items():
        if pack_filter and pack_name != pack_filter:
            continue
        for mode_name in pack_info.get("modes", []):
            _skill_path_key = pack_info.get("skill_path")
            relative = (
                (Path(_skill_path_key) if _skill_path_key else Path("canonical/skills") / pack_name)
                / "modes"
                / mode_name
                / "SKILL.md"
            )
            try:
                skill_md = catalog_path(content_source, relative)
            except ValueError as exc:
                return {"ok": False, "error": str(exc), "skills": []}
            config_yml = skill_md.parent / "config.yml"

            config_tier: str | None = None
            card_preference: str | None = None
            estimated_duration = None

            if config_yml.is_file():
                try:
                    import yaml as _yaml

                    config_data = _yaml.safe_load(config_yml.read_text(encoding="utf-8"))
                    if isinstance(config_data, dict):
                        config_tier = config_data.get("model_tier")
                except Exception:
                    pass

            if skill_md.is_file():
                try:
                    import yaml as _yaml

                    text = skill_md.read_text(encoding="utf-8-sig")
                    fm_match = _SKILL_FM_RE.match(text)
                    if fm_match:
                        fm_data = _yaml.safe_load(fm_match.group(1))
                        if isinstance(fm_data, dict):
                            ds_section = fm_data.get("dream_studio", {})
                            if isinstance(ds_section, dict):
                                estimated_duration = ds_section.get("estimated_duration")
                                card_preference = ds_section.get("model_preference")
                except Exception:
                    pass

            # One documented chain instead of "config.yml or the literal sonnet", which left
            # every card's declared tier inert. See config/skill_profiles.py for precedence.
            specifier = f"{pack_name}:{mode_name}"
            resolved = resolve_skill_model(
                specifier,
                card_preference=card_preference,
                config_tier=config_tier,
            )

            skills.append(
                {
                    "specifier": specifier,
                    "model_preference": resolved["tier"],
                    "model_source": resolved["source"],
                    "estimated_duration": estimated_duration,
                }
            )

    return {"ok": True, "skills": skills}
