import json
import io
import tempfile
import unittest
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

import pymupdf

from homebrewery_converter import cli
from homebrewery_converter.cli import (
    EXIT_TOKEN_LIMIT_PAUSED,
    MARKDOWN_DIR,
    _markdown_output_path,
    build_parser,
    process_pdf,
    run_interactive_wizard,
)
from homebrewery_converter.converter import TokenLimitReachedError


class MarkdownOutputPathTests(unittest.TestCase):
    def test_generic_prompt_style_preserves_legacy_cache_identity(self):
        legacy_manifest = {
            "source": "book.pdf",
            "source_size": 100,
            "source_mtime_ns": 200,
            "model": "gemini-3.5-flash-lite",
            "render_dpi": 140,
            "mode": "translate",
            "extract_images": True,
            "use_softmask": True,
            "target_language": "German",
        }
        generic_manifest = {
            **legacy_manifest,
            "prompt_profile_id": "generic",
            "prompt_profile_version": 1,
        }
        aim_manifest = {
            **legacy_manifest,
            "prompt_profile_id": "adventures-in-middle-earth",
            "prompt_profile_version": 1,
        }

        self.assertEqual(cli._cache_settings(legacy_manifest), cli._cache_settings(generic_manifest))
        self.assertNotEqual(cli._cache_settings(legacy_manifest), cli._cache_settings(aim_manifest))
        self.assertEqual(build_parser().parse_args(["book.pdf"]).prompt_style, "generic")

    def test_prompt_style_cache_isolation_and_same_profile_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "book.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text((72, 72), "Page one source text")
                document.save(pdf_path)

            model_calls = []

            def fake_translate(_client, _model, _pages, _glossary, _context, **kwargs):
                model_calls.append(kwargs["prompt_profile_id"])
                return {"markdown": "# Converted", "glossary_terms": [], "usage": {}}

            generic_args = build_parser().parse_args([
                str(pdf_path), "--no-extract-images", "--prompt-style", "generic",
            ])
            aim_args = build_parser().parse_args([
                str(pdf_path), "--no-extract-images", "--prompt-style", "adventures-in-middle-earth", "--resume",
            ])
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", side_effect=fake_translate):
                self.assertEqual(process_pdf(pdf_path, generic_args, None, "test", 1, 72), 0)
                self.assertEqual(process_pdf(pdf_path, aim_args, None, "test", 1, 72), 0)
                self.assertEqual(process_pdf(pdf_path, aim_args, None, "test", 1, 72), 0)

            self.assertEqual(model_calls, ["generic", "adventures-in-middle-earth"])

    def test_adventures_in_middle_earth_uses_larger_batch_continuity_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "two-pages.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text((72, 72), "First source page")
                document.new_page().insert_text((72, 72), "Second source page")
                document.save(pdf_path)

            first_markdown = "# First page\n" + ("continuity text " * 500)
            calls = []

            def fake_translate(_client, _model, pages, _glossary, previous_context, **kwargs):
                calls.append((pages[0].page_number, previous_context, kwargs["prompt_profile_id"]))
                markdown = first_markdown if pages[0].page_number == 1 else "# Second page"
                return {"markdown": markdown, "glossary_terms": [], "usage": {}}

            args = build_parser().parse_args([
                str(pdf_path), "--batch-size", "1", "--no-extract-images",
                "--prompt-style", "adventures-in-middle-earth",
            ])
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", side_effect=fake_translate):
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72), 0)

            self.assertEqual(calls[0], (1, "", "adventures-in-middle-earth"))
            self.assertEqual(calls[1][0], 2)
            self.assertEqual(calls[1][1], first_markdown[-5000:])
            self.assertEqual(calls[1][2], "adventures-in-middle-earth")

    def test_utf8_cache_and_markdown_preserve_special_characters(self):
        from homebrewery_converter.postprocess import assemble_batches, validate_homebrewery_format

        text = "\u00e4\u00fc\u00f6 \u00c4\u00dc\u00d6 \u00df \u00a9 \u201eStra\u00dfe\u201c \u2013 \u2014 \u2026 - Frage?\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache_path = root / "batch.json"
            cli.atomic_write(cache_path, json.dumps({"markdown": text}, ensure_ascii=False))
            self.assertIn(text.strip().encode("utf-8"), cache_path.read_bytes())
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            assembled = assemble_batches([cached["markdown"]])
            output_path = root / "unicode.md"
            cli.atomic_write(output_path, assembled)
            restored = output_path.read_text(encoding="utf-8")
            self.assertEqual(restored, text)
            self.assertEqual(validate_homebrewery_format(restored, repair=True).text, text)
            self.assertEqual(restored.count("?"), 1)

    def test_manual_format_validation_wraps_long_notes_in_columns(self):
        from homebrewery_converter.webapp import validate_markdown_file

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "long-note.md"
            source = "{{note,wide\n##### Long note\n" + "dwarf text " * 160 + "\n}}\n"
            path.write_text(source, encoding="utf-8")

            result = validate_markdown_file(path)
            updated = path.read_text(encoding="utf-8")

        self.assertTrue(result["ok"])
        self.assertEqual(len(result["fixes"]), 1)
        self.assertIn("##### Long note\n{{column-count:2\n", updated)
        self.assertTrue(updated.endswith("}}\n}}\n"))

    def test_format_validation_preserves_metadata_and_reports_missing_assets(self):
        from homebrewery_converter.webapp import validate_markdown_file

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "example.md"
            metadata = "```metadata\nstyleTemplate: adventures-in-middleearth\n```\n"
            path.write_text(metadata + "{{monster\n**Armor Class** 12\n}}\n![Art](missing.png)", encoding="utf-8")
            result = validate_markdown_file(path)
            self.assertFalse(result["ok"])
            self.assertEqual(len(result["fixes"]), 2)
            self.assertEqual(result["errors"], ["Missing local image asset: missing.png"])
            updated = path.read_text(encoding="utf-8")
            self.assertTrue(updated.startswith(metadata))
            self.assertIn("![Art](missing.png) {blendmode:multiply}", updated)
            self.assertEqual(validate_markdown_file(path)["fixes"], [])

    def test_combined_restart_is_guarded_and_reports_homebrewery_failures(self):
        from homebrewery_converter import webapp

        for running, failure, expected in [(True, None, 409), (False, OSError("offline"), 502), (False, None, 200)]:
            with self.subTest(running=running, failure=failure):
                handler = webapp.ConverterUIHandler.__new__(webapp.ConverterUIHandler)
                handler.path = "/api/restart"
                handler.headers = {"Host": "127.0.0.1:8050"}
                handler.rfile = io.BytesIO(b"{}")
                handler.server = SimpleNamespace(restarting=False, shutdown=Mock())
                handler._send_json = Mock()
                with patch.dict(webapp.JOB_MANAGER._state, {"running": running}), patch.object(webapp, "restart_homebrewery", side_effect=failure) as restart, patch.object(webapp.threading, "Thread") as thread:
                    handler.do_POST()
                    call = handler._send_json.call_args
                    self.assertEqual(call.args[1] if len(call.args) > 1 else 200, expected)
                    self.assertEqual(restart.call_count, 0 if running else 1)
                    self.assertEqual(thread.call_count, 1 if expected == 200 else 0)
                    self.assertEqual(handler.server.restarting, expected == 200)

    def test_start_endpoint_returns_json_and_honors_restart_guard(self):
        from homebrewery_converter import webapp

        payload = {"pdf": "example.pdf", "pages": "1-2"}
        body = json.dumps(payload).encode("utf-8")
        for restarting, accepted, expected in [(False, True, 200), (False, False, 409), (True, True, 409)]:
            with self.subTest(restarting=restarting, accepted=accepted):
                handler = webapp.ConverterUIHandler.__new__(webapp.ConverterUIHandler)
                handler.path = "/api/start"
                handler.headers = {"Content-Length": str(len(body))}
                handler.rfile = io.BytesIO(body)
                handler.server = SimpleNamespace(restarting=restarting)
                handler._send_json = Mock()
                handler.send_error = Mock()
                with patch.object(webapp.JOB_MANAGER, "start_job", return_value=(accepted, "Test message")) as start:
                    handler.do_POST()
                    handler.send_error.assert_not_called()
                    call = handler._send_json.call_args
                    status = call.kwargs.get("status", call.args[1] if len(call.args) > 1 else 200)
                    self.assertEqual(status, expected)
                    if restarting:
                        start.assert_not_called()
                        self.assertEqual(call.args[0]["error"], "The services are restarting.")
                    else:
                        start.assert_called_once_with(payload)
                        self.assertEqual(call.args[0]["ok"], accepted)
                        self.assertEqual(call.args[0]["error"], None if accepted else "Test message")

    def test_combined_restart_refuses_external_origins(self):
        from homebrewery_converter import webapp

        handler = webapp.ConverterUIHandler.__new__(webapp.ConverterUIHandler)
        handler.path = "/api/restart"
        handler.headers = {"Host": "127.0.0.1:8050", "Origin": "https://example.com"}
        handler.rfile = io.BytesIO(b"{}")
        handler._send_json = Mock()
        with patch.object(webapp, "restart_homebrewery") as restart:
            handler.do_POST()
            self.assertEqual(handler._send_json.call_args.args[1], 403)
            restart.assert_not_called()

    def test_manual_token_budget_is_not_bypassed_by_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "budget.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.new_page()
                document.save(pdf_path)
            args = build_parser().parse_args([str(pdf_path), "--token-limit", "1"])
            result = {"markdown": "# Completed", "glossary_terms": [], "usage": {"prompt_tokens": 2}}
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", return_value=result) as translate:
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72), EXIT_TOKEN_LIMIT_PAUSED)
                self.assertEqual(translate.call_count, 1)
            state = json.loads((root / "markdown/.cache/budget/state.json").read_text())
            self.assertEqual(state["status"], "paused_budget")

    def test_conversion_and_old_cache_receive_both_image_dimensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "book.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 160), False)
                image.clear_with(120)
                page.insert_image(pymupdf.Rect(72, 72, 252, 312), stream=image.tobytes("png"))
                document.save(pdf_path)

            def fake_translate(client, model, pages, *args, **kwargs):
                return {
                    "markdown": f"![Art]({pages[0].assets[0].path})",
                    "glossary_terms": [],
                    "usage": {
                        "prompt_tokens": 1200,
                        "cached_input_tokens": 200,
                        "output_tokens": 400,
                        "model_used": "gemini-3.8-flash",
                    },
                }

            args = build_parser().parse_args([str(pdf_path), "--resume"])
            events = []
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", side_effect=fake_translate) as translate:
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72, progress_callback=events.append), 0)
                output = root / "markdown/book.md"
                self.assertIn("{width:240px,height:320px,blendmode:multiply}", output.read_text())
                model_usage = next(event["model_usage"] for event in events if event.get("status") == "completed")
                self.assertEqual(model_usage["gemini-3.8-flash"]["input_tokens"], 1200)
                self.assertEqual(model_usage["gemini-3.8-flash"]["cached_input_tokens"], 200)
                self.assertEqual(model_usage["gemini-3.8-flash"]["output_tokens"], 400)
                self.assertAlmostEqual(model_usage["gemini-3.8-flash"]["estimated_cost_usd"], 0.002265)
                cache = next((root / "markdown/.cache/book/batches").glob("*/batch-*.json"))
                cached = json.loads(cache.read_text())
                cached.pop("artwork_metadata")
                cached["markdown"] = cached["markdown"].replace(",height:320px", "")
                cache.write_text(json.dumps(cached))
                events.clear()
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72, progress_callback=events.append), 0)
                self.assertEqual(translate.call_count, 1)
                resumed_usage = next(event["model_usage"] for event in events if event.get("status") == "completed")
                self.assertEqual(resumed_usage["gemini-3.8-flash"]["input_tokens"], 1200)
                self.assertEqual(resumed_usage["gemini-3.8-flash"]["cached_input_tokens"], 200)
                self.assertEqual(resumed_usage["gemini-3.8-flash"]["output_tokens"], 400)
                self.assertIn("{width:240px,height:320px,blendmode:multiply}", output.read_text())

    def test_resume_reuses_only_matching_artwork_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "settings.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text((72, 72), "Test text")
                document.save(pdf_path)
            parser = build_parser()
            result = {"markdown": "# Test", "glossary_terms": [], "usage": {}}
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", return_value=result) as translate:
                for flags, expected_calls in [
                    (["--no-extract-images"], 1),
                    (["--extract-images"], 2),
                    (["--extract-images", "--no-softmask-transparency"], 3),
                    (["--extract-images", "--no-softmask-transparency"], 3),
                    (["--no-extract-images"], 3),
                ]:
                    args = parser.parse_args([str(pdf_path), "--resume", *flags])
                    self.assertEqual(process_pdf(pdf_path, args, None, "test-model", 1, 72), 0)
                    self.assertEqual(translate.call_count, expected_calls)
                self.assertEqual(len(list((root / "markdown/.cache/settings/batches").glob("*/batch-*.json"))), 3)

    def test_artwork_only_job_has_no_model_calls_or_markdown_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "artwork.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.save(pdf_path)
            args = build_parser().parse_args([str(pdf_path), "--no-softmask-transparency"])
            events = []
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch") as translate:
                self.assertEqual(cli.extract_artwork_pdf(pdf_path, args, progress_callback=events.append), 0)
                translate.assert_not_called()
            manifest = json.loads((root / "markdown/assets/artwork/artwork-p1-1-opaque.json").read_text())
            self.assertFalse(manifest["use_softmask"])
            self.assertEqual(manifest["status"], "completed")
            self.assertFalse(list((root / "markdown").glob("*.md")))
            self.assertEqual(events[-1]["type"], "log")

    def test_selected_page_range_is_added_to_filename(self):
        self.assertEqual(
            _markdown_output_path("guide", [4, 5, 6, 7, 8, 9]),
            MARKDOWN_DIR / "guide-p5-10.md",
        )

    def test_full_pdf_filename_has_no_page_suffix(self):
        self.assertEqual(_markdown_output_path("guide"), MARKDOWN_DIR / "guide.md")

    def test_convert_only_mode_adds_converted_suffix(self):
        self.assertEqual(
            _markdown_output_path("guide", [0, 1], mode="convert"),
            MARKDOWN_DIR / "guide-converted-p1-2.md",
        )


class InteractiveWizardAndTokenLimitTests(unittest.TestCase):
    def test_interactive_wizard_selects_convert_only_mode_and_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "test_book.pdf"
            doc = pymupdf.open()
            for _ in range(4):
                doc.new_page()
            doc.save(pdf_path)
            doc.close()

            parser = build_parser()
            args = parser.parse_args([str(pdf_path), "--interactive"])
            # Inputs: extract_images=2 (no), mode=2 (convert only), pages="1-3", batch_size="2", token_limit="50000"
            answers = iter(["2", "2", "1-3", "2", "50000"])
            with patch.object(cli, "_find_saved_states", return_value=[]):
                pdf_paths, updated_args = run_interactive_wizard(args, input_fn=lambda _: next(answers))

            self.assertEqual(pdf_paths, [pdf_path])
            self.assertEqual(updated_args.mode, "convert")
            self.assertFalse(updated_args.extract_images)
            self.assertEqual(updated_args.pages, "1-3")
            self.assertEqual(updated_args.batch_size, 2)
            self.assertEqual(updated_args.token_limit, 50000)

    def test_token_limit_stops_gracefully_saves_partial_markdown_and_resumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "large_book.pdf"
            doc = pymupdf.open()
            for idx in range(4):
                page = doc.new_page()
                page.insert_text((72, 72), f"Page {idx + 1} content")
            doc.save(pdf_path)
            doc.close()

            call_count = 0

            def fake_translate_batch(*_args, **_kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return {
                        "markdown": "# Batch 1 Markdown",
                        "glossary_terms": [{"source": "Void", "translation": "Leere"}],
                        "usage": {"prompt_tokens": 1200, "output_tokens": 400, "total_tokens": 1600},
                    }
                raise TokenLimitReachedError("429 RESOURCE_EXHAUSTED: Quota exceeded for tokens per day")

            parser = build_parser()
            args = parser.parse_args([str(pdf_path), "--batch-size", "2", "--mode", "translate"])

            with (
                patch.object(cli, "ROOT", root),
                patch.object(cli, "MARKDOWN_DIR", root / "markdown"),
                patch.object(cli, "translate_batch", side_effect=fake_translate_batch),
            ):
                exit_code = process_pdf(pdf_path, args, client=None, model="gemini-2.5-flash", batch_size=2, dpi=72)
                self.assertEqual(exit_code, EXIT_TOKEN_LIMIT_PAUSED)

                output_md = root / "markdown" / "large-book.md"
                state_file = root / "markdown" / ".cache" / "large-book" / "state.json"
                self.assertTrue(output_md.is_file())
                self.assertEqual(output_md.read_text(encoding="utf-8"), "# Batch 1 Markdown\n")
                self.assertTrue(state_file.is_file())
                state = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(state["status"], "paused_quota")
                self.assertEqual(state["completed_batches"], 1)
                self.assertEqual(state["total_batches"], 2)
                self.assertEqual(state["next_page"], 3)
                self.assertTrue(state["extract_images"])

                # Now simulate tokens restored and running with --resume
                def fake_translate_batch_restored(*_args, **_kwargs):
                    return {
                        "markdown": "## Batch 2 Markdown",
                        "glossary_terms": [],
                        "usage": {"prompt_tokens": 1100, "output_tokens": 350, "total_tokens": 1450},
                    }

                resume_args = parser.parse_args([str(pdf_path), "--batch-size", "2", "--mode", "translate", "--resume"])
                with patch.object(cli, "translate_batch", side_effect=fake_translate_batch_restored) as mock_restored:
                    resume_code = process_pdf(
                        pdf_path, resume_args, client=None, model="gemini-2.5-flash", batch_size=2, dpi=72
                    )
                    self.assertEqual(resume_code, 0)
                    # Only batch 2 was sent to Gemini; batch 1 was loaded from cache
                    self.assertEqual(mock_restored.call_count, 1)

                self.assertEqual(
                    output_md.read_text(encoding="utf-8"),
                    "# Batch 1 Markdown\n\n## Batch 2 Markdown\n",
                )
                final_state = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(final_state["status"], "completed")
                self.assertEqual(final_state["completed_batches"], 2)


class ConverterOverloadFallbackAndWebAppTests(unittest.TestCase):
    def test_retry_defaults_allow_long_primary_model_requests(self):
        from homebrewery_converter.converter import ModelRetryPolicy

        with patch.dict("os.environ", {}, clear=True):
            policy = ModelRetryPolicy()
        self.assertEqual(policy.request_timeout, 300)
        self.assertEqual(policy.batch_retry_seconds, 900)
        self.assertEqual(policy.cooldown, 60)

    def test_primary_retries_before_fallback_and_returns_after_fallback_success(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        calls = []
        waits = []
        policy = ModelRetryPolicy(clock_fn=lambda: 0, cooldown_seconds=7)

        def generate_content(*, model, **kwargs):
            calls.append(model)
            if model == "primary" and calls.count("primary") <= 2:
                raise TimeoutError("Temporary timeout")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        page = PageContent(1, "", b"", ())
        for _ in range(2):
            translate_batch(client, "primary", [page], {}, "", fallback_models=["secondary"], retry_policy=policy, sleep_fn=waits.append)
        self.assertEqual(calls, ["primary", "primary", "secondary", "primary"])
        self.assertEqual(waits, [7, 7])

    def test_primary_recovers_from_transient_failure_without_using_fallback(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        calls = []

        def generate_content(*, model, **kwargs):
            calls.append(model)
            if len(calls) == 1:
                raise TimeoutError("Temporary timeout")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        translate_batch(client, "primary", [PageContent(1, "", b"", ())], {}, "", fallback_models=["secondary"],
                        retry_policy=ModelRetryPolicy(cooldown_seconds=0))
        self.assertEqual(calls, ["primary", "primary"])

    def test_dashboard_force_and_start_stop_controls(self):
        from homebrewery_converter.webapp import DASHBOARD_HTML

        node = shutil.which("node")
        if node is None:
            self.skipTest("Node.js is required to exercise dashboard JavaScript")
        script = Path(__file__).with_name("dashboard_controls.js")
        result = subprocess.run([node, str(script)], input=DASHBOARD_HTML, text=True, encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_billing_guidance_does_not_block_other_models_or_overwrite_overload(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        class ProviderError(Exception):
            def __init__(self, code, message):
                super().__init__(message)
                self.code = code

        calls = []
        policy = ModelRetryPolicy(cooldown_seconds=0)

        def generate_content(*, model, **kwargs):
            calls.append(model)
            if model == "busy":
                raise ProviderError(503, "High demand")
            if model == "exhausted":
                raise ProviderError(429, "Check your plan and billing details. Quota exceeded: GenerateRequestsPerDayPerProjectPerModel-FreeTier")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        translate_batch(client, "busy", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=["exhausted", "available"], retry_policy=policy)
        self.assertEqual(calls, ["busy", "busy", "exhausted", "available"])
        self.assertEqual(policy.blocked, {"exhausted": "quota"})
        self.assertEqual(policy.last_failures, {"busy": "overload", "exhausted": "quota"})

    def test_daily_quota_falls_back_mid_session_and_skips_exhausted_model(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        class QuotaError(Exception):
            code = 429

        calls = []
        events = []
        policy = ModelRetryPolicy(cooldown_seconds=0)

        def generate_content(*, model, **kwargs):
            calls.append(model)
            if model == "primary" and calls.count("primary") > 1:
                raise QuotaError("Quota exceeded for tokens per day")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        page = PageContent(1, "Text", b"png", ())
        for _ in range(3):
            translate_batch(client, "primary", [page], {}, "", fallback_models=["secondary"], retry_policy=policy, event_callback=events.append)
        self.assertEqual(calls, ["primary", "primary", "secondary", "secondary"])
        self.assertEqual(policy.blocked["primary"], "quota")
        self.assertIn("retrying_quota", [event["status"] for event in events])

    def test_timeouts_are_per_request_and_attempt_limits_are_per_model(self):
        from homebrewery_converter.converter import ModelRetryPolicy, RequestTimeoutError, translate_batch
        from homebrewery_converter.extractor import PageContent

        calls = []
        waits = []
        policy = ModelRetryPolicy(clock_fn=lambda: 0, request_timeout_seconds=2.5, cooldown_seconds=7)

        def generate_content(*, model, config, **kwargs):
            calls.append(model)
            self.assertEqual(config.http_options.timeout, 2500)
            self.assertEqual(config.http_options.retry_options.attempts, 1)
            raise TimeoutError("Request timed out")

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        with self.assertRaises(RequestTimeoutError) as paused:
            translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=["secondary"], retry_policy=policy, sleep_fn=waits.append)
        self.assertEqual(calls, ["primary", "primary", "secondary", "secondary"])
        self.assertEqual(waits, [7, 7])
        self.assertEqual(paused.exception.status, "paused_timeout")

    def test_batch_deadline_limits_the_next_request_timeout(self):
        from homebrewery_converter.converter import ModelRetryPolicy, ServiceOverloadError, translate_batch
        from homebrewery_converter.extractor import PageContent

        class OverloadError(Exception):
            code = 503

        clock = [0]
        timeouts = []
        policy = ModelRetryPolicy(clock_fn=lambda: clock[0], request_timeout_seconds=90, cooldown_seconds=0, batch_retry_seconds=100)

        def generate_content(*, config, **kwargs):
            timeouts.append(config.http_options.timeout)
            clock[0] += 60
            raise OverloadError("High demand")

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        with self.assertRaises(ServiceOverloadError):
            translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=["secondary"], retry_policy=policy)
        self.assertEqual(timeouts, [90000, 40000])

    def test_exhausted_pools_have_separate_quota_and_overload_statuses(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch, ConversionPausedError
        from homebrewery_converter.extractor import PageContent

        class ProviderError(Exception):
            def __init__(self, code, message):
                super().__init__(message)
                self.code = code

        for code, message, expected in [(429, "tokens per day exhausted", "paused_quota"), (503, "high demand", "paused_overload")]:
            calls = []

            def generate_content(*, model, **kwargs):
                calls.append(model)
                raise ProviderError(code, message)

            client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
            with self.assertRaises(ConversionPausedError) as paused:
                translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", max_attempts=1, fallback_models=["secondary"], retry_policy=ModelRetryPolicy(cooldown_seconds=0))
            self.assertEqual(calls, ["primary", "secondary"])
            self.assertEqual(paused.exception.status, expected)

    def test_provider_retry_after_is_respected(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        class RateError(Exception):
            code = 429
            response = SimpleNamespace(headers={"Retry-After": "120"})

        calls = []
        waits = []

        def generate_content(**kwargs):
            calls.append(True)
            if len(calls) == 1:
                raise RateError("Requests per minute exceeded. Check your plan and billing details.")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        policy = ModelRetryPolicy(clock_fn=lambda: 0, cooldown_seconds=0)
        translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=[], retry_policy=policy, sleep_fn=waits.append)
        self.assertEqual(waits, [120])
        self.assertEqual(policy.blocked, {})

    def test_authentication_failure_does_not_cycle_models(self):
        from homebrewery_converter.converter import translate_batch
        from homebrewery_converter.extractor import PageContent

        class AuthError(Exception):
            code = 401

        calls = []

        def generate_content(*, model, **kwargs):
            calls.append(model)
            raise AuthError("UNAUTHENTICATED")

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        with self.assertRaises(AuthError):
            translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=["secondary"])
        self.assertEqual(calls, ["primary"])

    def test_web_dashboard_tracks_input_and_output_tokens(self):
        from homebrewery_converter import webapp

        manager = webapp.ConversionJobManager()
        manager._on_progress({
            "type": "progress",
            "input_tokens": 1200,
            "output_tokens": 400,
        })

        snapshot = manager.get_snapshot()
        self.assertEqual(snapshot["input_tokens"], 1200)
        self.assertEqual(snapshot["output_tokens"], 400)

    def test_web_catalog_exposes_registered_prompt_styles(self):
        from homebrewery_converter import webapp

        handler = webapp.ConverterUIHandler.__new__(webapp.ConverterUIHandler)
        handler.path = "/api/catalog"
        handler._send_json = Mock()
        with patch.object(webapp, "load_dotenv"), patch.object(webapp, "list_pdf_catalog", return_value=[]), patch.object(webapp, "list_markdown_outputs", return_value=[]):
            handler.do_GET()

        catalog = handler._send_json.call_args.args[0]
        self.assertEqual(
            {profile["id"] for profile in catalog["prompt_styles"]},
            {"generic", "adventures-in-middle-earth"},
        )

    def test_web_worker_passes_prompt_style_and_rejects_unknown_style(self):
        from homebrewery_converter import webapp

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "profile.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.save(pdf_path)
            received = {}

            def process(*args, **kwargs):
                received["prompt_style"] = args[1].prompt_style
                return 0

            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}), patch.object(webapp, "load_dotenv"), patch.object(webapp, "process_pdf", side_effect=process), patch.object(webapp, "ProviderRouter", return_value=SimpleNamespace(close=lambda: None)):
                manager = webapp.ConversionJobManager()
                started, message = manager.start_job({
                    "pdf": str(pdf_path),
                    "prompt_style": "adventures-in-middle-earth",
                })
                self.assertTrue(started, message)
                manager._thread.join(timeout=5)
                self.assertEqual(received["prompt_style"], "adventures-in-middle-earth")
                self.assertEqual(manager.get_snapshot()["prompt_style"], "adventures-in-middle-earth")

                started, message = manager.start_job({"pdf": str(pdf_path), "prompt_style": "unknown-style"})
                self.assertFalse(started)
                self.assertIn("Unknown prompt style", message)

    def test_web_worker_retains_overload_pause_status(self):
        from homebrewery_converter import webapp

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "pause.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.save(pdf_path)

            def pause_process(*args, progress_callback, **kwargs):
                progress_callback({"type": "progress", "status": "paused_overload", "message": "All models overloaded"})
                return EXIT_TOKEN_LIMIT_PAUSED

            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}), patch.object(webapp, "load_dotenv"), patch.object(webapp, "process_pdf", side_effect=pause_process), patch.object(webapp, "ProviderRouter", return_value=SimpleNamespace(close=lambda: None)):
                manager = webapp.ConversionJobManager()
                started, message = manager.start_job({"pdf": str(pdf_path)})
                self.assertTrue(started, message)
                manager._thread.join(timeout=5)
                self.assertEqual(manager.get_snapshot()["status"], "paused_overload")
                self.assertEqual(manager.get_snapshot()["last_error"], "All models overloaded")

    def test_retry_policy_preserves_quota_blocks_and_overload_cooldowns(self):
        from homebrewery_converter.converter import ModelRetryPolicy, build_model_candidate_chain

        policy = ModelRetryPolicy(clock_fn=lambda: 10, cooldown_seconds=60)
        policy.fail("quota-model", "quota", permanent=True)
        policy.fail("busy-model", "overload")
        self.assertEqual(policy.blocked, {"quota-model": "quota"})
        self.assertEqual(policy.cooldowns["busy-model"], 70)
        with patch.dict("os.environ", {"GEMINI_MODEL": "unexpected-model"}):
            self.assertEqual(build_model_candidate_chain("chosen", ["fallback"]), ["chosen", "fallback"])

    def test_web_artwork_job_does_not_require_api_key(self):
        from homebrewery_converter import webapp

        with tempfile.TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "test.pdf"
            with pymupdf.open() as document:
                document.new_page()
                document.save(pdf_path)
            with patch.dict("os.environ", {"GEMINI_API_KEY": ""}), patch.object(webapp, "load_dotenv"), patch.object(webapp, "extract_artwork_pdf", return_value=0) as extract, patch.object(webapp, "ProviderRouter") as client:
                manager = webapp.ConversionJobManager()
                started, message = manager.start_job({"pdf": str(pdf_path), "job_type": "artwork", "use_softmask": False})
                self.assertTrue(started, message)
                manager._thread.join(timeout=5)
                self.assertFalse(manager.get_snapshot()["running"])
                self.assertEqual(manager.get_snapshot()["status"], "completed")
                self.assertFalse(extract.call_args.args[1].use_softmask)
                client.assert_not_called()

    def test_model_receives_exact_asset_preview_and_layout_context(self):
        from types import SimpleNamespace
        from homebrewery_converter.converter import translate_batch
        from homebrewery_converter.extractor import extract_page

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
                image.clear_with(120)
                page.insert_image(pymupdf.Rect(40, 80, 140, 180), stream=image.tobytes("png"))
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            client = Mock()
            client.models.generate_content.return_value = SimpleNamespace(
                text=json.dumps({"markdown": "# Test", "glossary_terms": []}), usage_metadata=None)
            translate_batch(client, "test-model", [content], {}, "", fallback_models=[])
            contents = client.models.generate_content.call_args.kwargs["contents"]
            self.assertIn("bbox (40.0, 80.0, 140.0, 180.0)", contents[0])
            self.assertIn("not a verified caption", contents[0])
            self.assertIn(content.assets[0].path, contents[1])
            self.assertEqual(contents[2].inline_data.mime_type, "image/png")
            self.assertTrue(contents[2].inline_data.data.startswith(b"\x89PNG"))

    def test_translate_batch_preserves_output_with_validation_issues_without_retry(self):
        from homebrewery_converter.converter import ModelRetryPolicy, translate_batch
        from homebrewery_converter.extractor import PageContent

        source_text = (
            "2: Of Herbs and Stewed Rabbit\n1d12 (Animals)\n1. Boar\n1d12 (Plants)\n1. Wild garlic\n"
            + ("The travellers walk along the road with the Loremaster. " * 20)
        )
        page = PageContent(1, source_text, b"png", ())
        prompts_seen = []
        logs = []
        bad_md = (
            "## 2: Of Herbs and Stewed Rabbit\n"
            "**1d12 (Plants)**\n1. Wild garlic\n"
            "This section presents a series of lists of suggestions for the Loremaster, each corresponding to a Journey Event."
        )
        raw_response = json.dumps({"markdown": bad_md, "glossary_terms": []})

        def generate_content(*, contents, **kwargs):
            self.assertEqual(kwargs["model"], "primary")
            prompts_seen.append(contents)
            return SimpleNamespace(
                text=raw_response,
                usage_metadata=SimpleNamespace(
                    prompt_token_count=100,
                    cached_content_token_count=25,
                    candidates_token_count=50,
                ),
            )

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        result = translate_batch(
            client,
            "primary",
            [page],
            {},
            "",
            fallback_models=["secondary"],
            log_callback=logs.append,
            retry_policy=ModelRetryPolicy(cooldown_seconds=0),
            sleep_fn=lambda _: None,
            prompt_profile_id="adventures-in-middle-earth",
        )
        self.assertEqual(len(prompts_seen), 1)
        self.assertIn("Document-style guidance for Adventures in Middle-earth PDFs", prompts_seen[0][0])
        self.assertEqual(result["markdown"], bad_md)
        self.assertEqual(result["original_markdown"], bad_md)
        self.assertEqual(result["raw_response"], raw_response)
        self.assertTrue(any("1d12" in issue for issue in result["validation_issues"]))
        self.assertEqual(result["usage"]["total_tokens"], 150)
        self.assertEqual(result["usage"]["cached_input_tokens"], 25)
        self.assertTrue(any("output preserved, no retry" in line for line in logs))

    def test_resume_preserves_cached_batch_with_validation_issues_and_writes_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_path = root / "quality.pdf"
            with pymupdf.open() as document:
                page = document.new_page()
                page.insert_textbox(
                    pymupdf.Rect(40, 80, 500, 400),
                    "2: Of Herbs and Stewed Rabbit\n1d12 (Animals)\n1. Boar\n1d12 (Plants)\n1. Wild garlic",
                    fontsize=11,
                )
                document.save(pdf_path)

            good_md = (
                "## 2: Von Kräutern und geschmortem Kaninchen\n"
                "**1d12 (Tiere)**\n1. Wildschwein\n\n"
                "**1d12 (Pflanzen)**\n1. Bärlauch"
            )
            args = build_parser().parse_args([str(pdf_path), "--resume", "--no-extract-images"])
            with (
                patch.object(cli, "ROOT", root),
                patch.object(cli, "MARKDOWN_DIR", root / "markdown"),
                patch.object(cli, "translate_batch", return_value={"markdown": good_md, "glossary_terms": [], "usage": {}}) as translate,
            ):
                self.assertEqual(process_pdf(pdf_path, args, None, "test-model", 1, 72), 0)
                self.assertEqual(translate.call_count, 1)

                cache_file = next((root / "markdown/.cache/quality/batches").glob("*/batch-*.json"))
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                cached["markdown"] = "## 2: Of Herbs and Stewed Rabbit\n**1d12 (Plants)**\n1. Wild garlic"
                cache_file.write_text(json.dumps(cached), encoding="utf-8")

                self.assertEqual(process_pdf(pdf_path, args, None, "test-model", 1, 72), 0)
                self.assertEqual(translate.call_count, 1)
                self.assertIn(cached["markdown"], (root / "markdown/quality.md").read_text(encoding="utf-8"))
                report = json.loads((root / "markdown/quality.validation.json").read_text(encoding="utf-8"))
                self.assertEqual(report["policy"], "advisory")
                self.assertEqual(len(report["batches"]), 1)
                self.assertEqual(report["batches"][0]["pages"], [1])
                self.assertTrue(any("1d12" in issue for issue in report["batches"][0]["issues"]))

    def test_conversion_saves_paid_output_and_format_issues_without_additional_requests(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "paid.pdf"
            with pymupdf.open() as document:
                document.new_page().insert_text((72, 100), "1d12 (Animals) and 1d12 (Plants)")
                document.save(pdf_path)
            markdown = "{{note\nThis section contains untranslated text and a missing table.\n}}\n![Art](assets/missing.png)"
            response = json.dumps({"markdown": markdown, "glossary_terms": []})
            generate = Mock(return_value=SimpleNamespace(
                text=response,
                usage_metadata=SimpleNamespace(prompt_token_count=100, candidates_token_count=50),
            ))
            client = SimpleNamespace(models=SimpleNamespace(generate_content=generate))
            args = build_parser().parse_args([str(pdf_path), "--resume", "--no-extract-images"])
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"):
                self.assertEqual(process_pdf(pdf_path, args, client, "primary", 1, 72), 0)
                self.assertEqual(process_pdf(pdf_path, args, client, "primary", 1, 72), 0)
            generate.assert_called_once()
            output = root / "markdown/paid.md"
            expected_output = markdown.replace(
                "![Art](assets/missing.png)",
                "![Art](assets/missing.png) {blendmode:multiply}",
            ) + "\n"
            self.assertEqual(output.read_text(encoding="utf-8"), expected_output)
            cache_path = next((root / "markdown/.cache/paid/batches").glob("*/batch-*.json"))
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            self.assertEqual(cached["original_markdown"], markdown)
            self.assertEqual(cached["raw_response"], response)
            report = json.loads((root / "markdown/paid.validation.json").read_text(encoding="utf-8"))
            self.assertEqual(len(report["batches"]), 1)
            batch = report["batches"][0]
            self.assertEqual(batch["model"], "primary")
            self.assertEqual(batch["usage"]["total_tokens"], 150)
            self.assertEqual((root / "markdown" / batch["cache"]).resolve(), cache_path.resolve())
            self.assertTrue(any("1d12" in issue for issue in batch["issues"]))
            self.assertIn("Missing local image asset: assets/missing.png", batch["issues"])
            self.assertIn("Missing local image asset: assets/missing.png", report["document_issues"])

    def test_503_overload_falls_back_to_secondary_model_and_succeeds(self):
        from homebrewery_converter.converter import translate_batch
        from homebrewery_converter.extractor import PageContent

        class Fake503Error(Exception):
            code = 503

        called_models = []

        class FakeModels:
            def generate_content(self, *, model, contents, config):
                called_models.append(model)
                if model == "gemini-2.5-pro":
                    raise Fake503Error("503 UNAVAILABLE: This model is currently experiencing high demand.")

                class FakeResp:
                    text = json.dumps({"markdown": "# Translated", "glossary_terms": []})
                    usage_metadata = None

                return FakeResp()

        class FakeClient:
            models = FakeModels()

        page = PageContent(page_number=1, text="Hello", snapshot=b"png", asset_links=(), assets=())
        res = translate_batch(
            FakeClient(),
            "gemini-2.5-pro",
            [page],
            {},
            "",
            max_attempts=5,
            fallback_models=["gemini-3.8-flash"],
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["markdown"], "# Translated")
        self.assertEqual(called_models, ["gemini-2.5-pro"] * 5 + ["gemini-3.8-flash"])
        self.assertEqual(res["usage"]["model_used"], "gemini-3.8-flash")

    def test_404_deprecated_model_immediately_switches_to_gemini_3_8_flash(self):
        from homebrewery_converter.converter import translate_batch
        from homebrewery_converter.extractor import PageContent

        class Fake404Error(Exception):
            code = 404

        called_models = []

        class FakeModels:
            def generate_content(self, *, model, contents, config):
                called_models.append(model)
                if model == "gemini-2.5-flash":
                    raise Fake404Error(
                        "404 NOT_FOUND: This model models/gemini-2.5-flash is no longer available to new users. "
                        "Please update your code to use models/gemini-3.8-flash"
                    )

                class FakeResp:
                    text = json.dumps({"markdown": "# Erebor", "glossary_terms": []})
                    usage_metadata = None

                return FakeResp()

        class FakeClient:
            models = FakeModels()

        page = PageContent(page_number=1, text="Hello", snapshot=b"png", asset_links=(), assets=())
        res = translate_batch(
            FakeClient(),
            "gemini-2.5-flash",
            [page],
            {},
            "",
            max_attempts=5,
            fallback_models=["gemini-3.8-flash"],
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["markdown"], "# Erebor")
        self.assertEqual(called_models, ["gemini-2.5-flash", "gemini-3.8-flash"])
        self.assertEqual(res["usage"]["model_used"], "gemini-3.8-flash")

    def test_persistent_503_raises_token_limit_reached_for_safe_pause(self):
        from homebrewery_converter.converter import translate_batch, ServiceOverloadError
        from homebrewery_converter.extractor import PageContent

        class Fake503Error(Exception):
            code = 503

        class FakeModels:
            def generate_content(self, **_kwargs):
                raise Fake503Error("503 UNAVAILABLE: High demand")

        class FakeClient:
            models = FakeModels()

        page = PageContent(page_number=1, text="Hello", snapshot=b"png", asset_links=(), assets=())
        with self.assertRaises(ServiceOverloadError):
            translate_batch(
                FakeClient(),
                "gemini-2.5-flash",
                [page],
                {},
                "",
                max_attempts=3,
                fallback_models=["gemini-2.5-flash-lite"],
                sleep_fn=lambda _: None,
            )

    def test_apply_template_to_markdown_file_injects_erebor_css(self):
        from homebrewery_converter.webapp import apply_template_to_markdown_file

        with tempfile.TemporaryDirectory() as tmp:
            md_file = Path(tmp) / "sample-book.md"
            md_file.write_text("# Chapter 1\n\nSome text.\n", encoding="utf-8")
            apply_template_to_markdown_file(md_file, template_id="erebor")
            updated = md_file.read_text(encoding="utf-8")
            self.assertTrue(updated.startswith("```metadata\n"))
            self.assertIn("styleTemplate: 'adventures-in-middleearth'", updated)
            self.assertNotIn("```css", updated)
            self.assertTrue(updated.endswith("# Chapter 1\n\nSome text.\n"))


if __name__ == "__main__":
    unittest.main()