import unittest

from wippen.providers.presets import CHAT_PRESETS, ChatPreset, InputCapabilities


class PresetInputTests(unittest.TestCase):
    def test_deepseek_image_and_pdf_routes_are_model_specific(self):
        preset = CHAT_PRESETS["deepseek"]
        flash = preset.input_capabilities("deepseek-flash")
        self.assertEqual(flash, InputCapabilities(
            image_media_types=frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"}),
            pdf_mode="file_id",
            image_edge_limits=((1, 8192), (15, 4096)),
            image_bytes=32 * 1024**2, image_request_bytes=48 * 1024**2, max_images=600,
            tool_image_media_types=frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"}),
        ))
        self.assertEqual(preset.input_capabilities("deepseek-v4-pro"), InputCapabilities())

    def test_kimi_images_and_pdf_text_extraction_are_distinct(self):
        preset = CHAT_PRESETS["kimi"]
        for model in ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"):
            with self.subTest(model=model):
                capabilities = preset.input_capabilities(model)
                self.assertIn("image/png", capabilities.image_media_types)
                self.assertNotIn("image/svg+xml", capabilities.image_media_types)
                self.assertEqual(capabilities.pdf_mode, "text_extraction")
                self.assertIsNone(capabilities.image_edge_limit(1))
                self.assertEqual(capabilities.preferred_image_size, (4096, 2160))

    def test_unlisted_deprecated_and_cross_provider_models_are_unknown(self):
        kimi = CHAT_PRESETS["kimi"]
        self.assertIsNone(kimi.input_capabilities("custom-model"))
        self.assertIsNone(kimi.input_capabilities("kimi-k2.6"))
        self.assertIsNone(kimi.input_capabilities("deepseek-flash"))
        custom = ChatPreset("https://example.invalid/v1", "CUSTOM_API_KEY")
        self.assertIsNone(custom.input_capabilities("kimi-k3"))
