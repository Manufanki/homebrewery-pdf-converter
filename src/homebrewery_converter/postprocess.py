from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .templates import build_frontmatter
from .extractor import ExtractedAsset

_IMAGE_LINK = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
_FENCE = re.compile(r"^\s*```", re.MULTILINE)
_LAYOUT_BREAK = re.compile(r"^[ \t]*\\(?:column|page)[ \t]*(?:\r?\n|$)")
_STRAY_STATBLOCK_LINE = re.compile(r"^[ \t]*monster,frame(?:,wide)?[ \t]*(?:\r?\n|$)")
_SIZED_IMAGE = re.compile(r"(?<!\\)(!\[[^\]]*\]\(([^)]+)\))(?:[ \t]*\{([^{}\n]*)\})?")
_ATTRIBUTE_PART = re.compile(r'''(?:[^,'"]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')+''')


def apply_image_dimensions(text: str, assets: list[ExtractedAsset]) -> str:
    by_path: dict[str, list[ExtractedAsset]] = {}
    for asset in assets:
        by_path.setdefault(asset.path, []).append(asset)
    occurrences: dict[str, int] = {}

    def replace(match: re.Match) -> str:
        path = match.group(2).split(" ", maxsplit=1)[0]
        candidates = by_path.get(path)
        if not candidates:
            return match.group(0)
        attributes = [part.strip() for part in _ATTRIBUTE_PART.findall(match.group(3) or "")]
        supplied = dict(part.split(":", maxsplit=1) for part in attributes if ":" in part)
        occurrence = occurrences.get(path, 0)
        asset = next((candidate for candidate in candidates
                      if supplied.get("width") == candidate.recommended_width
                      and supplied.get("height") == candidate.recommended_height),
                     candidates[min(occurrence, len(candidates) - 1)])
        occurrences[path] = occurrence + 1
        attributes = [part for part in attributes if part.split(":", maxsplit=1)[0].strip() not in {"width", "height"}]
        dimensions = [f"width:{asset.recommended_width}", f"height:{asset.recommended_height}"]
        return match.group(1) + " {" + ",".join(dimensions + attributes) + "}"

    lines = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        if _FENCE.match(line):
            in_fence = not in_fence
            lines.append(line)
        else:
            lines.append(line if in_fence else _SIZED_IMAGE.sub(replace, line))
    return "".join(lines)


def remove_outer_markdown_fence(text: str) -> str:
    stripped = text.strip()
    match = re.fullmatch(r"```(?:markdown|md)?\s*\n(.*?)\n```", stripped, re.DOTALL | re.IGNORECASE)
    return match.group(1).strip() if match else text.strip()


def remove_layout_breaks(text: str) -> str:
    cleaned: list[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        if _FENCE.match(line):
            in_fence = not in_fence
        if not in_fence and (_LAYOUT_BREAK.fullmatch(line) or _STRAY_STATBLOCK_LINE.fullmatch(line)):
            continue
        cleaned.append(line)
    return "".join(cleaned)


def validate_markdown(text: str, asset_root: Path | None = None) -> list[str]:
    errors: list[str] = []
    in_fence = False
    stack: list[int] = []

    for line_number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue

        for character in line:
            if character == "{":
                stack.append(line_number)
            elif character == "}":
                if stack:
                    stack.pop()
                else:
                    errors.append(f"Line {line_number}: unmatched closing brace.")

    if in_fence:
        errors.append("Unclosed fenced code block.")
    if stack:
        errors.append(f"Unmatched opening brace on line {stack[-1]}.")

    if asset_root is not None:
        for match in _IMAGE_LINK.finditer(text):
            target = match.group(1).split(" ", maxsplit=1)[0]
            if "://" in target or target.startswith("data:") or target.startswith("#"):
                continue
            asset_path = (asset_root / target).resolve()
            try:
                asset_path.relative_to(asset_root.resolve())
            except ValueError:
                errors.append(f"Image path escapes the output directory: {target}")
                continue
            if not asset_path.is_file():
                errors.append(f"Missing local image asset: {target}")

    return errors


@dataclass
class FormatValidationResult:
    text: str
    fixes: list[str]
    errors: list[str]


def validate_homebrewery_format(text: str, asset_root: Path | None = None, *, repair: bool = False) -> FormatValidationResult:
    fixes: list[str] = []
    errors: list[str] = []
    lines: list[str] = []
    in_fence = False
    monster_depth = 0
    previous_trait = False
    labels = re.compile(r"^(Armor Class|Hit Points|Speed|Skills|Senses|Languages|Challenge|Rüstungsklasse(?: \(RK\))?|Trefferpunkte(?: \(TP\))?|Bewegungsrate|Fertigkeiten|Sinne|Sprachen|Herausforderungsgrad(?: \(HG\))?)$", re.IGNORECASE)
    for line_number, line in enumerate(text.splitlines(keepends=True), 1):
        if _FENCE.match(line):
            in_fence = not in_fence
            previous_trait = False
        elif not in_fence:
            if re.match(r"^\s*{{monster(?:[,\s]|$)", line):
                monster_depth = 1
                previous_trait = False
            elif monster_depth and re.match(r"^\s*{{", line):
                monster_depth += 1
            elif monster_depth and line.strip() == "}}":
                monster_depth -= 1
                previous_trait = False
            elif monster_depth:
                stat = re.match(r"^(\s*\*\*([^*]+)\*\*)[ \t]+(?!::)(\S.*?)(\r?\n)?$", line)
                if stat and labels.fullmatch(stat.group(2)):
                    message = f"Line {line_number}: missing :: stat-list separator."
                    if repair:
                        line = f"{stat.group(1)} :: {stat.group(3)}{stat.group(4) or ''}"
                        fixes.append(message)
                    else:
                        errors.append(message)
                trait = bool(re.match(r"^\s*\*{2,3}[^*]+\.\*{2,3}\s", line))
                if trait and previous_trait:
                    message = f"Line {line_number}: missing : between monster traits."
                    if repair:
                        lines.append(":\n")
                        fixes.append(message)
                    else:
                        errors.append(message)
                if line.strip():
                    previous_trait = trait
        lines.append(line)
    result = "".join(lines)
    return FormatValidationResult(result, fixes, errors + validate_markdown(result, asset_root))


def assemble_batches(
    batch_markdowns: list[str],
    *,
    title: str | None = None,
    template: str | None = None,
    lang: str = "de",
) -> str:
    cleaned = [remove_layout_breaks(remove_outer_markdown_fence(part)) for part in batch_markdowns]
    body = "\n\n".join(part for part in cleaned if part).rstrip() + "\n"
    body = validate_homebrewery_format(body, repair=True).text
    if title:
        frontmatter = build_frontmatter(title, template=template, lang=lang)
        return frontmatter + body
    return body
