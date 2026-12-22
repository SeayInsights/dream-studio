"""WO 504c0ff8: domain skills must not direct writes/reads to the denied .planning disk tree.

The files-in-DB direction (P3) moved working state into the docstore and the on-edit hook
DENIES .planning disk writes. The domain skills (fullstack api-contract, website
direction-lock / brand) previously instructed writing/reading loose .planning/* files —
now flipped to the `ds files` docstore. This guards against regression.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.config.catalog import content_root

REPO = Path(__file__).resolve().parents[2]

# Concrete .planning artifact paths the domain skills must no longer reference (write or
# read). Bare ".planning" is allowed — the flipped text explains that ".planning/ disk
# writes are denied" — so we assert only the specific artifact-path prefixes are gone.
FORBIDDEN_PATHS = (".planning/api-contract", ".planning/direction-lock", ".planning/brand")


@pytest.fixture
def catalog_skills() -> Path:
    root = content_root(REPO)
    if root is None:
        pytest.skip("the optional agent and skill catalog is not attached")
    return root / "canonical" / "skills"


def test_domain_skills_have_no_planning_artifact_paths(catalog_skills: Path):
    fullstack = catalog_skills / "fullstack"
    website = catalog_skills / "website"
    domain_skill_files = [
        fullstack / "SKILL.md",
        fullstack / "templates" / "api-contract.md",
        fullstack / "modes" / "frontend" / "SKILL.md",
        fullstack / "modes" / "backend" / "SKILL.md",
        fullstack / "modes" / "integrate" / "SKILL.md",
        website / "modes" / "direction" / "SKILL.md",
        website / "modes" / "brand" / "SKILL.md",
    ]
    offenders = []
    for f in domain_skill_files:
        assert f.is_file(), f"expected domain skill file missing: {f}"
        text = f.read_text(encoding="utf-8")
        for bad in FORBIDDEN_PATHS:
            if bad in text:
                offenders.append(
                    f"{f.relative_to(catalog_skills).as_posix()} still references {bad!r}"
                )
    assert not offenders, "domain skills still write/read .planning disk artifacts:\n" + "\n".join(
        offenders
    )


def test_flipped_directives_use_the_docstore(catalog_skills: Path):
    fullstack = (catalog_skills / "fullstack" / "SKILL.md").read_text(encoding="utf-8")
    assert 'ds files write "api-contract.json" --category planning' in fullstack
    assert 'ds files read "api-contract.json"' in fullstack

    direction = (catalog_skills / "website" / "modes" / "direction" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert 'ds files write "direction-lock.json" --category planning' in direction
