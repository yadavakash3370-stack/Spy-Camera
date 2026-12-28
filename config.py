"""
Shared configuration and shared in-memory store.

IMPORTANT: Bot aur web app dono ko EK HI `LINKS` dict use karna chahiye.
Pehle bot.py aur web_app.py alag-alag DATABASE dict rakhte the, isliye
bot jo link banata tha woh web app ko kabhi dikhta hi nahi tha ("Link Expired").
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger("telegram_camera_bot")

try:  # local development ke liye (.env file ho to load ho jayegi)
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # dotenv na ho to bhi app chalni chahiye
    pass


def _clean(value) -> str:
    """Env value se extra spaces / trailing slash hatao."""
    return (value or "").strip().rstrip("/")


# Galti se log WEBHOOK_URL mein path laga dete hain, jaise https://app.onrender.com/webhook
# (ya poora .../webhook/cam/<id>). Camera page hamesha <base>/cam/<id> par hota hai, isliye ye
# kaam ke nahi hain. Inhe hata dete hain, warna bot .../webhook/cam/<id> jaisa link bhejta hai
# aur Flask "Not Found" dikhata hai.
_KNOWN_PATH_SUFFIXES = frozenset({
    "webhook", "webhook/cam", "cam", "webhook/photo", "photo", "webhook/upload", "upload",
    "webhook/health", "health", "webhook/status", "status", "webhook/api", "api",
})
_LINK_ID_RE = re.compile(r"[0-9a-f]{8}$", re.IGNORECASE)   # bot ke unique id (uuid4 ke pehle 8 hex chars)


def strip_known_path(url):
    """
    URL se galat se laga hua path (jaise /webhook) hatao, sirf scheme + host rakho.
    Sirf tab hataate hain jab POORA path inme se ho (ya hoke ek link-id se khatam ho),
    taaki kisi asli site path (jaise /app) ko na chhedein.
    Returns: (cleaned_url, hata_hua_path)
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return "", ""
    if "//" not in url:
        url = "https://" + url.lstrip("/")   # jaise spy-camera.onrender.com (bina https:// ke)
    parts = urlsplit(url)
    original = [seg for seg in parts.path.split("/") if seg]
    kept = list(original)                     # jo clean URL mein rahega
    # .../webhook/cam/0fa53855 -> link id alag rakho, phir baaki path check karo
    removed_tail = []
    if kept and _LINK_ID_RE.match(kept[-1]) and len(kept) > 1:
        removed_tail = [kept.pop()]
    if kept and "/".join(seg.lower() for seg in kept) in _KNOWN_PATH_SUFFIXES:
        removed = kept + removed_tail         # pura jaana-pehchita galat path tha
        kept = []
    else:
        removed = []                          # asli path hai (jaise /app) - mat chhedo
        kept = original
    clean_path = "/" + "/".join(kept) if kept else ""
    clean = urlunsplit((parts.scheme or "https", parts.netloc, clean_path, "", ""))
    return clean.rstrip("/"), ("/" + "/".join(removed)) if removed else ""


def _read_webhook_url():
    raw = os.environ.get("WEBHOOK_URL")
    cleaned, removed = strip_known_path(raw)
    if removed:
        logger.warning(
            "⚠️ WEBHOOK_URL '%s' mein extra path '%s' tha, hata diya - camera links '%s/cam/<id>' se banenge",
            raw, removed, cleaned,
        )
    return cleaned


# Code version - /health aur camera page dono mein dikhta hai, taaki pata chale ki
# Render par naya code chala hai ya purana (browser cache / purana deploy).
CODE_VERSION = "2026-12-28.3"

BOT_TOKEN = _clean(os.environ.get("BOT_TOKEN"))
WEBHOOK_URL = _read_webhook_url()  # optional, e.g. https://my-app.onrender.com
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
_EXPLICIT_SECRET = bool(os.environ.get("SECRET_KEY"))

# Render PORT env var deta hai (kabhi-kabhi khaali string bhi) - isliye `or` lagaya hai
PORT = int((os.environ.get("PORT") or "5000").strip())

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
    render_url, _ = strip_known_path(os.environ.get("RENDER_EXTERNAL_URL"))
    if render_url:
        return render_url
    return f"http://localhost:{PORT}"


def link_secret_warning():
    """SECRET_KEY fix nahi hai to warning text (warna restart par purane links toot sakte hain)."""
    if _EXPLICIT_SECRET:
        return None
    return (
        "SECRET_KEY set nahi hai - link signature BOT_TOKEN se ban raha hai. "
        "BOT_TOKEN kabhi na badlein, ya Render → Environment mein SECRET_KEY fix set karein."
    )


def missing_config() -> list:
    """Kaunse zaroori env vars missing hain (token ki value kabhi log/print nahi karte)."""
    missing = []
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        missing.append("BOT_TOKEN")
    return missing


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int((os.environ.get(name) or str(default)).strip()))
    except ValueError:
        logger.warning("⚠️ %s ki value sahi number nahi hai - %s use kar raha hoon", name, default)
        return default


LINK_EXPIRY_MINUTES = _int_env("LINK_EXPIRY_MINUTES", 10, 1)

# Render free service ~15 minute tak koi request na aane par so jaati hai. Pehli request par
# (camera link kholna bhi) woh jaagti hai - us jaagne mein 30-60s lag sakte hain. Link ki
# expiry itni der aur badha dete hain, warna link bante hi "expired" dikhta tha.
WAKE_GRACE_SECONDS = _int_env("LINK_WAKE_GRACE_SECONDS", 300)


def wake_grace_seconds() -> int:
    """Expiry ke baad kitni extra der link chalega (service jaagne ka time)."""
    return max(0, int(WAKE_GRACE_SECONDS))


def link_lifetime_seconds() -> int:
    return LINK_EXPIRY_MINUTES * 60 + wake_grace_seconds()

# Link store kaise rakhein (LINK_STORE env var):
# - auto (default): Render disk (/var/data) ho to wahan, warna /tmp mein. /tmp service ki neend/restart
#   ke baad bhi rehta hai, isliye link "Invalid or expired" nahi hota jab tak saaf na ho.
# - disk: sirf LINK_DB_PATH par (file na khul paaye to link memory mein hi rahenge)
# - memory: kuch save mat karo (service restart = saare links khatam)
#
# NOTE: link khud apne andar apna data rakhta hai (signed token, neeche "SELF-CONTAINED LINK"),
# isliye file/disk na hone par bhi purane link chalte rehte hain. File sirf bonus hai.
LINK_STORE = (os.environ.get("LINK_STORE") or "auto").strip().lower()
LINK_DB_PATH = (os.environ.get("LINK_DB_PATH") or "").strip()
RENDER_DISK_DIR = "/var/data"
DEFAULT_DB_FILE = "camera_bot_links.db"


def _resolve_db_path():
    if LINK_STORE == "memory":
        return None
    if LINK_STORE == "disk":
        return LINK_DB_PATH or os.path.join(RENDER_DISK_DIR, DEFAULT_DB_FILE)
    if LINK_DB_PATH:
        return LINK_DB_PATH
    if os.environ.get("RENDER"):
        try:
            if os.path.isdir(RENDER_DISK_DIR) and os.access(RENDER_DISK_DIR, os.W_OK):
                return os.path.join(RENDER_DISK_DIR, DEFAULT_DB_FILE)   # Render persistent disk
        except OSError:
            pass
        return os.path.join(tempfile.gettempdir(), DEFAULT_DB_FILE)        # /tmp - sleep/restart tak rehta hai
    return None  # local run (tests etc.): memory hi kaafi hai


def _open_db(path):
    """SQLite connection (thread-safe, busy par thoda wait) ya None agar file na khul paaye."""
    try:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS links (unique_id TEXT PRIMARY KEY, data TEXT NOT NULL, "
            "expires_at REAL NOT NULL)"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()
        return conn
    except (sqlite3.Error, OSError):
        logger.exception("⚠️ Link file '%s' nahi khul paayi - links sirf memory mein rahenge", path)
        return None


# ============ LINK STORE (memory + optional SQLite file) ============
# {unique_id: {"user_id", "user_name", "created_at", "expires_at", "status", "photos", "photo"}}

LINKS = {}
LINKS_LOCK = threading.RLock()
EXPIRED_GRACE = {}          # {unique_id: {"expired_at": datetime, "expires_at": datetime}}
PURGE_AFTER_SECONDS = 24 * 3600

DB_PATH = None             # actual file (agar SQLite chal raha hai)
DB = None                  # sqlite3 connection (None = sirf memory)
DB_ERROR = None
STORAGE_KIND = "memory"    # disk | temp | file | memory

init_done = False
store_started = None      # kab process start hua (monotonic)
startup_loaded = 0        # restart ke baad file se kitne links wapas aaye
last_load_at = None       # (monotonic, kitne naye links aaye)


def _json_default(value):
    if isinstance(value, bytes):
        return {"__b64__": __import__("base64").b64encode(value).decode("ascii")}
    raise TypeError(type(value))


def _json_hook(obj):
    if "__b64__" in obj and len(obj) == 1:
        import base64
        return base64.b64decode(obj["__b64__"])
    return obj


def _dumps(obj) -> str:
    import json
    return json.dumps(obj, default=_json_default, ensure_ascii=False)


def _loads(text: str):
    import json
    return json.loads(text, object_hook=_json_hook)


def _ts(iso: str) -> float:
    """File mein rakhne ke liye: link ka asli khatam hone ka time (grace ke saath)."""
    return datetime.fromisoformat(iso).timestamp() + wake_grace_seconds()


def init_store():
    """Link store tayyar karo (ek baar): SQLite file kholo aur purane (non-expired) links wapas lao."""
    global DB_PATH, DB, DB_ERROR, STORAGE_KIND, init_done, store_started, startup_loaded
    with LINKS_LOCK:
        if init_done:
            return
        init_done = True
        store_started = time.monotonic()
        path = _resolve_db_path()
        if not path:
            STORAGE_KIND = "memory"
            logger.info("🗄️ Link store: memory only (service restart par links khatam)")
            return
        DB = _open_db(path)
        if DB is None:
            DB_ERROR = f"Link file '{path}' nahi khul paayi - links sirf memory mein rahenge"
            STORAGE_KIND = "memory"
            return
        DB_PATH = path
        on_disk = os.path.abspath(path).startswith(os.path.abspath(RENDER_DISK_DIR) + os.sep)
        in_temp = os.path.abspath(path).startswith(os.path.abspath(tempfile.gettempdir()) + os.sep)
        STORAGE_KIND = "disk" if on_disk else ("temp" if in_temp else "file")
        startup_loaded = _load_from_db(only_valid=True)
        if startup_loaded:
            logger.info("🗄️ Link file '%s' se %d purane link wapas load hue", path, startup_loaded)
        else:
            logger.info("🗄️ Link store: %s", path)
        try:  # file saaf rakho (1 din purane expired links)
            cutoff = (datetime.now() - timedelta(seconds=PURGE_AFTER_SECONDS)).timestamp()
            DB.execute("DELETE FROM links WHERE expires_at < ?", (cutoff,))
            DB.commit()
        except sqlite3.Error:
            logger.exception("Purane links file se delete nahi ho paaye")


def _load_from_db(only_valid: bool = False) -> int:
    """SQLite file se links memory mein lao. Returns: kitne naye aaye."""
    if DB is None:
        return 0
    now = datetime.now().timestamp()
    added = 0
    try:
        rows = DB.execute("SELECT unique_id, data FROM links").fetchall()
    except sqlite3.Error:
        logger.exception("Link file padhi nahi ja paayi")
        return 0
    for uid, text in rows:
        if uid in LINKS:
            continue
        try:
            data = _loads(text)
            expires = _ts(data["expires_at"])
        except (ValueError, KeyError, TypeError):
            continue
        if expires + wake_grace_seconds() < now:
            continue   # kabka expire ho chuka
        if only_valid and expires + wake_grace_seconds() <= now:
            continue
        LINKS[uid] = data
        added += 1
    return added


def _delete_row(uid: str):
    if DB is None:
        return
    try:
        DB.execute("DELETE FROM links WHERE unique_id = ?", (uid,))
        DB.commit()
    except sqlite3.Error:
        logger.exception("Link file se delete nahi hua (%s)", uid)


def save_link(uid: str):
    """Link ko memory se utha kar turant file mein save karo."""
    with LINKS_LOCK:
        data = LINKS.get(uid)
        if data is None or DB is None:
            return
        try:
            DB.execute(
                "INSERT OR REPLACE INTO links (unique_id, data, expires_at) VALUES (?, ?, ?)",
                (uid, _dumps(data), _ts(data["expires_at"])),
            )
            DB.commit()
        except sqlite3.Error:
            logger.exception("Link file mein save nahi hua (%s)", uid)


def mark_dirty(uid: str):
    """Link badla hai (status/photos). File ho to turant save karo."""
    with LINKS_LOCK:
        if DB is not None:
            save_link(uid)
        elif uid in LINKS:
            LINKS[uid]["_dirty"] = True


def hard_expiry(data) -> datetime:
    """Link kab tak sach mein chalega: likha hua time + jaagne ka grace."""
    return datetime.fromisoformat(data["expires_at"]) + timedelta(seconds=wake_grace_seconds())


def is_expired(data, now=None) -> bool:
    return (now or datetime.now()) > hard_expiry(data)


def cleanup_expired_links() -> int:
    """
    Jin links ka time (+ grace) khatam ho gaya unhein hatao. Par turant nahi: 24 ghante tak
    EXPIRED_GRACE mein naam rehta hai, taaki "Expired" aur "Invalid" alag bata saken. Sirf
    "completed" (photos bheji ja chuki) links hataye jaate hain. Returns: kitne hata.
    """
    now = datetime.now()
    cutoff = now - timedelta(seconds=PURGE_AFTER_SECONDS)
    removed = 0
    with LINKS_LOCK:
        for uid, info in list(EXPIRED_GRACE.items()):
            if info["expired_at"] < cutoff:
                del EXPIRED_GRACE[uid]
        for uid, data in list(LINKS.items()):
            if not is_expired(data, now):
                continue
            if data.get("status") == "completed":
                del LINKS[uid]
                EXPIRED_GRACE[uid] = {"expired_at": now, "expires_at": datetime.fromisoformat(data["expires_at"])}
                _delete_row(uid)
                removed += 1
    return removed


def get_link(unique_id: str):
    """Valid (non-expired) link ka data, ya None."""
    init_store()
    cleanup_expired_links()
    with LINKS_LOCK:
        data = LINKS.get(unique_id)
        if data is not None and is_expired(data):
            return None
        return data


def expired_info(unique_id: str):
    """
    Link hai par time khatam? Returns: {"expires_at": datetime, "valid_until": datetime} ya None.
    """
    now = datetime.now()
    with LINKS_LOCK:
        info = EXPIRED_GRACE.get(unique_id)
        if info:
            return info
        data = LINKS.get(unique_id)
        if data and is_expired(data, now):
            return {
                "expires_at": datetime.fromisoformat(data["expires_at"]),
                "valid_until": hard_expiry(data),
            }
    return None


# ============ SELF-CONTAINED LINK (signed token) ============
# Har link ke andar hi uska zaroori data hota hai: kis user ka, original photo ka URL, kab tak
# valid - aur ek HMAC signature (SECRET_KEY se). Isliye service restart / sleep / redeploy hone
# par bhi purana link "Invalid" nahi hota: server token se record wapas bana leta hai.
# Signature ke bina token ke andar kuch badla nahi ja sakta.

TOKEN_VERSION = 1
TOKEN_SEPARATOR = "."


def link_secret() -> bytes:
    """
    Link token sign karne ki key. SECRET_KEY fix hona chahiye, warna restart par purane links
    signature fail karke "Invalid" ho jayenge. SECRET_KEY set na ho to BOT_TOKEN se stable key
    banate hain (token wahi rehta hai), taaki link phir bhi zinda rahe.
    """
    if _EXPLICIT_SECRET:
        return SECRET_KEY.encode("utf-8")
    return hashlib.sha256(((BOT_TOKEN or "") + "|camera-bot-link-signing").encode("utf-8")).digest()


def _sign(raw: bytes) -> str:
    return hmac.new(link_secret(), raw, hashlib.sha256).hexdigest()[:32]


def make_link_token(data) -> str:
    """Link record se URL-safe signed token banao."""
    payload = {
        "v": TOKEN_VERSION,
        "i": data["unique_id"],
        "u": data["user_id"],
        "n": (data.get("user_name") or "")[:60],
        "p": data.get("photo") or "",
        "e": int(datetime.fromisoformat(data["expires_at"]).timestamp()),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return body + TOKEN_SEPARATOR + _sign(raw)


def read_link_token(token):
    """
    Token check karke andar ka data do (expires_at datetime ke roop mein).
    Galat / badla hua / purane format ka token ho to None.
    """
    if not token or TOKEN_SEPARATOR not in token:
        return None
    body, _, signature = token.rpartition(TOKEN_SEPARATOR)
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (binascii.Error, ValueError):
        return None
    if not hmac.compare_digest(_sign(raw), signature):
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
        expires = datetime.fromtimestamp(int(payload.pop("e")))
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return None
    if payload.get("v") != TOKEN_VERSION or not payload.get("i") or not payload.get("u"):
        return None
    payload["expires_at"] = expires
    return payload


def materialize_link(payload):
    """
    Token ke data se is process mein link record banao (pehle se ho to wahi do).
    Isse restart ke baad bhi wahi link (same id) chalta rehta hai - photos/status bhi wahin jate hain.
    """
    uid = payload["i"]
    init_store()
    with LINKS_LOCK:
        data = LINKS.get(uid)
        if data is None:
            data = {
                "unique_id": uid,
                "user_id": payload["u"],
                "user_name": payload.get("n") or "Unknown",
                "created_at": (payload["expires_at"] - timedelta(minutes=LINK_EXPIRY_MINUTES)).isoformat(),
                "expires_at": payload["expires_at"].isoformat(),
                "status": "link_generated",
                "photos": [],
                "photo": payload.get("p") or None,
                "photo_bytes": None,
                "photo_mime": None,
                "from_token": True,
            }
            LINKS[uid] = data
        else:
            data.setdefault("unique_id", uid)
        save_link(uid)
        return data


def refresh_links():
    """
    Naye request par: baaki processes ne jo link file mein likhe wo lao (har ~2s mein ek baar),
    aur Telegram storage se bhi (har ~20s mein ek baar).
    """
    init_store()
    global last_load_at
    now = time.monotonic()
    if DB is not None:
        try:
            if store_started is not None and last_load_at is not None and now - last_load_at[0] < 2:
                pass
            else:
                with LINKS_LOCK:
                    added = _load_from_db()
                last_load_at = (now, added)
        except Exception:  # noqa: BLE001
            logger.exception("Link file se refresh nahi ho paaya")


def storage_status() -> dict:
    """/health ke liye: link kahan save ho rahe hain."""
    with LINKS_LOCK:
        count = len(LINKS)
    info = {
        "kind": STORAGE_KIND,
        "persistent_across_restart": True,   # signed links har restart ke baad bhi chalte hain
        "links_in_memory": count,
        "path": DB_PATH,
        "error": DB_ERROR,
    }
    if STORAGE_KIND == "temp":
        info["note"] = (
            "/tmp file (best effort) - asli bachav signed link token hai, isliye restart ke baad bhi "
            "link chalta hai. Hamesha ke liye Render disk /var/data mount karo."
        )
    return info


def render_runtime() -> dict:
    """
    Render free service kabhi so jaati hai aur link kholne par jaagti hai. Pehli request par
    batate hain ki abhi-jaage hai (isi wajah se link 'expired' dikhta tha).
    """
    now = time.monotonic()
    uptime = (now - store_started) if store_started is not None else None
    just_woke = uptime is not None and uptime < max(180, wake_grace_seconds())
    return {
        "is_render": bool(os.environ.get("RENDER")),
        "just_woke_up": just_woke,
        "uptime_seconds": int(uptime) if uptime is not None else None,
        "wake_grace_seconds": wake_grace_seconds(),
    }
