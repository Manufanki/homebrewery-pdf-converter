import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
                return {"markdown": f"![Art]({pages[0].assets[0].path})", "glossary_terms": [], "usage": {}}

            args = build_parser().parse_args([str(pdf_path), "--resume"])
            with patch.object(cli, "ROOT", root), patch.object(cli, "MARKDOWN_DIR", root / "markdown"), patch.object(cli, "translate_batch", side_effect=fake_translate) as translate:
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72), 0)
                output = root / "markdown/book.md"
                self.assertIn("{width:240px,height:320px}", output.read_text())
                cache = next((root / "markdown/.cache/book/batches").glob("*/batch-*.json"))
                cached = json.loads(cache.read_text())
                cached.pop("artwork_metadata")
                cached["markdown"] = cached["markdown"].replace(",height:320px", "")
                cache.write_text(json.dumps(cached))
                self.assertEqual(process_pdf(pdf_path, args, None, "test", 1, 72), 0)
                self.assertEqual(translate.call_count, 1)
                self.assertIn("{width:240px,height:320px}", output.read_text())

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
        self.assertEqual(calls, ["primary", "secondary", "primary", "secondary"])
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
                raise RateError("Requests per minute exceeded")
            return SimpleNamespace(text=json.dumps({"markdown": "# Result", "glossary_terms": []}), usage_metadata=None)

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        translate_batch(client, "primary", [PageContent(1, "Text", b"png", ())], {}, "", fallback_models=[], retry_policy=ModelRetryPolicy(clock_fn=lambda: 0, cooldown_seconds=0), sleep_fn=waits.append)
        self.assertEqual(waits, [120])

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

            with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}), patch.object(webapp, "load_dotenv"), patch.object(webapp, "process_pdf", side_effect=pause_process), patch.object(webapp.genai, "Client", return_value=SimpleNamespace(close=lambda: None)):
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
            with patch.dict("os.environ", {"GEMINI_API_KEY": ""}), patch.object(webapp, "load_dotenv"), patch.object(webapp, "extract_artwork_pdf", return_value=0) as extract, patch.object(webapp.genai, "Client") as client:
                manager = webapp.ConversionJobManager()
                started, message = manager.start_job({"pdf": str(pdf_path), "job_type": "artwork", "use_softmask": False})
                self.assertTrue(started, message)
                manager._thread.join(timeout=5)
                self.assertFalse(manager.get_snapshot()["running"])
                self.assertEqual(manager.get_snapshot()["status"], "completed")
                self.assertFalse(extract.call_args.args[1].use_softmask)
                client.assert_not_called()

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
        self.assertEqual(called_models, ["gemini-2.5-pro", "gemini-3.8-flash"])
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