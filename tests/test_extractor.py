import tempfile
import unittest
from pathlib import Path

import pymupdf

from homebrewery_converter.extractor import extract_page, _render_image_placement, _extract_image_bytes_with_transparency


class ExtractorTests(unittest.TestCase):
    def test_recovers_corrupt_jpeg_bytes_from_decodable_pdf_pixels(self) -> None:
        with pymupdf.open() as document:
            page = document.new_page(width=400, height=400)
            image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
            image.clear_with(120)
            xref = page.insert_image(pymupdf.Rect(40, 80, 140, 180), stream=image.tobytes("png"))
            with self.assertLogs("homebrewery_converter", level="WARNING"):
                processed = _extract_image_bytes_with_transparency(
                    document, xref, 0, {"image": b"\xdb\x09not-a-jpeg", "ext": "jpeg", "width": 100, "height": 100})
        self.assertIsNotNone(processed)
        image_data, extension, has_alpha, width, height = processed
        self.assertEqual((extension, has_alpha, width, height), ("png", False, 100, 100))
        self.assertEqual(pymupdf.Pixmap(image_data).pixel(50, 50), (120, 120, 120))

    def test_skips_undecodable_embedded_jpeg_bytes(self) -> None:
        with pymupdf.open() as document, self.assertLogs("homebrewery_converter", level="WARNING") as logs:
            document.new_page()
            processed = _extract_image_bytes_with_transparency(
                document, 999999, 0, {"image": b"\xdb\x09not-a-jpeg", "ext": "jpeg", "width": 100, "height": 100})
        self.assertIsNone(processed)
        self.assertIn("Skipping unreadable image xref=999999", logs.output[0])

    def test_uses_decodable_image_bytes_when_pdf_pixmap_fails(self) -> None:
        image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
        image.clear_with(120)
        image_data = image.tobytes("png")
        with pymupdf.open() as document:
            document.new_page()
            processed = _extract_image_bytes_with_transparency(
                document, 999999, 0, {"image": image_data, "ext": "png", "width": 100, "height": 100})
        self.assertEqual(processed, (image_data, "png", False, 100, 100))

    def test_excludes_page_background_beneath_prose_and_portraits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                background = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 400, 400), False)
                background.clear_with(240)
                portrait = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 100, 150), False)
                portrait.clear_with(80)
                for page_index in range(2):
                    page = document.new_page(width=400, height=400)
                    page.insert_image(page.rect, stream=background.tobytes("png"))
                    for left in (20, 220):
                        remaining = page.insert_textbox(pymupdf.Rect(left, 30, left + 160, 220), "Kelda and the travellers. " * 16, fontsize=10)
                        self.assertGreaterEqual(remaining, 0)
                    page.insert_image(pymupdf.Rect(40, 240, 140, 390), stream=portrait.tobytes("png"))
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            self.assertEqual(len(content.assets), 1)
            self.assertEqual(content.assets[0].bbox, (40.0, 240.0, 140.0, 390.0))

    def test_converts_single_channel_spot_color_artwork_to_browser_png(self) -> None:
        with pymupdf.open() as document:
            page = document.new_page(width=400, height=400)
            image = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 100, 100), False)
            image.clear_with(120)
            xref = page.insert_image(pymupdf.Rect(40, 80, 140, 180), stream=image.tobytes("png"))
            document.xref_set_key(xref, "ColorSpace", "[/DeviceN [/Black] /DeviceCMYK << /FunctionType 2 /Domain [0 1] /C0 [0 0 0 0] /C1 [0 0 0 1] /N 1 >>]")
            self.assertIn("DeviceN", str(pymupdf.Pixmap(document, xref).colorspace))
            processed = _extract_image_bytes_with_transparency(
                document, xref, 0, {"image": b"embedded-jpx", "ext": "jpx", "width": 100, "height": 100})
            self.assertIsNotNone(processed)
            image_data, extension, has_alpha, width, height = processed
            self.assertEqual((extension, has_alpha, width, height), ("png", False, 100, 100))
            self.assertTrue(image_data.startswith(b"\x89PNG"))
            self.assertEqual(pymupdf.Pixmap(image_data).colorspace.n, 3)

    def test_tiny_transform_values_are_valid_pdf_numbers(self) -> None:
        image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
        image.clear_with(120)
        rendered = _render_image_placement(image.tobytes("png"),
                                           pymupdf.Matrix(100, 5.96e-8, -1.14e-5, 100, 0, 0),
                                           pymupdf.Rect(0, 0, 100, 100), 72, False)
        self.assertEqual(rendered.pixel(50, 50), (120, 120, 120))

    def test_preserves_high_resolution_artwork_and_each_visible_placement(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1000, 1000), False)
                image.clear_with(120)
                xref = page.insert_image(pymupdf.Rect(240, 240, 340, 340), stream=image.tobytes("png"))
                page.insert_image(pymupdf.Rect(40, 80, 140, 180), xref=xref)
                page.insert_text((40, 195), "Figure 1: The northern gate")
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)

            self.assertEqual(len(content.asset_links), 1)
            self.assertEqual(len(content.assets), 2)
            self.assertEqual(content.assets[0].bbox, (40.0, 80.0, 140.0, 180.0))
            self.assertEqual(content.assets[1].bbox, (240.0, 240.0, 340.0, 340.0))
            self.assertIn("The northern gate", content.assets[0].nearby_text)
            self.assertIn("bbox", content.assets[0].format_for_prompt())
            self.assertTrue(content.assets[0].preview.startswith(b"\x89PNG"))

    def test_preserves_full_page_illustrations_and_small_content_images(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
                image.clear_with(120)
                xref = page.insert_image(page.rect, stream=image.tobytes("png"))
                page.insert_image(pymupdf.Rect(20, 20, 60, 60), xref=xref)
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            self.assertEqual(len(content.assets), 2)

    def test_rotated_asset_does_not_capture_surrounding_page_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 200), False)
                image.clear_with(120)
                page.insert_image(pymupdf.Rect(40, 80, 240, 180), stream=image.tobytes("png"), rotate=90)
                page.draw_rect(pymupdf.Rect(40, 80, 100, 140), color=(1, 0, 0), fill=(1, 0, 0))
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            self.assertEqual(len(content.assets), 1)
            extracted = pymupdf.Pixmap(str(root / content.asset_links[0]))
            self.assertEqual((extracted.width, extracted.height), (200, 100))
            self.assertEqual(extracted.pixel(10, 10), (120, 120, 120))
            self.assertEqual(extracted.pixel(190, 90), (120, 120, 120))

    def test_adjacent_image_tiles_form_one_complete_illustration(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
                image.clear_with(80)
                page.insert_image(pymupdf.Rect(40, 80, 140, 180), stream=image.tobytes("png"))
                image.clear_with(180)
                page.insert_image(pymupdf.Rect(140, 80, 240, 180), stream=image.tobytes("png"))
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            self.assertEqual(len(content.assets), 1)
            self.assertEqual(content.assets[0].source_kind, "composite artwork crop")
            self.assertEqual(content.assets[0].bbox, (40.0, 80.0, 240.0, 180.0))
            extracted = pymupdf.Pixmap(str(root / content.asset_links[0]))
            self.assertEqual(extracted.pixel(10, 10), (80, 80, 80))
            self.assertEqual(extracted.pixel(190, 10), (180, 180, 180))

    def test_extracts_vector_illustration_without_embedded_images(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=400, height=400)
                for offset in range(4):
                    page.draw_circle((120 + offset * 10, 140), 50, color=(0, 0, 0))
                content = extract_page(document, 0, root / "assets" / "sample", root / "snapshots",
                                       "sample", 72, {}, render_snapshot=False)
            self.assertEqual(len(content.assets), 1)
            self.assertEqual(content.assets[0].source_kind, "vector artwork crop")
            self.assertTrue((root / content.asset_links[0]).is_file())

    def test_extracts_text_and_renders_page_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            pdf_path = root / "sample.pdf"
            document = pymupdf.open()
            page = document.new_page(width=400, height=400)
            page.insert_text((72, 72), "Synthetic test page")
            source_image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
            for y in range(100):
                for x in range(100):
                    source_image.set_pixel(x, y, ((x * 3) % 256, (y * 5) % 256, ((x + y) * 2) % 256))
            image_path = root / "figure.png"
            source_image.save(image_path)
            page.insert_image(pymupdf.Rect(50, 100, 150, 200), filename=str(image_path))
            document.save(pdf_path)
            document.close()

            with pymupdf.open(pdf_path) as source:
                content = extract_page(
                    source,
                    0,
                    root / "assets" / "sample",
                    root / "snapshots",
                    "sample",
                    72,
                    {},
                )

            self.assertEqual(content.page_number, 1)
            self.assertIn("Synthetic test page", content.text)
            self.assertTrue(content.snapshot.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertTrue((root / "snapshots" / "page-0001.png").is_file())
            self.assertEqual(len(content.asset_links), 1)
            self.assertTrue((root / content.asset_links[0]).is_file())
            self.assertEqual(len(content.assets), 1)
            self.assertAlmostEqual(content.assets[0].pdf_width_pt, 100.0, places=0)
            self.assertAlmostEqual(content.assets[0].pdf_height_pt, 100.0, places=0)
            self.assertIn("px", content.assets[0].recommended_width)
            self.assertEqual(content.assets[0].recommended_height, content.assets[0].recommended_width)
            self.assertIn("height:", content.assets[0].format_for_prompt())

    def test_preserves_transparent_image_and_unmasked_image_without_background_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            pdf_path = root / "transparent.pdf"
            document = pymupdf.open()
            page = document.new_page(width=612, height=792)

            # 1) Create an RGBA image with transparency and gradient colors
            rgba_image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 160), True)
            for y in range(160):
                for x in range(120):
                    alpha = 0 if x < 20 else 220
                    rgba_image.set_pixel(x, y, ((x * 2) % 256, (y * 3) % 256, ((x + y) * 4) % 256, alpha))
            rgba_path = root / "rgba_art.png"
            rgba_image.save(rgba_path)
            page.insert_image(pymupdf.Rect(60, 80, 240, 320), filename=str(rgba_path))

            # 2) Create an opaque image with a solid background; it must remain unchanged.
            shadow_image = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 100, 100), False)
            shadow_image.clear_with(20)
            shadow_path = root / "shadow.png"
            shadow_image.save(shadow_path)
            page.insert_image(pymupdf.Rect(300, 100, 420, 220), filename=str(shadow_path))

            document.save(pdf_path)
            document.close()

            logs: list[str] = []
            with pymupdf.open(pdf_path) as source:
                content = extract_page(
                    source,
                    0,
                    root / "assets" / "transparent",
                    root / "snapshots",
                    "transparent",
                    72,
                    {},
                    log_callback=logs.append,
                )

            self.assertEqual(len(content.assets), 2)
            transparent_asset = next(asset for asset in content.assets if asset.has_transparency)
            opaque_asset = next(asset for asset in content.assets if not asset.has_transparency)
            self.assertTrue(transparent_asset.path.endswith(".png"))
            self.assertAlmostEqual(transparent_asset.pdf_width_pt, 180.0, places=0)
            self.assertAlmostEqual(transparent_asset.pdf_height_pt, 240.0, places=0)
            self.assertEqual(transparent_asset.recommended_width, "240px")
            self.assertEqual(transparent_asset.recommended_height, "320px")
            extracted_pix = pymupdf.Pixmap(str(root / transparent_asset.path))
            self.assertEqual(extracted_pix.alpha, 1)
            self.assertEqual(opaque_asset.path.rsplit(".", 1)[-1], "png")
            with pymupdf.open(pdf_path) as source:
                opaque_xref = next(
                    image[0] for image in source[0].get_images(full=True)
                    if source.extract_image(image[0]).get("width") == 100
                )
                self.assertEqual(
                    (root / opaque_asset.path).read_bytes(),
                    source.extract_image(opaque_xref)["image"],
                )
            self.assertTrue(any("transparent PNG" in line for line in logs))
            with pymupdf.open(pdf_path) as source:
                opaque_content = extract_page(
                    source, 0, root / "assets" / "no-mask", root / "no-snapshots",
                    "no-mask", 72, {}, use_softmask=False, render_snapshot=False,
                )
                self.assertEqual(len(opaque_content.assets), 2)
                self.assertTrue(all(not asset.has_transparency for asset in opaque_content.assets))
                self.assertEqual(opaque_content.snapshot, b"")
                self.assertFalse((root / "no-snapshots").exists())
                masked_xref = next(image[0] for image in source[0].get_images(full=True) if image[1])
                base_image = source.extract_image(masked_xref)["image"]
                self.assertIn(base_image, [(root / asset.path).read_bytes() for asset in opaque_content.assets])

    def test_can_skip_image_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            document = pymupdf.open()
            page = document.new_page(width=400, height=400)
            page.insert_text((72, 72), "Keep extracting page text")
            source_image = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
            source_image.clear_with(120)
            image_path = root / "figure.png"
            source_image.save(image_path)
            page.insert_image(pymupdf.Rect(50, 100, 150, 200), filename=str(image_path))

            content = extract_page(
                document,
                0,
                root / "assets" / "sample",
                root / "snapshots",
                "sample",
                72,
                {},
                extract_images=False,
            )

            self.assertIn("Keep extracting page text", content.text)
            self.assertEqual(content.asset_links, ())
            self.assertEqual(content.assets, ())
            document.close()

    def test_multi_column_text_extraction_preserves_reading_order_and_all_tables(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with pymupdf.open() as document:
                page = document.new_page(width=600, height=800)
                # Running header and footer page number should be filtered out
                page.insert_text((220, 40), "The Road Goes Ever On", fontsize=10)
                page.insert_text((300, 770), "4", fontsize=10)
                # Left column: title, quote, and 1d12 (Animals) table at bottom
                page.insert_textbox(
                    pymupdf.Rect(40, 100, 280, 260),
                    "Events Expanded\nIt is a dangerous business going out your door.",
                    fontsize=11,
                )
                page.insert_textbox(
                    pymupdf.Rect(40, 500, 280, 700),
                    "2: Of Herbs and Stewed Rabbit\n1d12 (Animals)\n1. Boar\n2. Goat/sheep\n12. Wood pigeon/wild fowl",
                    fontsize=10,
                )
                # Right column: 1d12 (Plants) at top and 5: Agents of the Enemy at bottom
                page.insert_textbox(
                    pymupdf.Rect(310, 90, 560, 300),
                    "1d12 (Plants)\n1. Wild garlic/wild onions\n2. Wild potatoes/turnips\n12. Duckweed/chickweed",
                    fontsize=10,
                )
                page.insert_textbox(
                    pymupdf.Rect(310, 500, 560, 700),
                    "5: Agents of the Enemy\n1d10\n1. Spying Crebain",
                    fontsize=10,
                )
                content = extract_page(
                    document,
                    0,
                    root / "assets" / "sample",
                    root / "snapshots",
                    "sample",
                    72,
                    {},
                    extract_images=False,
                    render_snapshot=False,
                )

            self.assertNotIn("The Road Goes Ever On", content.text)
            self.assertIn("1d12 (Animals)", content.text)
            self.assertIn("1d12 (Plants)", content.text)
            self.assertLess(content.text.index("Events Expanded"), content.text.index("1d12 (Animals)"))
            self.assertLess(content.text.index("1d12 (Animals)"), content.text.index("1d12 (Plants)"))
            self.assertLess(content.text.index("1d12 (Plants)"), content.text.index("5: Agents of the Enemy"))


if __name__ == "__main__":
    unittest.main()
