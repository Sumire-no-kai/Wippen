"""Connection settings for services using the Chat Completions adapter."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class InputCapabilities:
    """Documented input routes for a known model, which always accepts text."""

    image_media_types: frozenset[str] = frozenset()
    pdf_mode: Literal["inline", "file_id", "text_extraction"] | None = None
    # Each pair is (minimum image count in a request, hard maximum pixels per edge).
    image_edge_limits: tuple[tuple[int, int], ...] = ()
    tool_image_media_types: frozenset[str] = frozenset()
    tool_pdf: bool = False
    image_bytes: int | None = None
    image_request_bytes: int | None = None
    max_images: int | None = None
    preferred_image_size: tuple[int, int] | None = None

    def image_edge_limit(self, count: int) -> int | None:
        """Select the tightest declared edge for a request with this many images."""
        return min((edge for threshold, edge in self.image_edge_limits if count >= threshold), default=None)


@dataclass(frozen=True)
class ChatPreset:
    """A documented endpoint and its dedicated credential variable."""

    base_url: str
    key_env: str
    _model_inputs: tuple[tuple[str, InputCapabilities], ...] = ()

    def input_capabilities(self, model: str) -> InputCapabilities | None:
        """Look up an exact model ID, leaving unlisted models unknown."""
        for model_id, capabilities in self._model_inputs:
            if model_id == model:
                return capabilities
        return None


# Official model and input references checked on 2026-12-02.
# https://api-docs.deepseek.com/api/list-models/
# https://api-docs.deepseek.com/guides/vision/
# https://api-docs.deepseek.com/guides/document_parsing/
STANDARD_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
_DEEPSEEK_FLASH = InputCapabilities(
    image_media_types=STANDARD_IMAGE_TYPES,
    pdf_mode="file_id",
    image_edge_limits=((1, 8192), (15, 4096)),
    image_bytes=32 * 1024**2, image_request_bytes=48 * 1024**2, max_images=600,
    tool_image_media_types=STANDARD_IMAGE_TYPES,
)

# https://platform.kimi.ai/docs/models
# https://platform.kimi.ai/docs/guide/use-kimi-vision-model
# https://platform.kimi.ai/docs/guide/use-kimi-api-for-file-based-qa
_KIMI_K3 = InputCapabilities(
    image_media_types=frozenset({
        "image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp", "image/heic", "image/heif",
    }),
    pdf_mode="text_extraction",
    # The published dimensions are recommended, used here as an intake target.
    preferred_image_size=(4096, 2160), image_request_bytes=100_000_000,
)

CHAT_PRESETS = {
    "deepseek": ChatPreset("https://api.deepseek.com", "DEEPSEEK_API_KEY", (
        ("deepseek-flash", _DEEPSEEK_FLASH),
        ("deepseek-v4-pro", InputCapabilities()),
    )),
    "kimi": ChatPreset("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY", (
        ("kimi-k3.1-pro", _KIMI_K3),
        ("kimi-k3.1-pro-highspeed", _KIMI_K3),
        ("kimi-k3", _KIMI_K3),
    )),
}
CUSTOM_CHAT_KEY = "WIPPEN_CHAT_API_KEY"
CHAT_BASE_URL_ENV = {"deepseek": "DEEPSEEK_BASE_URL", "kimi": "MOONSHOT_BASE_URL", None: "WIPPEN_CHAT_BASE_URL"}
