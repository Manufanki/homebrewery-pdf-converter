# Homebrewery PDF Converter

A Python CLI that extracts page text and artwork from PDFs, sends small page batches to an AI model (Google Gemini or Anthropic Claude) for German translation and Homebrewery V3 formatting, and assembles a Markdown draft with resumable checkpoints.

Use it only for PDFs you have the right to process. The selected pages, extracted text, and rendered page images are sent to the AI provider of the model you choose; review that provider's terms and your source's license before running. This tool does not include or transform the sample PDF automatically.

## Setup

Requires Python 3.10 or newer.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
Copy-Item .env.example .env
```

Set the credentials for the provider you want to use in `.env`. Do not commit or share that file. `BATCH_SIZE` and `RENDER_DPI` are optional; defaults are 3 pages and 140 DPI. Existing `.env` files keep working unchanged.

### AI Providers

The provider follows from the model name: `claude-*` models use Anthropic Claude, every other model uses Google Gemini. Choose the model with `--model` on the command line or with **AI Provider** and **Primary Model** in the Web Studio. `LLM_PROVIDER` (`gemini` or `claude`, default `gemini`) only decides which provider's default model is used when you choose none; `--provider` does the same for one run.

| Provider | Credentials | Default model | Other settings |
|---|---|---|---|
| Google Gemini | `GEMINI_API_KEY` | `GEMINI_MODEL`, default `gemini-3.5-flash-lite` | `GEMINI_FALLBACK_MODELS` |
| Anthropic Claude | `ant auth login` (browser sign-in, no key to copy) or `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL`, default `claude-opus-5-5` | `ANTHROPIC_FALLBACK_MODELS` (empty by default), `ANTHROPIC_EFFORT` (`low` to `max`, default `medium`), `ANTHROPIC_MAX_TOKENS` (default 64000) |

The Web Studio offers Claude Opus 5.5, Sonnet 5.5 and Haiku 5.5. Claude requests use structured JSON output, cache the system prompt between batches, and stream the response so long batches do not hit HTTP timeouts. Opus 5.5 and Sonnet 5.5 requests opt into Anthropic's server-side refusal fallback (`fallbacks: "default"`), so a batch that a safety classifier declines is answered by Anthropic's recommended fallback model instead of failing; the log names the model that answered. A refusal that remains, or output cut off at `ANTHROPIC_MAX_TOKENS`, stops the conversion with a clear error rather than saving a broken batch.

Fallback models always stay with the primary model's provider, so a Claude run never switches to Gemini (or the other way round). Changing the model, and therefore the provider, regenerates batches under a separate cache key; earlier caches are kept.

To add another provider, implement the `LLMProvider` protocol in `src/homebrewery_converter/providers.py` (build the request, return the JSON text and token usage, classify timeout and connection errors) and register it in `PROVIDER_CLASSES`.

### Retries and Fallbacks

The default Gemini fallback pool uses models with nonzero limits in the provided account screenshot: Gemini 3.5 Flash Lite, 3.6 Flash, 3.1 Flash Lite, 3 Flash (preview API ID), 2.5 Flash Lite, and 3.8 Flash. This is configuration, not a guarantee of current availability or remaining quota. Models that return 404 are skipped for the session. Override the ordered pool with comma-separated `GEMINI_FALLBACK_MODELS`; the chosen primary is first, and `.env`'s primary is not inserted behind it.

Defaults: 300-second SDK request timeout, 60-second per-model cooldown, two attempts per model per batch, and a 900-second overall batch retry window. Configure timings with `LLM_REQUEST_TIMEOUT_SECONDS`, `LLM_MODEL_COOLDOWN_SECONDS`, and `LLM_BATCH_RETRY_SECONDS` (the older `GEMINI_*` names still work). These apply to every provider. Claude overload (529), rate-limit (429) and connection errors follow the same cooldown and fallback rules as Gemini; an exhausted Claude credit balance skips the model for the session like a daily Gemini quota. SDK automatic retries are disabled so the converter controls the retry budget. Numeric `Retry-After` headers extend the model's cooldown when necessary.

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

**Prompt Style** defaults to **Generic PDF**. Choose **Adventures in Middle-earth** for additional guidance on its note/sidebar layouts and continuity when a note interrupts prose across page or batch boundaries. Prompt style affects the AI instructions; the visual design template only affects the generated document's CSS metadata. Profile-specific batches use separate caches, while existing profile-less caches remain compatible with Generic.

The **Regenerate already converted pages** checkbox above **Start Conversion** ignores cached batches and regenerates the selected pages; leave it unchecked to resume using saved batches. Regenerating can incur additional API usage.

The form is grouped into PDF and pages, Output, AI Model and Artwork. The Studio remembers your last choices (PDF, mode, language, styles, provider, model, batch settings) in the browser. A provider without credentials is marked with ⚠ and explains what to set; **Reload** re-reads the `pdf/` folder, `.env` and templates without restarting. Missing PDFs, an invalid page range or a provider that is not set up are reported directly under the Start button instead of in a pop-up, and **Target Language** is disabled in Convert-only mode. Batch size and snapshot DPI are under **Advanced**. While a job runs, the button becomes **Stop Conversion**, then **Stopping...** until the current request or processing step finishes and completed work is saved.

### Interactive Console & CLI Flags

The **Extract Artworks** button performs local extraction for the selected PDF pages, without any AI request or API key. Files are saved under `markdown/assets/<pdf-name>/` with a page/asset manifest. **Include artwork in conversion** controls image inclusion during translation separately. **Soft-mask transparency** applies PDF soft masks when enabled; disabling it keeps the embedded base image without applying the mask. Existing artwork variants remain on disk.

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

# Translate with Claude instead of Gemini (needs `ant auth login` or ANTHROPIC_API_KEY)
python convert.py "pdf\ereboradventures.pdf" --pages 1-5 --model claude-opus-5-5

# Use the Adventures in Middle-earth PDF prompt profile
python convert.py "pdf\ereboradventures.pdf" --pages 1-5 --prompt-style adventures-in-middle-earth

# Convert only (keep original language, no translation)
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --mode convert

# Skip artwork extraction while still sending page snapshots for conversion
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --no-extract-images

# Resume after a pause, 503 overload, or Google API token/quota limit
python convert.py "pdf\your-authorized-source.pdf" --pages 1-5 --resume
```

The positional PDF can be anywhere. `--all` processes every `*.pdf` in `pdf/`. Use `--mode translate|convert`, `--target-lang`, `--batch-size`, `--token-limit`, `--model`, `--provider gemini|claude`, and `--prompt-style generic|adventures-in-middle-earth` to override settings. `--force` ignores saved batch results and regenerates them. `--pages` uses one-based inclusive page numbers.

### Detailed Console Logs, Image Transparency & Scale, and Token-Limit Auto-Save

Artwork placed in converted Markdown receives both dimensions, for example `![Artwork](assets/book/image.png) {width:240px,height:320px}`. Width uses the existing PDF-to-Homebrewery scale and column limits; height scales proportionally from the PDF image's displayed bounding box. The assembler enforces these attributes even if the model omits them, preserving other image attributes. Resume also upgrades older width-only cached results locally without another AI request.

In the local Homebrewery preview, add `blendmode` to image attributes: `![Artwork](assets/book/image.png) {width:319px,height:299px,blendmode: multiply}`. Supported modes are `normal`, `multiply`, `screen`, `overlay`, `darken`, `lighten`, `color-dodge`, `color-burn`, `hard-light`, `soft-light`, `difference`, `exclusion`, `hue`, `saturation`, `color`, `luminosity`, and `plus-lighter`; `add` is an alias for `plus-lighter`. Native `mix-blend-mode:multiply` syntax also works. Blending changes the appearance against the background, not the image file.

- **Complete Artwork**: Extraction follows visible image occurrences, including repeated placements and inline images. High-resolution, small, and full-page images are not discarded solely because of size. Repeated or stacked page-sized underlays beneath substantial prose and separate foreground artwork are excluded from artwork choices, preventing parchment textures from being used as portraits. Spot-color images such as single-channel DeviceN portraits are converted to browser-readable RGB PNGs; channel count alone does not determine PNG compatibility. Adjacent tiles with matching edges are combined into visible artwork crops when soft masks are enabled; conservative vector illustration regions are also rendered. Rotated, mirrored, and page-clipped embedded images are rendered in isolation so unrelated page text cannot enter the asset. Complex vector layouts and scanned pages can still require manual review.
- **Image Identity & Placement**: The model receives a bounded preview labelled with each exact asset path, plus source page, top-left bounding box, nearby text, and suggested dimensions for each occurrence. It is instructed to match the actual picture, preserve its position in the reading order, and use captions only when visually associated with that picture. Nearby text is explicitly not treated as a verified caption. These checks guide the model but cannot guarantee every generated caption or placement.
- **Existing Drafts**: Resume preserves cached Markdown, including old image choices and captions. Use **Extract Artworks** to inspect the improved local extraction without API calls. To regenerate a selected page range with the new visual guidance, use a fresh conversion or `--force`; regeneration sends requests to the AI provider and can incur charges. Individual asset previews also increase image-input usage.
- **Detailed Console Logs**: Timestamped progress logs report PDF metadata, per-page character counts, visible image placements and invalid/off-page images, per-image pixel & PDF point dimensions, AI request batch timings, and prompt/output/cumulative token counts.
- **Transparent Artwork & PDF Scale**: Image extraction is optional (`--extract-images` / `--no-extract-images`). Untransformed embedded images with an explicit PDF soft mask (`SMask`) retain that transparency; opaque embedded images retain their original bytes. Composite and vector crops preserve the visible PDF appearance, including any existing background; no artificial background removal is performed. Each artwork's PDF dimensions, page/column width percentages, and recommended width and height are passed to the model so image tags can match the original scale. Reused image links retain occurrence-specific sizes.
- **Natural Markdown Flow**: Generated Markdown must not include explicit `\column` or `\page` directives. The final assembler strips standalone directives if the model returns them.
- **Token-Limit Auto-Pause & State Saving**: Each completed batch immediately updates the assembled Markdown file and writes run state to `markdown/.cache/<pdf-name>/state.json` (or `state-convert.json`). If the provider returns a quota or rate-limit exhaustion (such as `429 RESOURCE_EXHAUSTED`) or the `--token-limit` budget is reached, conversion stops cleanly, saves the partial Markdown up to the last completed batch, and prints the exact `--resume` command to continue once tokens are restored.

Outputs:

- `markdown/<pdf-name>.md`: assembled Homebrewery V3 Markdown draft.
- `markdown/assets/<pdf-name>/`: extracted embedded images referenced with local paths.
- `markdown/.cache/<pdf-name>/`: rendered page snapshots, completed batch results, and resume metadata.

A page snapshot and extracted text are sent for each uncached batch. Checkpoints are local; keep them if you want to resume an interrupted conversion. Do not run simultaneous conversions of the same PDF into the same output folder.

## Review and publish

### Local Kokoro Preview Reader

Local Homebrewery (`start-homebrewery.bat`, file-storage mode) includes a small Kokoro reader at the bottom of the preview. Drag-select text in the **preview**, then press Play to read only that selection. Click a text position and press Play to read from there to the end. Without a selection or clicked position, Play reads the rendered preview from the beginning. Pause resumes within the current audio chunk; Stop ends playback; Next skips the current chunk. A new preview selection or document edit stops existing playback.

The text currently being spoken is highlighted automatically in the preview, and the preview scrolls to keep its starting point visible. The highlight advances when the next chunk starts playing, remains during Pause, and clears on Stop. Preloaded chunks are not highlighted before playback. Your chosen reading area is retained separately, so highlighting does not change what the reader will read. Modern browsers highlight only spoken text, excluding skipped statblocks; older browsers use a regular selection fallback.

**Skip statblocks** is enabled by default and excludes Homebrewery `monster` blocks and common `statblock` classes. Turn it off to include them. The reader uses rendered text rather than Markdown, excluding hidden content, page furniture, and layout directives such as `{{wide}}`. Text selection in the Markdown editor does not set the reader's starting point.

Kokoro runs locally in a resident Python process, automatically using a CUDA-capable NVIDIA GPU when available and otherwise falling back to the CPU. It uses [AkinVox Kokoro Multispeaker](https://huggingface.co/AKinvox/kokoro-multispeaker): the original Kokoro base with trained English and German language adapters. The voice selector offers eight voices per language; **Thorsten (DE)** is the default. German voices use the German adapter and eSpeak-NG 1.51 German phonemization, not an English accent workaround. Choose an EN voice for English passages. The selected voice controls the language; text is not translated or sent to a speech API. Pronunciation of invented names and unusual compounds can still vary.

On Windows, install Ubuntu in WSL first. The supported setup uses Ubuntu 22.04 on x86_64 with Python 3.10-3.12. From the workspace directory run:

```powershell
C:\Windows\System32\wsl.exe --distribution Ubuntu --exec python3 /mnt/c/Projects/homebrewery_naturalcrit/homebrewery/scripts/setup-kokoro.py
```

Adjust the `/mnt/c/...` path if the workspace is elsewhere. The **Install multilingual Kokoro (WSL)** VS Code task runs the same installer. Setup chooses CUDA 12.4 PyTorch when `nvidia-smi` detects a GPU, otherwise CPU PyTorch, and installs AkinVox 1.0.3, language assets, and eSpeak-NG 1.51 into `~/.local/share/homebrewery-kokoro` in Ubuntu. Native library packages and refreshed apt metadata stay in that user-owned directory; no administrator privileges or converter-environment changes are needed. WSL GPU access requires a compatible Windows NVIDIA driver. Restart Homebrewery after upgrading a CPU installation so the resident process loads the GPU build. `HB_KOKORO_WSL` selects a different WSL distribution; `HB_KOKORO_PYTHON` selects the Linux Python executable. On Linux, run the same installer with Python, then start Homebrewery normally.

The first Play downloads pinned model/adapters/voice assets from Hugging Face and verifies their checksums. Subsequent requests reuse the resident model and on-disk cache. While a chunk plays, the reader generates and preloads up to **two following chunks** in the background. Only one synthesis request runs at a time, with at most 400 characters per request; the whole document is never queued for synthesis. Pause retains the bounded buffer; Stop, a new selection, voice changes, or document edits cancel pending fetches and discard buffered audio. Next reuses the upcoming buffered chunk rather than generating it again.

Each request carries at most one neighboring word on either side as pronunciation context. These words are not narrated or included in the active-text highlight. Long quiet padding at the beginning and end of generated audio is trimmed conservatively, preserving speech and pauses inside each chunk and using short fades to avoid clicks.

The **Speed** slider adjusts playback from **0.5x to 2x**, preserving voice pitch. Changes apply immediately to the current audio and to all buffered/future chunks without regenerating speech. The first chunk still needs model initialization and synthesis; transitions can still pause if playback outruns available hardware, especially with CPU fallback. The endpoint is enabled only in localhost file-storage mode. Load/generation has a three-minute timeout; a failure is shown in the reader status (hover for the full message).

### Shared Style Templates

The text editor's **Optimize page space** button works on the whole document, or only on complete blocks in the current selection. It adjusts notes, monster blocks and images, moves eligible blocks across at most one neighboring text paragraph when the preview indicates they fit, and enlarges explicitly sized images proportionally by at most 1.75 times. Eligible wide blocks are placed at the bottom. Add `fixed` to prevent movement and resizing, `fixedPos` to prevent movement, or `fixedScale` to prevent image resizing, for example `{{monster,frame,wide,fixedPos` or `![Art](assets/art.png) {fixedScale,width:240px,height:320px}`. Notes and monster blocks are kept together when they fit; blocks taller than a page require editing or resizing before they can be laid out without splitting.

Each optimization stores its previous text in this browser. The **Undo space optimization** toolbar button restores it, even after reloading, provided the document has not been edited since the optimization. If pagination fails, the optimizer automatically undoes its changes when no subsequent edits have been made.

Add `fluid` to a note, monster block, or image to let following text use earlier space when the block flows to a later column on the same page. For example, use `{{note,fluid`, `{{monster,frame,fluid`, or `![Artwork](assets/book/image.png) {fluid,width:300px,height:400px}`. This changes rendering, not the Markdown order; text continues normally across page boundaries. Explicit `wide`, `fixed`, and `fixedPos` placement takes precedence over `fluid`; `fixedScale` does not prevent fluid placement.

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
