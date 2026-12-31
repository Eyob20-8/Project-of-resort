"""Backward-compatible entry point. Prefer running: python run.py"""
from app import app

if __name__ == "__main__":
    import os
    app.run(
        host=os.getenv("FLASK_HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true",
    )
