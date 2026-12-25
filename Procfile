# Render par SIRF web service chalani hai - web_app.py khud bot ko background thread mein start karta hai.
# Alag `worker: python bot.py` mat chalao: dono ek hi BOT_TOKEN se polling karenge to
# Telegram "Conflict" dega aur /start ka reply aana band ho jayega.
web: gunicorn --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT web_app:app
