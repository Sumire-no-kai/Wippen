"""Connection settings for services using the Chat Completions adapter."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ChatPreset:
    """A documented endpoint and its dedicated credential variable."""

    base_url: str
    key_env: str


# Official API references checked on 2026-12-01. Models and limits are chosen
# explicitly because the compatible endpoint can serve several model families.
CHAT_PRESETS = {
    "deepseek": ChatPreset("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "kimi": ChatPreset("https://api.moonshot.ai/v1", "MOONSHOT_API_KEY"),
}
CUSTOM_CHAT_KEY = "WIPPEN_CHAT_API_KEY"
