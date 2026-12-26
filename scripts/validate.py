#!/usr/bin/env python3
"""Validate every installable skill package with generic Agent Skills rules."""

from __future__ import annotations

import json
import pathlib
import re
import sys


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skills"
ALLOWED_REPO_ROOT = {
    ".git",
    ".github",
    ".gitattributes", ".gitignore",
    "LICENSE",
    "AGENTS.md",
    "CONTEXT.md",
    "README.md",
    "docs",
    "package.json",
    "scripts",
    "skills",
}
ALLOWED_TOP_LEVEL = {
    "SKILL.md",
    "LICENSE",
    "agents",
    "assets",
    "evals",
    "fixtures",
    "references",
    "scripts",
}
TEXT_SUFFIXES = {".md", ".json", ".yaml", ".yml", ".py", ".sh", ".txt"}


class Validation:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def require(self, condition: bool, message: str) -> None:
        if not condition:
            self.errors.append(message)


def frontmatter(path: pathlib.Path) -> dict[str, str]:
    """The `key: value` lines above a SKILL.md, or nothing when it has none. The catalog reads the same ones."""
    match = re.match(r"\A---\n(.*?)\n---\n", path.read_text(encoding="utf-8"), re.DOTALL)
    if not match:
        return {}
    values: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, separator, value = line.partition(":")
        if separator:
            values[key.strip()] = value.strip().strip('"')
    return values


def validate_openai_yaml(skill: pathlib.Path, check: Validation) -> None:
    path = skill / "agents" / "openai.yaml"
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    display = re.search(r'^\s*display_name:\s*"([^"]+)"', text, re.MULTILINE)
    short = re.search(r'^\s*short_description:\s*"([^"]+)"', text, re.MULTILINE)
    prompt = re.search(r'^\s*default_prompt:\s*"([^"]+)"', text, re.MULTILINE)
    check.require(display is not None, f"{skill.name}: openai.yaml missing display_name")
    check.require(short is not None, f"{skill.name}: openai.yaml missing short_description")
    check.require(prompt is not None, f"{skill.name}: openai.yaml missing default_prompt")
    if short:
        check.require(
            25 <= len(short.group(1)) <= 64,
            f"{skill.name}: short_description must be 25-64 characters",
        )
    policy = re.search(r'^\s*allow_implicit_invocation:\s*(true|false)', text, re.MULTILINE)
    if skill.name == "ops-audit":
        check.require(
            policy is not None and policy.group(1) == "false",
            "ops-audit: openai.yaml must disable implicit invocation",
        )
    if prompt:
        check.require(
            f"${skill.name}" in prompt.group(1),
            f"{skill.name}: default_prompt must mention ${skill.name}",
        )


def validate_evals(skill: pathlib.Path, check: Validation) -> None:
    path = skill / "evals" / "evals.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        check.require(False, f"{skill.name}: invalid eval JSON: {error}")
        return
    check.require(
        payload.get("skill_name") == skill.name,
        f"{skill.name}: eval skill_name mismatch",
    )
    evals = payload.get("evals")
    check.require(isinstance(evals, list) and bool(evals), f"{skill.name}: evals must be a non-empty list")
    if not isinstance(evals, list):
        return
    ids = [item.get("id") for item in evals if isinstance(item, dict)]
    check.require(len(ids) == len(set(ids)), f"{skill.name}: duplicate eval IDs")
    for item in evals:
        if not isinstance(item, dict):
            check.require(False, f"{skill.name}: every eval must be an object")
            continue
        eval_id = item.get("id", "unknown")
        check.require(bool(item.get("prompt")), f"{skill.name}: eval {eval_id} missing prompt")
        check.require(
            isinstance(item.get("assertions"), list) and bool(item.get("assertions")),
            f"{skill.name}: eval {eval_id} missing assertions",
        )


def validate_skill(skill: pathlib.Path, check: Validation) -> None:
    for required in (skill / "SKILL.md", skill / "LICENSE"):
        check.require(required.is_file(), f"{skill.name}: missing {required.name}")

    unexpected = sorted(
        path.name for path in skill.iterdir() if path.name not in ALLOWED_TOP_LEVEL
    )
    check.require(
        not unexpected,
        f"{skill.name}: unexpected top-level payload: {unexpected}",
    )

    skill_md = skill / "SKILL.md"
    if not skill_md.is_file():
        return
    values = frontmatter(skill_md)
    check.require(bool(values), f"{skill_md}: missing YAML frontmatter")
    check.require(
        set(values) == {"name", "description"}
        or (
            skill.name == "ops-audit"
            and set(values) == {"name", "description", "disable-model-invocation"}
        ),
        f"{skill.name}: frontmatter must contain only name and description (ops-audit also requires disable-model-invocation)",
    )
    check.require(values.get("name") == skill.name, f"{skill.name}: frontmatter name mismatch")
    check.require(
        not re.search(r"\$(\d|ARGUMENTS)", skill_md.read_text(encoding="utf-8")),
        f"{skill_md}: Claude Code replaces $0, $4 (also in $4,500) and $ARGUMENTS here with words of the request; in awk write $(0)",
    )
    check.require(bool(values.get("description")), f"{skill.name}: empty description")
    if skill.name == "ops-audit":
        check.require(values.get("disable-model-invocation") == "true", "ops-audit: must set disable-model-invocation: true")

    for path in skill.rglob("*"):
        check.require(not path.is_symlink(), f"{skill.name}: symlink is not allowed: {path}")
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        text = path.read_text(encoding="utf-8")
        check.require(not re.search(r"/(Users|home)/\w", text), f"{path}: leaks an absolute workstation path")
        if path.suffix.lower() == ".md":  # every page, not only SKILL.md: an agent follows a path wherever it reads it
            for reference in re.findall(r"(?:`|<[^>`]+>/)((?:references|scripts|assets|fixtures|evals)/[^`\s\"']+)", text):
                check.require((skill / reference).exists(), f"{path}: missing referenced path {reference}")

    validate_openai_yaml(skill, check)
    validate_evals(skill, check)


def discover_skills() -> list[pathlib.Path]:
    return sorted(path.parent for path in SKILLS_ROOT.rglob("SKILL.md"))


def main() -> None:
    check = Validation()
    unexpected_root = sorted(
        path.name for path in REPO_ROOT.iterdir() if path.name not in ALLOWED_REPO_ROOT
    )
    check.require(
        not unexpected_root,
        f"unexpected repository-root entries: {unexpected_root}",
    )

    skills = discover_skills()
    check.require(bool(skills), "no exported skills found")
    names: dict[str, pathlib.Path] = {}
    for skill in skills:
        relative = skill.relative_to(SKILLS_ROOT)
        check.require(
            len(relative.parts) == 2,
            f"{relative}: skill must live at skills/<category>/<name>",
        )
        validate_skill(skill, check)
        name = frontmatter(skill / "SKILL.md").get("name")
        if name in names:
            check.require(
                False,
                f"duplicate skill name {name}: {names[name]} and {skill}",
            )
        elif name:
            names[name] = skill
    if check.errors:
        for error in check.errors:
            print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Validated {len(skills)} skill(s): {', '.join(path.name for path in skills)}")


if __name__ == "__main__":
    main()
