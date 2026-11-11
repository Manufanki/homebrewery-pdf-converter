import unittest

from homebrewery_converter.prompts import (
    CONVERT_ONLY_SYSTEM_PROMPT,
    DEFAULT_PROMPT_PROFILE,
    IMAGE_FIDELITY_PROMPT,
    PROMPT_PROFILES,
    TRANSLATE_SYSTEM_PROMPT,
    get_prompt_profile,
    get_system_prompt,
    list_prompt_profiles,
)


class PromptProfileTests(unittest.TestCase):
    def test_generic_is_default_and_preserves_existing_prompt(self):
        self.assertEqual(DEFAULT_PROMPT_PROFILE, "generic")
        self.assertEqual(
            get_system_prompt(),
            TRANSLATE_SYSTEM_PROMPT + IMAGE_FIDELITY_PROMPT,
        )
        self.assertEqual(
            get_system_prompt(mode="convert"),
            CONVERT_ONLY_SYSTEM_PROMPT + IMAGE_FIDELITY_PROMPT,
        )

    def test_adventures_in_middle_earth_profile_contains_note_and_continuity_guidance(self):
        prompt = get_system_prompt(prompt_profile_id="adventures-in-middle-earth")

        self.assertIn("{{note,wide", prompt)
        self.assertIn("{{column-count:2", prompt)
        self.assertIn("printed page or conversion-batch boundary", prompt)
        self.assertIn("continuation of the same body passage", prompt)
        self.assertNotIn("{{note,wide", get_system_prompt())

    def test_profile_applies_to_convert_only_and_translated_prompts(self):
        convert_prompt = get_system_prompt(
            mode="convert",
            prompt_profile_id="adventures-in-middle-earth",
        )
        translated_prompt = get_system_prompt(
            target_language="French",
            prompt_profile_id="adventures-in-middle-earth",
        )

        self.assertIn(CONVERT_ONLY_SYSTEM_PROMPT, convert_prompt)
        self.assertIn("do NOT translate", convert_prompt)
        self.assertIn("into French Homebrewery V3 Markdown", translated_prompt)
        self.assertIn("{{note,wide", convert_prompt)
        self.assertIn("{{note,wide", translated_prompt)

    def test_profiles_expose_stable_version_and_context_limit(self):
        self.assertEqual(get_prompt_profile().version, 1)
        self.assertEqual(PROMPT_PROFILES["generic"].continuity_context_chars, 2500)
        self.assertEqual(
            PROMPT_PROFILES["adventures-in-middle-earth"].continuity_context_chars,
            5000,
        )
        self.assertEqual(
            {profile["id"] for profile in list_prompt_profiles()},
            {"generic", "adventures-in-middle-earth"},
        )

    def test_unknown_profile_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown prompt style"):
            get_system_prompt(prompt_profile_id="unknown")
        with self.assertRaisesRegex(ValueError, "Unknown prompt style"):
            get_system_prompt(prompt_profile_id=123)


if __name__ == "__main__":
    unittest.main()