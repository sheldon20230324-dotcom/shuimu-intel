from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

APP_HOST = os.getenv("APP_HOST", "127.0.0.1")
APP_PORT = int(os.getenv("APP_PORT", "8766"))
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "/opt/data/shuimu-intel/intel.db")

# LLM Cleaning Provider: "gemini" (supports Cloudflare AI Gateway via GEMINI_BASE_URL) or "openai" (DeepSeek/Groq/Workers AI/OpenRouter)
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_BASE_URL = os.getenv(
    "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
).strip().rstrip("/")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
GEMINI_FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1").strip().rstrip("/")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "deepseek-chat").strip()

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
WEBHOOK_TOKEN = os.getenv("WEBHOOK_TOKEN", "").strip()
SITE_TITLE = os.getenv("SITE_TITLE", "水木情报局")
SITE_DOMAIN = os.getenv("SITE_DOMAIN", "www.shuimuaiwork.com")
