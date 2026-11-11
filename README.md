# Homebrewery PDF Converter

A Python CLI that extracts page text and artwork from PDFs, sends small page batches to Google Gemini for German translation and Homebrewery V3 formatting, and assembles a Markdown draft with resumable checkpoints.

Use it only for PDFs you have the right to process. The selected pages, extracted text, and rendered page images are sent to Google Gemini; review the provider's terms and your source's license before running. This tool does not include or transform the sample PDF automatically.

## Setup

Requires Python 3.10 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
Copy-Item .env.example .env
```

Set `GEMINI_API_KEY` in `.env`. Do not commit or share that file. `GEMINI_MODEL`, `BATCH_SIZE`, and `RENDER_DPI` are optional; defaults are `gemini-3.5-flash-lite`, 3 pages, and 140 DPI. Existing `.env` model selections remain unchanged.

### Gemini Reliability

The default fallback pool uses models with nonzero limits in the provided account screenshot: Gemini 3.5 Flash Lite, 3.6 Flash, 3.1 Flash Lite, 3 Flash (preview API ID), 2.5 Flash Lite, and 3.8 Flash. This is configuration, not a guarantee of current availability or remaining quota. Models that return 404 are skipped for the session. Override the ordered pool with comma-separated `GEMINI_FALLBACK_MODELS`; the chosen primary is first, and `.env`'s primary is not inserted behind it.

Defaults: 300-second SDK request timeout, 60-second per-model cooldown, two attempts per model per batch, and a 900-second overall batch retry window. Configure timings with `GEMINI_REQUEST_TIMEOUT_SECONDS`, `GEMINI_MODEL_COOLDOWN_SECONDS`, and `GEMINI_BATCH_RETRY_SECONDS`. SDK automatic retries are disabled so the converter controls the retry budget. Numeric `Retry-After` headers extend the model's cooldown when necessary.

Overload, timeout, and temporary rate/token-limit errors retry the chosen primary model first, honoring its cooldown and all configured attempts before trying a fallback. Daily model quota exhaustion and 404 failures skip the unusable model for the rest of the session immediately. A successful fallback does not replace the chosen primary: subsequent batches try the primary again unless it is permanently blocked. If the primary's cooldown exceeds the remaining batch retry window, conversion pauses instead of downgrading just to avoid waiting. Project/account billing failures cannot be solved by switching models. When no eligible model succeeds before the deadline, completed batches remain saved, with distinct `paused_quota`, `paused_overload`, `paused_timeout`, or `paused_model_unavailable` statuses; user pauses are `paused_user`. A manually configured `--token-limit` remains a session spending cap and pauses as `paused_budget`, rather than bypassing that cap with a fallback.

Translation, completeness, and format validation is advisory: warnings never reject an output, trigger a paid retry, switch models, or regenerate cached batches on resume. The original Markdown and raw model response are retained in each new batch cache before formatting. A sibling `<output-name>.validation.json` report is updated after every completed batch, recording source pages, the actual model, usage, cache location, and validation issues, plus final-document issues. Review these reports manually or in a later automated correction process; conversion completion does not mean the text has passed every quality check. `--force` still explicitly requests regeneration.

## Convert (Web UI or CLI)

### Web Studio UI (Recommended)

Launch the local web dashboard to select PDFs from `pdf/`, choose page ranges (`From Page` / `To Page`), choose a **Prompt Style** independently from the **Visual Design Template**, watch a real-time progress bar and token/fallback log, and open converted Markdown files directly in Homebrewery:

```powershell
python convert.py --ui
# or run start-converter-ui.bat
```

The Web Studio opens at `http://127.0.0.1:8050`. You can also apply the **Erebor Adventures** CSS template to any existing Markdown file in `markdown/` with one click.

**Prompt Style** defaults to **Generic PDF**. Choose **Adventures in Middle-earth** for additional guidance on its note/sidebar layouts and continuity when a note interrupts prose across page or batch boundaries. Prompt style affects Gemini instructions; the visual design template only affects the generated document's CSS metadata. Profile-specific batches use separate caches, while existing profile-less caches remain compatible with Generic.

The **Force** checkbox beside **Start Conversion** ignores cached batches and regenerates the selected pages; leave it unchecked to resume using saved batches. Force can incur additional API usage. While a job runs, the button becomes **Stop Conversion**, then **Stopping...** until the current request or processing step finishes and completed work is saved.

### Interactive Console & CLI Flags

The **Extract Artworks** button performs local extraction for the selected PDF pages, without Gemini or an API key. Files are saved under `markdown/assets/<pdf-name>/` with a page/asset manifest. **Include artwork in conversion** controls image inclusion during translation separately. **Soft-mask transparency** applies PDF soft masks when enabled; disabling it keeps the embedded base image without applying the mask. Existing artwork variants remain on disk.

Changing extraction or soft-mask settings while using Resume no longer blocks conversion. Batches are cached under a settings-specific directory: incompatible batches regenerate, matching batches remain reusable, and previous caches are retained. Regenerating a translation can incur API charges. CLI users can disable masks with `--no-softmask-transparency`.

Run `python convert.py` without arguments (or with `--interactive` / `-i`) to open the **interactive console dialog**:
- Choose to resume a previously paused conversion or start a new one.
- First choose whether to extract embedded images.
- Pick a PDF from `pdf/` or enter a custom path.
- Choose between **Translate & Convert** (e.g. English → German) or **Convert Only** (keep the original PDF language while formatting into Homebrewery V3 Markdown).
- Select a page range (e.g. `1-5` or all pages), batch size, cache behavior, and an optional token budget.

You can also pass CLI flags directly:

```powershell
# Launch the Web Studio UI
python convert.py --ui

# Translate & convert a page slice with the Erebor Adventures design template
python convert.py "pdf\ereboradventures.pdf" --pages 1-5 --template erebor

# Use the Adventures in Middle-earth PDF prompt profile
python convert.py "pdf\ereboradventures.pdf" --pages 1-5 --prompt-style adventures-in-middle-earth

# Convert only (keep original language, no translation)
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --mode convert

# Skip artwork extraction while still sending page snapshots for conversion
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --no-extract-images

# Resume after a pause, 503 overload, or Google API token/quota limit
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --resume
```

The positional PDF can be anywhere. `--all` processes every `*.pdf` in `pdf/`. Use `--mode translate|convert`, `--target-lang`, `--batch-size`, `--token-limit`, `--model`, and `--prompt-style generic|adventures-in-middle-earth` to override settings. `--force` ignores saved batch results and regenerates them. `--pages` uses one-based inclusive page numbers.

### Detailed Console Logs, Image Transparency & Scale, and Token-Limit Auto-Save

Artwork placed in converted Markdown receives both dimensions, for example `![Artwork](assets/book/image.png) {width:240px,height:320px}`. Width uses the existing PDF-to-Homebrewery scale and column limits; height scales proportionally from the PDF image's displayed bounding box. The assembler enforces these attributes even if Gemini omits them, preserving other image attributes. Resume also upgrades older width-only cached results locally without another Gemini request.

In the local Homebrewery preview, add `blendmode` to image attributes: `![Artwork](assets/book/image.png) {width:319px,height:299px,blendmode: multiply}`. Supported modes are `normal`, `multiply`, `screen`, `overlay`, `darken`, `lighten`, `color-dodge`, `color-burn`, `hard-light`, `soft-light`, `difference`, `exclusion`, `hue`, `saturation`, `color`, `luminosity`, and `plus-lighter`; `add` is an alias for `plus-lighter`. Native `mix-blend-mode:multiply` syntax also works. Blending changes the appearance against the background, not the image file.

- **Complete Artwork**: Extraction follows visible image occurrences, including repeated placements and inline images. High-resolution, small, and full-page images are not discarded solely because of size. Repeated or stacked page-sized underlays beneath substantial prose and separate foreground artwork are excluded from artwork choices, preventing parchment textures from being used as portraits. Spot-color images such as single-channel DeviceN portraits are converted to browser-readable RGB PNGs; channel count alone does not determine PNG compatibility. Adjacent tiles with matching edges are combined into visible artwork crops when soft masks are enabled; conservative vector illustration regions are also rendered. Rotated, mirrored, and page-clipped embedded images are rendered in isolation so unrelated page text cannot enter the asset. Complex vector layouts and scanned pages can still require manual review.
- **Image Identity & Placement**: Gemini receives a bounded preview labelled with each exact asset path, plus source page, top-left bounding box, nearby text, and suggested dimensions for each occurrence. It is instructed to match the actual picture, preserve its position in the reading order, and use captions only when visually associated with that picture. Nearby text is explicitly not treated as a verified caption. These checks guide the model but cannot guarantee every generated caption or placement.
- **Existing Drafts**: Resume preserves cached Markdown, including old image choices and captions. Use **Extract Artworks** to inspect the improved local extraction without API calls. To regenerate a selected page range with the new visual guidance, use a fresh conversion or `--force`; regeneration sends requests to Gemini and can incur charges. Individual asset previews also increase image-input usage.
- **Detailed Console Logs**: Timestamped progress logs report PDF metadata, per-page character counts, visible image placements and invalid/off-page images, per-image pixel & PDF point dimensions, Gemini API batch timings, and prompt/output/cumulative token counts.
- **Transparent Artwork & PDF Scale**: Image extraction is optional (`--extract-images` / `--no-extract-images`). Untransformed embedded images with an explicit PDF soft mask (`SMask`) retain that transparency; opaque embedded images retain their original bytes. Composite and vector crops preserve the visible PDF appearance, including any existing background; no artificial background removal is performed. Each artwork's PDF dimensions, page/column width percentages, and recommended width and height are passed to Gemini so image tags can match the original scale. Reused image links retain occurrence-specific sizes.
- **Natural Markdown Flow**: Generated Markdown must not include explicit `\column` or `\page` directives. The final assembler strips standalone directives if the model returns them.
- **Token-Limit Auto-Pause & State Saving**: Each completed batch immediately updates the assembled Markdown file and writes run state to `markdown/.cache/<pdf-name>/state.json` (or `state-convert.json`). If Google Gemini returns a quota/rate-limit exhaustion (`429 RESOURCE_EXHAUSTED`) or the `--token-limit` budget is reached, conversion stops cleanly, saves the partial Markdown up to the last completed batch, and prints the exact `--resume` command to continue once tokens are restored.

Outputs:

- `markdown/<pdf-name>.md`: assembled Homebrewery V3 Markdown draft.
- `markdown/assets/<pdf-name>/`: extracted embedded images referenced with local paths.
- `markdown/.cache/<pdf-name>/`: rendered page snapshots, completed batch results, and resume metadata.

A page snapshot and extracted text are sent for each uncached batch. Checkpoints are local; keep them if you want to resume an interrupted conversion. Do not run simultaneous conversions of the same PDF into the same output folder.

## Review and publish

### Shared Style Templates

In local Homebrewery's automatic preview, a `{{wide,bottomArtwork` block containing an image reserves a full-width area at the bottom of its page. Use `![Artwork](assets/book/image.png) {width:100%,height:auto}` inside the block and close it with `}}`. Text flows through the columns above the artwork and continues onto subsequent pages without overlapping it. The image fills the printable content width, preserving the page margins and its aspect ratio. Artwork taller than the available printable page produces a layout error instead of silently covering text.

CSS presets live in the workspace's `style templates/` folder. Both the converter and local Homebrewery use these files. Presets include `adventures-in-middleearth.css` and `phb.css`; `erebor` remains a converter alias.

New conversions write `styleTemplate: adventures-in-middleearth` in Markdown metadata, not embedded CSS. Local Homebrewery (file-storage mode) loads that CSS for the editor, preview, and printing. Its style-editor save icon writes named CSS files into the shared folder. Reload styles to discover external changes; refresh the converter catalog to discover newly saved presets.

Saving a linked document preserves the reference without duplicating CSS. Editing its CSS without saving the shared preset detaches it on document save and preserves a local CSS override. Existing embedded CSS remains supported. The import icon recovers browser-saved styles without deleting the browser copies. Remove unused CSS files using the file explorer; keep templates referenced by documents.

References require local Homebrewery and the shared folder. Before publishing on public Homebrewery, embed the selected CSS using its Style Editor. Relative image/font URLs inside CSS are not automatically copied or rebased.

If Homebrewery is running on another port, set `HOMEBREWERY_URL` (for example `http://localhost:8001`) before launching the converter UI so its output links use that instance.

The converter validates balanced braces, code fences, and references to extracted local assets. This catches some syntax issues, not translation mistakes, omissions, or malformed Homebrewery semantics. Review each generated draft and render it in [Homebrewery](https://homebrewery.naturalcrit.com/) before sharing.

Local `assets/...` paths are useful in your working copy but are not publicly reachable by Homebrewery. You can host them yourself or use the optional Imgur uploader. Conversion itself never uploads images. To opt in, add an Imgur Client ID to `.env`, then run:

```powershell
python upload_assets.py markdown\your-authorized-source.md
```

This sends each referenced local image to Imgur and replaces the Markdown links with public HTTPS URLs. Use it only for images you have permission to upload; the Markdown file is updated only after all referenced uploads succeed.

## Tests

```powershell
python -m pip install -e ".[test]"
python -m unittest discover -s tests
```
