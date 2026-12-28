"""
Telegram Camera Bot - Web Application
=====================================
Ek hi process mein:
1. Flask web server - camera page serve karta hai aur photos receive karta hai
2. Telegram bot - background thread + apna event loop (BotService), polling mode

Setup:
1. Environment variables: BOT_TOKEN (zaroori), WEBHOOK_URL (optional), SECRET_KEY (optional)
2. pip install -r requirements.txt
3. Production (Render):  gunicorn --workers 1 --threads 8 --bind 0.0.0.0:$PORT web_app:app
   Development:          python web_app.py

Render par sirf EK web service chalani hai (render.yaml isi ke liye hai).
Agar bot do jagah chalega (2 Render services / local + Render) to Telegram
"Conflict: terminated by other getUpdates request" deta hai aur bot reply karna band kar deta hai.
"""

import asyncio
import base64
import binascii
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

from flask import Flask, Response, jsonify, request
from markupsafe import escape

import config
from bot import PHOTO_COUNT, BotService, create_link_record, fetch_photo_bytes, send_photos_to_user

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# httpx har Telegram request par INFO log karta hai (har second ek "getUpdates 200") - logs bhar jaate hain
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("telegram_camera_bot")

MAX_PHOTOS_PER_UPLOAD = 30
_LINK_ID_RE = re.compile(r"^[0-9A-Fa-f]{4,32}$")   # link id sirf hex characters ka hota hai

config.init_store()   # import hote hi link file kholo (gunicorn ke har worker mein)

# ============ FLASK APP ============
app = Flask(__name__)
app.secret_key = config.SECRET_KEY


# ============ BOT (single instance, started once) ============
_bot_service = None
_bot_lock = threading.Lock()
_bot_disabled = os.environ.get("DISABLE_BOT", "").strip().lower() in ("1", "true", "yes")


def get_bot():
    return _bot_service


def get_bot_status():
    if _bot_disabled:
        return {"running": False, "state": "disabled", "username": None, "error": "DISABLE_BOT set hai"}
    if _bot_service is None:
        return {"running": False, "state": "not_started", "error": None}
    return _bot_service.status()


def start_bot():
    """Bot ko ek hi baar start karta hai (dobara call karne se doosra instance nahi banega)."""
    global _bot_service
    with _bot_lock:
        if _bot_service is not None or _bot_disabled:
            return _bot_service

        missing = config.missing_config()
        if missing:
            logger.error(
                "❌ Environment variable(s) missing: %s. "
                "Render → service → Environment mein BOT_TOKEN set karein. Bot start NAHI hoga.",
                ", ".join(missing),
            )
            service = BotService(config.BOT_TOKEN)
            service.state = "error"
            service.last_error = f"Environment variable(s) missing: {', '.join(missing)}"
            _bot_service = service
            return _bot_service

        logger.info("🔗 Link base URL: %s", config.web_base_url())
        warning = config.link_secret_warning()
        if warning:
            logger.warning("⚠️ %s", warning)
        _bot_service = BotService(config.BOT_TOKEN)
        _bot_service.start()
        return _bot_service


_RESTART_COOLDOWN_SECONDS = int(os.environ.get("BOT_RESTART_COOLDOWN") or "60")
_last_restart_attempt = 0.0
_restart_logged = False


def restart_bot():
    """
    Bot ko band karke dobara start karta hai (sirf 'error' / 'stopped' state mein).
    Normal chal rahe bot ko nahi chhedta. Returns: restart hua ya nahi.
    """
    global _bot_service, _last_restart_attempt, _restart_logged
    if _bot_disabled or config.missing_config():
        return False
    with _bot_lock:
        service = _bot_service
        if service is not None and service.state in ("starting", "running"):
            return False
        if service is not None:
            # Purane instance ko POORI tarah band hone do, warna doosra polling Telegram Conflict dega
            service.stop(timeout=15)
            if service._thread is not None and service._thread.is_alive():
                logger.error("Purana bot thread abhi bhi chal raha hai - restart baad mein hoga")
                _last_restart_attempt = time.monotonic()
                return False
        logger.warning("Bot (re)start kar raha hoon...")
        _restart_logged = False
        _last_restart_attempt = time.monotonic()
        new_service = BotService(config.BOT_TOKEN)
        _bot_service = new_service
        new_service.start()
        if new_service.state == "starting":
            # 20s mein decide nahi ho paaya - agli request par dobara dekhenge
            new_service.state = "error"
            new_service.last_error = "Bot start hone mein bahut time lag raha hai (Telegram/network?)"
        return True


def ensure_bot_started():
    """
    Request aane par bot zinda hai ya nahi.
    Bot 'stopped' ho gaya ho to uthao. Agar 'error' mein hai (jaise Conflict) to thodi-thodi
    der baad dobara koshish karo - Render free plan mein koi alag cron/service nahi hota,
    isliye aane wale requests hi bot ko wapas laate hain (conflict khatam hote hi bot chalu).
    """
    if _bot_disabled:
        return
    if _bot_service is None:
        start_bot()
        return
    state = _bot_service.state
    if state in ("starting", "running"):
        return
    if _bot_service.is_alive():
        # Purana instance abhi apna shutdown poora kar raha hai (jaise Telegram Conflict ke baad)
        # - khatam hote hi agli request par restart ho jayega
        return
    global _restart_logged
    if state == "error" and time.monotonic() - _last_restart_attempt < _RESTART_COOLDOWN_SECONDS:
        return
    if config.missing_config():
        return  # token hi nahi hai - baar-baar try karne ka faayda nahi
    if not _restart_logged:  # log spam se bachne ke liye ek baar
        _restart_logged = True
        logger.info("Bot '%s' state mein hai - background mein restart ki koshish hoti rahegi", state)
    restart_bot()


# ============ BOT WATCHDOG ============
# Render free plan par koi cron/worker nahi hota. Pehle bot agar kisi wajah se ek baar ruk jata
# (boot par network blip, Telegram Conflict, error) to sirf aane wali requests use uthaati thi -
# koi request na aaye to bot hamesha ke liye chup ho jata tha ("/start par koi reply nahi").
# Ab ek background watchdog hai: har 20 second mein dekhta hai, bot zinda nahi to khud start karta hai.

_WATCHDOG_INTERVAL = int(os.environ.get("BOT_WATCHDOG_INTERVAL") or "20")   # 0 = band
_watchdog_thread = None
_watchdog_restarts = 0
_watchdog_last_fix = None


def _watchdog_tick() -> bool:
    """Ek baar check: bot chal raha hai? Nahi to dobara start karo. Returns: restart kiya ya nahi."""
    global _watchdog_restarts, _watchdog_last_fix
    if _bot_disabled or _WATCHDOG_INTERVAL <= 0 or config.missing_config():
        return False
    service = _bot_service
    if service is None:
        start_bot()
        return True
    if service.state in ("starting", "running") or service.is_alive():
        return False
    if time.monotonic() - _last_restart_attempt < _RESTART_COOLDOWN_SECONDS:
        return False
    logger.warning(
        "🩺 Watchdog: bot '%s' hai (error: %s) - dobara start kar raha hoon",
        service.state, service.last_error,
    )
    started = restart_bot()
    if started:
        _watchdog_restarts += 1
        _watchdog_last_fix = datetime.now().isoformat()
    return started


def _watchdog_loop():
    while True:
        try:
            _watchdog_tick()
        except Exception:  # noqa: BLE001
            logger.exception("Bot watchdog mein error")
        time.sleep(max(5, _WATCHDOG_INTERVAL))


def start_watchdog():
    """Background watchdog (ek hi baar chalu hota hai)."""
    global _watchdog_thread
    if _bot_disabled or _WATCHDOG_INTERVAL <= 0:
        return
    if _watchdog_thread is not None and _watchdog_thread.is_alive():
        return
    _watchdog_thread = threading.Thread(target=_watchdog_loop, name="bot-watchdog", daemon=True)
    _watchdog_thread.start()
    logger.info("🩺 Bot watchdog chalu (har %ss check)", _WATCHDOG_INTERVAL)


def watchdog_status() -> dict:
    """Watchdog ka status. Thread mar gaya ho to yahin se dobara chalu kar dete hain (self-heal)."""
    alive = bool(_watchdog_thread and _watchdog_thread.is_alive())
    if not alive and not _bot_disabled and _WATCHDOG_INTERVAL > 0:
        start_watchdog()
        alive = bool(_watchdog_thread and _watchdog_thread.is_alive())
    return {
        "interval_seconds": _WATCHDOG_INTERVAL,
        "alive": alive,
        "restarts": _watchdog_restarts,
        "last_fix": _watchdog_last_fix,
    }


# ============ PENDING SEND RETRY ============
# Kabhi-kabhi photos server tak pahunch jati hain par Telegram pe bhejne wala thread fail ho jata
# hai (bot us waqt ready nahi tha, network error, Telegram 5xx). Pehle woh photos hamesha ke liye
# atak jati thin. Ab har 15s mein check hota hai aur un links ki photos dobara bhejne ki koshish
# hoti hai (max 5 koshish, taaki loop na bane).

SEND_RETRY_INTERVAL = int(os.environ.get("SEND_RETRY_INTERVAL") or "15")   # 0 = band
MAX_SEND_ATTEMPTS = 5
_send_retry_thread = None
_send_retry_count = 0


def _pending_sends():
    """Woh links jinki photos aa gayi hain par Telegram pe nahi gayi."""
    pending = []
    with config.LINKS_LOCK:
        for uid, data in config.LINKS.items():
            if data.get("status") not in ("photos_received", "send_failed", "sending"):
                continue
            if not data.get("photos"):
                continue
            if data.get("send_attempts", 0) >= MAX_SEND_ATTEMPTS:
                continue
            pending.append((uid, data.get("status"), data.get("send_attempts", 0)))
    return pending


def _pending_send_tick() -> int:
    """Ek baar dekho aur atki hui photos dobara bhejo. Returns: kitni retry shuru ki."""
    global _send_retry_count
    service = get_bot()
    if service is None or not service.running:
        return 0
    started = 0
    for uid, status, attempts in _pending_sends():
        with config.LINKS_LOCK:
            data = config.LINKS.get(uid)
            if data is None:
                continue
            # 'sending' ho to thodi der do; stuck ho to (60s+) dobara try karo
            if status == "sending" and data.get("send_started_at"):
                try:
                    age = (datetime.now() - datetime.fromisoformat(data["send_started_at"])).total_seconds()
                except ValueError:
                    age = 999
                if age < 60:
                    continue
            data["send_attempts"] = attempts + 1
            data["send_started"] = True
            data["send_started_at"] = datetime.now().isoformat()
            data["status"] = "sending"
            config.mark_dirty(uid)
        logger.warning("🔁 Photos dobara bhej raha hoon (link %s, koshish %d)", _short(uid), attempts + 1)
        threading.Thread(target=send_photos_in_background, args=(uid,), daemon=True).start()
        _send_retry_count += 1
        started += 1
    return started


def _send_retry_loop():
    while True:
        try:
            _pending_send_tick()
        except Exception:  # noqa: BLE001
            logger.exception("Pending send retry loop mein error")
        time.sleep(max(5, SEND_RETRY_INTERVAL))


def start_send_retry():
    global _send_retry_thread
    if SEND_RETRY_INTERVAL <= 0:
        return
    if _send_retry_thread is not None and _send_retry_thread.is_alive():
        return
    _send_retry_thread = threading.Thread(target=_send_retry_loop, name="send-retry", daemon=True)
    _send_retry_thread.start()
    logger.info("🔁 Photo send retry loop chalu (har %ss)", SEND_RETRY_INTERVAL)


# ============ HELPERS ============

@app.before_request
def _before_request():
    """
    Har request par: link store kholo aur baaki processes / Telegram storage se naye links lao.
    Pehli request (Render service ke jaagne ke baad) par bhi yahi hota hai.
    """
    try:
        config.init_store()
        config.refresh_links()
    except Exception:  # noqa: BLE001
        logger.exception("Link store refresh nahi ho paaya")
    _tick_watchdog_if_due()


_last_watchdog_tick = 0.0


def _tick_watchdog_if_due():
    """Request aane par bhi (har ~15s) bot ko check karo - thread par hi depend na raho."""
    global _last_watchdog_tick
    if _bot_disabled or _WATCHDOG_INTERVAL <= 0:
        return
    now = time.monotonic()
    if now - _last_watchdog_tick < 15:
        return
    _last_watchdog_tick = now
    try:
        _watchdog_tick()
    except Exception:  # noqa: BLE001
        logger.exception("Watchdog tick (request) mein error")


def _short(link_id) -> str:
    """Log mein poora link na chhape - bas shuruaat."""
    text = str(link_id or "")
    return text[:12] + ("…" if len(text) > 12 else "")


def _active_links_count() -> int:
    with config.LINKS_LOCK:
        return len(config.LINKS)


def decode_data_url(data_url):
    """'data:image/jpeg;base64,....' -> bytes"""
    if not isinstance(data_url, str) or not data_url.startswith("data:image"):
        raise ValueError("photo data invalid hai")
    _, encoded = data_url.split(",", 1)
    return base64.b64decode(encoded, validate=True)


def _page_prefix() -> str:
    """
    Kaunsa URL prefix chal raha hai: "" (normal) ya "/webhook" (purane galat style ke links).
    Camera page is prefix ke saath relative URLs banata hai, taaki photo/upload bhi isi prefix par jaayein.
    """
    return request.path.rsplit("/cam/", 1)[0]


def send_photos_in_background(unique_id):
    service = get_bot()
    if service is None or not service.running:
        logger.error("Photos bheji nahi ja sakin: bot chal nahi raha (link %s)", unique_id)
        _record_send_error(unique_id, "Bot Telegram se connected nahi hai")
        return
    try:
        sent = service.run_coroutine(send_photos_to_user(unique_id), timeout=180)
        logger.info("Background send complete: %d photos for %s", sent, unique_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Photos bhejne mein error (link %s)", unique_id)
        _record_send_error(unique_id, str(exc))


def _record_send_error(unique_id, message):
    """Send fail hone ki wajah record karo - /status aur camera page (debug) mein dikhti hai."""
    with config.LINKS_LOCK:
        data = config.LINKS.get(unique_id)
        if data is None:
            return
        data["last_send_error"] = message[:500]
        if data.get("status") != "completed":
            data["status"] = "send_failed"
        config.mark_dirty(unique_id)


# ============ ROUTES ============

@app.route("/")
def home():
    """Home page - service + bot status"""
    ensure_bot_started()
    config.cleanup_expired_links()
    bot_status = get_bot_status()
    server_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if bot_status["running"]:
        username = bot_status.get("username")
        bot_line = "✅ Telegram bot chal raha hai (polling on)"
        if username:
            bot_line += f' - <a href="https://t.me/{escape(username)}">@{escape(username)}</a>'
    else:
        bot_line = f"❌ Telegram bot chal NAHI raha ({escape(bot_status['state'])})"
    error = bot_status.get("error")
    error_html = f'<p style="color:#c00">⚠️ {escape(error)}</p>' if error else ""
    health_warning = bot_status.get("last_polling_error")
    warning_html = (
        f'<p style="color:#a60">⚠️ Telegram connection issue: {escape(health_warning)}</p>'
        if health_warning else ""
    )

    body = (
        "<h1>🤖 Telegram Camera Bot</h1>"
        f'<div class="status"><h2>{bot_line}</h2>{error_html}{warning_html}'
        f"<p>Active links: {_active_links_count()}</p>"
        f"<p>Link store: {escape(_storage_line())}</p>"
        f"<p>Watchdog: {escape(_watchdog_line())}</p>"
        f"<p>Link expiry: {config.LINK_EXPIRY_MINUTES} min (+ {config.wake_grace_seconds() // 60} min jaagne ka extra)</p>"
        f"<p>Link base URL: {escape(config.web_base_url())}</p>"
        f"<p>Server time: {server_time}</p>"
        '<p><a href="/health">/health</a></p></div>'
    )
    return _html_page("Telegram Camera Bot", body)


def _watchdog_line() -> str:
    st = watchdog_status()
    if st["interval_seconds"] <= 0:
        return "band (BOT_WATCHDOG_INTERVAL=0)"
    state = "chalu" if st["alive"] else "band"
    extra = f", {st['restarts']} baar bot ko wapas laaya" if st["restarts"] else ""
    return f"{state} (har {st['interval_seconds']}s check{extra})"


def _storage_line() -> str:
    st = config.storage_status()
    kind = st["kind"]
    if kind == "disk":
        return "Render disk — service restart ke baad bhi links zinda"
    if kind == "temp":
        return f"/tmp file ({st['path']}) — sleep/restart tak zinda, redeploy par saaf"
    if kind == "file":
        return f"file {st['path']}"
    return "⚠️ sirf memory — service restart par saare links khatam (/storage dekhein)"


def _html_page(title: str, body: str, extra_style: str = "") -> str:
    """Simple HTML page (status / expired link) - saaf, escaped content ke saath."""
    return (
        "<!DOCTYPE html>\n<html>\n<head>\n"
        f"<title>{escape(title)}</title>\n"
        "<style>\n"
        "body { font-family: Arial, sans-serif; text-align: center; padding: 50px; }\n"
        "h1 { color: #0088cc; }\n"
        ".status { background: #f0f0f0; padding: 20px; border-radius: 10px; margin: 20px; }\n"
        + extra_style +
        "</style>\n</head>\n<body>\n"
        + body +
        "\n</body>\n</html>"
    )


@app.errorhandler(404)
def page_not_found(_error):
    """
    Flask ka default 'Not Found - The requested URL was not found on the server' page confusing tha.
    Ab batao ki kahan jaana hai.
    """
    body = (
        "<h1>❌ Page nahi mila (404)</h1>"
        "<p>Aap jis link par aaye ho woh is server par nahi hai.</p>"
        "<p>Agar yeh camera link tha: Telegram mein bot ko nayi photo bhej kar <b>naya link</b> lo.</p>"
        '<p>Bot ka status dekhne ke liye <a href="/">home</a> ya '
        '<a href="/health">/health</a> kholo.</p>'
    )
    return _html_page("Not Found", body, ".error { color: #ff4444; }\n"), 404


@app.route("/health")
def health():
    """Health/status JSON - Render health check aur debugging ke liye."""
    ensure_bot_started()   # Render ka health check aata rahe to bot bhi zinda rehta hai
    config.cleanup_expired_links()
    bot_status = get_bot_status()
    body = {
        "ok": True,
        "bot": bot_status,
        "token_configured": not config.missing_config(),
        "link_base_url": config.web_base_url(),
        "active_links": _active_links_count(),
        "link_store": config.storage_status(),
        "version": config.CODE_VERSION,
        "watchdog": watchdog_status(),
        "pending_sends": [{"link": _short(uid), "status": st, "attempts": a} for uid, st, a in _pending_sends()],
        "link_expiry_minutes": config.LINK_EXPIRY_MINUTES,
        "runtime": config.render_runtime(),
        "server_time": datetime.now().isoformat(),
    }
    return jsonify(body), 200


def _invalid_link_page(unique_id):
    """Link is server par hai hi nahi - wajah samjhao."""
    runtime = config.render_runtime()
    store = config.storage_status()
    reasons = []
    if runtime["is_render"] and runtime["just_woke_up"]:
        reasons.append(
            "<li><b>Server abhi jaaga hai</b> (Render free service so jaati hai). Link purana ho to is dauran saaf ho gaya "
            "ho sakta hai.</li>"
        )
    if store["kind"] == "memory":
        reasons.append(
            "<li>Is server par <b>links sirf memory mein</b> rehte hain - har restart / naye deploy par purane links khatam ho jaate hain.</li>"
        )
    elif store["kind"] == "temp":
        reasons.append("<li>Server <b>redeploy / restart</b> hua to /tmp bhi saaf ho jaata hai.</li>")
    reasons.append("<li>Link <b>adhoora copy</b> hua ho - Telegram se poora link copy karo (woh lamba hota hai).</li>")
    reasons.append("<li>Link <b>bohot purana</b> ho (expire ho chuka ho) - purane links par 'Expired' page aata hai.</li>")
    body = (
        "<h1>⚠️ Link Invalid or Expired</h1>"
        f'<p>Link <code>{escape(unique_id)}</code> is server par maujood nahi hai.</p>'
        "<p><b>Wajah ho sakti hai:</b></p><ul style='text-align:left;display:inline-block'>"
        + "".join(reasons) +
        "</ul>"
        "<p><b>Kya karein:</b> Telegram mein bot ko ek <u>nayi photo</u> bhejo aur naya link turant kholo. "
        "Naya link server restart hone par bhi chalta rahega.</p>"
        "<p style='color:#666;font-size:14px'>Bot ko <code>/fixlink purana-link</code> bhi bhej sakte ho - "
        "agar link abhi zinda hai to bot sahi URL dega.</p>"
        f'<p style="color:#666;font-size:13px">Server abhi: {escape(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))} · '
        f'uptime {runtime["uptime_seconds"]}s · link store: {escape(store["kind"])}</p>'
    )
    return _html_page("Link Expired", body, ".error { color: #ff4444; font-size: 24px; }\n"), 404


def _expired_link_page(info):
    mins = config.LINK_EXPIRY_MINUTES
    valid_until = info.get("valid_until") or info.get("expires_at")
    body = (
        "<h1>⌛ Link Expired</h1>"
        f"<p>Yeh link {escape(valid_until.strftime('%H:%M:%S'))} baje expire ho gaya "
        f"(har link {mins} minute chalta hai"
        + (f", + {config.wake_grace_seconds() // 60} minute server ke jaagne ka" if config.wake_grace_seconds() else "")
        + ").</p>"
        "<p>Naya lene ke liye Telegram mein bot ko ek <b>nayi photo</b> bhejo.</p>"
        "<p style='color:#666;font-size:14px'>Link jaldi kholna - Render free plan par service ko jaagne mein 30-60 second lag sakte hain.</p>"
    )
    return _html_page("Link Expired", body, ".error { color: #ff4444; font-size: 24px; }\n"), 410


def _resolve_link(link_id):
    """
    Link ka hissa do tarah ka ho sakta hai:
    - naya signed token (jaise "eyJ2Ijox...a1b2c3") - link ke andar hi data hai, isliye server
      restart / sleep / redeploy ke baad bhi chalta hai
    - purana 8-character id (jaise "0fa53855") - server ke store se
    Returns: (data, None, None) | (None, "expired", info) | (None, "invalid", None)
    """
    link_id = (link_id or "").strip()
    if _LINK_ID_RE.match(link_id):
        data = config.get_link(link_id)
        if data is not None:
            return data, None, None
        info = config.expired_info(link_id)
        if info is not None:
            return None, "expired", info
        return None, "invalid", None

    payload = config.read_link_token(link_id)
    if payload is None:
        return None, "invalid", None
    valid_until = payload["expires_at"] + timedelta(seconds=config.wake_grace_seconds())
    if datetime.now() > valid_until:
        return None, "expired", {"expires_at": payload["expires_at"], "valid_until": valid_until}
    data = config.materialize_link(payload)
    if data is None:
        return None, "invalid", None
    return data, None, None


@app.route("/ping/<link_id>")
@app.route("/webhook/ping/<link_id>")
def camera_page_ping(link_id):
    """
    Camera page khulte hi yahan ek chhoti call karta hai. Isse Render logs mein pata chalta hai ki
    page khula tha ya nahi (photos na aane par yahi sabse bada sawaal hota hai).
    """
    data, reason, info = _resolve_link(link_id)
    if data is None:
        logger.warning("📍 camera page khula par link %s hai (%s)", _short(link_id), reason)
        return jsonify({"ok": False, "reason": reason, "version": config.CODE_VERSION}), (
            410 if reason == "expired" else 404
        )
    uid = data.get("unique_id") or link_id
    valid_until = config.hard_expiry(data)
    logger.info(
        "📍 camera page khula: link=%s status=%s photos=%d version=%s",
        _short(uid), data.get("status"), len(data.get("photos") or []), config.CODE_VERSION,
    )
    return jsonify({
        "ok": True,
        "version": config.CODE_VERSION,
        "photo_count": PHOTO_COUNT,
        "status": data.get("status"),
        "seconds_left": max(0, int((valid_until - datetime.now()).total_seconds())),
    })


@app.route("/cam/<link_id>")
@app.route("/webhook/cam/<link_id>")   # purane links, jinme WEBHOOK_URL ke saath /webhook lag gaya tha
def camera_page(link_id):
    """Camera capture page render karta hai"""
    ensure_bot_started()

    data, reason, info = _resolve_link(link_id)
    if reason == "expired":
        return _expired_link_page(info)
    if data is None:
        return _invalid_link_page(link_id)

    uid = data.get("unique_id") or link_id
    with config.LINKS_LOCK:
        if data.get("status") == "link_generated":
            data["status"] = "camera_opened"
        data["opened_at"] = datetime.now().isoformat()
        config.mark_dirty(uid)

    # Original photo hamare server ke through serve hoti hai (Telegram CDN URL 1 hour mein expire ho jata hai)
    has_photo = bool(data.get("photo"))
    prefix = _page_prefix()
    return app.jinja_env.get_template("camera.html").render(
        unique_id=link_id,          # token hi bhejna hai (server isse data wapas bana leta hai)
        prefix=prefix,
        photo=f"{prefix}/photo/{link_id}" if has_photo else "",
        photo_count=PHOTO_COUNT,
        version=config.CODE_VERSION,
    )


@app.route("/photo/<link_id>")
@app.route("/webhook/photo/<link_id>")
def original_photo(link_id):
    """User ki bheji hui original photo serve karta hai (server-side proxy)."""
    data, reason, _info = _resolve_link(link_id)
    if data is None:
        return Response("Not found", status=410 if reason == "expired" else 404)
    uid = data.get("unique_id") or link_id

    with config.LINKS_LOCK:
        url = data.get("photo")
        cached = data.get("photo_bytes")
        cached_mime = data.get("photo_mime", "image/jpeg")
    if cached:
        return Response(cached, mimetype=cached_mime)
    if not url:
        return Response("Not found", status=404)

    service = get_bot()
    try:
        if service is not None and service.loop is not None and service.loop.is_running():
            content = service.run_coroutine(fetch_photo_bytes(url), timeout=30)
        else:
            content = asyncio.run(fetch_photo_bytes(url))
    except Exception:  # noqa: BLE001
        logger.exception("Original photo download failed (link %s)", uid)
        return Response("Photo unavailable", status=404)

    mime = "image/jpeg"
    if content[:8].startswith(b"\x89PNG"):
        mime = "image/png"
    elif content[:4] == b"RIFF":
        mime = "image/webp"

    with config.LINKS_LOCK:
        data["photo_bytes"] = content
        data["photo_mime"] = mime
        config.mark_dirty(uid)
    return Response(content, mimetype=mime)


@app.route("/upload", methods=["POST"])
@app.route("/webhook/upload", methods=["POST"])
def upload_photos():
    """
    Photos receive karta hai aur Telegram pe bhejta hai.

    Camera page photos CHHOTE CHUNKS mein bhejta hai (ek saath 20 photos bhejne par bada payload
    mobile/Render par fail ho jata tha - "20 photo click ho gayi par chat mein kuch nahi aaya").
    Har chunk idempotent hai (`part` number), isliye retry se photos duplicate nahi hoti.
    `done: true` aane par (ya PHOTO_COUNT photos pure hone par) Telegram pe bheja jata hai.
    """
    try:
        data = request.get_json(silent=True) or {}
        link_id = data.get("unique_id")
        photos = data.get("photos") or []
        done = bool(data.get("done"))
        part = data.get("part")

        if not link_id:
            return jsonify({"error": "Missing unique_id"}), 400

        link, reason, _info = _resolve_link(link_id)
        if link is None:
            logger.warning("📥 upload REJECT (%s) link=%s part=%s", reason, _short(link_id), part)
            if reason == "expired":
                return jsonify({"error": "Link ka time khatam ho gaya. Telegram mein bot ko nayi photo bhejo."}), 410
            return jsonify({"error": "Link invalid hai (ya link adhoora copy hua). Bot ko nayi photo bhejo."}), 404
        unique_id = link.get("unique_id") or link_id

        if not isinstance(photos, list) or (len(photos) == 0 and not done):
            return jsonify({"error": "No photos received"}), 400
        if len(photos) > MAX_PHOTOS_PER_UPLOAD:
            photos = photos[:MAX_PHOTOS_PER_UPLOAD]

        service = get_bot()
        if service is None or not service.running:
            # Camera page is 503 par khud retry karta hai (bot jaagne mein 30-60s lag sakte hain)
            logger.warning("📥 upload 503 (bot chal nahi raha) link=%s part=%s", _short(unique_id), part)
            ensure_bot_started()
            return jsonify({
                "error": "Bot abhi Telegram se connected nahi hai, isliye photos nahi bheji ja sakin. "
                         "Kuch der baad dobara try karein.",
                "retry": True,
            }), 503

        try:
            photo_bytes = [decode_data_url(p) for p in photos]
        except (ValueError, binascii.Error) as exc:
            return jsonify({"error": f"Invalid photo data: {exc}"}), 400

        with config.LINKS_LOCK:
            # same chunk dobara aaya (retry) to duplicate mat karo
            if part is not None:
                seen = link.setdefault("parts", [])
                if part in seen:
                    return jsonify({
                        "success": True,
                        "duplicate": True,
                        "count": 0,
                        "total": len(link.get("photos") or []),
                        "sending": link.get("status") == "sending",
                    })
                seen.append(part)

            stored = link.setdefault("photos", [])
            stored.extend(photo_bytes)
            total = len(stored)
            if photo_bytes:
                link["received_at"] = datetime.now().isoformat()
            if link.get("status") in (None, "link_generated", "camera_opened", "photos_received"):
                link["status"] = "photos_received"

            # Telegram pe kab bhejein: `done` aaya, ya saari photos aa gayi. Purani koshish fail
            # hui thi (status send_failed) to dobara bhejne do.
            failed_before = link.get("status") == "send_failed"
            should_send = bool(
                total and (done or total >= PHOTO_COUNT)
                and (not link.get("send_started") or failed_before)
            )
            if should_send:
                link["send_started"] = True
                link["send_started_at"] = datetime.now().isoformat()
                link["send_attempts"] = link.get("send_attempts", 0) + 1
                link["status"] = "sending"
            config.mark_dirty(unique_id)

        logger.info(
            "📥 upload link=%s part=%s photos=%d total=%d sending=%s (browser se aaya)",
            _short(unique_id), part, len(photo_bytes), total, should_send,
        )
        if should_send:
            # Photos background mein Telegram pe bhejo (browser ko wait nahi karwana)
            threading.Thread(
                target=send_photos_in_background,
                args=(unique_id,),
                daemon=True,
            ).start()

        return jsonify({
            "success": True,
            "count": len(photo_bytes),
            "total": total,
            "sending": should_send,
            "message": "Photos received" + (" and being sent" if should_send else ""),
        })

    except Exception as e:  # noqa: BLE001
        logger.exception("Upload error")
        return jsonify({"error": str(e), "retry": True}), 500


@app.route("/status/<link_id>")
@app.route("/webhook/status/<link_id>")
def check_status(link_id):
    """Link status check karta hai"""
    link, reason, _info = _resolve_link(link_id)
    if link is None:
        return jsonify({"status": reason, "server_time": datetime.now().isoformat()}), 410 if reason == "expired" else 404

    valid_until = config.hard_expiry(link)
    return jsonify({
        "status": link["status"],
        "photos_count": len(link.get("photos", [])),
        "sent_count": link.get("sent_count", 0),
        "parts_received": len(link.get("parts") or []),
        "sending": bool(link.get("send_started")) and link.get("status") == "sending",
        "last_send_error": link.get("last_send_error"),
        "version": config.CODE_VERSION,
        "created_at": link["created_at"],
        "expires_at": link["expires_at"],
        "valid_until": valid_until.isoformat(),
        "seconds_left": max(0, int((valid_until - datetime.now()).total_seconds())),
        "server_time": datetime.now().isoformat(),
    })


# ============ API ENDPOINTS ============

@app.route("/api/create-link", methods=["POST"])
def api_create_link():
    """API endpoint for creating links programmatically"""
    try:
        data = request.get_json(silent=True) or {}
        user_id = data.get("user_id")
        user_name = data.get("user_name", "Unknown")
        photo_path = data.get("photo_path")

        if not user_id:
            return jsonify({"error": "Missing user_id"}), 400

        link, unique_id = create_link_record(user_id, user_name, photo_path)

        return jsonify({
            "success": True,
            "link": link,
            "unique_id": unique_id,
            "expires_in": f"{config.LINK_EXPIRY_MINUTES} minutes",
        })

    except Exception as e:  # noqa: BLE001
        logger.exception("create-link error")
        return jsonify({"error": str(e)}), 500


@app.route("/api/stats")
def api_stats():
    """Bot statistics"""
    config.cleanup_expired_links()
    with config.LINKS_LOCK:
        links = list(config.LINKS.values())
    return jsonify({
        "active_links": len(links),
        "total_photos": sum(len(d.get("photos", [])) for d in links),
        "bot": get_bot_status(),
        "server_time": datetime.now().isoformat(),
    })


# ============ WSGI / GUNICORN ============
# Note: yahan import-time par bot start hota hai taaki `gunicorn web_app:app`
# chalte hi /start ka reply aane lage. Isliye gunicorn --workers 1 hona chahiye
# (zyada workers = zyada polling = Telegram Conflict).

ensure_bot_started()
start_watchdog()     # bot kisi bhi wajah se ruk jaye to khud wapas aata rahe
start_send_retry()   # photos aa gayi par Telegram pe na gayi ho to dobara koshish hoti rahe


if __name__ == "__main__":
    port = config.PORT
    logger.info("🌐 Starting web server on port %s...", port)
    start_bot()
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
