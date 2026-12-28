"""
Telegram Camera Bot - core logic (Flask se independent)
=========================================================
Bot jo user ki photo receive karta hai, unique link generate karta hai,
aur link ke through camera se photos capture karke wapas bhejta hai.

Flow:
1. User A sends photo to bot
2. Bot generates unique link
3. User B opens link → camera permission → 20 photos captured
4. Photos sent to User A via bot

Is file mein:
- Telegram command handlers (/start, /help, /status, photo handler)
- build_application()  -> python-telegram-bot Application (sirf build karta hai)
- BotService           -> bot ko background thread mein safely start/stop karta hai

NOTE: python-telegram-bot 21.x mein saare Bot methods async hote hain. Pehle code
`bot.send_message(...)` / `bot.send_media_group(...)` ko bina await kiye call karta tha,
isliye photos kabhi deliver nahi hoti thi. Ab sab kuch ek dedicated event loop
(`BotService`) ke through await hota hai.
"""

import asyncio
import io
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta

import httpx
from telegram import (
    BotCommand,
    InputFile,
    InputMediaPhoto,
    LinkPreviewOptions,
    Update,
)
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config

logger = logging.getLogger("telegram_camera_bot")

# Chal raha BotService. Pehle ise `application._bot_service = self` se rakhte the, par naye
# python-telegram-bot / Python par `Application` ke paas `__dict__` nahi hota aur woh line
# AttributeError deti hai:
#   "'Application' object has no attribute '_bot_service' and no __dict__ for setting new attributes"
# Isi wajah se Render par bot start hi nahi hota tha (state "error", /start par koi reply nahi).
_CURRENT_SERVICE = None


def current_service():
    """Abhi chal raha BotService (ya None)."""
    return _CURRENT_SERVICE

PHOTO_COUNT = 20  # camera page jitni photos capture karta hai
TELEGRAM_COMMANDS = [
    BotCommand("start", "Bot shuru karein"),
    BotCommand("help", "Kaise use karein"),
    BotCommand("status", "Bot aur links ka status"),
    BotCommand("storage", "Links kahan save ho rahe hain"),
    BotCommand("fixlink", "Purane URL wala link sahi karein: /fixlink <link ya id>"),
]

CONFLICT_MESSAGE = (
    "Telegram ne 'Conflict 409: terminated by other getUpdates request' diya - "
    "is BOT_TOKEN se bot EK SE ZYADA jagah chal raha hai (jaise doosra Render service ya "
    "aapke laptop par `python bot.py`). Jab tak dono chalenge, /start ka reply nahi aayega. "
    "Doosri jagah wala bot band karein, phir Render service ko Restart karein."
)

WELCOME_TEXT = (
    "🤖 *Welcome to Camera Capture Bot!*\n\n"
    "1️⃣ Send me a photo\n"
    "2️⃣ I'll generate a unique link\n"
    "3️⃣ Share that link with anyone\n"
    "4️⃣ They open it → camera permission → photos captured → you get them!\n\n"
    "⚠️ *Note:* Link expires in {expiry} minutes.\n\n"
    "Type /help for details."
)

HELP_TEXT = (
    "📖 *How to use:*\n\n"
    "1️⃣ Send any photo to me\n"
    "2️⃣ I'll give you a unique link\n"
    "3️⃣ Send that link to anyone\n"
    "4️⃣ They open it → allow camera → {count} photos captured\n"
    "5️⃣ Photos automatically come back to you!\n\n"
    "⚠️ *Important:*\n"
    "• Link {expiry} minutes mein expire hota hai - jaldi kholna\n"
    "• Render free plan par link kholne mein pehli baar 30-60s lag sakte hain (service jaagti hai) - page khul jaane do\n"
    "• Camera permission is required\n"
    "• Photos are sent directly via Telegram\n"
    "• Koi purana link galat URL deta hai to: /fixlink <link>\n\n"
    "Type /start to begin!"
)


# ============ HELPERS ============

def generate_unique_id() -> str:
    """Unique ID generate karta hai (8 chars, URL-safe)."""
    return uuid.uuid4().hex[:8]


def create_link_record(user_id, user_name, photo_url=None, photo_bytes=None):
    """
    Naya unique link record banata hai aur SHARED store (config.LINKS) mein daalta hai
    (aur turant file mein save karta hai, taaki service restart par link zinda rahe).
    Returns: (link, unique_id)
    """
    config.init_store()
    unique_id = generate_unique_id()
    now = datetime.now()

    with config.LINKS_LOCK:
        config.cleanup_expired_links()
        config.LINKS[unique_id] = {
            "unique_id": unique_id,
            "user_id": user_id,
            "user_name": user_name,
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=config.LINK_EXPIRY_MINUTES)).isoformat(),
            "status": "link_generated",
            "photos": [],
            "photo": photo_url,
            "photo_bytes": photo_bytes,
            "photo_mime": "image/jpeg" if photo_bytes else None,
        }
        config.save_link(unique_id)

    # Link ke andar hi data + signature hota hai (signed token), isliye restart/redeploy ke baad
    # bhi yeh link "Invalid" nahi hota. Purane /cam/<8-char id> links bhi support hain.
    with config.LINKS_LOCK:
        token = config.make_link_token(config.LINKS[unique_id])
    link = f"{config.web_base_url()}/cam/{token}"
    logger.info("🔗 Link %s bana (signed token)", unique_id)
    return link, unique_id


# ============ TELEGRAM BOT HANDLERS ============

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start command handler"""
    if not update.message:
        return
    await update.message.reply_text(
        WELCOME_TEXT.format(expiry=config.LINK_EXPIRY_MINUTES),
        parse_mode="Markdown",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/help command handler"""
    if not update.message:
        return
    await update.message.reply_text(
        HELP_TEXT.format(expiry=config.LINK_EXPIRY_MINUTES, count=PHOTO_COUNT),
        parse_mode="Markdown",
    )

def _store_summary() -> str:
    st = config.storage_status()
    kind = st["kind"]
    if kind == "disk":
        return "✅ Render disk (service restart/redeploy ke baad bhi links zinda rehte hain)"
    if kind == "temp":
        return "✅ /tmp file + signed links (restart/sleep ke baad bhi links zinda; Render disk se aur bhi pakka)"
    if kind == "file":
        return "✅ SQLite file (LINK_DB_PATH) + signed links"
    return "✅ signed links (restart ke baad bhi chalte hain; disk ho to jawab turant milta hai)"


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/status - bot zinda hai ya nahi, user ko batao"""
    if not update.message:
        return
    base = config.web_base_url()
    where = "WEBHOOK_URL se" if config.WEBHOOK_URL else (
        "Render URL se" if config._clean(os.environ.get("RENDER_EXTERNAL_URL"))
        else "localhost (WEBHOOK_URL set nahi hai!)"
    )
    await update.message.reply_text(
        "✅ Bot chal raha hai!\n"
        f"🔗 Link base: {base} ({where})\n"
        f"⏰ Link expiry: {config.LINK_EXPIRY_MINUTES} minutes\n"
        f"🗄️ Links store: {_store_summary()}",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def storage_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/storage - links kahan save ho rahe hain aur kaise behtar karein"""
    if not update.message:
        return
    st = config.storage_status()
    lines = [
        "🗄️ *Links kahan save ho rahe hain*",
        f"Abhi: {_store_summary()}",
        f"Abhi memory mein links: {st['links_in_memory']}",
        f"Link expiry: {config.LINK_EXPIRY_MINUTES} min (+ {config.wake_grace_seconds() // 60} min jaagne ka grace)",
        "",
        "*Link kyun zinda rehta hai:*",
        "Link ke andar hi uska data + signature hota hai, isliye service restart / sleep / redeploy",
        "ke baad bhi wahi link khulta hai. Disk ki zarurat nahi.",
        "",
        "*Option - Render disk (optional, jawab turant):*",
        "Render → service → Disks → Add Disk → Mount path `/var/data`.",
        "Code khud pehchan leta hai (`LINK_STORE=auto`).",
    ]
    await update.message.reply_text(
        "\n".join(lines), parse_mode="Markdown",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Koi normal text aaye to batao kya karna hai (bot khamosh nahi rahega)."""
    if not update.message or not update.effective_user:
        return
    await update.message.reply_text(
        "📷 Mujhe ek photo bhejiye, main aapke liye ek unique link bana dunga.\n"
        "Details ke liye /help type karein.",
    )


_LINK_IN_TEXT = re.compile(r"/(?:webhook/)?cam/([A-Za-z0-9._\-]+)")
_PLAIN_LINK_PART = re.compile(r"^[A-Za-z0-9._\-]{4,600}$")


def _link_part_from_text(text: str):
    """Text (ya poora URL) se /cam/ ke baad wala hissa nikalo - token ya purana 8-char id."""
    match = _LINK_IN_TEXT.search(text or "")
    if match:
        return match.group(1)
    stripped = (text or "").strip()
    if _PLAIN_LINK_PART.match(stripped):
        return stripped
    return None


def _uid_from_link_part(part: str):
    """Link ka hissa (token ya id) -> unique id. Token ka signature bhi check hota hai."""
    if not part:
        return None
    if re.fullmatch(r"[0-9A-Fa-f]{4,32}", part):
        return part.lower()
    payload = config.read_link_token(part)
    return payload["i"] if payload else None


async def fixlink_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /fixlink <purana link ya id> - purane (galat URL / expire / server restart) link ko
    check karta hai, zinda ho to sahi URL deta hai.
    """
    if not update.message or not update.effective_user:
        return
    text = (update.message.text or "").strip()
    arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not arg:
        await update.message.reply_text(
            "Use: /fixlink <poora link>\n"
            "Example: /fixlink https://app.onrender.com/cam/eyJ2IjoxLCJpIjoi...",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return
    part = _link_part_from_text(arg)
    uid = _uid_from_link_part(part)
    if not uid:
        await update.message.reply_text(
            "Isme link nahi mila (ya link ka signature galat hai).\n"
            "Poora link copy karke bhejo: https://app.onrender.com/cam/...",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return
    config.refresh_links()
    data = config.get_link(uid)
    if data is None and part:
        payload = config.read_link_token(part)
        if payload is not None:
            candidate = config.materialize_link(payload)
            if not config.is_expired(candidate):
                data = candidate
    if data is None:
        info = config.expired_info(uid)
        if info is not None:
            await update.message.reply_text(
                f"⌛ Link `{uid}` ka time khatam ho gaya tha. Naya lene ke liye mujhe ek nayi photo bhejo.",
                parse_mode="Markdown",
            )
            return
        await update.message.reply_text(
            f"❌ Link `{uid}` ab is server par maujood nahi hai.\n"
            "Naya lene ke liye mujhe ek nayi photo bhejo.",
            parse_mode="Markdown",
        )
        return
    if data.get("user_id") != update.effective_user.id:
        await update.message.reply_text("❌ Yeh link aapka nahi hai.")
        return
    expires = config.hard_expiry(data)
    left = expires - datetime.now()
    mins = max(0, int(left.total_seconds() // 60))
    secs = max(0, int(left.total_seconds() % 60))
    data.setdefault("unique_id", uid)
    with config.LINKS_LOCK:
        new_link = f"{config.web_base_url()}/cam/{config.make_link_token(data)}"
    await update.message.reply_text(
        "✅ Yeh link abhi zinda hai!\n\n"
        f"🔗 Sahi link: `{new_link}`\n"
        f"⏰ Baaki time: {mins} min {secs} sec\n\n"
        "(Purane /webhook wale link bhi chalenge.)",
        parse_mode="Markdown",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Photo receive handler"""
    if not update.message or not update.effective_user or not update.message.photo:
        return

    user = update.effective_user
    photo = update.message.photo[-1]

    # Original photo: bytes pehle rakh lete hain (Telegram CDN URL sirf ~1 ghanta chalta hai)
    photo_url = None
    photo_bytes = None
    try:
        tg_file = await context.bot.get_file(photo.file_id)
        photo_url = tg_file.file_path
        if photo.file_size is None or photo.file_size <= 9 * 1024 * 1024:
            photo_bytes = bytes(await tg_file.download_as_bytearray())
    except (TelegramError, OSError):
        logger.exception("get_file failed")

    link, unique_id = create_link_record(user.id, user.full_name, photo_url, photo_bytes)
    store_note = (
        "🛡️ Yeh link signed hai - server restart / sleep / redeploy ke baad bhi chalega "
        f"(sirf {config.LINK_EXPIRY_MINUTES} min tak)."
    )

    # Link ko backtick code mein rakhte hain taaki Telegram /webhook ko apne aap link na banaye
    await update.message.reply_text(
        "✅ *Photo received!*\n\n"
        f"🔗 *Your unique link:*\n`{link}`\n\n"
        f"⏰ *Expires in:* {config.LINK_EXPIRY_MINUTES} minutes (server ke jaagne ka extra {config.wake_grace_seconds() // 60} minute bhi milta hai)\n"
        f"{store_note}\n"
        f"📸 *Flow:* Link kholega → Camera permission → {PHOTO_COUNT} photos → Aapko mil jaayengi\n\n"
        "*Share this link with anyone:*\n"
        "_(Link ko tap karne se yahin khul jaayega; share karne ke liye tap karke 'Copy Link' karo.)_",
        parse_mode="Markdown",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    logger.info("Link %s created for user %s", unique_id, user.id)


async def error_handler(update, context: ContextTypes.DEFAULT_TYPE):
    """Error handler - har exception log hoti hai (Render logs mein dikhegi)."""
    if isinstance(context.error, Conflict):
        logger.error("❌ %s", CONFLICT_MESSAGE)
        return
    logger.error("Handler error while processing update %s", update, exc_info=context.error)


# ============ APPLICATION ============

def build_application():
    """Handlers ke saath python-telegram-bot Application banata hai (initialize nahi karta)."""
    builder = Application.builder().token(config.BOT_TOKEN)
    # Tests ke liye: fake Telegram server (normal mein None = asli api.telegram.org)
    if config.TELEGRAM_API_BASE_URL:
        builder = builder.base_url(config.TELEGRAM_API_BASE_URL)
    if config.TELEGRAM_FILE_BASE_URL:
        builder = builder.base_file_url(config.TELEGRAM_FILE_BASE_URL)
    application = builder.build()

    # IMPORTANT: python-telegram-bot 21 mein CommandHandler ka default filter
    # `filters.UpdateType.MESSAGES` hai (sirf channel posts!). Isliye pehle /start par
    # koi reply nahi aata tha. filters.ALL se normal private/group messages bhi match hote hain.
    application.add_handler(CommandHandler("start", start_command, filters=filters.ALL))
    application.add_handler(CommandHandler("help", help_command, filters=filters.ALL))
    application.add_handler(CommandHandler("status", status_command, filters=filters.ALL))
    application.add_handler(CommandHandler("storage", storage_command, filters=filters.ALL))
    application.add_handler(CommandHandler("fixlink", fixlink_command, filters=filters.ALL))
    application.add_handler(MessageHandler(filters.PHOTO, photo_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    application.add_error_handler(error_handler)

    return application


async def prepare_polling(application):
    """
    Polling shuru karne se pehle:
    - jo webhook pehle se set ho use hatao (warna Telegram polling updates nahi deta!)
    - application (bot + updater) initialize karo aur token check karo (get_me)
    """
    await application.initialize()  # Bot aur Updater dono initialize hote hain
    await application.bot.delete_webhook(drop_pending_updates=False)
    try:  # Telegram ke command menu mein /start, /help ... dikhne ke liye (optional)
        await application.bot.set_my_commands(TELEGRAM_COMMANDS)
    except TelegramError:
        logger.warning("Bot commands set nahi ho paaye", exc_info=True)
    me = await application.bot.get_me()
    logger.info("🤖 Telegram bot @%s (%s) ready - polling shuru", me.username, me.first_name)
    return me


# ============ PHOTOS -> TELEGRAM ============

async def _download_photo(url):
    """Telegram CDN URL se photo bytes download karta hai (camera page ke liye)."""
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(url)
        response.raise_for_status()
        return response.content


async def fetch_photo_bytes(url):
    return await _download_photo(url)


async def send_photos_to_user(unique_id):
    """
    Captured photos ko original user ko Telegram pe bhejta hai.
    `BotService` ke event loop par chalta hai. Returns: kitni photos bheji gayi.
    """
    data = config.get_link(unique_id)
    if not data:
        logger.warning("send_photos: link %s nahi mila (expired?)", unique_id)
        return 0

    user_id = data["user_id"]
    photos = data.get("photos") or []
    if not photos:
        return 0

    from web_app import get_bot  # late import (circular import se bachne ke liye)

    service = get_bot()
    if service is None or not service.running or service.application is None:
        raise RuntimeError("Bot abhi Telegram se connected nahi hai, photos baad mein bhejne ki koshish karein")

    bot = service.application.bot

    await bot.send_message(
        chat_id=user_id,
        text=f"📸 {len(photos)} photos captured!\n\nCaptured photos:",
    )

    sent = 0
    # Telegram media group mein max 10 photos
    for start in range(0, len(photos), 10):
        batch = photos[start:start + 10]
        media = [
            InputMediaPhoto(
                media=InputFile(io.BytesIO(raw), filename=f"photo_{start + i + 1}.jpg"),
            )
            for i, raw in enumerate(batch)
        ]
        try:
            await bot.send_media_group(chat_id=user_id, media=media)
            sent += len(batch)
        except TelegramError:
            logger.exception("send_media_group failed (batch starting %d)", start)
            # Fallback: ek-ek karke bhejo
            for i, raw in enumerate(batch):
                try:
                    await bot.send_photo(
                        chat_id=user_id,
                        photo=InputFile(io.BytesIO(raw), filename=f"photo_{start + i + 1}.jpg"),
                    )
                    sent += 1
                except TelegramError:
                    logger.exception("send_photo failed (#%d)", start + i + 1)

    with config.LINKS_LOCK:
        if unique_id in config.LINKS:
            # Kuch bhi na ja paaya to "completed" mat likho - warna pata hi nahi chalega
            config.LINKS[unique_id]["status"] = "completed" if sent else "send_failed"
            config.LINKS[unique_id]["sent_count"] = sent
            config.mark_dirty(unique_id)

    logger.info("✅ %d/%d photos sent for link %s", sent, len(photos), unique_id)
    return sent


# ============ BOT SERVICE (background thread + dedicated event loop) ============

class BotService:
    """
    Telegram bot ko ek background thread mein chalata hai jiska APNA event loop hota hai.

    Pehle code `application.run_polling()` ko normal thread mein call karta tha - Python 3.10+
    mein naye thread mein event loop nahi hota, isliye turant
    "RuntimeError: There is no current event loop in thread" se mar jata tha aur
    /start par kabhi reply nahi aata tha. Render web service par bot shuru hote hi mar jata tha.

    Ye class:
    - naya event loop banata hai aur set karta hai
    - webhook delete karke polling start karta hai
    - galat token / Telegram Conflict par clear message deta hai aur web service ko crash nahi hone deta
    - shutdown bounded hai (kabhi hang nahi hota), isliye restart bhi hamesha ho sakta hai
    - web app ko `run_coroutine()` deta hai jisse Flask threads bot ko use kar sakte hain
    """

    def __init__(self, token):
        self.token = token
        self.application: Application = None
        self.loop: asyncio.AbstractEventLoop = None
        self.running = False
        self.state = "starting"   # starting | running | error | stopped
        self.last_error: str = None
        self.bot_username: str = None
        self._thread: threading.Thread = None
        self._started = threading.Event()          # start() isi par return hota hai
        self._stop_event: asyncio.Event = None     # loop ke andar; set hote hi bot band hota hai
        self._fatal_message: str = None            # fatal polling error (Conflict / InvalidToken)
        self._last_polling_error: str = None       # temporary network error (PTB retry karta hai)
        self._warned_errors = set()

    # ---- lifecycle ----

    def start(self, wait_timeout=20):
        """Bot background thread mein start karta hai aur 'running'/'error' hone tak wait karta hai."""
        if self._thread and self._thread.is_alive():
            return
        self._started.clear()
        self._thread = threading.Thread(target=self._run, name="telegram-bot", daemon=True)
        self._thread.start()
        self._started.wait(timeout=wait_timeout)
        if self.state == "starting":
            logger.warning("⚠️ Bot ko start hone mein %.0fs se zyada lag rahe hain - background mein try ho raha hai", wait_timeout)

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop
        try:
            loop.run_until_complete(self._serve())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()
                self.running = False
                global _CURRENT_SERVICE
                if _CURRENT_SERVICE is self:
                    _CURRENT_SERVICE = None
                self._started.set()  # kisi bhi haal mein start() ko atakne mat do
                if self.state != "error":
                    self.state = "stopped"

    async def _serve(self):
        global _CURRENT_SERVICE
        self._stop_event = asyncio.Event()
        try:
            application = build_application()
            _CURRENT_SERVICE = self       # module-level (Application par attribute set nahi karte)
            self.application = application
            me = await self._prepare_with_retry(application)
        except InvalidToken:
            self._fail(
                "BOT_TOKEN galat hai (Telegram ne 'Unauthorized: Invalid token' bola). "
                "Render → service → Environment mein BotFather wala token dobara paste karein."
            )
            return
        except TelegramError as exc:
            self._fail(f"Telegram se connect nahi ho paaya: {exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Bot start failed")
            self._fail(f"Bot start nahi ho paaya: {exc}")
            return

        self.bot_username = me.username
        try:
            await application.updater.start_polling(
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                error_callback=self._on_polling_error,
            )
            await application.start()
        except InvalidToken:
            self._fail(
                "BOT_TOKEN galat hai. Render → service → Environment mein BotFather wala token dobara paste karein."
            )
            await self._shutdown_quietly()
            return
        except Conflict:
            self._fail(CONFLICT_MESSAGE)
            await self._shutdown_quietly()
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Polling start failed")
            self._fail(f"Polling start nahi ho paaya: {exc}")
            await self._shutdown_quietly()
            return

        self.running = True
        self.state = "running"
        self._started.set()
        logger.info("🤖 Bot @%s polling chal rahi hai - Telegram par /start bhej kar dekhein", me.username)

        # Bot ko zinda rakho jab tak stop() na bole (ya koi fatal polling error na aa jaye)
        try:
            await self._stop_event.wait()
            if self._fatal_message:
                # Bot updates le hi nahi raha - user ko saaf batao
                self._fail(self._fatal_message)
        finally:
            await self._shutdown_quietly()

    async def _prepare_with_retry(self, application, attempts=3):
        """
        Boot par Telegram/network ek do baar fail ho sakta hai (Render cold start, DNS). Aise
        transient error par turant 'error' state mein na jao - thoda ruk kar dobara try karo.
        """
        delay = 2
        for attempt in range(1, attempts + 1):
            try:
                return await prepare_polling(application)
            except (InvalidToken, Conflict):
                raise                      # yeh retry se theek nahi honge
            except TelegramError as exc:
                if attempt == attempts:
                    raise
                logger.warning(
                    "⚠️ Telegram se connect nahi hua (%s) - %ss baad dobara koshish (%d/%d)",
                    exc, delay, attempt, attempts,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15)
        return await prepare_polling(application)

    def _on_polling_error(self, error: TelegramError):
        """
        Polling ke dauraan aayi errors (PTB ke background loop se call hota hai).

        Conflict 409 ka matlab: isi BOT_TOKEN se bot kahin aur bhi chal raha hai. Aise mein
        Telegram is instance ko updates deta hi nahi - bot "running" dikhta hai par /start ka
        reply kabhi nahi aata. Isliye ise pakad kar bot ko 'error' state mein laate hain.
        """
        if isinstance(error, Conflict):
            if self._fatal_message is None:
                self._fatal_message = CONFLICT_MESSAGE   # pehle set karo (loop turant jaag jayega)
                self._request_stop()
            return
        if isinstance(error, InvalidToken):
            if self._fatal_message is None:
                self._fatal_message = (
                    "BOT_TOKEN galat ho gaya hai (Telegram: Invalid token). "
                    "Render → Environment mein token check karein."
                )
                self._request_stop()
            return
        # Network / temporary error: PTB khud retry karta hai, hum sirf status mein dikhate hain
        message = str(error)
        self._last_polling_error = message
        if message not in self._warned_errors:  # log spam se bachne ke liye ek baar
            self._warned_errors.add(message)
            logger.warning("⚠️ Telegram polling error (retry ho raha hai): %s", message)

    def _request_stop(self):
        if self._stop_event is not None and self.loop is not None:
            try:
                self.loop.call_soon_threadsafe(self._stop_event.set)
            except RuntimeError:
                pass

    async def _shutdown_quietly(self):
        """
        Bot ko theek se band karo: updater -> application -> bot.
        Har step bounded hai, taaki shutdown kabhi hang na kare (warna restart bhi hang hota).
        """
        app = self.application
        if app is None:
            return
        if app.updater is not None and app.updater.running:
            try:
                await asyncio.wait_for(app.updater.stop(), timeout=5)
            except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                # Timeout tab aata hai jab Telegram conflict/network ki wajah se offset report nahi ho paata
                logger.warning("Updater stop theek se nahi hua (%s) - zabardasti band kar raha hoon", exc or "timeout")
                try:
                    app.updater._running = False  # noqa: SLF001 (PTB ka internal flag)
                except Exception:  # noqa: BLE001
                    pass
        if app.running:
            try:
                await asyncio.wait_for(app.stop(), timeout=5)
            except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                logger.warning("Application stop theek se nahi hua (%s) - zabardisti band kar raha hoon", exc or "timeout")
                try:
                    app.running = False
                except Exception:  # noqa: BLE001
                    pass
        if getattr(app, "_initialized", False):  # PTB 21 mein public `initialized` property nahi hai
            try:
                await asyncio.wait_for(app.shutdown(), timeout=5)
            except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001
                logger.warning("Bot shutdown theek se nahi hua (%s)", exc or "timeout")

    def _fail(self, message: str):
        self.running = False
        self.state = "error"
        self.last_error = message
        self._started.set()
        logger.error("❌ %s", message)

    def stop(self, timeout=20):
        """
        Bot ko band karta hai aur thread ke poori tarah khatam hone ka wait karta hai.
        Returns True jab bot poora band ho gaya (tabhi naya instance start karna safe hai).
        """
        self.running = False
        self._request_stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        closed = self.loop is None or not self.loop.is_running()
        if self._thread is not None and self._thread.is_alive():
            closed = False
        if closed and self.state != "error":
            self.state = "stopped"
        return closed

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    # ---- web app ke liye ----

    def run_coroutine(self, coro, timeout=60):
        """Bot ke loop par coroutine chalao (Flask thread se)."""
        if not self.loop or not self.loop.is_running():
            coro.close()
            raise RuntimeError("Bot ka event loop chal nahi raha")
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def status(self):
        base_url = self.application.bot.base_url if self.application else None
        if base_url and self.token:
            # BOT_TOKEN kabhi bahar na dikhe (/health public ho sakta hai)
            base_url = base_url.replace(self.token, "<token>")
        return {
            "running": self.running,
            "state": self.state,
            "username": self.bot_username,
            "error": self.last_error,
            "last_polling_error": self._last_polling_error,
            "telegram_api_base_url": base_url,
        }


# ============ LOCAL RUNNER ============

def run_bot():
    """
    Standalone bot chalata hai: `python bot.py`
    (Web service par zarurat nahi - wahan web_app.py khud bot start karta hai.)
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    missing = config.missing_config()
    if missing:
        raise SystemExit(
            f"❌ Missing environment variable(s): {', '.join(missing)}  "
            "(.env file ya hosting dashboard mein set karein)"
        )

    application = build_application()

    async def _post_init(app: Application):
        # Purana webhook hatao warna Telegram polling updates nahi deta
        await app.bot.delete_webhook(drop_pending_updates=False)
        me = await app.bot.get_me()
        logger.info("🤖 Bot @%s connected. Telegram par /start bhejein. (Ctrl+C to stop)", me.username)

    application.post_init = _post_init

    # NOTE: is function ko HAMESHA main thread se hi call karein (`python bot.py`).
    # Background thread ke liye BotService.start() use hota hai.
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    run_bot()
