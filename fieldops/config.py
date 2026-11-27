import re
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path.cwd()
ASSETS = Path(__file__).resolve().parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(ROOT / ".env", ROOT / ".env.local"), extra="ignore", hide_input_in_errors=True
    )
    ai_provider: Literal["demo", "gemini", "openrouter", "foundry", "compatible"] = "demo"
    ai_chat_url: str = ""
    ai_model: str = ""
    ai_api_key: str = Field(default="", repr=False)
    ai_auth_header: Literal["bearer", "api-key"] = "bearer"
    ai_timeout_seconds: float = 25
    gemini_thinking_level: Literal["", "minimal", "low", "medium", "high"] = ""
    voice_enabled: bool = False
    voice_gemini_model: str = "gemini-3.1-flash-lite"
    research_enabled: bool = False
    research_provider: Literal["gemini"] = "gemini"
    research_model: str = ""
    research_api_key: str = Field(default="", repr=False)
    public_base_url: str = ""
    # Set only in hosted deployments. Local development remains on SQLite.
    database_url: str = Field(default="", repr=False)
    database_path: str = "data/fieldops.sqlite3"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    project_timezone: str = "UTC"
    default_language: Literal["es", "en"] = "en"
    web_enabled: bool = False
    simulator_enabled: bool = True
    simulator_token: str = Field(default="", repr=False)
    # Internal operations console. Keep disabled unless it is explicitly configured.
    admin_enabled: bool = False
    admin_username: str = ""
    admin_password: str = Field(default="", repr=False)
    synthetic_only: bool = True
    # True selects deterministic supplier availability; false selects user handoff.
    whatsapp_enabled: bool = False
    whatsapp_app_secret: str = Field(default="", repr=False)
    whatsapp_verify_token: str = Field(default="", repr=False)
    whatsapp_access_token: str = Field(default="", repr=False)
    whatsapp_phone_number_id: str = ""
    # Displayed business number for click-to-chat links, never the Graph API ID.
    whatsapp_business_phone_number: str = ""
    whatsapp_api_version: str = ""
    # Each approved template has one body text parameter.
    whatsapp_reminder_template: str = ""
    whatsapp_reminder_template_language: str = "es"
    whatsapp_reminder_template_es: str = ""
    whatsapp_reminder_template_es_language: str = "es"
    whatsapp_reminder_template_es_parameter: str = "recordatorio"
    whatsapp_reminder_template_en: str = ""
    whatsapp_reminder_template_en_language: str = "en"
    whatsapp_reminder_template_en_parameter: str = "reminder"

    def reminder_template_for(self, language):
        """Never send a template in a different language as an implicit fallback."""
        if language not in {"es", "en"}:
            return None
        name = getattr(self, f"whatsapp_reminder_template_{language}")
        locale = getattr(self, f"whatsapp_reminder_template_{language}_language")
        if name:
            return name, locale, getattr(self, f"whatsapp_reminder_template_{language}_parameter")
        if self.whatsapp_reminder_template and self.whatsapp_reminder_template_language.split("_")[0].lower() == language:
            return self.whatsapp_reminder_template, self.whatsapp_reminder_template_language, ""
        return None

    @model_validator(mode="after")
    def valid_configuration(self):
        ZoneInfo(self.project_timezone)
        for name in (self.whatsapp_reminder_template, self.whatsapp_reminder_template_es, self.whatsapp_reminder_template_en):
            if name and not re.fullmatch(r"[a-z0-9_]{1,512}", name):
                raise ValueError("WhatsApp reminder template names must contain only lowercase letters, numbers and underscores")
        for language in ("es", "en"):
            name = getattr(self, f"whatsapp_reminder_template_{language}")
            locale = getattr(self, f"whatsapp_reminder_template_{language}_language")
            if name and not re.fullmatch(language + r"(?:_[A-Z]{2})?", locale):
                raise ValueError(f"Reminder template language for {language} must use a matching Meta language code")
            parameter = getattr(self, f"whatsapp_reminder_template_{language}_parameter")
            if parameter and not re.fullmatch(r"[a-z0-9_]+", parameter):
                raise ValueError("Reminder parameter names must use lowercase letters, numbers or underscores")
        if self.voice_enabled and (self.ai_provider != "gemini" or not self.ai_api_key or not self.voice_gemini_model):
            raise ValueError("Voice requires AI_PROVIDER=gemini, AI_API_KEY and VOICE_GEMINI_MODEL")
        if self.public_base_url:
            parsed = urlparse(self.public_base_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
                raise ValueError("PUBLIC_BASE_URL must be a public HTTPS origin without credentials or a path")
            self.public_base_url = self.public_base_url.rstrip("/")
        if self.research_enabled and not self.public_base_url:
            raise ValueError("Research requires PUBLIC_BASE_URL for sourced result pages")
        if self.research_enabled and not (self.research_api_key or (self.ai_provider == "gemini" and self.ai_api_key)):
            raise ValueError("Research requires RESEARCH_API_KEY, or the existing Gemini AI_API_KEY")
        if self.whatsapp_business_phone_number:
            digits = re.sub(r"[+\s()-]", "", self.whatsapp_business_phone_number)
            if not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
                raise ValueError("WHATSAPP_BUSINESS_PHONE_NUMBER must be an international phone number")
            self.whatsapp_business_phone_number = digits
        if not self.synthetic_only:
            raise ValueError("This hackathon build only supports synthetic data; keep SYNTHETIC_ONLY=true")
        if self.ai_provider != "demo":
            if not self.ai_model or not self.ai_api_key:
                raise ValueError("AI_MODEL and AI_API_KEY are required for live AI")
            if not self.ai_chat_url and self.ai_provider == "openrouter":
                self.ai_chat_url = "https://openrouter.ai/api/v1/chat/completions"
            if not self.ai_chat_url and self.ai_provider == "gemini":
                model = quote(self.ai_model.removeprefix("models/"), safe="")
                self.ai_chat_url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                )
            if urlparse(self.ai_chat_url).scheme != "https":
                raise ValueError("Set AI_CHAT_URL to the provider's complete HTTPS inference endpoint")
        if self.whatsapp_enabled and not all(
            (
                self.whatsapp_app_secret,
                self.whatsapp_verify_token,
                self.whatsapp_access_token,
                self.whatsapp_phone_number_id,
                self.whatsapp_api_version,
            )
        ):
            raise ValueError("WhatsApp enabled: all WHATSAPP credentials and API version are required")
        if self.admin_enabled and (not self.admin_username or not self.admin_password):
            raise ValueError("Admin enabled: ADMIN_USERNAME and ADMIN_PASSWORD are required")
        return self

    @property
    def db_path(self) -> Path:
        p = Path(self.database_path)
        return p if p.is_absolute() else ROOT / p
