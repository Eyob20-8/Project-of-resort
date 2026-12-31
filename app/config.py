"""Application configuration loaded from environment variables."""
import os


class Config:
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY")
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024
    CHAPA_SECRET_KEY = os.getenv("CHAPA_SECRET_KEY")
    CHAPA_API_BASE_URL = os.getenv("CHAPA_API_BASE_URL", "https://api.chapa.global/v2")
