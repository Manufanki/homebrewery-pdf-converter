from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pymupdf as fitz
from dotenv import load_dotenv

from .converter import ConversionPausedError, ModelRetryPolicy, normalize_model_name, translate_batch
from .providers import PROVIDER_CLASSES, ProviderRouter, default_model_for_provider, missing_credentials_message, normalize_provider_id, provider_id_for_model
from .extractor import PageContent, ExtractedAsset, extract_page, _extract_ordered_page_text
from .postprocess import assemble_batches, validate_homebrewery_format, apply_image_dimensions, verify_batch_translation_completeness
from .pricing import add_model_usage
from .prompts import DEFAULT_PROMPT_PROFILE, PROMPT_PROFILES, get_prompt_profile
from .templates import list_templates

ROOT = Path(__file__).resolve().parents[2]
MARKDOWN_DIR = ROOT / "markdown"
GLOSSARY_PATH = Path(__file__).with_name("glossary.json")
EXIT_TOKEN_LIMIT_PAUSED = 3
EXIT_CANCELLED = 4


def console_log(message: str, *, level: str = "INFO", stream=None) -> None:
    timestamp = datetime.now().strftime("%H:%M:%S")
    prefix = f"[{timestamp}] [{level}]"
    print(f"{prefix} {message}", file=stream or sys.stdout, flush=True)


def safe_slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", normalized).strip("-").lower()
    return slug or "converted-pdf"


def _markdown_output_path(
    asset_slug: str,
    selected_indices: list[int] | None = None,
    mode: str = "translate",
) -> Path:
    mode_suffix = "-converted" if mode == "convert" else ""
    page_suffix = f"-p{selected_indices[0] + 1}-{selected_indices[-1] + 1}" if selected_indices else ""
    return MARKDOWN_DIR / f"{asset_slug}{mode_suffix}{page_suffix}.md"


def parse_page_range(value: str, page_count: int) -> list[int]:
    try:
        if "-" in value:
            start_text, end_text = value.split("-", maxsplit=1)
            start, end = int(start_text), int(end_text)
        else:
            start = end = int(value)
    except (ValueError, TypeError) as error:
        raise argparse.ArgumentTypeError("Page range must look like 1-5 (or a single page number).") from error
    if start < 1 or end < start or end > page_count:
        raise argparse.ArgumentTypeError(f"Page range must be within 1-{page_count}.")
    return list(range(start - 1, end))


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(text, encoding="utf-8")
    temporary_path.replace(path)


def load_glossary() -> dict[str, str]:
    return json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))


def _batch_cache_filename(first_page: int, last_page: int, mode: str) -> str:
    prefix = "batch-convert" if mode == "convert" else "batch"
    return f"{prefix}-{first_page:04d}-{last_page:04d}.json"


def _cache_settings(manifest: dict) -> dict:
    settings = {
        key: manifest.get(key, default)
        for key, default in {
            "source": None, "source_size": None, "source_mtime_ns": None,
            "model": None, "render_dpi": None, "mode": "translate",
            "extract_images": True, "use_softmask": True, "target_language": "German",
        }.items()
    }
    prompt_profile_id = str(manifest.get("prompt_profile_id", DEFAULT_PROMPT_PROFILE))
    prompt_profile_version = int(manifest.get("prompt_profile_version", 1))
    if prompt_profile_id != DEFAULT_PROMPT_PROFILE or prompt_profile_version != 1:
        settings["prompt_profile_id"] = prompt_profile_id
        settings["prompt_profile_version"] = prompt_profile_version
    return settings


def _save_run_state(
    state_path: Path,
    *,
    pdf_path: Path,
    mode: str,
    target_language: str,
    model: str,
    batch_size: int,
    dpi: int,
    selected_indices: list[int],
    extract_images: bool,
    completed_batches: int,
    total_batches: int,
    status: str,
    output_path: Path,
    total_prompt_tokens: int,
    total_output_tokens: int,
    next_page: int | None = None,
    last_error: str | None = None,
    template: str | None = None,
    use_softmask: bool = True,
    prompt_profile_id: str = DEFAULT_PROMPT_PROFILE,
    prompt_profile_version: int = 1,
) -> None:
    state = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": str(pdf_path.resolve()),
        "mode": mode,
        "extract_images": extract_images,
        "use_softmask": use_softmask,
        "target_language": target_language,
        "model": model,
        "batch_size": batch_size,
        "render_dpi": dpi,
        "selected_pages": f"{selected_indices[0] + 1}-{selected_indices[-1] + 1}" if selected_indices else "",
        "completed_batches": completed_batches,
        "total_batches": total_batches,
        "status": status,
        "next_page": next_page,
        "output_path": str(output_path),
        "total_prompt_tokens": total_prompt_tokens,
        "total_output_tokens": total_output_tokens,
        "total_tokens": total_prompt_tokens + total_output_tokens,
        "last_error": last_error,
        "prompt_profile_id": prompt_profile_id,
        "prompt_profile_version": prompt_profile_version,
    }
    if template is not None:
        state["template"] = template
    atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=2))


def process_pdf(
    pdf_path: Path,
    args: argparse.Namespace,
    client: ProviderRouter | None,
    model: str,
    batch_size: int,
    dpi: int,
    progress_callback: Callable[[dict], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    retry_policy: ModelRetryPolicy | None = None,
) -> int:
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"PDF not found or not a PDF: {pdf_path}")

    mode = getattr(args, "mode", "translate") or "translate"
    target_language = getattr(args, "target_lang", "German") or "German"
    token_budget = int(getattr(args, "token_limit", 0) or 0)
    extract_images_option = getattr(args, "extract_images", None)
    extract_images = True if extract_images_option is None else bool(extract_images_option)
    use_softmask = bool(getattr(args, "use_softmask", True))
    policy = retry_policy or ModelRetryPolicy()
    template = getattr(args, "template", None)
    prompt_profile = get_prompt_profile(getattr(args, "prompt_style", DEFAULT_PROMPT_PROFILE))
    lang_code = "de" if mode == "translate" and target_language.strip().lower() in {"german", "de", "deutsch"} else "en"

    def emit_log(msg: str, *, level: str = "INFO", stream=None) -> None:
        console_log(msg, level=level, stream=stream)
        if progress_callback:
            progress_callback({"type": "log", "level": level, "message": msg})

    pdf_stat = pdf_path.stat()
    asset_slug = safe_slug(pdf_path.stem)
    cache_dir = MARKDOWN_DIR / ".cache" / asset_slug
    snapshot_dir = cache_dir / "pages"
    asset_dir = MARKDOWN_DIR / "assets" / asset_slug
    manifest_name = "manifest-convert.json" if mode == "convert" else "manifest.json"
    manifest_path = cache_dir / manifest_name
    state_path = cache_dir / ("state-convert.json" if mode == "convert" else "state.json")
    cache_dir.mkdir(parents=True, exist_ok=True)

    run_started = time.perf_counter()

    with fitz.open(pdf_path) as document:
        page_count = document.page_count
        selected_indices = parse_page_range(args.pages, page_count) if args.pages else list(range(page_count))
        output_path = _markdown_output_path(
            asset_slug,
            selected_indices if args.pages else None,
            mode=mode,
        )
        brew_title = output_path.stem if template else None
        validation_path = output_path.with_suffix(".validation.json")
        validation_report = {
            "source": str(pdf_path.resolve()),
            "output": str(output_path),
            "mode": mode,
            "target_language": target_language,
            "policy": "advisory",
            "batches": [],
            "document_issues": [],
        }

        mode_label = (
            f"Translate & Convert (-> {target_language})"
            if mode == "translate"
            else "Convert Only (keep original language)"
        )
        emit_log("=" * 72)
        emit_log(f"PDF Source      : {pdf_path.name} ({page_count} total pages, {pdf_stat.st_size / (1024 * 1024):.1f} MB)")
        emit_log(f"Selected Pages  : {selected_indices[0] + 1}-{selected_indices[-1] + 1} ({len(selected_indices)} page(s))")
        emit_log(f"Operation Mode  : {mode_label}")
        if template:
            emit_log(f"Design Template : {template}")
        emit_log(f"Extract Images  : {'Yes' if extract_images else 'No'}")
        emit_log(f"Soft Masks      : {'Enabled' if use_softmask else 'Disabled'}")
        provider_name = PROVIDER_CLASSES[provider_id_for_model(model)].display_name
        emit_log(f"AI Model        : {model} ({provider_name}) | Batch Size: {batch_size} | Render DPI: {dpi}")
        if token_budget > 0:
            emit_log(f"Token Budget    : {token_budget:,} tokens")
        emit_log(f"Output File     : {output_path.relative_to(ROOT)}")
        emit_log("=" * 72)

        manifest = {
            "source": str(pdf_path.resolve()),
            "source_size": pdf_stat.st_size,
            "source_mtime_ns": pdf_stat.st_mtime_ns,
            "page_indices": selected_indices,
            "batch_size": batch_size,
            "model": model,
            "render_dpi": dpi,
            "mode": mode,
            "extract_images": extract_images,
            "use_softmask": use_softmask if extract_images else True,
            "prompt_profile_id": prompt_profile.id,
            "prompt_profile_version": prompt_profile.version,
        }
        if mode == "translate" and target_language != "German":
            manifest["target_language"] = target_language

        settings = _cache_settings(manifest)
        cache_key = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:20]
        batch_dir = cache_dir / "batches" / cache_key
        batch_dir.mkdir(parents=True, exist_ok=True)
        old_manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        legacy_manifest_path = cache_dir / f"legacy-{manifest_name}"
        if old_manifest and not legacy_manifest_path.exists():
            atomic_write(legacy_manifest_path, json.dumps(old_manifest, sort_keys=True, indent=2))
        legacy_manifest = json.loads(legacy_manifest_path.read_text(encoding="utf-8")) if legacy_manifest_path.exists() else {}
        legacy_compatible = bool(legacy_manifest) and _cache_settings(legacy_manifest) == settings
        if args.resume and old_manifest and _cache_settings(old_manifest) != settings:
            emit_log("Settings changed: incompatible batches will be regenerated; previous caches are preserved.", level="WARN")
        atomic_write(manifest_path, json.dumps(manifest, sort_keys=True, indent=2))

        glossary = load_glossary() if mode == "translate" else {}
        dynamic_glossary_path = cache_dir / "glossary_dynamic.json"
        if mode == "translate" and args.resume and dynamic_glossary_path.exists() and _cache_settings(old_manifest).get("target_language") == settings["target_language"]:
            glossary.update(json.loads(dynamic_glossary_path.read_text(encoding="utf-8")))
            emit_log(f"Loaded {len(glossary)} terminology glossary entries (including cached dynamic terms).")

        seen_assets: dict[str, Path] = {}
        batch_results: list[str] = []
        previous_context = ""
        batch_count = (len(selected_indices) + batch_size - 1) // batch_size
        total_prompt_tokens = 0
        total_output_tokens = 0
        model_usage: dict[str, dict] = {}
        total_extracted_images = 0

        if progress_callback:
            progress_callback(
                {
                    "type": "progress",
                    "status": "starting",
                    "completed_batches": 0,
                    "total_batches": batch_count,
                    "current_pages": f"{selected_indices[0] + 1}-{selected_indices[-1] + 1}",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "model_usage": {},
                    "output_file": output_path.name,
                }
            )

        for batch_number, offset in enumerate(range(0, len(selected_indices), batch_size), start=1):
            batch_indices = selected_indices[offset : offset + batch_size]
            first_page, last_page = batch_indices[0] + 1, batch_indices[-1] + 1
            batch_cache = batch_dir / _batch_cache_filename(first_page, last_page, mode)
            legacy_cache = cache_dir / _batch_cache_filename(first_page, last_page, mode)
            if args.resume and not args.force and not batch_cache.exists() and legacy_compatible and legacy_cache.is_file():
                atomic_write(batch_cache, legacy_cache.read_text(encoding="utf-8"))

            if cancel_check and cancel_check():
                msg = f"Conversion paused by user before pages {first_page}-{last_page}."
                emit_log(msg, level="WARN")
                _save_partial_progress(
                    output_path=output_path,
                    batch_results=batch_results,
                    state_path=state_path,
                    pdf_path=pdf_path,
                    mode=mode,
                    target_language=target_language,
                    model=model,
                    batch_size=batch_size,
                    dpi=dpi,
                    selected_indices=selected_indices,
                    extract_images=extract_images,
                    completed_batches=batch_number - 1,
                    total_batches=batch_count,
                    total_prompt_tokens=total_prompt_tokens,
                    total_output_tokens=total_output_tokens,
                    next_page=first_page,
                    reason=msg,
                    title=brew_title,
                    template=template,
                    lang=lang_code,
                    use_softmask=use_softmask,
                    paused_status="paused_user",
                    prompt_profile_id=prompt_profile.id,
                    prompt_profile_version=prompt_profile.version,
                )
                return EXIT_CANCELLED

            use_cached_batch = False
            if args.resume and not args.force and batch_cache.is_file():
                cached_result = json.loads(batch_cache.read_text(encoding="utf-8"))
                cached_markdown = cached_result.get("markdown", "")
                source_texts = [_extract_ordered_page_text(document.load_page(idx)) for idx in batch_indices]
                cached_issues = (
                    verify_batch_translation_completeness(
                        source_texts,
                        cached_markdown,
                        mode=mode,
                        target_language=target_language,
                    )
                    if isinstance(cached_markdown, str)
                    else ["Invalid cached markdown."]
                )
                if not isinstance(cached_markdown, str):
                    raise ValueError(f"Invalid cached Markdown in {batch_cache}; cache preserved without regeneration.")
                result = cached_result
                result.setdefault("original_markdown", cached_markdown)
                result["validation_issues"] = cached_issues
                use_cached_batch = True
                atomic_write(batch_cache, json.dumps(result, ensure_ascii=False, indent=2))
                usage = result.get("usage", {})
                total_prompt_tokens += int(usage.get("prompt_tokens", 0) or 0)
                total_output_tokens += int(usage.get("output_tokens", 0) or 0)
                add_model_usage(
                    model_usage,
                    str(usage.get("model_used") or model),
                    int(usage.get("prompt_tokens", 0) or 0),
                    int(usage.get("output_tokens", 0) or 0),
                    (
                        int(usage["cached_input_tokens"])
                        if usage.get("cached_input_tokens") is not None
                        else None
                    ),
                )
                emit_log(
                    f"[Batch {batch_number}/{batch_count}] Using cached result for pages {first_page}-{last_page} "
                    f"({batch_cache.name})"
                )
            if not use_cached_batch:
                if token_budget > 0 and (total_prompt_tokens + total_output_tokens) >= token_budget:
                    msg = (
                        f"Configured token budget ({token_budget:,} tokens) reached before pages "
                        f"{first_page}-{last_page} (used {total_prompt_tokens + total_output_tokens:,} tokens)."
                    )
                    emit_log(msg, level="WARN")
                    _save_partial_progress(
                        output_path=output_path,
                        batch_results=batch_results,
                        state_path=state_path,
                        pdf_path=pdf_path,
                        mode=mode,
                        target_language=target_language,
                        model=model,
                        batch_size=batch_size,
                        dpi=dpi,
                        selected_indices=selected_indices,
                        extract_images=extract_images,
                        use_softmask=use_softmask,
                        completed_batches=batch_number - 1,
                        total_batches=batch_count,
                        total_prompt_tokens=total_prompt_tokens,
                        total_output_tokens=total_output_tokens,
                        next_page=first_page,
                        reason=msg,
                        title=brew_title,
                        template=template,
                        lang=lang_code,
                        paused_status="paused_budget",
                        prompt_profile_id=prompt_profile.id,
                        prompt_profile_version=prompt_profile.version,
                    )
                    if progress_callback:
                        progress_callback({"type": "progress", "status": "paused_budget", "message": msg})
                    return EXIT_TOKEN_LIMIT_PAUSED

                emit_log(f"[Batch {batch_number}/{batch_count}] Extracting PDF pages {first_page}-{last_page}...")
                if progress_callback:
                    progress_callback(
                        {
                            "type": "progress",
                            "status": "extracting",
                            "completed_batches": batch_number - 1,
                            "total_batches": batch_count,
                            "current_pages": f"{first_page}-{last_page}",
                            "input_tokens": total_prompt_tokens,
                            "output_tokens": total_output_tokens,
                            "total_tokens": total_prompt_tokens + total_output_tokens,
                            "model_usage": model_usage,
                            "output_file": output_path.name,
                        }
                    )

                pages: list[PageContent] = []
                for page_index in batch_indices:
                    page_content = extract_page(
                        document,
                        page_index,
                        asset_dir,
                        snapshot_dir,
                        asset_slug,
                        dpi,
                        seen_assets,
                        log_callback=lambda line: emit_log(line),
                        extract_images=extract_images,
                        use_softmask=use_softmask,
                    )
                    total_extracted_images += len(page_content.assets)
                    pages.append(page_content)

                action_verb = f"Translating (-> {target_language}) & converting" if mode == "translate" else "Converting"
                emit_log(
                    f"[Batch {batch_number}/{batch_count}] {action_verb} pages {first_page}-{last_page} "
                    f"with {model}..."
                )
                if progress_callback:
                    progress_callback(
                        {
                            "type": "progress",
                            "status": "translating",
                            "completed_batches": batch_number - 1,
                            "total_batches": batch_count,
                            "current_pages": f"{first_page}-{last_page}",
                            "input_tokens": total_prompt_tokens,
                            "output_tokens": total_output_tokens,
                            "total_tokens": total_prompt_tokens + total_output_tokens,
                            "model_usage": model_usage,
                            "output_file": output_path.name,
                        }
                    )
                try:
                    result = translate_batch(
                        client,
                        model,
                        pages,
                        glossary,
                        previous_context,
                        mode=mode,
                        target_language=target_language,
                        log_callback=lambda line: emit_log(line),
                        retry_policy=policy,
                        cancel_check=cancel_check,
                        event_callback=(lambda event: progress_callback({"type": "progress", **event})) if progress_callback else None,
                        prompt_profile_id=prompt_profile.id,
                    )
                except ConversionPausedError as limit_error:
                    if progress_callback:
                        progress_callback({"type": "progress", "status": limit_error.status, "message": str(limit_error)})
                    emit_log(
                        f"Conversion {limit_error.status} while processing pages {first_page}-{last_page}: "
                        f"{limit_error}",
                        level="WARN",
                    )
                    _save_partial_progress(
                        output_path=output_path,
                        batch_results=batch_results,
                        state_path=state_path,
                        pdf_path=pdf_path,
                        mode=mode,
                        target_language=target_language,
                        model=model,
                        batch_size=batch_size,
                        dpi=dpi,
                        selected_indices=selected_indices,
                        extract_images=extract_images,
                        completed_batches=batch_number - 1,
                        total_batches=batch_count,
                        total_prompt_tokens=total_prompt_tokens,
                        total_output_tokens=total_output_tokens,
                        next_page=first_page,
                        reason=str(limit_error),
                        title=brew_title,
                        template=template,
                        lang=lang_code,
                        use_softmask=use_softmask,
                        paused_status=limit_error.status,
                        prompt_profile_id=prompt_profile.id,
                        prompt_profile_version=prompt_profile.version,
                    )
                    return EXIT_CANCELLED if limit_error.status == "paused_user" else EXIT_TOKEN_LIMIT_PAUSED

                batch_assets = [asset for page in pages for asset in page.assets]
                result.setdefault("original_markdown", result.get("markdown", ""))
                atomic_write(batch_cache, json.dumps(result, ensure_ascii=False, indent=2))
                result["artwork_metadata"] = [asdict(asset) for asset in batch_assets]
                result["markdown"] = apply_image_dimensions(result["markdown"], batch_assets)
                atomic_write(batch_cache, json.dumps(result, ensure_ascii=False, indent=2))

                usage = result.get("usage", {})
                p_tok = int(usage.get("prompt_tokens", 0) or 0)
                o_tok = int(usage.get("output_tokens", 0) or 0)
                elapsed_s = float(usage.get("elapsed_seconds", 0.0) or 0.0)
                total_prompt_tokens += p_tok
                total_output_tokens += o_tok
                add_model_usage(
                    model_usage,
                    str(usage.get("model_used") or model),
                    p_tok,
                    o_tok,
                    (
                        int(usage["cached_input_tokens"])
                        if usage.get("cached_input_tokens") is not None
                        else None
                    ),
                )

                new_terms_count = 0
                if mode == "translate":
                    for term in result.get("glossary_terms", []):
                        source = term.get("source")
                        translation = term.get("translation")
                        if (
                            isinstance(source, str)
                            and isinstance(translation, str)
                            and source.strip()
                            and translation.strip()
                        ):
                            if source.strip() not in glossary:
                                new_terms_count += 1
                            glossary[source.strip()] = translation.strip()
                    atomic_write(dynamic_glossary_path, json.dumps(glossary, ensure_ascii=False, indent=2))

                emit_log(
                    f"  Done in {elapsed_s:.1f}s | Tokens: {p_tok:,} in / {o_tok:,} out "
                    f"(cumulative: {total_prompt_tokens + total_output_tokens:,}) | "
                    f"New glossary terms: {new_terms_count}"
                )

            markdown = result.get("markdown", "")
            if not isinstance(markdown, str):
                raise ValueError(f"Invalid cached Markdown in {batch_cache}.")
            if extract_images:
                metadata = result.get("artwork_metadata")
                if isinstance(metadata, list):
                    batch_assets = [ExtractedAsset(**asset) for asset in metadata]
                else:
                    emit_log(f"Refreshing artwork dimensions locally for cached pages {first_page}-{last_page}...")
                    batch_assets = [
                        asset
                        for index in batch_indices
                        for asset in extract_page(
                            document, index, asset_dir, snapshot_dir, asset_slug, dpi, seen_assets,
                            extract_images=True, use_softmask=use_softmask, render_snapshot=False,
                        ).assets
                    ]
                sized_markdown = apply_image_dimensions(markdown, batch_assets)
                if sized_markdown != markdown or not isinstance(metadata, list):
                    result["markdown"] = sized_markdown
                    result["artwork_metadata"] = [asdict(asset) for asset in batch_assets]
                    atomic_write(batch_cache, json.dumps(result, ensure_ascii=False, indent=2))
                markdown = sized_markdown
            batch_results.append(markdown)
            previous_context = markdown[-prompt_profile.continuity_context_chars:]
            issues = list(dict.fromkeys([
                *result.get("validation_issues", []),
                *validate_homebrewery_format(result.get("original_markdown", markdown), MARKDOWN_DIR).errors,
            ]))
            validation_report["batches"].append({
                "pages": [index + 1 for index in batch_indices],
                "model": result.get("usage", {}).get("model_used", model),
                "cache": str(batch_cache.relative_to(MARKDOWN_DIR)),
                "usage": result.get("usage", {}),
                "issues": issues,
            })
            if issues:
                emit_log(
                    f"[Batch {batch_number}/{batch_count}] Validation warnings for pages {first_page}-{last_page} "
                    f"(output preserved, no regeneration): {' | '.join(issues)}",
                    level="WARN",
                )

            # Continuously write the assembled Markdown after each batch so progress is always on disk
            partial_assembled = assemble_batches(
                batch_results,
                title=brew_title,
                template=template,
                lang=lang_code,
            )
            atomic_write(output_path, partial_assembled)
            validation_report["document_issues"] = validate_homebrewery_format(partial_assembled, MARKDOWN_DIR).errors
            atomic_write(validation_path, json.dumps(validation_report, ensure_ascii=False, indent=2))
            next_page_num = (
                selected_indices[offset + batch_size] + 1
                if (offset + batch_size) < len(selected_indices)
                else None
            )
            _save_run_state(
                state_path,
                pdf_path=pdf_path,
                mode=mode,
                target_language=target_language,
                model=model,
                batch_size=batch_size,
                dpi=dpi,
                selected_indices=selected_indices,
                extract_images=extract_images,
                completed_batches=batch_number,
                total_batches=batch_count,
                status="in_progress" if next_page_num is not None else "completed",
                output_path=output_path,
                total_prompt_tokens=total_prompt_tokens,
                total_output_tokens=total_output_tokens,
                next_page=next_page_num,
                template=template,
                use_softmask=use_softmask,
                prompt_profile_id=prompt_profile.id,
                prompt_profile_version=prompt_profile.version,
            )
            if progress_callback:
                progress_callback(
                    {
                        "type": "progress",
                        "status": "in_progress" if next_page_num is not None else "completed",
                        "completed_batches": batch_number,
                        "total_batches": batch_count,
                        "current_pages": f"{first_page}-{last_page}",
                        "next_page": next_page_num,
                        "input_tokens": total_prompt_tokens,
                        "output_tokens": total_output_tokens,
                        "total_tokens": total_prompt_tokens + total_output_tokens,
                        "model_usage": model_usage,
                        "output_file": output_path.name,
                    }
                )

        assembled = assemble_batches(
            batch_results,
            title=brew_title,
            template=template,
            lang=lang_code,
        )
        atomic_write(output_path, assembled)
        errors = validate_homebrewery_format(assembled, MARKDOWN_DIR).errors
        validation_report["document_issues"] = errors
        atomic_write(validation_path, json.dumps(validation_report, ensure_ascii=False, indent=2))

    total_elapsed = time.perf_counter() - run_started
    emit_log("-" * 72)
    emit_log(
        f"Completed {batch_count}/{batch_count} batch(es) in {total_elapsed:.1f}s | "
        f"Total tokens: {total_prompt_tokens + total_output_tokens:,} "
        f"({total_prompt_tokens:,} prompt + {total_output_tokens:,} output)"
    )
    emit_log(f"Wrote {output_path.relative_to(ROOT)}")
    emit_log(f"Validation report: {validation_path.relative_to(ROOT)}")
    if errors:
        emit_log("Validation warnings:", level="WARN", stream=sys.stderr)
        for error in errors:
            emit_log(f"- {error}", level="WARN", stream=sys.stderr)
    else:
        emit_log("Structural validation passed.")
    return 0


def _save_partial_progress(
    *,
    output_path: Path,
    batch_results: list[str],
    state_path: Path,
    pdf_path: Path,
    mode: str,
    target_language: str,
    model: str,
    batch_size: int,
    dpi: int,
    selected_indices: list[int],
    extract_images: bool,
    completed_batches: int,
    total_batches: int,
    total_prompt_tokens: int,
    total_output_tokens: int,
    next_page: int,
    reason: str,
    title: str | None = None,
    template: str | None = None,
    lang: str = "de",
    use_softmask: bool = True,
    prompt_profile_id: str = DEFAULT_PROMPT_PROFILE,
    prompt_profile_version: int = 1,
    paused_status: str = "paused_token_limit",
) -> None:
    if batch_results:
        partial_assembled = assemble_batches(
            batch_results,
            title=title,
            template=template,
            lang=lang,
        )
        atomic_write(output_path, partial_assembled)
        console_log(
            f"Saved partial Markdown ({completed_batches}/{total_batches} batch(es)) to "
            f"{output_path.relative_to(ROOT)}",
            level="WARN",
        )
    _save_run_state(
        state_path,
        pdf_path=pdf_path,
        mode=mode,
        target_language=target_language,
        model=model,
        batch_size=batch_size,
        dpi=dpi,
        selected_indices=selected_indices,
        extract_images=extract_images,
        completed_batches=completed_batches,
        total_batches=total_batches,
        status=paused_status,
        output_path=output_path,
        total_prompt_tokens=total_prompt_tokens,
        total_output_tokens=total_output_tokens,
        next_page=next_page,
        last_error=reason,
        template=template,
        use_softmask=use_softmask,
        prompt_profile_id=prompt_profile_id,
        prompt_profile_version=prompt_profile_version,
    )
    pages_arg = f" --pages {selected_indices[0] + 1}-{selected_indices[-1] + 1}" if selected_indices else ""
    mode_arg = f" --mode {mode}" if mode != "translate" else ""
    image_arg = "" if extract_images else " --no-extract-images"
    mask_arg = "" if use_softmask else " --no-softmask-transparency"
    model_arg = f' --model "{model}"'
    console_log(
        f"State saved to {state_path.relative_to(ROOT)} (paused at page {next_page}). "
        f"When model availability/quota is restored, resume with:\n"
        f'  python convert.py "{pdf_path}"{pages_arg}{mode_arg}{image_arg}{mask_arg}{model_arg} --resume',
        level="WARN",
    )


def extract_artwork_pdf(
    pdf_path: Path,
    args: argparse.Namespace,
    progress_callback: Callable[[dict], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> int:
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        raise ValueError("Select a valid PDF file.")
    slug = safe_slug(pdf_path.stem)
    asset_dir = MARKDOWN_DIR / "assets" / slug
    use_softmask = bool(getattr(args, "use_softmask", True))
    seen_assets: dict[str, Path] = {}

    def log(message: str) -> None:
        console_log(message)
        if progress_callback:
            progress_callback({"type": "log", "level": "INFO", "message": message})

    with fitz.open(pdf_path) as document:
        indices = parse_page_range(args.pages, document.page_count) if args.pages else list(range(document.page_count))
        if not indices:
            raise ValueError("The PDF has no pages.")
        mask_label = "softmask" if use_softmask else "opaque"
        manifest_path = asset_dir / f"artwork-p{indices[0] + 1}-{indices[-1] + 1}-{mask_label}.json"
        manifest = {"source": str(pdf_path.resolve()), "use_softmask": use_softmask, "status": "extracting", "pages": []}
        log(f"Extracting artwork locally from {pdf_path.name}; soft masks: {use_softmask}. No Gemini requests.")
        atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
        for done, index in enumerate(indices):
            if cancel_check and cancel_check():
                manifest["status"] = "paused_user"
                atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
                return EXIT_CANCELLED
            if progress_callback:
                progress_callback({"type": "progress", "status": "extracting", "completed_batches": done,
                                   "total_batches": len(indices), "current_pages": str(index + 1),
                                   "asset_directory": str(asset_dir.relative_to(ROOT))})
            content = extract_page(
                document, index, asset_dir, MARKDOWN_DIR / ".cache" / slug / "pages", slug,
                args.dpi, seen_assets, log_callback=log, use_softmask=use_softmask, render_snapshot=False,
            )
            manifest["pages"].append({"page": index + 1, "assets": [asdict(asset) for asset in content.assets]})
            manifest["status"] = "completed" if done + 1 == len(indices) else "extracting"
            atomic_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))
            if progress_callback:
                progress_callback({"type": "progress", "status": manifest["status"], "completed_batches": done + 1,
                                   "total_batches": len(indices), "current_pages": str(index + 1),
                                   "asset_directory": str(asset_dir.relative_to(ROOT)), "artwork_count": len(seen_assets)})
        log(f"Extracted {len(seen_assets)} unique artwork file(s) to {asset_dir.relative_to(ROOT)}")
    return 0


def _find_saved_states() -> list[tuple[Path, dict]]:
    cache_root = MARKDOWN_DIR / ".cache"
    if not cache_root.is_dir():
        return []
    saved: list[tuple[Path, dict]] = []
    for state_file in sorted(cache_root.glob("*/state*.json")):
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("status") in {
                "paused_token_limit", "in_progress", "paused_quota", "paused_overload",
                "paused_timeout", "paused_model_unavailable", "paused_user", "paused_budget",
            }:
                saved.append((state_file, data))
        except Exception:
            continue
    return saved


def _prompt_choice(prompt_text: str, valid_choices: set[str], default: str, input_fn: Callable[[str], str] = input) -> str:
    while True:
        raw = input_fn(f"{prompt_text} [{default}]: ").strip()
        if not raw:
            return default
        if raw in valid_choices:
            return raw
        print(f"  Please enter one of: {', '.join(sorted(valid_choices))}")


def run_interactive_wizard(
    args: argparse.Namespace,
    input_fn: Callable[[str], str] = input,
) -> tuple[list[Path], argparse.Namespace]:
    print("\n" + "=" * 72)
    print("  Homebrewery V3 PDF Converter & Translator - Interactive Console")
    print("=" * 72)

    saved_states = _find_saved_states()
    state_image_default = bool(saved_states[0][1].get("extract_images", True)) if saved_states else True
    image_option = getattr(args, "extract_images", None)
    image_default = "1" if (state_image_default if image_option is None else image_option) else "2"
    image_choice = _prompt_choice(
        "Extract embedded images from the PDF? (1=yes, 2=no)", {"1", "2"}, image_default, input_fn=input_fn
    )
    args.extract_images = image_choice == "1"

    # Check if there is an interrupted / token-paused session to resume
    if saved_states and args.pdf is None and not args.all:
        print("\nFound unfinished / paused conversion session(s):")
        for idx, (_, state) in enumerate(saved_states, start=1):
            src_name = Path(state.get("source", "unknown.pdf")).name
            status = state.get("status", "unknown")
            done = state.get("completed_batches", 0)
            total = state.get("total_batches", 0)
            next_p = state.get("next_page", "?")
            mode_str = state.get("mode", "translate")
            pages_str = state.get("selected_pages", "all")
            print(
                f"  [{idx}] {src_name} (mode={mode_str}, pages={pages_str}, "
                f"batches={done}/{total}, next page={next_p}, status={status})"
            )
        print("  [N] Start a new conversion")
        valid = {str(i) for i in range(1, len(saved_states) + 1)} | {"n", "N"}
        choice = _prompt_choice("Resume a saved session or start new?", valid, "1", input_fn=input_fn)
        if choice.lower() != "n":
            _, chosen_state = saved_states[int(choice) - 1]
            pdf_path = Path(chosen_state["source"])
            args.pdf = pdf_path
            args.mode = chosen_state.get("mode", "translate")
            args.target_lang = chosen_state.get("target_language", "German")
            args.model = chosen_state.get("model", args.model)
            args.batch_size = int(chosen_state.get("batch_size", args.batch_size))
            args.dpi = int(chosen_state.get("render_dpi", args.dpi))
            args.pages = chosen_state.get("selected_pages") or None
            args.extract_images = bool(chosen_state.get("extract_images", args.extract_images))
            args.use_softmask = bool(chosen_state.get("use_softmask", True))
            console_log(
                f"Resuming with saved image extraction setting: {'Yes' if args.extract_images else 'No'}"
            )
            args.resume = True
            args.force = False
            return [pdf_path], args

    # 1. Choose PDF source
    if args.pdf is None and not args.all:
        available_pdfs = sorted((ROOT / "pdf").glob("*.pdf"))
        print("\nSelect a PDF to process:")
        for idx, candidate in enumerate(available_pdfs, start=1):
            size_mb = candidate.stat().st_size / (1024 * 1024)
            try:
                with fitz.open(candidate) as doc:
                    pcount = f"{doc.page_count} pages"
            except Exception:
                pcount = "unknown pages"
            print(f"  [{idx}] {candidate.name} ({pcount}, {size_mb:.1f} MB)")
        if len(available_pdfs) > 1:
            print("  [A] Process all PDFs in pdf/")
        print("  [C] Enter a custom PDF file path")

        default_choice = "1" if available_pdfs else "C"
        while True:
            raw = input_fn(f"Your choice [{default_choice}]: ").strip() or default_choice
            if raw.lower() == "a" and len(available_pdfs) > 1:
                args.all = True
                pdf_paths = available_pdfs
                break
            if raw.lower() == "c":
                custom = input_fn("Enter path to PDF file: ").strip().strip('"')
                candidate_path = Path(custom)
                if candidate_path.is_file() and candidate_path.suffix.lower() == ".pdf":
                    args.pdf = candidate_path
                    pdf_paths = [candidate_path]
                    break
                print(f"  File not found or not a PDF: {custom}")
                continue
            if raw.isdigit() and 1 <= int(raw) <= len(available_pdfs):
                chosen = available_pdfs[int(raw) - 1]
                args.pdf = chosen
                pdf_paths = [chosen]
                break
            print("  Invalid selection, please try again.")
    elif args.all:
        pdf_paths = sorted((ROOT / "pdf").glob("*.pdf"))
    else:
        pdf_paths = [args.pdf]

    # 2. Choose Mode: Translate vs Convert only
    print("\nWhat would you like to do with the PDF?")
    print("  [1] Translate & Convert into Homebrewery V3 Markdown (e.g. English -> German)")
    print("  [2] Convert Only into Homebrewery V3 Markdown (keep original PDF language)")
    default_mode = "2" if getattr(args, "mode", None) == "convert" else "1"
    mode_choice = _prompt_choice("Select mode (1 or 2)", {"1", "2"}, default_mode, input_fn=input_fn)
    args.mode = "convert" if mode_choice == "2" else "translate"

    if args.mode == "translate":
        lang_default = getattr(args, "target_lang", "German") or "German"
        lang_input = input_fn(f"Target language for translation [{lang_default}]: ").strip()
        args.target_lang = lang_input or lang_default

    # 3. Choose Page Range
    if len(pdf_paths) == 1 and not args.pages:
        try:
            with fitz.open(pdf_paths[0]) as doc:
                total_pages = doc.page_count
        except Exception:
            total_pages = 0
        range_hint = f"1-{total_pages}" if total_pages else "all"
        while True:
            raw_pages = input_fn(f"\nPage range to process (e.g. 1-5, or Enter for all [{range_hint}]): ").strip()
            if not raw_pages or raw_pages.lower() == "all":
                args.pages = None
                break
            try:
                if total_pages:
                    parse_page_range(raw_pages, total_pages)
                args.pages = raw_pages
                break
            except argparse.ArgumentTypeError as err:
                print(f"  {err}")

    # 4. Check existing cache for selected PDF & ask about resume/force
    if len(pdf_paths) == 1 and not args.resume and not args.force:
        slug = safe_slug(pdf_paths[0].stem)
        cache_dir = MARKDOWN_DIR / ".cache" / slug
        pattern = "batch-convert-*.json" if args.mode == "convert" else "batch-*.json"
        cached_batches = [
            p for p in cache_dir.glob(pattern)
            if (args.mode == "convert" or not p.name.startswith("batch-convert-"))
        ] if cache_dir.is_dir() else []
        if cached_batches:
            print(f"\nFound {len(cached_batches)} cached batch(es) for {pdf_paths[0].name}:")
            print("  [1] Resume / reuse completed batches from cache (recommended)")
            print("  [2] Force regenerate all selected pages from scratch")
            cache_choice = _prompt_choice("Cache handling (1 or 2)", {"1", "2"}, "1", input_fn=input_fn)
            if cache_choice == "1":
                args.resume = True
            else:
                args.force = True
        else:
            # Default to resume=True so any interruption during this run can be seamlessly resumed
            args.resume = True

    # 5. Batch size & optional token budget
    raw_batch = input_fn(f"\nPages per AI request batch [{args.batch_size}]: ").strip()
    if raw_batch.isdigit() and int(raw_batch) >= 1:
        args.batch_size = int(raw_batch)

    raw_budget = input_fn("Optional max token budget before auto-pausing (Enter for unlimited): ").strip()
    if raw_budget.isdigit() and int(raw_budget) > 0:
        args.token_limit = int(raw_budget)

    print()
    return pdf_paths, args


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert or translate authorized PDF pages into Homebrewery V3 Markdown."
    )
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("pdf", nargs="?", type=Path, help="PDF file to convert")
    source.add_argument("--all", action="store_true", help="Convert every PDF in the workspace pdf/ folder")
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="Launch interactive console dialogs to choose PDF, mode, pages, and options",
    )
    parser.add_argument(
        "--mode",
        choices=("translate", "convert"),
        default=None,
        help="Operation mode: 'translate' (translate & format) or 'convert' (format only in original language)",
    )
    parser.add_argument(
        "--target-lang",
        default=os.getenv("TARGET_LANGUAGE", "German"),
        help="Target language when --mode=translate (default: German)",
    )
    parser.add_argument("--pages", help="One-based inclusive page range, for example 1-5")
    image_group = parser.add_mutually_exclusive_group()
    image_group.add_argument(
        "--extract-images", dest="extract_images", action="store_true", help="Extract embedded PDF artwork (default)"
    )
    image_group.add_argument(
        "--no-extract-images", dest="extract_images", action="store_false", help="Skip embedded artwork extraction"
    )
    parser.set_defaults(extract_images=None)
    mask_group = parser.add_mutually_exclusive_group()
    mask_group.add_argument("--softmask-transparency", dest="use_softmask", action="store_true")
    mask_group.add_argument("--no-softmask-transparency", dest="use_softmask", action="store_false")
    parser.set_defaults(use_softmask=True)
    parser.add_argument("--batch-size", type=int, default=int(os.getenv("BATCH_SIZE", "3")))
    parser.add_argument(
        "--provider",
        choices=tuple(PROVIDER_CLASSES) + ("google", "anthropic"),
        default=None,
        help="AI provider whose default model to use when --model is not given (default: LLM_PROVIDER or gemini)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model ID, e.g. gemini-3.5-flash-lite or claude-opus-5-5; the provider follows from the model name",
    )
    parser.add_argument(
        "--prompt-style",
        choices=tuple(PROMPT_PROFILES),
        default=DEFAULT_PROMPT_PROFILE,
        help="PDF layout/content prompt profile (default: generic)",
    )
    parser.add_argument("--dpi", type=int, default=int(os.getenv("RENDER_DPI", "140")))
    parser.add_argument(
        "--template",
        choices=tuple(list_templates()) + ("erebor",),
        default=None,
        help="Shared CSS template referenced by Homebrewery metadata",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the web user interface for selecting PDFs, page ranges, templates, and monitoring progress",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("CONVERTER_UI_PORT", "8050")),
        help="Port for the web UI when --ui is used (default: 8050)",
    )
    parser.add_argument(
        "--token-limit",
        type=int,
        default=int(os.getenv("TOKEN_LIMIT", "0")),
        help="Optional cumulative token limit; pauses and saves state when reached",
    )
    parser.add_argument("--resume", action="store_true", help="Reuse completed batches from a matching prior run")
    parser.add_argument("--force", action="store_true", help="Ignore cached batches and regenerate selected pages")
    return parser


def main(argv: list[str] | None = None, input_fn: Callable[[str], str] = input) -> int:
    load_dotenv(ROOT / ".env")
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.resume and args.force:
        parser.error("--resume and --force cannot be used together.")
    if args.batch_size < 1 or not 36 <= args.dpi <= 300:
        parser.error("--batch-size must be positive and --dpi must be between 36 and 300.")

    if getattr(args, "ui", False):
        from .webapp import run_web_ui

        run_web_ui(port=args.port)
        return 0

    # Launch interactive console wizard if requested or when no PDF / --all flag was supplied
    use_wizard = args.interactive or (args.pdf is None and not args.all)
    if use_wizard:
        if not args.interactive and argv is not None and len(argv) > 0:
            # Non-empty CLI argv without a PDF or --interactive should report parser error
            parser.error("one of the arguments pdf --all --interactive/-i is required")
        pdf_paths, args = run_interactive_wizard(args, input_fn=input_fn)
    elif args.all:
        pdf_paths = sorted((ROOT / "pdf").glob("*.pdf"))
        if not pdf_paths:
            parser.error("No PDF files found in the workspace pdf/ folder.")
    else:
        pdf_paths = [args.pdf]

    if args.mode is None:
        args.mode = "translate"

    if args.model:
        model = normalize_model_name(args.model)
    else:
        model = default_model_for_provider(normalize_provider_id(args.provider) if args.provider else None)
    if args.provider and provider_id_for_model(model) != normalize_provider_id(args.provider):
        parser.error(f"--model {model} does not belong to provider {args.provider}.")
    credentials_error = missing_credentials_message(model)
    if credentials_error:
        parser.error(credentials_error)

    batch_size = args.batch_size
    dpi = args.dpi
    client = ProviderRouter()
    retry_policy = ModelRetryPolicy()
    result = 0
    for pdf_path in pdf_paths:
        try:
            code = process_pdf(pdf_path, args, client, model, batch_size, dpi, retry_policy=retry_policy)
            result = max(result, code)
            if code == EXIT_TOKEN_LIMIT_PAUSED:
                break
        except Exception as error:
            console_log(f"Conversion failed for {pdf_path}: {error}", level="ERROR", stream=sys.stderr)
            result = 1
    client.close()
    return result
