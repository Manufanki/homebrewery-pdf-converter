from __future__ import annotations

from pathlib import Path
import re

STYLE_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "style templates"


def template_id(value: str) -> str:
    normalized = "adventures-in-middleearth" if value == "erebor" else value
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", normalized):
        raise ValueError("Invalid style template ID.")
    if not (STYLE_TEMPLATE_DIR / f"{normalized}.css").is_file():
        raise ValueError(f"Style template not found: {normalized}")
    return normalized


def list_templates() -> dict[str, dict[str, str]]:
    names = {"adventures-in-middleearth": "Adventures in Middleearth", "phb": "Standard 5e PHB"}
    return {
        file.stem: {"id": file.stem, "name": names.get(file.stem, file.stem.replace("-", " ").title()),
                    "description": "Shared CSS style template."}
        for file in sorted(STYLE_TEMPLATE_DIR.glob("*.css"))
        if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", file.stem)
    }


TEMPLATES = list_templates()


def _quote_yaml_scalar(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_frontmatter(
    title: str,
    *,
    template: str | None = None,
    lang: str = "de",
    description: str = "",
) -> str:
    metadata_lines = [
        f"title: {_quote_yaml_scalar(title)}",
        f"description: {_quote_yaml_scalar(description)}",
        "tags: []",
        f"lang: {_quote_yaml_scalar(lang)}",
        "renderer: V3",
        "theme: 5ePHB",
        "columns: '2'",
        "columnGutter: .125in",
        "license: None",
        "legalAuthors: ''",
        "bleedSize:",
        "  top: .125in",
        "  bottom: .125in",
        "  inner: .125in",
        "  outer: .125in",
        "safetySpace:",
        "  top: .25in",
        "  bottom: .25in",
        "  outer: .25in",
        "  inner: .5in",
        "trimSize:",
        "  width: 8.5in",
        "  height: 11in",
    ]
    if template:
        metadata_lines.append(f"styleTemplate: {_quote_yaml_scalar(template_id(template))}")
    return "```metadata\n" + "\n".join(metadata_lines) + "\n```\n\n"
