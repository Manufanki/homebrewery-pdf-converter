from pathlib import Path

import unittest
from tempfile import TemporaryDirectory
from homebrewery_converter.postprocess import assemble_batches, validate_markdown, apply_image_dimensions, validate_homebrewery_format
from homebrewery_converter.extractor import ExtractedAsset


class PostprocessTests(unittest.TestCase):
    def test_format_validator_repairs_stats_and_trait_spacing_idempotently(self):
        text = "{{monster,frame\n## Test\n**Armor Class** 12\n***First.*** One.\n\n***Second.*** Two.\n}}\n"
        self.assertEqual(len(validate_homebrewery_format(text).errors), 2)
        result = validate_homebrewery_format(text, repair=True)
        self.assertEqual(len(result.fixes), 2)
        self.assertEqual(result.errors, [])
        self.assertIn("**Armor Class** :: 12", result.text)
        self.assertIn(":\n***Second.", result.text)
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])
        self.assertEqual(assemble_batches([text]), result.text)

    def test_format_validator_preserves_code_examples_and_existing_separators(self):
        text = "```md\n{{monster\n**Armor Class** 12\n}}\n```\n{{monster\n**Armor Class** :: 12\n***First.*** One.\n:\n***Second.*** Two.\n}}\n"
        self.assertEqual(validate_homebrewery_format(text, repair=True).text, text)

    def test_image_width_and_height_are_inserted_and_preserve_other_attributes(self):
        asset = ExtractedAsset("assets/art.png", 120, 160, 180, 240, 29, 70, "240px", False)
        text = '![Art](assets/art.png) {width:99px,height:99px,float:right,border:"1px solid rgb(1, 2, 3)"}'
        expected = '![Art](assets/art.png) {width:240px,height:320px,float:right,border:"1px solid rgb(1, 2, 3)"}'
        self.assertEqual(apply_image_dimensions(text, [asset]), expected)
        self.assertEqual(apply_image_dimensions(expected, [asset]), expected)
        self.assertEqual(apply_image_dimensions("![Art](assets/art.png)", [asset]), "![Art](assets/art.png) {width:240px,height:320px}")

    def test_image_sizing_keeps_fenced_examples_and_unknown_images(self):
        asset = ExtractedAsset("assets/art.png", 100, 100, 100, 100, 20, 40, "133px", False)
        text = "```md\n![Art](assets/art.png)\n```\n![Other](https://example.com/art.png)\n"
        self.assertEqual(apply_image_dimensions(text, [asset]), text)

    def test_reused_image_preserves_each_occurrence_size(self):
        small = ExtractedAsset("assets/art.png", 100, 100, 100, 100, 20, 40, "133px", False)
        large = ExtractedAsset("assets/art.png", 100, 100, 200, 200, 40, 80, "267px", False)
        text = "![First](assets/art.png)\n![Second](assets/art.png)"
        expected = "![First](assets/art.png) {width:133px,height:133px}\n![Second](assets/art.png) {width:267px,height:267px}"
        self.assertEqual(apply_image_dimensions(text, [small, large]), expected)
        self.assertEqual(apply_image_dimensions(expected, [small, large]), expected)
        self.assertEqual(apply_image_dimensions("![Second](assets/art.png) {width:267px,height:267px}",
                                               [small, large]), expected.splitlines()[1])

    def test_valid_homebrewery_braces_and_table(self) -> None:
        text = "{{monster,frame\n## Example\n**Armor Class** :: 12\n}}"
        self.assertEqual(validate_markdown(text), [])

    def test_unmatched_braces_are_reported(self) -> None:
        self.assertIn("Unmatched opening brace", validate_markdown("{{note\nMissing close")[-1])
        self.assertIn("unmatched closing brace", validate_markdown("Extra }}")[0])

    def test_unclosed_fence_is_reported(self) -> None:
        self.assertEqual(validate_markdown("```text\nexample")[0], "Unclosed fenced code block.")

    def test_missing_local_asset_is_reported(self) -> None:
        with TemporaryDirectory() as directory:
            errors = validate_markdown("![art](assets/missing.png)", Path(directory))
            self.assertEqual(errors, ["Missing local image asset: assets/missing.png"])

    def test_assembly_joins_batches(self) -> None:
        result = assemble_batches(["# One", "# Two"])
        self.assertEqual(result, "# One\n\n# Two\n")

    def test_assembly_removes_outer_markdown_fence(self) -> None:
        result = assemble_batches(["```markdown\n# One\n```"])
        self.assertEqual(result, "# One\n")

    def test_assembly_removes_page_and_column_breaks_but_keeps_code_examples(self) -> None:
        result = assemble_batches(["# One\n\\column\n```text\n\\page\n```\n\\page\n# Two"])
        self.assertEqual(result, "# One\n```text\n\\page\n```\n# Two\n")

    def test_assembly_removes_stray_monster_frame_lines(self) -> None:
        result = assemble_batches(["{{monster,frame\n## Orc\nmonster,frame\n### Aktionen\n}}"])
        self.assertEqual(result, "{{monster,frame\n## Orc\n### Aktionen\n}}\n")

    def test_assembly_references_shared_template_without_embedding_css(self) -> None:
        result = assemble_batches(["# Erebor"], title="Erebor Adventures", template="erebor", lang="de")
        self.assertTrue(result.startswith("```metadata\ntitle: 'Erebor Adventures'"))
        self.assertIn("styleTemplate: 'adventures-in-middleearth'", result)
        self.assertNotIn("```css", result)
        self.assertNotIn("--Erebor_Crimson", result)
        self.assertTrue(result.endswith("\n```\n\n# Erebor\n"))


if __name__ == "__main__":
    unittest.main()
