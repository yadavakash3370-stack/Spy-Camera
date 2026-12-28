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
| `bot.error` mein `'Application' object has no attribute '_bot_service'` | Purana code + naya python-telegram-bot/Python (Application par naya attribute set nahi hota) | Latest `main` deploy karo (fix ho chuka hai). Code ab `Application` par kuch set nahi karta. |
| `/health` par `502` / page hi nahi khulta | Deploy fail hua ya service crash ho gayi | Render → Logs dekho; Deploy tab mein "Build failed" ho to log ka error bhejo. Service Restart / Manual Deploy karo. |
| Bot **bilkul** reply nahi kar raha, `/health` par `"running": false` | Bot start hote waqt hi ruk gaya (boot par network blip / Conflict / token) | Pehle app ka URL kholo (service ko jaga do), phir `/start` bhejo. Watchdog har 20s mein khud restart karta hai - 1 minute ruk kar dobara bhejo. `bot.error` mein wajah likhi hoti hai. |
| Link kholne par `Not Found - The requested URL was not found on the server` | URL mein extra hissa hai, jaise `.../webhook/cam/<id>` | Render → Environment → `WEBHOOK_URL` sirf `https://your-app.onrender.com` rakho (aakhir mein `/webhook` kuch mat lagao) ya delete karo. App ab `/webhook` khud hata deta hai aur `/webhook/cam/...` purane links bhi chalata hai. |
| Photos capture ho gayi par Telegram chat mein nahi aayi | Upload fail hua (bada payload / bot band / link expire) | Latest `main` deploy karo: page ab 3-3 photo ke chhote chunks mein upload karta hai, fail hone par khud retry karta hai, aur `done` ke baad hi Telegram pe bhejta hai. `/status/<link>` mein `status` `sending` → `completed` dikhta hai. |
| Link kholne par `⌛ Link Expired` | 10 minute (+ 5 min jaagne ka grace) se zyada ho gaye | Bot ko nayi photo bhejo, naya link lo. Jaldi kholna. |
| Link kholne par `⚠️ Link Invalid or Expired` | Link adhoora copy hua, ya bahut purane (8-char id wale) format ka link hai | Telegram se poora link copy karo (lamba hota hai: `.../cam/eyJ2Ijox...`). Ya bot ko `/fixlink <link>` bhejo. |
| Render logs mein `There is no current event loop in thread` | Purana code deploy hai | Latest `main` deploy karo aur manual Deploy → Clear build cache & deploy. |

Render logs mein yeh lines aani chahiye:

```
INFO telegram_camera_bot: 🔗 Link base URL: https://your-app.onrender.com
INFO telegram_camera_bot: 🤖 Telegram bot @your_bot (Your Bot) ready - polling shuru
INFO telegram_camera_bot: 🤖 Bot @your_bot polling chal rahi hai - Telegram par /start bhej kar dekhein
INFO telegram_camera_bot: 🔗 Link 1a2b3c4d bana (signed token)
```

## Links restart ke baad bhi kaise chalte hain

Pehle links sirf server ki memory mein the, isliye deploy / restart / free-plan ke sleep se hi
"Link Expired or Invalid" aata tha. Ab link khud apne andar apna data rakhta hai:

```
https://your-app.onrender.com/cam/eyJ2IjoxLCJpIjoiMWEyYjNjNGQiLCJ1Ijo0MjQyLC...<signature>
```

- Link ke andar: kis user ka link hai, original photo ka URL, aur kab tak valid - sab **signed**
  (HMAC, `SECRET_KEY` se). Server koi bhi request par ise wapas padh leta hai, isliye restart /
  sleep / redeploy ke baad bhi **wahi link khulta hai**.
- Token ke andar kuch badla to signature fail hota hai → `Link Invalid` (safety).
- `SECRET_KEY` badla to purane links kaam nahi karenge - isliye Render par `SECRET_KEY` ko fix
  rakho (render.yaml `generateValue` se ek baar ban kar save rehta hai).
- Saath mein ek chhoti **SQLite file** bhi hai (best effort): Render disk mount `/var/data` ho to
  service restart ke baad bhi turant jawab, warna `/tmp` file. Iska status: `/storage` ya
  `/health` ka `link_store`.
- Upload kiye photos server ki memory mein hi rehte hain (photos bhejne ke turant baad), inhe
  restart ke baad wapas nahi mila ja sakta - isliye camera page kholte hi photos bhej do.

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
par photos, galat/missing token, Conflict + auto-recovery, link expiry, aur **signed link ka
restart ke baad chalna** (`tests/test_links.py`: naya process + khaali memory, token link phir bhi khulta hai).

## Camera page kaisa dikhta hai

- **Sirf aapki bheji hui photo + safed (white) background** — page par koi text, button, progress ya status nahi.
- Camera **background mein** chalti hai (video element chhupa hua hai, 2px, opacity 0.01) — page par camera
  preview kabhi nahi dikhta.
- Page khulte hi 20 photos (200ms gap) capture hoti hain, har photo max 720px JPEG (chhoti file) aur
  **3-3 photos ke chunk** mein upload hoti hai. Network/503 par chunk khud retry hota hai (idempotent,
  duplicate nahi hoti), sab bhejne ke baad `done` bheja jata hai — tab bot Telegram pe photos bhejta hai.
- Photo ka link kholne par agar photo nahi hai to bhi bas safed page dikhta hai.
- Kuch samajh na aaye to link ke aakhir mein `?debug=1` laga do
  (jaise `.../cam/<link>?debug=1`) — tab page ke neeche chhota black box khulta hai jisme dikhta hai:
  kitni photos capture hui, kaunsa chunk bheja gaya, server ka jawab, `/status` ka `completed/send_failed`
  aur error. Normal page par woh box nahi dikhta.
- `/health` mein `version` dikhta hai (`2026-12-28.3`) — isse pata chalta hai ki Render par naya code
  chala hai ya purana (browser cache / purana deploy).

## Photos na aayein to (logs se pata karo)

Render → Logs mein ab yeh lines aati hain (link chhota karke likha hota hai):

```
📍 camera page khula: link=eyJ2Ijox… status=link_generated photos=0          <- page khula
📥 upload link=eyJ2Ijox… part=0 photos=3 total=3 sending=False (browser se aaya)   <- chunk aaya
📥 upload link=eyJ2Ijox… part=6 photos=2 total=20 sending=True
✅ 20/20 photos sent for link …                                              <- Telegram pe gayi
```

- `📍` line aayi par `📥` nahi → browser se photos nahi aayi (camera permission / device / purana page).
- Dono lines hi nahi → page khula hi nahi (purana cached page ya galat URL).
- `📥` aayi par `✅` nahi → Telegram bhejne mein dikkat; `status` `send_failed` aur `/health` ka
  `pending_sends` dekho, retry loop har 15s khud dobara koshish karta hai (max 5).
- `SEND_RETRY_INTERVAL` (default 15, 0 = band) se retry loop control hota hai.

## Bot commands

| Command | Kaam |
|---|---|
| `/start`, `/help` | Kaise use karein |
| `/status` | Bot chal raha hai ya nahi, link base URL, expiry |
| `/storage` | Links kahan save ho rahe hain (disk / tmp / memory) + Render disk kaise lagayein |
| `/fixlink <link ya id>` | Purana link check karo: zinda ho to naya (sahi) link milta hai |

## Bot ruk na jaye (watchdog)

Render free plan par koi cron/worker nahi hota, isliye pehle bot agar boot par ek baar fail ho jata
to hamesha chup reh jata tha. Ab app ke andar ek **watchdog** hai (`BOT_WATCHDOG_INTERVAL`, default
20 second): bot zinda nahi to khud `restart` karta hai, aur `start` ke waqt Telegram/network error
par 3 baar retry hota hai (2s, 4s, 8s). Status: `/health` ka `watchdog` (restarts, last_fix) aur
home page par "Watchdog" line.

Deploy ke baad `/health` mein `"bot": {"state": "running", "running": true}` dikhna chahiye.
Agar `state` `error` hai to `bot.error` mein asli wajah likhi hoti hai (token galat / Conflict / network).

## Limits (jaan lo)

- Link **10 minute** chalta hai, + **5 minute** grace (Render ko jaagne ka time). Iske baad
  `⌛ Link Expired` page aata hai. `LINK_EXPIRY_MINUTES` / `LINK_WAKE_GRACE_SECONDS` se badal sakte ho.
- Links restart/redeploy ke baad bhi chalte hain (signed token). Lekin camera page se aayi photos
  server ki memory mein hoti hain - agar service photos bhejne se pehle restart ho jaye to woh
  batch chala jayega; page dobara kholo (link zinda hai) aur photos phir bhejo.
- Render free plan ~15 minute koi request na aane par service ko sula deta hai; neend mein bot reply nahi karega.
  Always-on ke liye paid plan ya alag worker chahiye (par bot sirf EK jagah hi chalana).
