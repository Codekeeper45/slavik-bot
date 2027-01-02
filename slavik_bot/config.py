from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _load_google_genai_keys() -> tuple[str, ...]:
    raw: list[str] = []
    for var in ("GOOGLE_GENAI_API_KEYS", "GOOGLE_GENAI_API_KEY"):
        val = os.getenv(var, "")
        for part in val.split(","):
            k = part.strip()
            if k and k not in raw:
                raw.append(k)
    return tuple(raw)


@dataclass
class Settings:
    telegram_api_id: int = int(os.getenv("TELEGRAM_API_ID", "0"))
    telegram_api_hash: str = os.getenv("TELEGRAM_API_HASH", "")
    telegram_phone: str = os.getenv("TELEGRAM_PHONE", "")
    telegram_device_model: str = os.getenv("TELEGRAM_DEVICE_MODEL", "MindGame Desktop")
    session_path: Path = BASE_DIR / "data" / "slavik"

    owner_id: int = int(os.getenv("OWNER_ID", "1529155574"))
    owner_username: str = os.getenv("OWNER_USERNAME", "Embir1")
    bot_name: str = os.getenv("BOT_NAME", "Славик")

    opencode_go_base_url: str = os.getenv("OPENCODE_GO_BASE_URL", "https://opencode.ai/zen/go/v1").rstrip("/")
    opencode_go_api_key: str = os.getenv("OPENCODE_GO_API_KEY", "")

    openrouter_base_url: str = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")

    nanogpt_base_url: str = os.getenv("NANOGPT_BASE_URL", "https://api.nano-gpt.com/api/v1").rstrip("/")
    nanogpt_api_key: str = os.getenv("NANOGPT_API_KEY", "")

    # Embro's own muse2api gateway on Kubik: creative ideas (llm.muse_idea) and Muse Image 2 when it is chosen
    # as the image model explicitly. It never replaces GPT Image on its own (Embro, 23.12).
    muse_image_base_url: str = os.getenv("MUSE_IMAGE_BASE_URL", "http://127.0.0.1:18610/v1").rstrip("/")
    muse_image_api_key: str = os.getenv("MUSE_IMAGE_API_KEY", "")
    muse_image_model: str = os.getenv("MUSE_IMAGE_MODEL", "muse-image")

    cliproxy_base_url: str = os.getenv("CLIPROXY_BASE_URL", "http://127.0.0.1:8317/v1").rstrip("/")
    cliproxy_api_key: str = os.getenv("CLIPROXY_API_KEY", "")
    cliproxy_management_password: str = os.getenv("CLIPROXY_MANAGEMENT_PASSWORD", "")
    # Any OpenAI-compatible provider (base URL + key); its models are chosen as `custom/<model>`.
    # The web panel can override all three (stored in SQLite, the key is never sent back).
    custom_llm_base_url: str = os.getenv("CUSTOM_LLM_BASE_URL", "").rstrip("/")
    custom_llm_api_key: str = os.getenv("CUSTOM_LLM_API_KEY", "")
    custom_llm_models: str = os.getenv("CUSTOM_LLM_MODELS", "")
    fish_audio_api_key: str = os.getenv("FISH_AUDIO_API_KEY", "")
    # Archive of the Toster Script AI shows (built on the laptops and synced to Kubik, read-only here).
    toster_archive_db: str = os.getenv("TOSTER_ARCHIVE_DB", "/home/hermes/projects/toster-archive/data/toster.db")
    toster_archive_chats: str = os.getenv("TOSTER_ARCHIVE_CHATS", "-1002567687026,-1001953788663,-1003931608844")
    fish_audio_model: str = os.getenv("FISH_AUDIO_MODEL", "s3-pro-free")
    google_genai_api_keys: tuple[str, ...] = _load_google_genai_keys()
    gemini_tts_model: str = os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts")
    tavily_api_key: str = os.getenv("TAVILY_API_KEY", "")
    saucenao_api_key: str = os.getenv("SAUCENAO_API_KEY", "")
    serpapi_api_key: str = os.getenv("SERPAPI_API_KEY", "")

    web_host: str = os.getenv("WEB_HOST", "100.85.202.124")
    web_port: int = int(os.getenv("WEB_PORT", "8790"))
    web_panel_token: str = os.getenv("WEB_PANEL_TOKEN", "")
    web_trust_tailscale: bool = os.getenv("WEB_TRUST_TAILSCALE", "0").strip().lower() in ("1", "true", "yes")
    web_tailscale_allowed_user: str = os.getenv("WEB_TAILSCALE_ALLOWED_USER", "").strip().lower()

    db_path: Path = BASE_DIR / "data" / "slavik.db"
    cache_dir: Path = BASE_DIR / "data" / "cache"

    # Runtime defaults (editable live in Web Panel / SQLite settings)
    default_chat_model: str = "gpt-6.1-terra"
    default_aux_model: str = "opencode-go/deepseek-v4.1-flash"
    default_scan_fallback_models: str = os.getenv(
        "DEFAULT_SCAN_FALLBACK_MODELS", "gpt-6-luna,grok-3-mini-fast"
    )
    default_audio_model: str = "gemini-3.8-flash"
    default_video_model: str = os.getenv("DEFAULT_VIDEO_MODEL", "opencode-go/muse-ember-1.1")
    default_video_director_model: str = os.getenv("DEFAULT_VIDEO_DIRECTOR_MODEL", "gpt-6.2-sol")
    default_image_model: str = "gpt-image-2.6"
    default_music_model: str = os.getenv("DEFAULT_MUSIC_MODEL", "openrouter/google/lyria-4")
    default_tts_provider: str = "fish"  # fish | gemini | edge | grok
    default_tts_voice: str = "6ada82e315e648b6a30a2e2210844cbf"  # Fish Audio: Дерзкий Парень
    default_reasoning_effort: str = "auto"
    default_aliases: tuple[str, ...] = ("славик", "слава", "слав", "рейнхард", "slavik")

    # Anti-ban safety limits
    global_max_msgs_per_min: int = 14
    min_cross_chat_gap_sec: float = 1.5
    max_burst_messages: int = 3
    live_context_char_budget: int = 28000
    max_stored_msgs_per_chat: int = 25000


settings = Settings()
