import tempfile
import unittest
from pathlib import Path

import pymupdf

from homebrewery_converter.extractor import extract_page


class ExtractorTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
