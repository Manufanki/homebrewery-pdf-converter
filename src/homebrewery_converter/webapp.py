from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pymupdf as fitz
from dotenv import load_dotenv

from .cli import (
    EXIT_CANCELLED,
    EXIT_TOKEN_LIMIT_PAUSED,
    MARKDOWN_DIR,
    ROOT,
    _find_saved_states,
    console_log,
    process_pdf,
    atomic_write,
    extract_artwork_pdf,
)
from .converter import normalize_model_name
from .providers import ProviderRouter, default_model_for_provider, default_provider_id, list_providers, missing_credentials_message, provider_id_for_model
from .prompts import DEFAULT_PROMPT_PROFILE, get_prompt_profile, list_prompt_profiles
from .templates import build_frontmatter, list_templates, template_id as resolve_template_id
from .postprocess import validate_homebrewery_format


def _encode_homebrewery_id(filename: str) -> str:
    raw = base64.urlsafe_b64encode(filename.encode("utf-8")).decode("ascii")
    return raw.rstrip("=")


def homebrewery_url() -> str:
    return os.getenv("HOMEBREWERY_URL", "http://localhost:8000").rstrip("/")


def restart_homebrewery() -> None:
  url = homebrewery_url()
  parsed = urlparse(url)
  if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
    raise ValueError("Only a local Homebrewery server can be restarted.")
  request = Request(f"{url}/api/restart", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
  with urlopen(request, timeout=10) as response:
    if not json.load(response).get("ok"):
      raise ValueError("Homebrewery did not accept the restart.")


def validate_markdown_file(path: Path) -> dict[str, Any]:
  original = path.read_text(encoding="utf-8")
  result = validate_homebrewery_format(original, path.parent, repair=True)
  if result.text != original:
    atomic_write(path, result.text)
  return {"ok": not result.errors, "fixes": result.fixes, "errors": result.errors}


def list_pdf_catalog(pdf_dir: Path | None = None) -> list[dict[str, Any]]:
    target_dir = pdf_dir or (ROOT / "pdf")
    if not target_dir.is_dir():
        return []
    catalog: list[dict[str, Any]] = []
    for candidate in sorted(target_dir.glob("*.pdf")):
        size_mb = round(candidate.stat().st_size / (1024 * 1024), 2)
        try:
            with fitz.open(candidate) as doc:
                pages = doc.page_count
        except Exception:
            pages = 0
        catalog.append(
            {
                "name": candidate.name,
                "path": str(candidate.resolve()),
                "pages": pages,
                "size_mb": size_mb,
            }
        )
    return catalog


def list_markdown_outputs(md_dir: Path | None = None) -> list[dict[str, Any]]:
    target_dir = md_dir or MARKDOWN_DIR
    if not target_dir.is_dir():
        return []
    outputs: list[dict[str, Any]] = []
    for md_file in sorted(target_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True):
        edit_id = _encode_homebrewery_id(md_file.name)
        text = md_file.read_text(encoding="utf-8", errors="replace")
        has_erebor = "--Erebor_Crimson" in text or "styleTemplate: 'adventures-in-middleearth'" in text or "styleTemplate: adventures-in-middleearth" in text
        outputs.append(
            {
                "name": md_file.name,
                "size_kb": round(md_file.stat().st_size / 1024, 1),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(md_file.stat().st_mtime)),
                "edit_url": f"{homebrewery_url()}/edit/{edit_id}",
                "share_url": f"{homebrewery_url()}/share/{edit_id}",
                "has_erebor_theme": has_erebor,
            }
        )
    return outputs


def apply_template_to_markdown_file(md_path: Path, template_id: str = "erebor") -> None:
  selected = resolve_template_id(template_id)
  source = md_path.read_text(encoding="utf-8").replace("\r\n", "\n")
  frontmatter = build_frontmatter(md_path.stem, template=selected)
  if source.startswith("```metadata\n"):
    header, separator, body = source.partition("\n```\n\n")
    if not separator:
      raise ValueError("Unclosed Markdown metadata block.")
    lines = [line for line in header.splitlines()[1:] if not line.startswith("styleTemplate:")]
    lines.append(f"styleTemplate: '{selected}'")
    frontmatter = "```metadata\n" + "\n".join(lines) + "\n```\n\n"
    source = body
  if source.startswith("```css\n"):
    header, separator, source = source.partition("\n```\n\n")
    if not separator:
      raise ValueError("Unclosed Markdown CSS block.")
  atomic_write(md_path, frontmatter + source)


class ConversionJobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel_requested = False
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "pdf_name": "",
            "mode": "translate",
            "template": "adventures-in-middleearth",
            "prompt_style": DEFAULT_PROMPT_PROFILE,
            "model": default_model_for_provider(),
            "completed_batches": 0,
            "total_batches": 0,
            "percent": 0,
            "current_pages": "",
            "input_tokens": 0,
            "output_tokens": 0,
            "model_usage": {},
            "output_file": "",
            "edit_url": "",
            "last_error": "",
            "job_type": "conversion",
            "asset_directory": "",
            "artwork_count": 0,
            "logs": [],
        }

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(
                self._state,
                logs=list(self._state["logs"][-200:]),
                model_usage={name: dict(usage) for name, usage in self._state["model_usage"].items()},
            )

    def request_cancel(self) -> bool:
        with self._lock:
            if not self._state["running"]:
                return False
            self._cancel_requested = True
            self._state["status"] = "pausing"
            return True

    def is_cancel_requested(self) -> bool:
        with self._lock:
            return self._cancel_requested

    def _on_progress(self, event: dict[str, Any]) -> None:
        with self._lock:
            evt_type = event.get("type")
            if evt_type == "log":
                timestamp = time.strftime("%H:%M:%S")
                lvl = event.get("level", "INFO")
                msg = event.get("message", "")
                self._state["logs"].append(f"[{timestamp}] [{lvl}] {msg}")
                if len(self._state["logs"]) > 300:
                    self._state["logs"] = self._state["logs"][-300:]
            elif evt_type == "progress":
                done = int(event.get("completed_batches", self._state["completed_batches"]))
                total = int(event.get("total_batches", self._state["total_batches"]))
                pct = round((done / total) * 100) if total > 0 else 0
                self._state["completed_batches"] = done
                self._state["total_batches"] = total
                self._state["percent"] = pct
                self._state["status"] = event.get("status", self._state["status"])
                if "current_pages" in event:
                    self._state["current_pages"] = event["current_pages"]
                for key in ("input_tokens", "output_tokens"):
                  if key in event:
                    self._state[key] = event[key]
                if "model_usage" in event:
                    self._state["model_usage"] = {
                        name: dict(usage) for name, usage in event["model_usage"].items()
                    }
                if "model" in event:
                  self._state["model"] = event["model"]
                if "message" in event:
                  self._state["last_error"] = event["message"]
                elif event.get("status") in {"translating", "completed"}:
                  self._state["last_error"] = ""
                for key in ("asset_directory", "artwork_count"):
                  if key in event:
                    self._state[key] = event[key]
                if event.get("output_file"):
                    out_name = event["output_file"]
                    self._state["output_file"] = out_name
                    self._state["edit_url"] = f"{homebrewery_url()}/edit/{_encode_homebrewery_id(out_name)}"

    def start_job(self, payload: dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            if self._state["running"]:
                return False, "A conversion job is already running."

            load_dotenv(ROOT / ".env")
            job_type = str(payload.get("job_type", "conversion"))
            if job_type not in {"conversion", "artwork"}:
              return False, "Invalid job type."

            pdf_name = str(payload.get("pdf", "")).strip()
            pdf_path = Path(pdf_name)
            if not pdf_path.is_Absolute() if hasattr(pdf_path, "is_Absolute") else not pdf_path.is_absolute():
                pdf_path = ROOT / "pdf" / pdf_name
            if not pdf_path.is_file():
                return False, f"PDF file not found: {pdf_name}"

            mode = str(payload.get("mode", "translate") or "translate")
            target_lang = str(payload.get("target_lang", "German") or "German")
            try:
              prompt_profile = get_prompt_profile(payload.get("prompt_style", DEFAULT_PROMPT_PROFILE))
            except (TypeError, ValueError) as error:
              return False, str(error)
            pages = str(payload.get("pages", "") or "").strip() or None
            batch_size = max(1, int(payload.get("batch_size", 3) or 3))
            dpi = max(72, min(300, int(payload.get("dpi", 140) or 140)))
            raw_model = str(payload.get("model") or default_model_for_provider()).strip()
            model = normalize_model_name(raw_model)
            if job_type == "conversion":
                credentials_error = missing_credentials_message(model)
                if credentials_error:
                    return False, credentials_error
            template = str(payload.get("template", "adventures-in-middleearth") or "adventures-in-middleearth").strip()
            extract_images = bool(payload.get("extract_images", True))
            use_softmask = bool(payload.get("use_softmask", True))
            cache_mode = str(payload.get("cache_mode", "resume") or "resume")
            token_limit = max(0, int(payload.get("token_limit", 0) or 0))

            self._cancel_requested = False
            self._state.update(
                {
                    "running": True,
                    "status": "starting",
                    "pdf_name": pdf_path.name,
                    "mode": mode,
                    "template": template,
                    "prompt_style": prompt_profile.id,
                    "model": model,
                    "completed_batches": 0,
                    "total_batches": 0,
                    "percent": 0,
                    "current_pages": pages or "all",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "model_usage": {},
                    "output_file": "",
                    "edit_url": "",
                    "last_error": "",
                    "logs": [],
                    "job_type": job_type,
                    "asset_directory": "",
                    "artwork_count": 0,
                }
            )

            args = argparse.Namespace(
                pdf=pdf_path,
                all=False,
                interactive=False,
                mode=mode,
                target_lang=target_lang,
                prompt_style=prompt_profile.id,
                pages=pages,
                extract_images=extract_images,
                use_softmask=use_softmask,
                batch_size=batch_size,
                model=model,
                dpi=dpi,
                template=template if template != "none" else None,
                token_limit=token_limit,
                resume=(cache_mode == "resume"),
                force=(cache_mode == "force"),
            )

            def worker() -> None:
                try:
                    if job_type == "artwork":
                        code = extract_artwork_pdf(pdf_path, args, self._on_progress, self.is_cancel_requested)
                    else:
                        client = ProviderRouter()
                        try:
                            code = process_pdf(
                                pdf_path, args, client, model, batch_size, dpi,
                                progress_callback=self._on_progress, cancel_check=self.is_cancel_requested,
                            )
                        finally:
                            client.close()
                    with self._lock:
                        self._state["running"] = False
                        if code == 0:
                            self._state["status"] = "completed"
                            self._state["percent"] = 100
                        elif code == EXIT_TOKEN_LIMIT_PAUSED:
                          if not self._state["status"].startswith("paused_"):
                            self._state["status"] = "paused_quota"
                        elif code == EXIT_CANCELLED:
                            self._state["status"] = "paused_user"
                        else:
                            self._state["status"] = "completed_with_warnings"
                            self._state["percent"] = 100
                except Exception as exc:
                    with self._lock:
                        self._state["running"] = False
                        self._state["status"] = "failed"
                        self._state["last_error"] = str(exc)
                        timestamp = time.strftime("%H:%M:%S")
                        self._state["logs"].append(f"[{timestamp}] [ERROR] {exc}")

            self._thread = threading.Thread(target=worker, daemon=True)
            self._thread.start()
            return True, "Conversion started."


JOB_MANAGER = ConversionJobManager()


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Erebor & D&D PDF → German Homebrewery Studio</title>
<style>
  :root {
    --bg-dark: #1A1612;
    --parchment: #F4EFE3;
    --parchment-card: #EDE5D2;
    --parchment-input: #FAF6EC;
    --crimson: #A51E22;
    --crimson-dark: #7A1417;
    --gold: #9E8A63;
    --gold-light: #C8B58B;
    --ink: #231F20;
    --ink-muted: #5C4E38;
    --green: #1E6B3A;
    --amber: #B26B00;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: radial-gradient(circle at top, #2C241D 0%, #14110E 100%);
    color: var(--ink);
    font-family: 'Georgia', 'Book Antiqua', serif;
    min-height: 100vh;
  }
  header {
    background: linear-gradient(90deg, #1E1813 0%, #2D1F18 50%, #1E1813 100%);
    border-bottom: 2px solid var(--gold);
    padding: 18px 32px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    color: var(--parchment);
    box-shadow: 0 4px 16px rgba(0,0,0,0.45);
  }
  header h1 {
    margin: 0;
    font-size: 1.5rem;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    color: #F4EFE3;
  }
  header h1 span {
    color: #E05256;
  }
  header .subtitle {
    font-size: 0.88rem;
    color: var(--gold-light);
    margin-top: 4px;
  }
  .header-links a {
    display: inline-block;
    text-decoration: none;
    background: var(--crimson);
    color: #FFF;
    padding: 9px 16px;
    border-radius: 4px;
    border: 1px solid var(--gold);
    font-weight: bold;
    font-size: 0.9rem;
    transition: background 0.15s;
  }
  .header-links a:hover {
    background: var(--crimson-dark);
  }
  .header-links { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .header-links button {
    background: transparent;
    color: #E8DFCA;
    padding: 9px 14px;
    border-radius: 4px;
    border: 1px solid var(--gold);
    font-family: inherit;
    font-weight: bold;
    font-size: 0.9rem;
    cursor: pointer;
  }
  .header-links button:hover { background: rgba(255, 255, 255, 0.08); }
  .header-links button:disabled { opacity: 0.6; cursor: wait; }
  .hint.warn { color: var(--crimson); font-weight: bold; }
  .form-notice { display: none; margin-top: 12px; padding: 10px 12px; border-radius: 3px; font-size: 0.88rem; line-height: 1.4; white-space: pre-wrap; }
  .form-notice.error { display: block; background: #F6DEDA; border: 1px solid var(--crimson); color: #5A1410; }
  .form-notice.info { display: block; background: #EFE4C8; border: 1px solid var(--amber); color: var(--ink); }
  details.advanced { margin: 4px 0 10px; }
  details.advanced summary { cursor: pointer; font-weight: bold; font-size: 0.86rem; color: var(--ink-muted); margin-bottom: 10px; }
  select:disabled, input:disabled { opacity: 0.55; }
  .empty-state { font-size: 0.85rem; color: var(--crimson); font-weight: bold; }
  .container {
    max-width: 1320px;
    margin: 24px auto;
    padding: 0 20px;
    display: grid;
    grid-template-columns: 440px 1fr;
    gap: 24px;
  }
  @media (max-width: 980px) {
    .container { grid-template-columns: 1fr; }
  }
  .card {
    min-width: 0;
    background: var(--parchment);
    border: 2px solid var(--gold);
    border-radius: 4px;
    box-shadow: inset 0 0 0 2px #F9F6EE, 0 8px 24px rgba(0,0,0,0.4);
    padding: 20px 22px;
  }
  .card h2 {
    margin: 0 0 14px 0;
    color: var(--crimson);
    font-size: 1.18rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    border-bottom: 1.5px solid var(--gold);
    padding-bottom: 6px;
  }
  .form-group {
    margin-bottom: 14px;
  }
  .form-row {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: 12px;
  }
  label {
    display: block;
    font-weight: bold;
    font-size: 0.86rem;
    color: var(--ink);
    margin-bottom: 5px;
    text-transform: uppercase;
    letter-spacing: 0.02em;
  }
  select, input[type="text"], input[type="number"] {
    width: 100%;
    padding: 8px 10px;
    background: var(--parchment-input);
    border: 1px solid var(--gold);
    border-radius: 3px;
    font-family: inherit;
    font-size: 0.95rem;
    color: var(--ink);
  }
  .hint {
    font-size: 0.78rem;
    color: var(--ink-muted);
    margin-top: 3px;
  }
  .quick-pages {
    display: flex;
    gap: 6px;
    margin-top: 6px;
    flex-wrap: wrap;
  }
  .quick-pages button {
    background: var(--parchment-card);
    border: 1px solid var(--gold);
    color: var(--ink);
    font-size: 0.75rem;
    padding: 3px 8px;
    border-radius: 3px;
    cursor: pointer;
  }
  .quick-pages button:hover {
    background: var(--gold-light);
  }
  .checkbox-row {
    display: flex;
    align-items: center;
    gap: 8px;
    margin: 12px 0;
    font-size: 0.92rem;
  }
  .btn-row {
    display: flex;
    gap: 10px;
    margin-top: 16px;
  }
  .btn-primary {
    flex: 1;
    background: var(--crimson);
    color: #FFF;
    border: 1px solid #590D10;
    padding: 11px 16px;
    font-size: 0.98rem;
    font-weight: bold;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    border-radius: 3px;
    cursor: pointer;
  }
  .btn-primary:hover:not(:disabled) {
    background: var(--crimson-dark);
  }
  .btn-primary:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  .btn-secondary {
    background: var(--parchment-card);
    color: var(--ink);
    border: 1px solid var(--gold);
    padding: 10px 14px;
    font-weight: bold;
    border-radius: 3px;
    cursor: pointer;
  }
  .btn-secondary:hover:not(:disabled) {
    background: var(--gold-light);
  }
  .progress-box {
    background: var(--parchment-card);
    border: 1.5px solid var(--gold);
    padding: 16px;
    border-radius: 4px;
    margin-bottom: 18px;
  }
  .progress-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 8px;
    font-weight: bold;
  }
  .status-badge {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 12px;
    font-size: 0.78rem;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    background: #D9D0BE;
    color: var(--ink);
  }
  .status-badge.running { background: var(--crimson); color: #FFF; }
  .status-badge.completed { background: var(--green); color: #FFF; }
  .status-badge.paused { background: var(--amber); color: #FFF; }
  .progress-bar-outer {
    width: 100%;
    height: 22px;
    background: #D8CEB8;
    border: 1px solid var(--gold);
    border-radius: 3px;
    overflow: hidden;
    position: relative;
  }
  .progress-bar-inner {
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, #7A1417 0%, #A51E22 50%, #C83A3E 100%);
    transition: width 0.35s ease;
  }
  .progress-bar-label {
    position: absolute;
    inset: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 0.8rem;
    font-weight: bold;
    color: var(--ink);
    text-shadow: 0 0 4px rgba(255,255,255,0.8);
  }
  .metrics-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 10px;
    margin-top: 12px;
    font-size: 0.84rem;
  }
  .token-metric {
    appearance: none;
    width: 100%;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }
  .token-metric:hover { border-color: var(--crimson); }
  .token-metric:focus-visible { outline: 2px solid var(--crimson); outline-offset: 2px; }
  .metric-cost { color: var(--ink-muted); font-size: 0.72rem; margin-top: 3px; }
  .token-cost-dialog {
    width: min(940px, calc(100vw - 24px));
    max-height: min(82vh, 760px);
    padding: 18px;
    color: var(--ink);
    background: var(--parchment);
    border: 1px solid var(--gold);
    border-radius: 4px;
  }
  .token-cost-dialog::backdrop { background: rgba(18, 14, 11, 0.62); }
  .token-cost-dialog-header { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
  .token-cost-dialog-header h2 { margin: 0; font-size: 1.15rem; }
  .token-cost-dialog .close-button { border: 1px solid var(--gold); border-radius: 3px; padding: 5px 10px; cursor: pointer; }
  .token-cost-table-wrap { overflow-x: auto; margin: 14px 0; }
  .token-cost-table { width: 100%; border-collapse: collapse; white-space: nowrap; }
  .token-cost-table th, .token-cost-table td { border-bottom: 1px solid var(--gold); padding: 7px 9px; text-align: right; }
  .token-cost-table th:first-child, .token-cost-table td:first-child { text-align: left; }
  .token-cost-table thead { color: var(--crimson); }
  .token-cost-table tfoot { font-weight: bold; }
  .token-cost-note { color: var(--ink-muted); font-size: 0.82rem; line-height: 1.45; }
  .token-cost-note a { color: var(--crimson); }
  .metric-card {
    background: var(--parchment);
    border: 1px solid var(--gold);
    padding: 8px 10px;
    border-radius: 3px;
  }
  .metric-card .k {
    color: var(--ink-muted);
    font-size: 0.74rem;
    text-transform: uppercase;
  }
  .metric-card .v {
    font-weight: bold;
    font-size: 0.96rem;
    margin-top: 2px;
  }
  .log-console {
    background: #181410;
    color: #E8DFCA;
    font-family: 'Consolas', 'Courier New', monospace;
    font-size: 0.82rem;
    line-height: 1.45;
    height: 270px;
    overflow-y: auto;
    padding: 12px;
    border: 1.5px solid var(--gold);
    border-radius: 3px;
    white-space: pre-wrap;
  }
  #artworkResult { overflow-wrap: anywhere; margin-top: 8px; }
  @media (max-width: 540px) {
    header { padding: 12px; flex-wrap: wrap; gap: 12px; }
    .container { padding: 0 10px; grid-template-columns: minmax(0, 1fr); }
    .form-row { grid-template-columns: 1fr; }
    .metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .btn-row { flex-wrap: wrap; }
    .files-table { table-layout: fixed; }
    .files-table th, .files-table td { overflow-wrap: anywhere; }
    .files-table .action-link, .files-table .action-btn { max-width: 100%; overflow-wrap: anywhere; }
    .progress-header { flex-wrap: wrap; gap: 6px; overflow-wrap: anywhere; }
  }
  .files-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.88rem;
    margin-top: 8px;
  }
  .files-table th {
    text-align: left;
    color: var(--crimson);
    border-bottom: 1.5px solid var(--gold);
    padding: 6px 8px;
    text-transform: uppercase;
    font-size: 0.78rem;
  }
  .files-table td {
    padding: 7px 8px;
    border-bottom: 1px solid #DED4BE;
  }
  .files-table tr:nth-child(odd) td {
    background: rgba(214, 201, 174, 0.35);
  }
  .action-link {
    display: inline-block;
    text-decoration: none;
    background: var(--crimson);
    color: #FFF;
    padding: 4px 9px;
    border-radius: 3px;
    font-size: 0.78rem;
    font-weight: bold;
    margin-right: 4px;
  }
  .action-btn {
    background: var(--parchment-card);
    border: 1px solid var(--gold);
    color: var(--ink);
    padding: 4px 8px;
    border-radius: 3px;
    font-size: 0.76rem;
    cursor: pointer;
  }
  .action-btn:hover {
    background: var(--gold-light);
  }
  .saved-banner {
    background: #EFE4C8;
    border: 1px solid var(--amber);
    padding: 10px 12px;
    border-radius: 3px;
    margin-bottom: 14px;
    font-size: 0.85rem;
  }
</style>
</head>
<body>
<header>
  <div>
    <h1><span>Erebor</span> &amp; D&amp;D PDF Translator Studio</h1>
    <div class="subtitle">English → German D&amp;D 5e / Adventures in Middle-earth Converter &bull; Homebrewery V3</div>
  </div>
  <div class="header-links">
    <a href="http://localhost:8000/files" target="_blank" rel="noopener">Open Local Homebrewery Server (:8000)</a>
    <button type="button" id="restartButton" onclick="restartStudio()">Restart Studio &amp; Homebrewery</button>
  </div>
</header>

<div class="container">
  <!-- Left Column: Configuration & Job Launcher -->
  <div class="card">
    <h2>1. Select PDF &amp; Page Range</h2>
    <div id="savedSessionsBox"></div>

    <div class="form-group">
      <label for="pdfSelect" style="display:flex;justify-content:space-between;align-items:center;">Source PDF Book
        <button type="button" class="action-btn" onclick="reloadCatalog()" title="Re-read the pdf/ folder, .env keys and templates" style="text-transform:none;">Reload</button>
      </label>
      <select id="pdfSelect"></select>
      <div class="hint" id="pdfMetaHint">Select a PDF from the workspace pdf/ folder.</div>
    </div>

    <div class="form-row">
      <div class="form-group">
        <label for="startPage">From Page</label>
        <input type="number" id="startPage" min="1" value="1" />
      </div>
      <div class="form-group">
        <label for="endPage">To Page</label>
        <input type="number" id="endPage" min="1" value="5" />
      </div>
    </div>
    <div class="quick-pages">
      <button type="button" onclick="setQuickPages(1, 5)">Pages 1–5 (Pilot)</button>
      <button type="button" onclick="setQuickPages(1, 15)">Pages 1–15</button>
      <button type="button" onclick="setAllPages()">All Pages</button>
    </div>

    <h2 style="margin-top:20px;">2. Output</h2>
    <div class="form-row">
      <div class="form-group">
        <label for="modeSelect">Operation Mode</label>
        <select id="modeSelect" onchange="updateModeControls(); saveFormSettings();">
          <option value="translate">Translate &amp; convert</option>
          <option value="convert">Convert only (keep language)</option>
        </select>
      </div>
      <div class="form-group">
        <label for="targetLang">Target Language</label>
        <input type="text" id="targetLang" value="German" onchange="saveFormSettings()" />
      </div>
    </div>

    <div class="form-group">
      <label for="promptStyleSelect">Prompt Style</label>
      <select id="promptStyleSelect" onchange="saveFormSettings()">
        <option value="generic" selected>Generic PDF</option>
      </select>
      <div class="hint">Controls PDF content and layout interpretation; separate from visual CSS.</div>
    </div>

    <div class="form-group">
      <label for="templateSelect">Visual Design Template</label>
      <select id="templateSelect" onchange="saveFormSettings()">
        <option value="adventures-in-middleearth">Adventures in Middleearth</option>
        <option value="phb">Standard D&amp;D 5e PHB</option>
      </select>
      <div class="hint">Shared CSS template</div>
    </div>

    <h2 style="margin-top:20px;">3. AI Model</h2>
    <div class="form-row">
      <div class="form-group">
        <label for="providerSelect">AI Provider</label>
        <select id="providerSelect" onchange="renderModelOptions(); saveFormSettings();">
          <option value="gemini">Google Gemini</option>
        </select>
      </div>
      <div class="form-group">
        <label for="modelSelect">Primary Model</label>
        <select id="modelSelect" onchange="saveFormSettings()">
          <option value="gemini-3.5-flash-lite">Gemini 3.5 Flash Lite</option>
        </select>
      </div>
    </div>
    <div class="hint" id="providerHint" style="margin:-8px 0 12px;">API key from .env</div>

    <details class="advanced">
      <summary>Advanced: batch size &amp; snapshot resolution</summary>
      <div class="form-row">
        <div class="form-group">
          <label for="batchSize">Pages per Batch</label>
          <input type="number" id="batchSize" min="1" max="10" value="3" onchange="saveFormSettings()" />
          <div class="hint">Fewer pages per request: smaller, safer answers.</div>
        </div>
        <div class="form-group">
          <label for="dpiInput">Snapshot DPI</label>
          <input type="number" id="dpiInput" min="72" max="300" value="140" onchange="saveFormSettings()" />
          <div class="hint">Higher DPI: sharper page images, more input tokens.</div>
        </div>
      </div>
    </details>

    <h2 style="margin-top:20px;">4. Artwork</h2>
    <div class="checkbox-row">
      <input type="checkbox" id="extractImages" checked onchange="saveFormSettings()" />
      <label for="extractImages" style="margin:0;text-transform:none;">Include artwork in conversion</label>
    </div>
    <div class="checkbox-row">
      <input type="checkbox" id="useSoftmask" checked onchange="saveFormSettings()" />
      <label for="useSoftmask" style="margin:0;text-transform:none;">Soft-mask transparency</label>
    </div>
    <div class="btn-row">
      <button class="btn-secondary" id="extractArtworkBtn" onclick="startConversion('artwork')">Extract Artworks</button>
    </div>

    <div class="checkbox-row" style="margin-top:14px;">
      <input type="checkbox" id="forceConversion" />
      <label for="forceConversion" style="margin:0;text-transform:none;" title="Ignore cached batches and regenerate selected pages; additional API usage may apply.">Regenerate already converted pages (costs API usage again)</label>
    </div>
    <div class="btn-row">
      <button class="btn-primary" id="startBtn" onclick="toggleConversion()" style="flex:1;">Start Conversion</button>
    </div>
    <div class="form-notice" id="formNotice" role="alert"></div>
  </div>

  <!-- Right Column: Live Progress Bar, Telemetry & Generated Brews -->
  <div>
    <div class="card" style="margin-bottom:24px;">
      <h2>Live Conversion Progress</h2>
      <div class="progress-box">
        <div class="progress-header">
          <span id="jobTitle">Ready to convert</span>
          <span class="status-badge" id="statusBadge">IDLE</span>
        </div>
        <div class="progress-bar-outer">
          <div class="progress-bar-inner" id="progressBar"></div>
          <div class="progress-bar-label" id="progressLabel">0% (0 / 0 batches)</div>
        </div>
        <div class="metrics-grid">
          <div class="metric-card">
            <div class="k">Current Pages</div>
            <div class="v" id="metricPages">—</div>
          </div>
          <div class="metric-card">
            <div class="k">Batches Done</div>
            <div class="v" id="metricBatches">0 / 0</div>
          </div>
          <button type="button" class="metric-card token-metric" id="inputTokenCard" aria-haspopup="dialog" aria-controls="tokenCostDialog" aria-label="Input token usage and estimated cost; open model breakdown">
            <div class="k">Input Tokens</div>
            <div class="v" id="metricInputTokens">0</div>
            <div class="metric-cost" id="metricInputCost">Est. $0.000000 USD</div>
          </button>
          <button type="button" class="metric-card token-metric" id="outputTokenCard" aria-haspopup="dialog" aria-controls="tokenCostDialog" aria-label="Output token usage and estimated cost; open model breakdown">
            <div class="k">Output Tokens</div>
            <div class="v" id="metricOutputTokens">0</div>
            <div class="metric-cost" id="metricOutputCost">Est. $0.000000 USD</div>
          </button>
          <div class="metric-card">
            <div class="k">Preview in Homebrewery</div>
            <div class="v" id="metricLink">—</div>
          </div>
        </div>
      </div>

      <dialog class="token-cost-dialog" id="tokenCostDialog" aria-labelledby="tokenCostTitle">
        <div class="token-cost-dialog-header">
          <h2 id="tokenCostTitle">Token and Cost Breakdown</h2>
          <button type="button" class="close-button" id="closeTokenCostDialog">Close</button>
        </div>
        <div class="token-cost-table-wrap">
          <table class="token-cost-table">
            <thead>
              <tr><th>Model</th><th>Input tokens</th><th>Cached input</th><th>Uncached input cost</th><th>Cached input cost</th><th>Output tokens</th><th>Output cost</th><th>Total cost</th></tr>
            </thead>
            <tbody id="tokenCostRows"></tbody>
            <tfoot>
              <tr><th>Total</th><td id="tokenCostInputTokens">0</td><td id="tokenCostCachedTokens">0</td><td id="tokenCostInputUsd">$0.000000</td><td id="tokenCostCachedUsd">$0.000000</td><td id="tokenCostOutputTokens">0</td><td id="tokenCostOutputUsd">$0.000000</td><td id="tokenCostTotalUsd">$0.000000</td></tr>
            </tfoot>
          </table>
        </div>
        <p class="token-cost-note">Estimates use each provider's standard list prices in USD (Gemini: November 11, 2026; Claude: December 6, 2026). Cached input is billed at the model's cached-token rate. For older batches without cached-token metadata, the estimate assumes those input tokens were uncached and may overstate cost. Claude prompt-cache writes are counted at the normal input rate, although they are billed at 1.25x, so Claude estimates can be slightly low. Free-tier eligibility, discounts, and account-specific billing can also change actual charges.</p>
        <p class="token-cost-note"><a href="https://aistudio.google.com/docs/pricing" target="_blank" rel="noopener noreferrer">Google Gemini API pricing</a> · <a href="https://platform.claude.com/docs/en/about-claude/pricing" target="_blank" rel="noopener noreferrer">Anthropic Claude API pricing</a></p>
      </dialog>

      <label>Live Pipeline &amp; Auto-Fallback Log</label>
      <div class="log-console" id="logConsole">Waiting for conversion job...</div>
      <div id="artworkResult" role="status"></div>
    </div>

    <div class="card">
      <h2>Generated Homebrewery Markdown Files</h2>
      <table class="files-table">
        <thead>
          <tr>
            <th>Markdown File</th>
            <th>Style</th>
            <th>Size</th>
            <th>Updated</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody id="filesTableBody"></tbody>
      </table>
    </div>
  </div>
</div>

<script>
let pdfCatalog = [];
let modelsLoaded = false;
let providerCatalog = [];
const SETTINGS_KEY = 'converterStudio.formSettings.v1';
const SETTING_FIELDS = {
  pdfSelect: 'value', modeSelect: 'value', targetLang: 'value', promptStyleSelect: 'value',
  templateSelect: 'value', providerSelect: 'value', modelSelect: 'value', batchSize: 'value',
  dpiInput: 'value', extractImages: 'checked', useSoftmask: 'checked',
};

function notify(message, kind = 'error') {
  const box = document.getElementById('formNotice');
  box.textContent = message || '';
  box.className = message ? `form-notice ${kind}` : 'form-notice';
}

function loadFormSettings() {
  try {
    if (typeof localStorage === 'undefined') return {};
    return JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}') || {};
  } catch (error) { return {}; }
}

function saveFormSettings() {
  try {
    if (typeof localStorage === 'undefined' || !modelsLoaded) return;
    const settings = {};
    for (const [id, prop] of Object.entries(SETTING_FIELDS)) settings[id] = document.getElementById(id)[prop];
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
  } catch (error) { /* storage unavailable: settings are simply not remembered */ }
}

function applySetting(settings, id) {
  if (!(id in settings)) return;
  const el = document.getElementById(id);
  const prop = SETTING_FIELDS[id];
  if (prop === 'checked') { el.checked = Boolean(settings[id]); return; }
  if (el.options && ![...el.options].some(o => o.value === settings[id])) return;
  el.value = settings[id];
}

function updateModeControls() {
  const convertOnly = document.getElementById('modeSelect').value === 'convert';
  document.getElementById('targetLang').disabled = convertOnly;
}

function selectedProvider() {
  return providerCatalog.find(p => p.id === document.getElementById('providerSelect').value);
}

function providerForModel(model) {
  if (!model) return null;
  return String(model).toLowerCase().startsWith('claude-') ? 'claude' : 'gemini';
}

function renderModelOptions(preferredModel) {
  const providerSel = document.getElementById('providerSelect');
  const modelSel = document.getElementById('modelSelect');
  const provider = providerCatalog.find(p => p.id === providerSel.value);
  if (!provider) return;
  const previousModel = preferredModel || modelSel.value;
  modelSel.replaceChildren();
  for (const model of provider.models || []) {
    const option = document.createElement('option');
    option.value = model.id;
    option.textContent = model.name;
    modelSel.appendChild(option);
  }
  if (provider.default_model && ![...modelSel.options].some(o => o.value === provider.default_model)) {
    const customOpt = document.createElement('option');
    customOpt.value = provider.default_model;
    customOpt.textContent = `${provider.default_model} (.env default)`;
    modelSel.prepend(customOpt);
  }
  const keep = [...modelSel.options].some(o => o.value === previousModel) && providerForModel(previousModel) === provider.id;
  modelSel.value = keep ? previousModel : provider.default_model;
  const hint = document.getElementById('providerHint');
  if (provider.ready === false) {
    hint.textContent = `Not set up yet: ${provider.setup_hint} Then press Reload.`;
    hint.className = 'hint warn';
  } else {
    hint.textContent = provider.id === 'claude'
      ? 'Ready. Uses ANTHROPIC_API_KEY from .env or your `ant auth login` sign-in.'
      : `Ready. Uses ${provider.api_key_env} from .env.`;
    hint.className = 'hint';
  }
}
let latestJobState = {};

function formatUsd(value) {
  return value === null || value === undefined || !Number.isFinite(Number(value))
    ? 'Unpriced'
    : `$${Number(value).toFixed(6)}`;
}

function costSummary(modelUsage, tokenKey, costKey) {
  const entries = Object.values(modelUsage || {});
  const knownCost = entries.reduce((sum, usage) => {
    const cachedCost = tokenKey === 'input_tokens' && usage.cache_usage_known
      ? Number(usage.cached_input_cost_usd) || 0
      : 0;
    return sum + (Number(usage[costKey]) || 0) + cachedCost;
  }, 0);
  const hasUnpricedUsage = entries.some(usage => !usage.pricing_available && (usage[tokenKey] || 0) > 0);
  const hasUnknownCacheUsage = tokenKey === 'input_tokens'
    && entries.some(usage => !usage.cache_usage_known && (usage.input_tokens || 0) > 0);
  return `${hasUnknownCacheUsage ? 'Up to ' : 'Est. '}${formatUsd(knownCost)}${hasUnpricedUsage ? '+' : ''} USD`;
}

function openTokenCostDialog() {
  const usageByModel = latestJobState.model_usage || {};
  const entries = Object.entries(usageByModel).sort(([first], [second]) => first.localeCompare(second));
  const rows = document.getElementById('tokenCostRows');
  rows.replaceChildren();
  let inputTokens = 0;
  let cachedInputTokens = 0;
  let outputTokens = 0;
  let inputCost = 0;
  let cachedInputCost = 0;
  let outputCost = 0;
  let hasUnpricedUsage = false;
  let hasUnknownCacheUsage = false;

  for (const [modelName, usage] of entries) {
    const row = document.createElement('tr');
    const values = [
      modelName,
      (usage.input_tokens || 0).toLocaleString(),
      usage.cache_usage_known ? (usage.cached_input_tokens || 0).toLocaleString() : 'Not recorded',
      usage.pricing_available ? formatUsd(usage.input_cost_usd) : 'Unpriced',
      usage.pricing_available && usage.cache_usage_known ? formatUsd(usage.cached_input_cost_usd) : (usage.pricing_available ? 'Not recorded' : 'Unpriced'),
      (usage.output_tokens || 0).toLocaleString(),
      usage.pricing_available ? formatUsd(usage.output_cost_usd) : 'Unpriced',
      usage.pricing_available ? formatUsd(usage.estimated_cost_usd) : 'Unpriced',
    ];
    for (const value of values) {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.appendChild(cell);
    }
    rows.appendChild(row);
    inputTokens += usage.input_tokens || 0;
    cachedInputTokens += usage.cached_input_tokens || 0;
    outputTokens += usage.output_tokens || 0;
    if (usage.pricing_available) {
      inputCost += usage.input_cost_usd || 0;
      cachedInputCost += usage.cached_input_cost_usd || 0;
      outputCost += usage.output_cost_usd || 0;
    } else if ((usage.input_tokens || 0) + (usage.output_tokens || 0) > 0) {
      hasUnpricedUsage = true;
    }
    if (!usage.cache_usage_known && (usage.input_tokens || 0) > 0) hasUnknownCacheUsage = true;
  }

  if (!entries.length) {
    const row = document.createElement('tr');
    const cell = document.createElement('td');
    cell.colSpan = 8;
    cell.textContent = 'No model token usage yet.';
    row.appendChild(cell);
    rows.appendChild(row);
  }

  document.getElementById('tokenCostInputTokens').textContent = inputTokens.toLocaleString();
  document.getElementById('tokenCostCachedTokens').textContent = hasUnknownCacheUsage ? 'Not recorded' : cachedInputTokens.toLocaleString();
  document.getElementById('tokenCostOutputTokens').textContent = outputTokens.toLocaleString();
  document.getElementById('tokenCostInputUsd').textContent = `${formatUsd(inputCost)}${hasUnpricedUsage ? '+' : ''}`;
  document.getElementById('tokenCostCachedUsd').textContent = hasUnknownCacheUsage ? 'Not recorded' : `${formatUsd(cachedInputCost)}${hasUnpricedUsage ? '+' : ''}`;
  document.getElementById('tokenCostOutputUsd').textContent = `${formatUsd(outputCost)}${hasUnpricedUsage ? '+' : ''}`;
  document.getElementById('tokenCostTotalUsd').textContent = `${formatUsd(inputCost + cachedInputCost + outputCost)}${hasUnknownCacheUsage ? '*' : ''}${hasUnpricedUsage ? '+' : ''}`;
  document.getElementById('tokenCostDialog').showModal();
}

document.getElementById('inputTokenCard').addEventListener('click', openTokenCostDialog);
document.getElementById('outputTokenCard').addEventListener('click', openTokenCostDialog);
document.getElementById('closeTokenCostDialog').addEventListener('click', () => {
  document.getElementById('tokenCostDialog').close();
});

async function reloadCatalog() {
  try {
    await fetchCatalog();
    const provider = selectedProvider();
    if (provider) renderModelOptions();
    notify('');
  } catch (error) { notify(`Could not reload: ${error.message}`); }
}

async function fetchCatalog() {
  const res = await fetch('/api/catalog');
  const data = await res.json();
  pdfCatalog = data.pdfs || [];
  const sel = document.getElementById('pdfSelect');
  sel.innerHTML = '';
  for (const item of pdfCatalog) {
    const opt = document.createElement('option');
    opt.value = item.name;
    opt.textContent = `${item.name} (${item.pages} pages, ${item.size_mb} MB)`;
    if (item.name.toLowerCase().includes('erebor')) {
      opt.selected = true;
    }
    sel.appendChild(opt);
  }
  if (!pdfCatalog.length) {
    const hint = document.getElementById('pdfMetaHint');
    hint.textContent = 'No PDFs found. Copy your PDFs into the pdf/ folder next to convert.py, then press Reload.';
    hint.className = 'hint warn';
  }
  updatePdfBounds();
  const templateSelect = document.getElementById('templateSelect');
  const previousTemplate = templateSelect.value;
  templateSelect.replaceChildren();
  for (const template of data.templates || []) {
    const option = document.createElement('option');
    option.value = template.id;
    option.textContent = template.name;
    templateSelect.appendChild(option);
  }
  if ([...templateSelect.options].some(option => option.value === previousTemplate)) templateSelect.value = previousTemplate;
  const promptStyleSelect = document.getElementById('promptStyleSelect');
  const previousPromptStyle = promptStyleSelect.value;
  promptStyleSelect.replaceChildren();
  for (const profile of data.prompt_styles || []) {
    const option = document.createElement('option');
    option.value = profile.id;
    option.textContent = profile.name;
    promptStyleSelect.appendChild(option);
  }
  if ([...promptStyleSelect.options].some(option => option.value === previousPromptStyle)) {
    promptStyleSelect.value = previousPromptStyle;
  } else {
    promptStyleSelect.value = 'generic';
  }
  if (data.default_model) {
    providerCatalog = data.providers || [];
    const providerSel = document.getElementById('providerSelect');
    const previousProvider = providerSel.value;
    providerSel.replaceChildren();
    for (const provider of providerCatalog) {
      const option = document.createElement('option');
      option.value = provider.id;
      option.textContent = provider.ready === false ? `${provider.name} ⚠` : provider.name;
      providerSel.appendChild(option);
    }
    const saved = modelsLoaded ? {} : loadFormSettings();
    const defaultProvider = providerForModel(data.default_model) || data.default_provider || 'gemini';
    providerSel.value = modelsLoaded && [...providerSel.options].some(o => o.value === previousProvider) ? previousProvider : defaultProvider;
    if (saved.providerSelect && [...providerSel.options].some(o => o.value === saved.providerSelect)) providerSel.value = saved.providerSelect;
    renderModelOptions(modelsLoaded ? null : (saved.modelSelect || data.default_model));
    if (!modelsLoaded) {
      for (const id of ['pdfSelect', 'modeSelect', 'targetLang', 'promptStyleSelect', 'templateSelect', 'batchSize', 'dpiInput', 'extractImages', 'useSoftmask']) {
        applySetting(saved, id);
      }
      updatePdfBounds();
      updateModeControls();
    }
    modelsLoaded = true;
  }
  renderSavedSessions(data.saved_states || []);
  renderOutputs(data.outputs || []);
}

function updatePdfBounds() {
  const sel = document.getElementById('pdfSelect');
  const found = pdfCatalog.find(p => p.name === sel.value);
  if (found && found.pages > 0) {
    document.getElementById('startPage').max = found.pages;
    document.getElementById('endPage').max = found.pages;
    document.getElementById('pdfMetaHint').textContent = `${found.name} has ${found.pages} total pages (${found.size_mb} MB).`;
    document.getElementById('pdfMetaHint').className = 'hint';
  }
}

document.getElementById('pdfSelect').addEventListener('change', () => { updatePdfBounds(); saveFormSettings(); });

function setQuickPages(start, end) {
  const sel = document.getElementById('pdfSelect');
  const found = pdfCatalog.find(p => p.name === sel.value);
  const maxP = found && found.pages ? found.pages : end;
  document.getElementById('startPage').value = start;
  document.getElementById('endPage').value = Math.min(end, maxP);
}

function setAllPages() {
  const sel = document.getElementById('pdfSelect');
  const found = pdfCatalog.find(p => p.name === sel.value);
  if (found && found.pages) {
    document.getElementById('startPage').value = 1;
    document.getElementById('endPage').value = found.pages;
  }
}

function renderSavedSessions(states) {
  const box = document.getElementById('savedSessionsBox');
  if (!states.length) {
    box.innerHTML = '';
    return;
  }
  const s = states[0];
  box.innerHTML = `
    <div class="saved-banner">
      <strong>Paused Session Detected:</strong> ${s.pdf_name} (Pages ${s.selected_pages || 'all'}, ${s.completed_batches}/${s.total_batches} batches done, next page ${s.next_page || '?'}).
      <button type="button" class="action-btn" style="margin-left:8px;" onclick='resumeSaved(${JSON.stringify(s)})'>Load &amp; Resume</button>
    </div>
  `;
}

function resumeSaved(s) {
  document.getElementById('pdfSelect').value = s.pdf_name;
  updatePdfBounds();
  if (s.selected_pages && s.selected_pages.includes('-')) {
    const [a, b] = s.selected_pages.split('-');
    document.getElementById('startPage').value = parseInt(a, 10) || 1;
    document.getElementById('endPage').value = parseInt(b, 10) || 5;
  }
  document.getElementById('modeSelect').value = s.mode || 'translate';
  if (s.model) {
    const savedProvider = providerForModel(s.model);
    const providerSel = document.getElementById('providerSelect');
    if ([...providerSel.options].some(option => option.value === savedProvider)) {
      providerSel.value = savedProvider;
      renderModelOptions(s.model);
    }
    const modelSel = document.getElementById('modelSelect');
    if (![...modelSel.options].some(option => option.value === s.model)) {
      const savedOpt = document.createElement('option');
      savedOpt.value = s.model;
      savedOpt.textContent = `${s.model} (saved session)`;
      modelSel.prepend(savedOpt);
    }
    modelSel.value = s.model;
  }
  document.getElementById('extractImages').checked = s.extract_images !== false;
  document.getElementById('useSoftmask').checked = s.use_softmask !== false;
  if (s.batch_size) document.getElementById('batchSize').value = s.batch_size;
  if (s.render_dpi) document.getElementById('dpiInput').value = s.render_dpi;
  document.getElementById('forceConversion').checked = false;
  startConversion();
}

function renderOutputs(outputs) {
  const tbody = document.getElementById('filesTableBody');
  tbody.innerHTML = '';
  for (const out of outputs) {
    const tr = document.createElement('tr');
    const badge = out.has_erebor_theme
      ? '<span style="color:#A51E22;font-weight:bold;">Adventures in Middleearth</span>'
      : '<span style="color:#5C4E38;">Standard 5ePHB</span>';
    tr.innerHTML = `
      <td><strong>${out.name}</strong></td>
      <td>${badge}</td>
      <td>${out.size_kb} KB</td>
      <td>${out.updated_at}</td>
      <td>
        <a class="action-link" href="${out.edit_url}" target="_blank" rel="noopener">Open in Homebrewery</a>
        <button class="action-btn" type="button">Validate &amp; Fix Format</button>
      </td>
    `;
    const button = tr.querySelector('button');
    button.addEventListener('click', () => validateFormat(out.name, button));
    tbody.appendChild(tr);
  }
}

async function validateFormat(filename, button) {
  button.disabled = true;
  try {
    const response = await fetch('/api/validate-format', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({filename})
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Validation failed.');
    notify(`${filename}: ${result.ok ? 'Format checks passed.' : 'Formatting problems remain.'} ${result.fixes.length} fix(es).` + (result.errors.length ? '\n' + result.errors.join('\n') : ''), result.ok ? 'info' : 'error');
    await fetchCatalog();
  } catch (error) { notify(error.message); }
  finally { button.disabled = false; }
}

let lastRunning = false;
let lastStatus = 'idle';
let conversionRequestPending = false;

function updateConversionControls() {
  const stopping = lastRunning && lastStatus === 'pausing';
  const button = document.getElementById('startBtn');
  button.textContent = stopping ? 'Stopping...' : (lastRunning ? 'Stop Conversion' : 'Start Conversion');
  button.disabled = conversionRequestPending || stopping;
  document.getElementById('extractArtworkBtn').disabled = lastRunning || conversionRequestPending;
  document.getElementById('forceConversion').disabled = lastRunning || conversionRequestPending;
}

async function toggleConversion() {
  if (lastRunning) await pauseConversion();
  else await startConversion();
}

async function startConversion(jobType = 'conversion') {
  if (lastRunning || conversionRequestPending) return;
  notify('');
  const pdf = document.getElementById('pdfSelect').value;
  const sPage = parseInt(document.getElementById('startPage').value, 10) || 1;
  const ePage = parseInt(document.getElementById('endPage').value, 10) || sPage;
  if (!pdf) {
    notify('Choose a PDF first. Copy PDFs into the pdf/ folder if the list is empty.');
    return;
  }
  const found = pdfCatalog.find(p => p.name === pdf);
  if (found && found.pages && (sPage > found.pages || ePage < sPage)) {
    notify(`Check the page range: ${pdf} has ${found.pages} pages and "From" must not be after "To".`);
    return;
  }
  const provider = selectedProvider();
  if (jobType === 'conversion' && provider && provider.ready === false) {
    notify(`${provider.name} is not set up yet. ${provider.setup_hint}`);
    return;
  }
  const payload = {
    pdf,
    pages: `${sPage}-${Math.max(sPage, ePage)}`,
    mode: document.getElementById('modeSelect').value,
    target_lang: document.getElementById('targetLang').value,
    prompt_style: document.getElementById('promptStyleSelect').value,
    template: document.getElementById('templateSelect').value,
    model: document.getElementById('modelSelect').value,
    batch_size: parseInt(document.getElementById('batchSize').value, 10) || 3,
    cache_mode: document.getElementById('forceConversion').checked ? 'force' : 'resume',
    dpi: parseInt(document.getElementById('dpiInput').value, 10) || 140,
    extract_images: document.getElementById('extractImages').checked,
    use_softmask: document.getElementById('useSoftmask').checked,
    job_type: jobType,
  };
  conversionRequestPending = true;
  updateConversionControls();
  try {
    const res = await fetch('/api/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || 'Could not start conversion.');
    lastRunning = true;
    lastStatus = 'starting';
  } catch (error) {
    notify(error.message);
  } finally {
    conversionRequestPending = false;
    updateConversionControls();
    await pollStatus();
  }
}

async function pauseConversion() {
  if (!lastRunning || conversionRequestPending || lastStatus === 'pausing') return;
  conversionRequestPending = true;
  updateConversionControls();
  try {
    const res = await fetch('/api/cancel', {method: 'POST'});
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || 'Could not stop conversion.');
    lastStatus = 'pausing';
  } catch (error) {
    notify(error.message);
  } finally {
    conversionRequestPending = false;
    updateConversionControls();
    await pollStatus();
  }
}

async function pollStatus() {
  try {
    const res = await fetch('/api/status');
    const st = await res.json();
    latestJobState = st;
    const wasRunning = lastRunning;
    lastRunning = st.running;
    lastStatus = st.status || 'idle';
    updateConversionControls();

    const badge = document.getElementById('statusBadge');
    badge.textContent = (st.status || 'idle').replace(/_/g, ' ').toUpperCase();
    badge.className = 'status-badge ' + (
      st.running ? 'running' : (st.status === 'completed' ? 'completed' : (st.status.includes('pause') ? 'paused' : ''))
    );

    if (st.pdf_name) {
      document.getElementById('jobTitle').textContent = `${st.pdf_name} (${st.job_type === 'artwork' ? 'Artwork' : st.model})`;
    }
    const pct = st.percent || 0;
    document.getElementById('progressBar').style.width = `${pct}%`;
    document.getElementById('progressLabel').textContent = `${pct}% (${st.completed_batches} / ${st.total_batches} ${st.job_type === 'artwork' ? 'pages' : 'batches'})`;
    document.getElementById('metricPages').textContent = st.current_pages || '—';
    document.getElementById('metricBatches').textContent = `${st.completed_batches} / ${st.total_batches}`;
    document.getElementById('metricInputTokens').textContent = (st.input_tokens || 0).toLocaleString();
    document.getElementById('metricOutputTokens').textContent = (st.output_tokens || 0).toLocaleString();
    document.getElementById('metricInputCost').textContent = costSummary(st.model_usage, 'input_tokens', 'input_cost_usd');
    document.getElementById('metricOutputCost').textContent = costSummary(st.model_usage, 'output_tokens', 'output_cost_usd');

    if (st.edit_url) {
      document.getElementById('metricLink').innerHTML = `<a href="${st.edit_url}" target="_blank" rel="noopener" style="color:#A51E22;">Open Live Brew &rarr;</a>`;
    } else document.getElementById('metricLink').textContent = '—';
    document.getElementById('artworkResult').textContent = st.asset_directory ? `${st.artwork_count || 0} artwork files · ${st.asset_directory}` : '';

    if (st.logs && st.logs.length) {
      const logEl = document.getElementById('logConsole');
      const atBottom = logEl.scrollHeight - logEl.clientHeight <= logEl.scrollTop + 40;
      logEl.textContent = st.logs.join('\n');
      if (atBottom) {
        logEl.scrollTop = logEl.scrollHeight;
      }
    }

    if (wasRunning && !st.running) {
      fetchCatalog();
    }
  } catch (e) {
    // ignore transient poll errors
  }
}

async function restartStudio() {
  if (!confirm('Restart Studio and Homebrewery? Save any unsaved Homebrewery changes first.')) return;
  const button = document.getElementById('restartButton');
  button.disabled = true;
  try {
    const response = await fetch('/api/restart', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Restart failed.');
    const deadline = Date.now() + 60000;
    const check = async () => {
      try {
        const status = await fetch('/api/status', {cache: 'no-store'});
        if (status.ok && !(await status.json()).restarting) { location.reload(); return; }
      } catch (error) {}
      if (Date.now() < deadline) setTimeout(check, 1000);
      else { button.disabled = false; notify('Restart timed out. Start the services manually.'); }
    };
    setTimeout(check, 1000);
  } catch (error) { button.disabled = false; notify(error.message); }
}

fetchCatalog();
pollStatus();
setInterval(pollStatus, 1000);
</script>
</body>
</html>
"""


class ConverterUIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in {"/", "/index.html"}:
            self._send_html(DASHBOARD_HTML.replace("http://localhost:8000", homebrewery_url()))
            return
        if parsed.path == "/api/catalog":
            load_dotenv(ROOT / ".env")
            saved_list = []
            for _, state in _find_saved_states():
                src_path = Path(state.get("source", ""))
                saved_list.append(
                    {
                        "pdf_name": src_path.name,
                        "mode": state.get("mode", "translate"),
                        "prompt_style": state.get("prompt_profile_id", DEFAULT_PROMPT_PROFILE),
                        "model": state.get("model", default_model_for_provider()),
                        "selected_pages": state.get("selected_pages", ""),
                        "completed_batches": state.get("completed_batches", 0),
                        "total_batches": state.get("total_batches", 0),
                        "next_page": state.get("next_page"),
                        "status": state.get("status", ""),
                        "extract_images": state.get("extract_images", True),
                        "use_softmask": state.get("use_softmask", True),
                        "batch_size": state.get("batch_size", 3),
                        "render_dpi": state.get("render_dpi", 140),
                    }
                )
            self._send_json(
                {
                    "default_provider": default_provider_id(),
                    "default_model": default_model_for_provider(),
                    "providers": list_providers(),
                    "models": [
                        {**model, "provider": provider["id"]}
                        for provider in list_providers()
                        for model in provider["models"]
                    ],
                    "prompt_styles": list_prompt_profiles(),
                    "pdfs": list_pdf_catalog(),
                    "templates": [
                        {"id": k, "name": v["name"], "description": v["description"]}
                        for k, v in list_templates().items()
                    ],
                    "saved_states": saved_list,
                    "outputs": list_markdown_outputs(),
                }
            )
            return
        if parsed.path == "/api/status":
            self._send_json({**JOB_MANAGER.get_snapshot(), "restarting": getattr(self.server, "restarting", False)})
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        try:
            payload = json.loads(raw_body) if raw_body else {}
        except json.JSONDecodeError:
            self._send_json({"error": "Invalid JSON body."}, status=HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/restart":
          origin = self.headers.get("Origin")
          if (origin and origin != f"http://{self.headers.get('Host')}") or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self._send_json({"error": "Cross-origin restarts are not allowed."}, HTTPStatus.FORBIDDEN)
            return
          with JOB_MANAGER._lock:
            if JOB_MANAGER._state["running"] or getattr(self.server, "restarting", False):
              self._send_json({"error": "Finish or pause the conversion before restarting, or wait for the current restart."}, HTTPStatus.CONFLICT)
              return
            self.server.restarting = True
          try:
            restart_homebrewery()
          except (OSError, ValueError) as error:
            self.server.restarting = False
            self._send_json({"error": f"Homebrewery restart failed: {error}. Restart Homebrewery manually once to load its restart endpoint."}, HTTPStatus.BAD_GATEWAY)
            return
          self._send_json({"ok": True})
          threading.Thread(target=self.server.shutdown, daemon=True).start()
          return

        if parsed.path == "/api/start":
            if getattr(self.server, "restarting", False):
                self._send_json({"error": "The services are restarting."}, HTTPStatus.CONFLICT)
                return
            ok, msg = JOB_MANAGER.start_job(payload)
            status = HTTPStatus.OK if ok else HTTPStatus.CONFLICT
            self._send_json({"ok": ok, "message": msg, "error": None if ok else msg}, status=status)
            return

        if parsed.path == "/api/cancel":
            ok = JOB_MANAGER.request_cancel()
            self._send_json({"ok": ok})
            return

        if parsed.path == "/api/validate-format":
          origin = self.headers.get("Origin")
          if (origin and origin != f"http://{self.headers.get('Host')}") or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self._send_json({"error": "Cross-origin writes are not allowed."}, HTTPStatus.FORBIDDEN)
            return
          if JOB_MANAGER.get_snapshot()["running"]:
            self._send_json({"error": "Pause or finish the conversion before repairing output files."}, HTTPStatus.CONFLICT)
            return
          target = (MARKDOWN_DIR / str(payload.get("filename", ""))).resolve()
          try:
            target.relative_to(MARKDOWN_DIR.resolve())
            if target.suffix.lower() != ".md":
              raise ValueError("Only Markdown files can be validated.")
          except ValueError:
            self._send_json({"error": "Invalid Markdown file path."}, HTTPStatus.BAD_REQUEST)
            return
          if not target.is_file():
            self._send_json({"error": "Markdown file not found."}, HTTPStatus.NOT_FOUND)
            return
          try:
            self._send_json(validate_markdown_file(target))
          except (OSError, UnicodeError) as error:
            self._send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
          return

        if parsed.path == "/api/apply-template":
            filename = str(payload.get("filename", "")).strip()
            template_id = str(payload.get("template", "erebor") or "erebor").strip()
            target_md = (MARKDOWN_DIR / filename).resolve()
            try:
                target_md.relative_to(MARKDOWN_DIR.resolve())
            except ValueError:
                self._send_json({"error": "Invalid file path."}, status=HTTPStatus.BAD_REQUEST)
                return
            if not target_md.is_file():
                self._send_json({"error": "Markdown file not found."}, status=HTTPStatus.NOT_FOUND)
                return
            apply_template_to_markdown_file(target_md, template_id=template_id)
            self._send_json({"ok": True, "filename": filename, "template": template_id})
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def create_http_server(host: str = "127.0.0.1", port: int = 8050) -> ThreadingHTTPServer:
  server = ThreadingHTTPServer((host, port), ConverterUIHandler, bind_and_activate=False)
  server.allow_reuse_address = False
  server.restarting = False
  server.server_bind()
  server.server_activate()
  return server


def run_web_ui(host: str = "127.0.0.1", port: int = 8050, open_browser: bool = True) -> None:
    server = create_http_server(host=host, port=port)
    url = f"http://{host}:{port}"
    console_log(f"Erebor & D&D PDF Converter Studio running at {url}")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        console_log("Shutting down web UI...")
    finally:
        server.server_close()
    if server.restarting:
      command = "from homebrewery_converter.webapp import run_web_ui; " + f"run_web_ui(host={host!r}, port={server.server_port}, open_browser=False)"
      env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
      subprocess.Popen([sys.executable, "-B", "-c", command], cwd=ROOT, env=env,
               creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0)
