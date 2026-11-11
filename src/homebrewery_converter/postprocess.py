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
_ORPHANED_IMAGE_DIMENSIONS = re.compile(r";[ \t]*\{(?=[^{}\r\n]*(?:width|height)\s*:)[^{}\r\n]*\}\}(?=[ \t]*(?:\r?\n|$))", re.IGNORECASE)
_MUSTACHE_DELIMITER = re.compile(r"(?<!\\)\{\{|(?<!\\)\}\}")
_SIZED_IMAGE = re.compile(r"(?<!\\)(!\[[^\]]*\]\(([^)]+)\))(?:[ \t]*\{([^{}\n]*)\})?")
_ATTRIBUTE_PART = re.compile(r'''(?:[^,'"]|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')+''')
_LONG_NOTE_WORD_LIMIT = 300
_WIDE_STATBLOCK_WORD_LIMIT = 220

_ENGLISH_FUNCTION_WORDS = {
    "the", "and", "of", "to", "that", "for", "with", "from", "this",
    "they", "their", "have", "has", "had", "would", "could", "should", "when",
    "where", "which", "while", "there", "these", "those", "some", "into",
    "upon", "along", "might", "must", "will", "were", "been", "being", "about",
    "after", "before", "between", "through", "during", "without", "within",
    "other", "another", "such", "more", "most", "many", "much", "very", "also",
    "only", "just", "even", "still", "already", "always", "never", "often",
    "sometimes", "however", "though", "although", "because", "unless", "until",
}
_GERMAN_FUNCTION_WORDS = {
    "der", "die", "das", "und", "zu", "den", "von", "mit", "sich", "auf",
    "für", "nicht", "ein", "eine", "dem", "als", "auch", "es", "an", "werden",
    "aus", "er", "hat", "dass", "sie", "nach", "wird", "bei", "einer", "um",
    "am", "sind", "noch", "wie", "einem", "über", "einen", "so", "zum", "war",
    "haben", "nur", "oder", "aber", "vor", "zur", "bis", "mehr", "durch", "man",
    "sein", "wurde", "sei", "kann", "gegen", "vom", "können", "schon", "wenn",
    "immer", "seine", "ihre", "ihren", "ihrem", "eines", "unter", "anderen",
}


def find_untranslated_english_lines(text: str, *, ignore_ogl: bool = True) -> list[tuple[int, str]]:
    untranslated: list[tuple[int, str]] = []
    in_fence = False
    in_ogl = False
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if _FENCE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence or not line or line.startswith("!["):
            continue
        if ignore_ogl and re.search(
            r"OPEN GAME LICENSE|Wizards of the Coast|Product Identity:\s*The following|Open Game Content:\s*The Open",
            line,
            re.IGNORECASE,
        ):
            in_ogl = True
        if in_ogl:
            continue
        if line.startswith("{{") and len(line) < 28:
            continue
        words = [word.lower() for word in re.findall(r"[A-Za-zÄÖÜäöüß']+", line)]
        if len(words) < 3:
            continue
        en_hits = sum(1 for word in words if word in _ENGLISH_FUNCTION_WORDS)
        de_hits = sum(1 for word in words if word in _GERMAN_FUNCTION_WORDS)
        has_umlaut = any(char in line for char in "äöüÄÖÜß")
        if (en_hits >= 2 and de_hits == 0 and not has_umlaut) or (
            len(words) >= 5 and en_hits / len(words) >= 0.35 and de_hits == 0
        ):
            untranslated.append((line_number, line))
    return untranslated


def verify_batch_translation_completeness(
    source_pages_text: list[str],
    markdown: str,
    *,
    mode: str = "translate",
    target_language: str = "German",
) -> list[str]:
    issues: list[str] = []
    source_combined = "\n\n".join(page_text.strip() for page_text in source_pages_text if page_text.strip())
    if not source_combined:
        return issues

    source_dice = [die.lower().replace("w", "d") for die in re.findall(r"\b\d+[dw]\d+\b", source_combined, re.IGNORECASE)]
    output_dice = [die.lower().replace("w", "d") for die in re.findall(r"\b\d+[dw]\d+\b", markdown, re.IGNORECASE)]
    for die_type in sorted(set(source_dice)):
        if output_dice.count(die_type) < source_dice.count(die_type):
            issues.append(
                f"Missing dice roll/table '{die_type}': source has {source_dice.count(die_type)}, "
                f"output has {output_dice.count(die_type)}."
            )

    if mode == "translate" and target_language.strip().lower() in {"german", "de", "deutsch"}:
        untranslated = find_untranslated_english_lines(markdown, ignore_ogl=True)
        if untranslated:
            examples = "; ".join(f"L{line_no}: {content[:70]}" for line_no, content in untranslated[:4])
            issues.append(f"Untranslated English text remained in {len(untranslated)} line(s) ({examples}).")

    markdown_without_images = re.sub(r"!\[[^\]]*\]\([^)]+\)\s*(?:\{[^}]*\})?", "", markdown)
    source_words = len(re.findall(r"\b\w+\b", source_combined))
    output_words = len(re.findall(r"\b\w+\b", markdown_without_images))
    if source_words >= 120 and output_words < source_words * 0.72:
        issues.append(
            f"Output word count ({output_words}) is significantly shorter than source ({source_words}); "
            "content was likely omitted."
        )

    return issues


def _repair_long_notes(text: str) -> tuple[str, list[str]]:
    lines = text.splitlines(keepends=True)
    stack: list[tuple[bool, int, int, int]] = []
    note_blocks: list[tuple[int, int, int]] = []
    line_offset = 0
    in_fence = False

    for line in lines:
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            for delimiter in _MUSTACHE_DELIMITER.finditer(line):
                if delimiter.group() == "{{":
                    is_note = bool(re.match(r"\{\{note(?=[,\s}]|$)", line[delimiter.start():], re.IGNORECASE))
                    stack.append((is_note, line_offset, line_offset + len(line), line_offset))
                elif stack:
                    is_note, start, body_start, _ = stack.pop()
                    if is_note:
                        note_blocks.append((start, body_start, line_offset))
        line_offset += len(line)

    insertions: list[tuple[int, str]] = []
    fixes: list[str] = []
    for start, body_start, end in note_blocks:
        body = text[body_start:end]
        note_attributes = text[start + len("{{note"):body_start].rstrip("\r\n")
        has_wide = bool(re.search(r"(?:^|[, \t])wide(?:[, \t\r\n]|$)", note_attributes, re.IGNORECASE))
        has_two_columns = bool(re.search(r"\{\{\s*column-count\s*:\s*2\b", body, re.IGNORECASE))
        if has_two_columns:
            if not has_wide:
                insertions.append((start + len("{{note"), ",wide"))
                line_number = text.count("\n", 0, start) + 1
                fixes.append(f"Line {line_number}: added wide layout to two-column note.")
            continue
        if re.search(r"\{\{\s*column-count\s*:\s*\d+", body, re.IGNORECASE):
            continue

        in_note_fence = False
        words = 0
        for line in body.splitlines():
            if _FENCE.match(line):
                in_note_fence = not in_note_fence
                continue
            if in_note_fence or line.strip() == "}}" or line.lstrip().startswith("{{"):
                continue
            words += len(re.findall(r"\b[\w]+(?:[’'-][\w]+)*\b", line, re.UNICODE))

        if words <= _LONG_NOTE_WORD_LIMIT:
            continue

        line_number = text.count("\n", 0, start) + 1
        if not has_wide:
            insertions.append((start + len("{{note"), ",wide"))
        column_start = body_start
        body_lines = text[body_start:end].splitlines(keepends=True)
        body_offset = body_start
        for line in body_lines:
            if re.match(r"^\s{0,3}#{1,6}\s+", line):
                column_start = body_offset + len(line)
                break
            body_offset += len(line)
        insertions.append((column_start, "{{column-count:2\n"))
        insertions.append((end, "}}\n"))
        fixes.append(f"Line {line_number}: added wide two-column layout to long note ({words} words).")

    for position, addition in sorted(insertions, reverse=True):
        text = text[:position] + addition + text[position:]
    return text, fixes


def _repair_wide_statblocks(text: str) -> tuple[str, list[str]]:
    stack: list[tuple[bool, int, int, int]] = []
    statblocks: list[tuple[int, int, int, int]] = []
    line_offset = 0
    in_fence = False

    for line in text.splitlines(keepends=True):
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            for delimiter in _MUSTACHE_DELIMITER.finditer(line):
                if delimiter.group() == "{{":
                    opener_end = line_offset + len(line.rstrip("\r\n"))
                    opener = line[delimiter.start():].rstrip("\r\n")
                    is_statblock = bool(re.match(r"\{\{monster(?:[,\s}]|$)", opener, re.IGNORECASE)
                                               and re.search(r"(?:^|[, \t])frame(?:[, \t]|$)", opener, re.IGNORECASE))
                    stack.append((is_statblock, line_offset + delimiter.start(), opener_end, line_offset + len(line)))
                elif stack:
                    is_statblock, start, opener_end, body_start = stack.pop()
                    if is_statblock:
                        statblocks.append((start, opener_end, body_start, line_offset))
        line_offset += len(line)

    insertions: list[tuple[int, str]] = []
    fixes: list[str] = []
    for start, opener_end, body_start, end in statblocks:
        block = text[body_start:end]
        if re.search(r"(?:^|[, \t])wide(?:[, \t]|$)", text[start:opener_end], re.IGNORECASE):
            continue

        in_block_fence = False
        words = 0
        for line in block.splitlines():
            if _FENCE.match(line):
                in_block_fence = not in_block_fence
                continue
            if not in_block_fence and line.strip() != "}}":
                words += len(re.findall(r"\b[\w]+(?:[’'-][\w]+)*\b", line, re.UNICODE))

        if words <= _WIDE_STATBLOCK_WORD_LIMIT:
            continue

        line_number = text.count("\n", 0, start) + 1
        insertions.append((opener_end, ",wide"))
        fixes.append(f"Line {line_number}: made large monster statblock wide ({words} words).")

    for position, addition in sorted(insertions, reverse=True):
        text = text[:position] + addition + text[position:]
    return text, fixes


def _repair_orphaned_image_dimensions(text: str) -> tuple[str, list[str]]:
    fixed_lines: list[str] = []
    fixes: list[str] = []
    in_fence = False
    for line_number, line in enumerate(text.splitlines(keepends=True), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence and "![" not in line:
            match = _ORPHANED_IMAGE_DIMENSIONS.search(line)
            if match:
                line = line[:match.start()] + line[match.end():]
                fixes.append(f"Line {line_number}: removed orphaned image dimensions from text.")
        fixed_lines.append(line)
    return "".join(fixed_lines), fixes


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
            if target.startswith("/files/content/"):
                target = target.removeprefix("/files/content/")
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
    if repair:
        text, blendmode_fixes = _repair_image_blendmode(text)
        fixes.extend(blendmode_fixes)
        text, dimension_fixes = _repair_orphaned_image_dimensions(text)
        fixes.extend(dimension_fixes)
        text, note_fixes = _repair_long_notes(text)
        fixes.extend(note_fixes)
        text, statblock_fixes = _repair_wide_statblocks(text)
        fixes.extend(statblock_fixes)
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
    if re.search(r"^```metadata\b[\s\S]*?^\s*lang:\s*['\"]?de['\"]?\s*$", result, re.MULTILINE):
        untranslated = find_untranslated_english_lines(result, ignore_ogl=True)
        for line_no, raw_line in untranslated[:10]:
            errors.append(f"Line {line_no}: untranslated English text: {raw_line[:80]}")
    return FormatValidationResult(
        result,
        fixes,
        errors + _validate_image_blendmode(result) + validate_markdown(result, asset_root),
    )


def _validate_image_blendmode(text: str) -> list[str]:
    errors: list[str] = []
    in_fence = False
    for line_number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            for image in _SIZED_IMAGE.finditer(line):
                attributes = [part.strip() for part in _ATTRIBUTE_PART.findall(image.group(3) or "")]
                blendmodes = [
                    part.split(":", maxsplit=1)[1].strip().lower()
                    for part in attributes
                    if ":" in part and part.split(":", maxsplit=1)[0].strip().lower() == "blendmode"
                ]
                if blendmodes != ["multiply"]:
                    errors.append(f"Line {line_number}: image must have blendmode:multiply.")
    return errors


def _repair_image_blendmode(text: str) -> tuple[str, list[str]]:
    fixed_lines: list[str] = []
    fixes: list[str] = []
    in_fence = False
    for line_number, line in enumerate(text.splitlines(keepends=True), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence:
            def replace(match: re.Match) -> str:
                attributes = [part.strip() for part in _ATTRIBUTE_PART.findall(match.group(3) or "")]
                blendmode_indices = [
                    index for index, part in enumerate(attributes)
                    if part.split(":", maxsplit=1)[0].strip().lower() == "blendmode"
                ]
                if (
                    len(blendmode_indices) == 1
                    and attributes[blendmode_indices[0]] == "blendmode:multiply"
                ):
                    return match.group(0)

                if blendmode_indices:
                    first_index = blendmode_indices[0]
                    attributes[first_index] = "blendmode:multiply"
                    attributes = [
                        part for index, part in enumerate(attributes)
                        if index == first_index or index not in blendmode_indices
                    ]
                else:
                    attributes.append("blendmode:multiply")
                fixes.append(f"Line {line_number}: set image blendmode to multiply.")
                return match.group(1) + " {" + ",".join(attributes) + "}"

            line = _SIZED_IMAGE.sub(replace, line)
        fixed_lines.append(line)
    return "".join(fixed_lines), fixes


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
