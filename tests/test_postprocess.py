from pathlib import Path

import unittest
from tempfile import TemporaryDirectory
from homebrewery_converter.postprocess import (
    assemble_batches,
    validate_markdown,
    apply_image_dimensions,
    validate_homebrewery_format,
    find_untranslated_english_lines,
    verify_batch_translation_completeness,
)
from homebrewery_converter.extractor import ExtractedAsset


class PostprocessTests(unittest.TestCase):
    def test_long_notes_are_wrapped_in_two_columns_and_short_notes_are_unchanged(self):
        short_note = "{{note\n### Short\n" + "short text " * 120 + "\n}}\n"
        long_note = "{{note\n##### Long\n" + "long text " * 160 + "\n}}\n"
        text = short_note + "\n" + long_note

        result = validate_homebrewery_format(text, repair=True)

        self.assertIn(short_note, result.text)
        self.assertIn("{{note,wide\n##### Long\n{{column-count:2\n", result.text)
        self.assertTrue(result.text.endswith("}}\n}}\n"))
        self.assertEqual(len(result.fixes), 1)
        self.assertRegex(result.fixes[0], r"wide two-column layout to long note \(\d+ words\)")
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])

    def test_long_note_repair_skips_existing_columns_and_code_examples(self):
        existing_columns = "{{note\n{{column-count:2\n" + "existing text " * 160 + "\n}}\n}}\n"
        code_only = "{{note\n```text\n" + "code " * 400 + "\n```\nshort note text\n}}\n"
        text = existing_columns + code_only

        result = validate_homebrewery_format(text, repair=True)

        self.assertTrue(result.text.startswith("{{note,wide\n{{column-count:2\n"))
        self.assertTrue(result.text.endswith(code_only))
        self.assertEqual(len(result.fixes), 1)
        self.assertIn("wide layout to two-column note", result.fixes[0])
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])

    def test_existing_wide_two_column_note_is_unchanged(self):
        text = "{{note,wide\n{{column-count:2\nshort text\n}}\n}}\n"
        result = validate_homebrewery_format(text, repair=True)
        self.assertEqual(result.text, text)
        self.assertEqual(result.fixes, [])

    def test_large_monster_statblocks_are_wide_and_small_or_existing_wide_ones_are_unchanged(self):
        small = "{{monster,frame\n### Small\n" + "short stat " * 20 + "\n}}\n"
        large = "{{monster,frame\n### Large\n" + "long stat " * 120 + "\n}}\n"
        already_wide = "{{monster,frame,wide\n### Already wide\n" + "long stat " * 120 + "\n}}\n"
        text = small + large + already_wide

        result = validate_homebrewery_format(text, repair=True)

        self.assertIn(small, result.text)
        self.assertIn("{{monster,frame,wide\n### Large\n", result.text)
        self.assertIn(already_wide, result.text)
        self.assertEqual(len(result.fixes), 1)
        self.assertIn("large monster statblock wide", result.fixes[0])
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])

    def test_repairs_orphaned_image_dimensions_and_is_idempotent(self):
        text = "Story ends here;{width:680px,height:315px}}\n"
        result = validate_homebrewery_format(text, repair=True)
        self.assertEqual(result.text, "Story ends here\n")
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.fixes), 1)
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])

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

    def test_format_repair_adds_multiply_blendmode_to_all_images(self):
        text = (
            "![First](first.png)\n"
            "![Second](second.png) {width:100px,blendmode:screen,float:right}\n"
            "```md\n![Example](example.png)\n```\n"
        )

        result = validate_homebrewery_format(text, repair=True)

        self.assertEqual(
            result.text,
            "![First](first.png) {blendmode:multiply}\n"
            "![Second](second.png) {width:100px,blendmode:multiply,float:right}\n"
            "```md\n![Example](example.png)\n```\n",
        )
        self.assertEqual(len(result.fixes), 2)
        self.assertEqual(result.errors, [])
        self.assertEqual(validate_homebrewery_format(result.text, repair=True).fixes, [])

    def test_format_validation_flags_images_without_multiply_blendmode(self):
        errors = validate_homebrewery_format(
            "![First](first.png)\n![Second](second.png) {blendmode:screen}"
        ).errors

        self.assertEqual(len(errors), 2)
        self.assertTrue(all("blendmode:multiply" in error for error in errors))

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

    def test_homebrewery_content_image_path_resolves_under_asset_root(self) -> None:
        with TemporaryDirectory() as directory:
            asset = Path(directory) / "assets" / "dropped" / "image.png"
            asset.parent.mkdir(parents=True)
            asset.write_bytes(b"png")
            self.assertEqual(validate_markdown("![art](/files/content/assets/dropped/image.png)", Path(directory)), [])
            errors = validate_markdown("![art](/files/content/assets/dropped/missing.png)", Path(directory))
            self.assertEqual(errors, ["Missing local image asset: assets/dropped/missing.png"])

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

    def test_detects_missing_dice_tables_and_untranslated_english_lines(self) -> None:
        source_pages = [
            "2: Of Herbs and Stewed Rabbit\n1d12 (Animals)\n1. Boar\n1d12 (Plants)\n1. Wild garlic\n"
            + ("The travellers walk along the ancient road with the Loremaster. " * 25)
        ]
        # Missing one 1d12 table and left in English
        defective_md = (
            "## 2: Of Herbs and Stewed Rabbit\n\n"
            "**1d12 (Plants)**\n1. Wild garlic\n\n"
            "This section presents a series of lists of suggestions for the Loremaster, each corresponding to a Journey Event.\n"
        )
        issues = verify_batch_translation_completeness(
            source_pages, defective_md, mode="translate", target_language="German"
        )
        self.assertTrue(any("1d12" in issue for issue in issues))
        self.assertTrue(any("Untranslated English" in issue for issue in issues))

        valid_german_md = (
            "## 2: Von Kräutern und geschmortem Kaninchen\n\n"
            "**1d12 (Tiere)**\n1. Wildschwein\n\n"
            "**1d12 (Pflanzen)**\n1. Bärlauch\n\n"
            + ("Die Reisenden wandern auf der alten Straße gemeinsam mit dem Wissensmeister durch das Land. " * 20)
        )
        self.assertEqual(
            verify_batch_translation_completeness(
                source_pages, valid_german_md, mode="translate", target_language="German"
            ),
            [],
        )
        self.assertEqual(find_untranslated_english_lines(valid_german_md), [])

    def test_format_validator_flags_untranslated_english_when_lang_is_de(self) -> None:
        doc = (
            "```metadata\ntitle: 'Test'\nlang: de\n```\n\n"
            "# - Events - Expanded\n\n"
            "This section presents a series of lists of suggestions for the Loremaster, each corresponding to a Journey Event.\n"
        )
        result = validate_homebrewery_format(doc, repair=False)
        self.assertTrue(any("untranslated English text" in err for err in result.errors))


if __name__ == "__main__":
    unittest.main()
