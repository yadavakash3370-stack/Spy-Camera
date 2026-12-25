"""
Shared configuration and shared in-memory store.

IMPORTANT: Bot aur web app dono ko EK HI `LINKS` dict use karna chahiye.
Pehle bot.py aur web_app.py alag-alag DATABASE dict rakhte the, isliye
bot jo link banata tha woh web app ko kabhi dikhta hi nahi tha ("Link Expired").
"""

import os
import secrets
import threading
from datetime import datetime

try:  # local development ke liye (.env file ho to load ho jayegi)
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # dotenv na ho to bhi app chalni chahiye
    pass


def _clean(value) -> str:
    """Env value se extra spaces / trailing slash hatao."""
    return (value or "").strip().rstrip("/")


BOT_TOKEN = _clean(os.environ.get("BOT_TOKEN"))
WEBHOOK_URL = _clean(os.environ.get("WEBHOOK_URL"))  # optional, e.g. https://my-app.onrender.com
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

# Render PORT env var deta hai (kabhi-kabhi khaali string bhi) - isliye `or` lagaya hai
PORT = int((os.environ.get("PORT") or "5000").strip())

LINK_EXPIRY_MINUTES = int(os.environ.get("LINK_EXPIRY_MINUTES") or "10")

# Sirf automated tests ke liye override (production mein None rehta hai)
TELEGRAM_API_BASE_URL = os.environ.get("TELEGRAM_API_BASE_URL") or None
TELEGRAM_FILE_BASE_URL = os.environ.get("TELEGRAM_FILE_BASE_URL") or None


def web_base_url() -> str:
    """
    Public URL jiske saamne links bante hain.

    1. WEBHOOK_URL env var (agar set hai)
    2. RENDER_EXTERNAL_URL (Render khud set karta hai - Render pe kuch set karne ki zarurat nahi)
    3. localhost (sirf local testing ke liye)
    """
    if WEBHOOK_URL:
        return WEBHOOK_URL
    render_url = _clean(os.environ.get("RENDER_EXTERNAL_URL"))
    if render_url:
        return render_url
    return f"http://localhost:{PORT}"


def missing_config() -> list:
    """Kaunse zaroori env vars missing hain (token ki value kabhi log/print nahi karte)."""
    """Kaunse zaroori env vars missing hain (naam kabhi log/print nahi karte)."""
    missing = []
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        missing.append("BOT_TOKEN")
    return missing


# ============ SHARED IN-MEMORY STORE ============
# {unique_id: {"user_id", "user_name", "created_at", "expires_at", "status", "photos", "photo"}}

LINKS = {}
LINKS_LOCK = threading.RLock()


def cleanup_expired_links() -> int:
    """Expire ho chuke links hatao. Returns: kitne hata."""
    now = datetime.now()
    with LINKS_LOCK:
        expired = [
            uid for uid, data in LINKS.items()
            if now > datetime.fromisoformat(data["expires_at"])
        ]
        for uid in expired:
            del LINKS[uid]
    return len(expired)


def get_link(unique_id: str):
    """Valid (non-expired) link ka data, ya None."""
    cleanup_expired_links()
    with LINKS_LOCK:
        return LINKS.get(unique_id)
