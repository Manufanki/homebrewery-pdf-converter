from __future__ import annotations

import re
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
    by_path = {asset.path: asset for asset in assets}

    def replace(match: re.Match) -> str:
        asset = by_path.get(match.group(2).split(" ", maxsplit=1)[0])
        if asset is None:
            return match.group(0)
        attributes = [part.strip() for part in _ATTRIBUTE_PART.findall(match.group(3) or "")]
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


def assemble_batches(
    batch_markdowns: list[str],
    *,
    title: str | None = None,
    template: str | None = None,
    lang: str = "de",
) -> str:
    cleaned = [remove_layout_breaks(remove_outer_markdown_fence(part)) for part in batch_markdowns]
    body = "\n\n".join(part for part in cleaned if part).rstrip() + "\n"
    if title:
        frontmatter = build_frontmatter(title, template=template, lang=lang)
        return frontmatter + body
    return body
