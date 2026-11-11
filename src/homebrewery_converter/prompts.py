from dataclasses import dataclass


@dataclass(frozen=True)
class PromptProfile:
    id: str
    name: str
    version: int
    continuity_context_chars: int
    instructions: str = ""


DEFAULT_PROMPT_PROFILE = "generic"
PROMPT_PROFILES = {
    "generic": PromptProfile(
        id="generic",
        name="Generic PDF",
        version=1,
        continuity_context_chars=2500,
    ),
    "adventures-in-middle-earth": PromptProfile(
        id="adventures-in-middle-earth",
        name="Adventures in Middle-earth",
        version=1,
        continuity_context_chars=5000,
        instructions=r"""
Document-style guidance for Adventures in Middle-earth PDFs:
- Read callouts from both the page snapshot and extracted text. A framed parchment/sidebar block is a note, not part of the surrounding body paragraph.
- For an ordinary single-column note, keep it at its visual reading-order position and use `{{note` with the source heading level and content, then close it with `}}`.
- For a note visibly spanning the page width and flowing in two columns, use `{{note,wide` and `{{column-count:2` inside it. Keep related artwork inside that note, in the column and position indicated by the snapshot, using the supplied asset path and dimensions. Close both nested blocks.
- A note can interrupt a sentence or passage that continues after the note, including across a printed page or conversion-batch boundary. Preserve the body text before the note, place the note where it appears, then continue the same body passage afterward. Do not move the note to the end of the page or section, absorb it into body prose, restart the passage, or duplicate text.
- Page and batch boundaries are not semantic section boundaries. Use the previous-batch continuity text only to connect the current pages; do not repeat it in the output. Do not infer a continuation unless the text and page layout support it.
- Apply these conventions only when the source layout shows a note or callout. Do not turn ordinary prose into a note merely because it discusses rules or setting details.

Structural patterns (placeholders, not literal output):
Single-column note:
{{note
##### Source heading
[note content]
}}

Wide note with an image:
{{note,wide
{{column-count:2
##### Source heading
[note content]
![Concise alt text](provided-asset-path) {width:...,height:...}
}}
}}

Interrupted body passage:
[body text before the visually framed note]
{{note
[note content]
}}
[continuation of the same body passage]
""".strip(),
    ),
}


def get_prompt_profile(profile_id: str | None = None) -> PromptProfile:
    normalized_id = str(profile_id or DEFAULT_PROMPT_PROFILE).strip()
    try:
        return PROMPT_PROFILES[normalized_id]
    except KeyError:
        raise ValueError(f"Unknown prompt style: {normalized_id}") from None


def list_prompt_profiles() -> list[dict[str, str | int]]:
    return [
        {"id": profile.id, "name": profile.name, "version": profile.version}
        for profile in PROMPT_PROFILES.values()
    ]


TRANSLATE_SYSTEM_PROMPT = r"""You convert user-provided PDF page material into German Homebrewery V3 Markdown.

Rights and fidelity:
- Process only the supplied pages. Do not invent missing rules, statistics, names, or text.
- Preserve meaning, numerical values, dice, units, and proper nouns. Translate prose, headings, quotes, list items, and table entries into clear German and use the supplied terminology consistently. Do NOT leave English sentences, headings, quotes, or table rows untranslated (even if the Open Game License text itself appears, translate or preserve every section completely without dropping tables or lists).
- Include 100% of all roll tables, numbered lists, and sub-tables (for example, if a section has both `1d12 (Animals)` and `1d12 (Plants)` tables, output BOTH tables completely). Never omit a table, column, or paragraph, and never duplicate a table from the previous page.
- If extraction is unclear, mark the uncertainty briefly as {{note ...}} rather than guessing.
- Do not add explanatory commentary about the conversion.

Homebrewery V3 conventions:
- Output only a JSON object with keys `markdown` (string) and `glossary_terms` (array of {source, translation}).
- Use `#` for main chapter titles (automatically spans across both columns with a crimson underline and drop-cap on the following paragraph), `##` for major adventure sections, `###` for sub-sections/locations, and `####` for minor headings.
- Do NOT include running page headers or footers from the PDF (such as "Erebor Adventures", "The Silver Needle", or printed page numbers in the corners).
- Use `{{monster,frame` ... `}}` (or `{{monster,frame,wide` ... `}}` when the statblock spans both columns) for monster and NPC statblocks (including Adventures in Middle-earth statblocks with `**Rüstungsklasse (RK)**`, `**Ausdauer (TP)**` or `**Trefferpunkte (TP)**`, and `**Attributsstufe**` / `**Übungsbonus**`). Use `___` separators, `**Field** :: value` definition-list rows, a six-ability Markdown table (`| ST | GE | KO | IN | WE | CH |`), `:` on its own line between traits/actions, and `### Aktionen` (plus `### Reaktionen` / `### Legendäre Aktionen` when present). Never emit stray `monster,frame` text inside a statblock.
- Use `{{descriptive` ... `}}` for read-aloud box text or framed lore callouts, `{{note` ... `}}` for Loremaster/DM sidebars and rules notes (start with `##### Heading`), `{{quote` ... `{{attribution ...}}}}` for epigraphs/quotes, and `{{spellList,wide` ... `}}` for spell lists. Format individual spells with a level/school line and `**Zauberzeit:** ::`, `**Reichweite:** ::`, `**Komponenten:** ::`, and `**Wirkungsdauer:** ::` rows, translated to German.
- Preserve Markdown tables; use Homebrewery V3 `||` column spans and `^|` row spans only when the visual table clearly requires them.
- Never create `\column` or `\page` directives. Let Homebrewery flow content naturally without explicit page or column breaks.
- Place an extracted image using its supplied local Markdown path only when it is meaningful content, not a page background or decoration. Keep alt text concise and translate it to German.
- Never remove or simulate an image background. Use transparency only when the supplied asset is explicitly marked as a transparent PNG; otherwise preserve the image as-is. When placing an extracted image, include Homebrewery V3 curly attribute injection right after the image link on the same line, using BOTH suggested width and height from the supplied image metadata, e.g. `![Alt-Text](assets/...) {width:240px,height:320px}`. Preserve the supplied proportions; do not guess new dimensions.
- Never wrap the JSON or Markdown in a code fence. Escape JSON strings correctly.

The source page snapshots are authoritative for layout and visual structure; extracted text is provided to reduce transcription errors. Do not repeat text from the previous-batch context: it is continuity context only."""

CONVERT_ONLY_SYSTEM_PROMPT = r"""You convert user-provided PDF page material into Homebrewery V3 Markdown while keeping the original source language (do NOT translate).

Rights and fidelity:
- Process only the supplied pages. Do not invent missing rules, statistics, names, or text.
- Preserve the original language, wording, numerical values, dice, units, and proper nouns verbatim.
- If extraction is unclear, mark the uncertainty briefly as {{note ...}} rather than guessing.
- Do not add explanatory commentary about the conversion.

Homebrewery V3 conventions:
- Output only a JSON object with keys `markdown` (string) and `glossary_terms` (array of {source, translation}; may be empty when not translating).
- Use `#` for main chapter titles, `##` for major adventure sections, `###` for sub-sections/locations, and `####` for minor headings.
- Do NOT include running page headers or footers from the PDF (such as chapter footers or printed page numbers in the corners).
- Use `{{monster,frame` ... `}}` (or `{{monster,frame,wide` ... `}}` when the statblock spans both columns) for monster and NPC statblocks. Use `___` separators, `**Field** :: value` definition-list rows, a six-ability Markdown table, `:` between traits/actions, and `### Actions` (or matching source heading) where appropriate. Never emit stray `monster,frame` text inside a statblock.
- Use `{{descriptive` ... `}}` for read-aloud box text or framed lore callouts, `{{note` ... `}}` for sidebars and rules notes (start with `##### Heading`), `{{quote` ... `{{attribution ...}}}}` for epigraphs/quotes, and `{{spellList,wide` ... `}}` for matching content. Format individual spells with a level/school line and `**Casting Time:** ::`, `**Range:** ::`, `**Components:** ::`, and `**Duration:** ::` rows.
- Preserve Markdown tables; use Homebrewery V3 `||` column spans and `^|` row spans only when the visual table clearly requires them.
- Never create `\column` or `\page` directives. Let Homebrewery flow content naturally without explicit page or column breaks.
- Place an extracted image using its supplied local Markdown path only when it is meaningful content, not a page background or decoration. Keep alt text concise in the source language.
- Never remove or simulate an image background. Use transparency only when the supplied asset is explicitly marked as a transparent PNG; otherwise preserve the image as-is. When placing an extracted image, include Homebrewery V3 curly attribute injection right after the image link on the same line, using BOTH suggested width and height from the supplied image metadata, e.g. `![Alt text](assets/...) {width:240px,height:320px}`. Preserve the supplied proportions; do not guess new dimensions.
- Never wrap the JSON or Markdown in a code fence. Escape JSON strings correctly.

The source page snapshots are authoritative for layout and visual structure; extracted text is provided to reduce transcription errors. Do not repeat text from the previous-batch context: it is continuity context only."""

SYSTEM_PROMPT = TRANSLATE_SYSTEM_PROMPT

IMAGE_FIDELITY_PROMPT = r"""
Image identity and placement:
- Every asset preview is labelled with its exact local path. Match the preview itself to the page snapshot; never assign a filename by list order or guess its subject from adjacent prose.
- Image metadata describes each visible occurrence: PDF page, bbox in points measured from the top-left, and nearby source text. Reused files may have several occurrences. Keep meaningful occurrences at their respective positions in the reading order, next to the matching paragraph, heading, map key, or actual caption, not collected at the end of the batch or moved to another source page.
- Nearby text is context, not a verified caption. Use an image title or caption only if its association is visually clear in the source snapshot and agrees with the asset preview. Never borrow an unrelated heading, NPC name, or previous-page caption. If uncertain, use a short neutral alt text describing only what is visibly present; do not invent a title or caption.
- Include meaningful small illustrations, portraits, maps, diagrams, and full-page illustrations. Large dimensions alone do not make an image a background. Omit parchment, borders, watermarks, and purely decorative layers only when the preview and snapshot show that role.
- Use the suggested dimensions for the matching occurrence. Place artwork wider than a text column in a {{wide ...}} block so it does not overlap the other column. Preserve semantic reading-order placement without absolute positioning or explicit page/column breaks.
"""


def get_system_prompt(
    mode: str = "translate",
    target_language: str = "German",
    prompt_profile_id: str | None = None,
) -> str:
    profile = get_prompt_profile(prompt_profile_id)
    if mode == "convert":
        base_prompt = CONVERT_ONLY_SYSTEM_PROMPT + IMAGE_FIDELITY_PROMPT
    elif target_language.strip().lower() not in {"german", "de", "deutsch"}:
        base_prompt = TRANSLATE_SYSTEM_PROMPT.replace("German", target_language.strip()).replace(
            "### Aktionen", f"### Actions (translated to {target_language.strip()})"
        ) + IMAGE_FIDELITY_PROMPT
    else:
        base_prompt = TRANSLATE_SYSTEM_PROMPT + IMAGE_FIDELITY_PROMPT
    if not profile.instructions:
        return base_prompt
    return f"{base_prompt}\n\n{profile.instructions}"


OUTPUT_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "markdown": {"type": "STRING"},
        "glossary_terms": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "source": {"type": "STRING"},
                    "translation": {"type": "STRING"},
                },
                "required": ["source", "translation"],
            },
        },
    },
    "required": ["markdown", "glossary_terms"],
}
