# Telegram Camera Bot

Telegram bot jo user se photo leta hai, uske liye ek unique link banata hai, aur link kholne
par camera se photos capture karke wapas Telegram par bhej deta hai.

- `bot.py` — Telegram bot (`/start`, `/help`, `/status`, photo → link) aur `BotService`
- `web_app.py` — Flask web server (camera page, `/upload`, `/health`) jo **bot ko bhi isi process mein chalata hai**
- `config.py` — environment variables aur bot + web app ka **shared** store
- `templates/camera.html` — camera capture page

## Deploy on Render

**Sirf EK Web Service chalani hai.** `render.yaml` isi ke liye hai.

1. Render → New → Blueprint (repo connect karo) **ya** New → Web Service:
   - Build command: `pip install -r requirements.txt`
   - Start command: `gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT web_app:app`
2. Environment variables set karo (Render → service → Environment):
   - `BOT_TOKEN` — **zaroori.** BotFather se mila token.
   - `WEBHOOK_URL` — optional, jaise `https://your-app.onrender.com`. Na set karo to Render apna
     `RENDER_EXTERNAL_URL` khud deta hai, links wahin se banenge.
   - `SECRET_KEY` — optional.
3. Deploy → service ka URL kholo. Page par likha hoga
   `✅ Telegram bot chal raha hai (polling on) - @your_bot`.
4. Telegram par bot ko `/start` bhejo → reply aana chahiye.

Check karne ke liye: `https://your-app.onrender.com/health`

```json
{"ok": true, "bot": {"running": true, "state": "running", "username": "your_bot", "error": null}}
```

> **Gunicorn `--workers 1` hi rakhna.** Bot polling ek hi process mein chalta hai; zyada workers =
> zyada polling = Telegram `Conflict` = bot reply karna band kar deta hai.
> Alag se `python bot.py` (local laptop par ya Render Background Worker) **mat chalao** jab web service chal rahi ho.
> BotFather mein webhook set karne ki zarurat nahi hai — bot polling use karta hai aur start par purana webhook khud hata deta hai.

## `/start` ka reply nahi aa raha? (troubleshooting)

`/health` (ya service ka home page `/`) kholo — wajah wahin likhi milti hai:

| `/health` mein dikhe | Matlab | Kya karein |
|---|---|---|
| `"running": true` | Bot chal raha hai | Galat bot ko to message nahi bhej rahe? `/health` ka `username` dekho. Bot ko pehle `/start` bhejna zaroori hai. |
| `"token_configured": false`, error mein `BOT_TOKEN` | Env var missing | Render → Environment → `BOT_TOKEN` set karke service restart karo. |
| error mein `Invalid token` / `BOT_TOKEN galat` | Token galat hai | BotFather se token dobara copy karo (spaces bhi mat rehne do). |
| error mein `Conflict 409` | Bot 2 jagah chal raha hai | Doosra Render service / local `python bot.py` band karo. Bot khud 1 minute ke andar wapas aa jayega, ya service Restart karo. |
| `"state": "disabled"` | `DISABLE_BOT=1` set hai | Env var hatao. |
| Link kholne par `Not Found - The requested URL was not found on the server` | URL mein extra hissa hai, jaise `.../webhook/cam/<id>` | Render → Environment → `WEBHOOK_URL` sirf `https://your-app.onrender.com` rakho (aakhir mein `/webhook` kuch mat lagao) ya delete karo. App ab `/webhook` khud hata deta hai aur `/webhook/cam/...` purane links bhi chalata hai. |
| Link kholne par `❌ Link Expired or Invalid` | Link expire ho gaya ya server restart hua | Bot ko nayi photo bhejo, naya link lo. |
| Render logs mein `There is no current event loop in thread` | Purana code deploy hai | Latest `main` deploy karo aur manual Deploy → Clear build cache & deploy. |

Render logs mein yeh lines aani chahiye:

```
INFO telegram_camera_bot: 🔗 Link base URL: https://your-app.onrender.com
INFO telegram_camera_bot: 🤖 Telegram bot @your_bot (Your Bot) ready - polling shuru
INFO telegram_camera_bot: 🤖 Bot @your_bot polling chal rahi hai - Telegram par /start bhej kar dekhein
```

## Local run

```bash
cp .env.example .env        # BOT_TOKEN bharo
pip install -r requirements.txt

python web_app.py           # web server + bot (port 5000)
# ya sirf bot:
python bot.py
```

Camera page browser mein sirf `https://` ya `http://localhost` par camera access maangta hai.

## Tests

```bash
pip install pytest
pytest
```

Tests ek fake Telegram API server use karte hain — koi asli token ya network nahi chahiye.
Cover hota hai: `/start` reply, photo → link (bot aur web app ka shared store), camera page, upload → Telegram
par photos, galat/missing token, Conflict + auto-recovery, link expiry.

## Limits (jaan lo)

- Links **memory** mein hain: service restart / redeploy hote hi purane links khatam ho jaate hain.
- Render free plan ~15 minute koi request na aane par service ko sula deta hai; neend mein bot reply nahi karega.
  Always-on ke liye paid plan ya alag worker chahiye (par bot sirf EK jagah hi chalana).
