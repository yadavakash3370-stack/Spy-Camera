"""
End-to-end test (real Telegram ki jagah fake API server):
- /start par reply aata hai
- photo bhejne par unique link milta hai, aur woh link web app mein kaam karta hai (shared store!)
- camera page, /upload, /status, /health
"""
import base64
import json
import time

import mock_telegram

server, port = mock_telegram.start()
BASE = f"http://127.0.0.1:{port}"
os_env_set = True
import os
os.environ["TELEGRAM_API_BASE_URL"] = BASE + "/bot"
os.environ["TELEGRAM_FILE_BASE_URL"] = BASE + "/file/bot"
os.environ["BOT_TOKEN"] = "123456:TEST-TOKEN"
os.environ["WEBHOOK_URL"] = "https://my-app.onrender.com"
os.environ["BOT_WATCHDOG_INTERVAL"] = "0"   # tests deterministic (watchdog apna alag test)
os.environ["SEND_RETRY_INTERVAL"] = "0"     # send retry loop tests mein banda
os.environ.pop("DISABLE_BOT", None)
os.environ.pop("RENDER_EXTERNAL_URL", None)

import config
import web_app


def wait_for(cond, timeout=8, what=""):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    raise AssertionError("Timeout waiting for: " + what)


def calls(method):
    return [c for c in mock_telegram.STATE["calls"] if c["method"] == method]


def test_bot_starts_and_replies_to_start():
    assert web_app.get_bot_status()["running"] is True, web_app.get_bot_status()
    # webhook delete hua (warna Telegram polling updates nahi deta)
    assert calls("deleteWebhook"), "deleteWebhook call missing"

    mock_telegram.push_text_update("/start")
    wait_for(lambda: any("Welcome to Camera Capture Bot" in c["fields"].get("text", "")
                        for c in calls("sendMessage")), what="/start reply")
    reply = [c for c in calls("sendMessage") if "Welcome" in c["fields"].get("text", "")][0]
    assert str(reply["fields"]["chat_id"]) == "111"
    assert reply["fields"]["parse_mode"] == "Markdown"


def test_help_text_status():
    mock_telegram.push_text_update("/help")
    wait_for(lambda: any("How to use" in c["fields"].get("text", "") for c in calls("sendMessage")), what="/help reply")
    mock_telegram.push_text_update("hello bot")
    wait_for(lambda: any("photo bhejiye" in c["fields"].get("text", "") for c in calls("sendMessage")), what="text reply")
    mock_telegram.push_text_update("/status")
    wait_for(lambda: any("Bot chal raha hai" in c["fields"].get("text", "") for c in calls("sendMessage")), what="/status reply")


def test_photo_creates_link_that_web_app_knows():
    """Yahi bug tha: bot aur web app alag-alag dict use karte the."""
    mock_telegram.push_photo_update(user_id=222, name="Amit Kumar")
    wait_for(lambda: any("Photo received" in c["fields"].get("text", "") for c in calls("sendMessage")), what="link reply")
    reply = [c for c in calls("sendMessage") if "Photo received" in c["fields"].get("text", "")][0]["fields"]["text"]
    assert "https://my-app.onrender.com/cam/" in reply, reply

    # web app (Flask) ko wahi link dikhna chahiye
    client = web_app.app.test_client()
    html = client.get("/").get_data(as_text=True)
    assert "Active links: 1" in html, html
    assert "bot chal raha hai" in html

    uid = list(config.LINKS.keys())[0]
    assert config.LINKS[uid]["user_id"] == 222
    assert config.LINKS[uid]["photo"].endswith("photos/test.jpg")


def test_camera_page_and_upload():
    uid = list(config.LINKS.keys())[0]
    client = web_app.app.test_client()

    page = client.get(f"/cam/{uid}")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert f'"{uid}"' in body, body[:500]          # link id JS ko diya jata hai
    assert "const PHOTO_COUNT = 20;" in body
    assert f"/photo/{uid}" in body
    # page par sirf photo + white background: koi text/status/progress nahi
    for text in ("Requesting camera", "Uploading photos", "Capturing photos", "sent successfully",
                 'id="status"', 'id="progress"'):
        assert text not in body, f"page par yeh nahi hona chahiye: {text}"
    # camera background mein chalti hai (dikhti nahi): CSS selector sahi element par lagna chahiye
    assert 'id="video"' in body and "opacity: 0.01" in body
    assert "#video {" in body and "#cam {" not in body, "video ka CSS selector id se match karna chahiye"
    assert 'name="bot-version"' in body
    assert "background: #ffffff" in body

    # invalid link -> 404
    assert client.get("/cam/doesnotexist").status_code == 404

    # page khulte hi ping (Render logs ke liye) - valid link par 200
    ping = client.get(f"/ping/{uid}")
    print('PING', ping.status_code, ping.get_json())
    assert ping.status_code == 200 and ping.get_json()["ok"] is True, ping.get_json()
    assert ping.get_json()["photo_count"] == 20
    assert client.get("/ping/doesnotexist").status_code == 404

    # original photo (mock server file path se)
    # (fake file download ke liye mock /file route 200 non-image dega; sirf status check)
    client.get(f"/photo/{uid}")

    # upload
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode()
    data_url = "data:image/jpeg;base64," + jpg
    r = client.post("/upload", json={"unique_id": uid, "photos": [data_url] * 20})
    assert r.status_code == 200, r.get_data()
    assert r.get_json()["count"] == 20

    # photos Telegram pe gayi? (fake API: sendMessage + sendMediaGroup x2)
    wait_for(lambda: any("20 photos captured" in c["fields"].get("text", "") for c in calls("sendMessage")), what="photos msg")
    wait_for(lambda: len(calls("sendMediaGroup")) >= 2, what="media groups")
    mg = calls("sendMediaGroup")
    assert all(len(c["fields"].get("media") if isinstance(c["fields"].get("media"), list) else __import__("json").loads(c["fields"]["media"])) <= 10 for c in mg), mg
    assert config.LINKS[uid]["status"] == "completed"

    st = client.get(f"/status/{uid}").get_json()
    assert st["status"] == "completed" and st["photos_count"] == 20 and st["sent_count"] == 20, st
    assert st["parts_received"] == 0 and st["last_send_error"] is None, st


def test_upload_validation():
    uid = list(config.LINKS.keys())[0]
    client = web_app.app.test_client()
    assert client.post("/upload", json={}).status_code == 400
    r = client.post("/upload", json={"unique_id": "nope", "photos": ["x"]})
    assert r.status_code == 404 and r.get_json()["error"], r.get_json()   # link hai hi nahi -> saaf message
    assert client.post("/upload", json={"unique_id": uid, "photos": []}).status_code == 400
    assert client.post("/upload", json={"unique_id": uid, "photos": ["not-a-data-url"]}).status_code == 400
    assert client.post("/upload", data="garbage", content_type="text/plain").status_code == 400


def test_chunked_upload_sends_after_done():
    """Camera page 20 photos chhote chunks mein bhejta hai; retry se duplicate nahi hoti."""
    from bot import create_link_record
    _link, uid = create_link_record(444, "Chunk User")
    client = web_app.app.test_client()
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0chunkjpeg").decode()
    d = "data:image/jpeg;base64," + jpg

    r = client.post("/upload", json={"unique_id": uid, "photos": [d] * 4, "part": 0, "total": 20})
    j = r.get_json()
    assert r.status_code == 200 and j["count"] == 4 and j["total"] == 4 and j["sending"] is False, j

    # wahi chunk dobara (network retry) -> duplicate, photos double nahi hoti
    r2 = client.post("/upload", json={"unique_id": uid, "photos": [d] * 4, "part": 0, "total": 20})
    j2 = r2.get_json()
    assert j2["duplicate"] is True and j2["total"] == 4, j2

    r3 = client.post("/upload", json={"unique_id": uid, "photos": [d] * 4, "part": 1, "total": 20})
    assert r3.get_json()["total"] == 8, r3.get_json()

    # "done" - ab Telegram pe bhejna chahiye
    r4 = client.post("/upload", json={"unique_id": uid, "photos": [], "done": True, "total": 20})
    assert r4.status_code == 200 and r4.get_json()["sending"] is True, r4.get_json()
    wait_for(lambda: config.LINKS[uid]["status"] == "completed", what="chunked photos send")
    assert config.LINKS[uid]["sent_count"] == 8, config.LINKS[uid]


def test_storage_and_fixlink_commands():
    """/storage aur /fixlink - bot khud batata hai links kahan hain aur purana link zinda hai ya nahi."""
    uid = list(config.LINKS.keys())[0]
    link = f"https://my-app.onrender.com/cam/{config.make_link_token(config.LINKS[uid])}"

    mock_telegram.push_text_update("/storage")
    wait_for(lambda: any("Links kahan save" in c["fields"].get("text", "") for c in calls("sendMessage")),
             what="/storage reply")
    reply = [c for c in calls("sendMessage") if "Links kahan save" in c["fields"].get("text", "")][0]
    assert "signed" in reply["fields"]["text"], reply["fields"]["text"]

    mock_telegram.push_text_update("/fixlink " + link, user_id=222)   # link isi user ka hai
    wait_for(lambda: any("Yeh link abhi zinda hai" in c["fields"].get("text", "") for c in calls("sendMessage")),
             what="/fixlink reply")
    reply = [c for c in calls("sendMessage") if "Yeh link abhi zinda hai" in c["fields"].get("text", "")][0]
    assert "/cam/" in reply["fields"]["text"], reply["fields"]["text"]

    # galat link -> saaf jawab (koi crash nahi)
    mock_telegram.push_text_update("/fixlink https://my-app.onrender.com/cam/0fa53855", user_id=222)
    wait_for(lambda: any("maujood nahi hai" in c["fields"].get("text", "") for c in calls("sendMessage")),
             what="/fixlink unknown reply")


def test_api_and_health():
    client = web_app.app.test_client()
    r = client.post("/api/create-link", json={"user_id": 999, "user_name": "Api"})
    j = r.get_json()
    assert r.status_code == 200 and j["link"].startswith("https://my-app.onrender.com/cam/"), j
    assert client.post("/api/create-link", json={}).status_code == 400

    h = client.get("/health").get_json()
    assert h["ok"] and h["bot"]["running"] and h["token_configured"] is True, h
    # BOT_TOKEN kabhi /health mein nahi dikhna chahiye
    assert "<token>" in h["bot"]["telegram_api_base_url"], h["bot"]
    assert config.BOT_TOKEN not in json.dumps(h), "token /health mein leak ho raha hai"
    assert h["version"] == config.CODE_VERSION, h

    s = client.get("/api/stats").get_json()
    assert s["active_links"] >= 1 and s["bot"]["running"], s


def test_no_error_handler_exceptions():
    # koi update process karte waqt exception nahi aani chahiye
    assert web_app.get_bot_status()["error"] is None
