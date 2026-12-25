"""
Chhota sa fake Telegram Bot API server (sirf tests ke liye).
Real api.telegram.org jaisa JSON deta hai, aur jo calls hue unko /__log par record karta hai.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

STATE = {"calls": [], "updates": [], "next_update_id": 1, "fail_getupdates": None}
LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, obj):
        body = json.dumps(obj).encode()
        # Real Telegram errors ke liye bhi HTTP status set karta hai (401 Unauthorized, 409 Conflict ...)
        status = 200 if obj.get("ok", True) else int(obj.get("error_code", 400))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/__log":
            with LOCK:
                return self._reply({"calls": STATE["calls"]})
        if self.path.startswith("/file/bot"):
            # Telegram CDN jaisa: ek chhoti JPEG
            body = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01fake-original-photo\xff\xd9"
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._reply({"ok": False, "description": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        ctype = self.headers.get("Content-Type", "")
        fields = {}
        if ctype.startswith("application/json"):
            try:
                fields = json.loads(raw.decode() or "{}")
            except Exception:
                fields = {}
        elif ctype.startswith("multipart/form-data"):
            # sirf simple fields nikaalo (files ignore)
            import re
            for m in re.finditer(rb'name="([^"]+)"\r\n(?:[^\r\n]+\r\n)*\r\n(.*?)\r\n--', raw, re.S):
                fields[m.group(1).decode()] = m.group(2).decode(errors="replace")
        elif ctype.startswith("application/x-www-form-urlencoded"):
            fields = {k: v[0] for k, v in parse_qs(raw.decode()).items()}

        # ---- test-control endpoints (sirf local testing) ----
        if self.path == "/__push_text":
            push_text_update(fields.get("text", ""), int(fields.get("user_id", 111)), fields.get("name", "Aakash"))
            return self._reply({"ok": True})
        if self.path == "/__push_photo":
            push_photo_update(int(fields.get("user_id", 111)), fields.get("name", "Aakash"))
            return self._reply({"ok": True})
        if self.path == "/__fail_getupdates":
            with LOCK:
                STATE["fail_getupdates"] = (409, fields.get("description", "Conflict: terminated by other getUpdates request; make sure that only one bot instance is running")) if fields.get("on") else None
            return self._reply({"ok": True})
        if self.path == "/__reset_log":
            with LOCK:
                STATE["calls"] = [c for c in STATE["calls"] if c["method"] == "getUpdates"]
            return self._reply({"ok": True})

        method = self.path.rstrip("/").split("/")[-1]
        with LOCK:
            STATE["calls"].append({"method": method, "fields": fields, "path": self.path})

        if method == "getMe":
            return self._reply({"ok": True, "result": {
                "id": 42, "is_bot": True, "first_name": "TestBot", "username": "test_camera_bot"}})
        if method == "deleteWebhook":
            return self._reply({"ok": True, "result": True})
        if method == "setMyCommands":
            return self._reply({"ok": True, "result": True})
        if method == "getUpdates":
            with LOCK:
                if STATE["fail_getupdates"]:
                    err = STATE["fail_getupdates"]
                    return self._reply({"ok": False, "error_code": err[0], "description": err[1]})
                ups = STATE["updates"]
                STATE["updates"] = []
            if not ups:
                import time
                time.sleep(0.3)
            try:
                return self._reply({"ok": True, "result": ups})
            except (BrokenPipeError, ConnectionResetError):
                return
            return
        if method == "sendMessage":
            chat_id = int(fields.get("chat_id", 0))
            return self._reply({"ok": True, "result": {
                "message_id": len(STATE["calls"]), "date": 1700000000,
                "chat": {"id": chat_id, "type": "private"}, "text": fields.get("text", "")}})
        if method in ("sendPhoto", "sendMediaGroup", "sendMediaGroup".lower()):
            chat_id = int(fields.get("chat_id", 0))
            msg = {"message_id": len(STATE["calls"]), "date": 1700000000,
                   "chat": {"id": chat_id, "type": "private"},
                   "photo": [{"file_id": "f1", "file_unique_id": "u1", "width": 1, "height": 1}]}
            if method == "sendMediaGroup":
                return self._reply({"ok": True, "result": [msg, msg]})
            return self._reply({"ok": True, "result": msg})
        if method == "getFile":
            return self._reply({"ok": True, "result": {
                "file_id": "x", "file_unique_id": "y", "file_path": "photos/test.jpg"}})
        return self._reply({"ok": True, "result": True})


def push_text_update(text, user_id=111, name="Aakash"):
    # Real Telegram commands ke saath "entities": [{"type": "bot_command", ...}] bhejta hai
    msg = {"message_id": 0, "date": 1700000000, "text": text,
           "chat": {"id": user_id, "type": "private", "first_name": name},
           "from": {"id": user_id, "is_bot": False, "first_name": name}}
    if text.startswith("/"):
        cmd = text.split()[0]
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(cmd)}]
    with LOCK:
        uid = STATE["next_update_id"]
        STATE["next_update_id"] += 1
        msg["message_id"] = uid
        STATE["updates"].append({"update_id": uid, "message": msg})


def push_photo_update(user_id=111, name="Aakash"):
    with LOCK:
        uid = STATE["next_update_id"]
        STATE["next_update_id"] += 1
        STATE["updates"].append({
            "update_id": uid,
            "message": {"message_id": uid, "date": 1700000000,
                        "chat": {"id": user_id, "type": "private", "first_name": name},
                        "from": {"id": user_id, "is_bot": False, "first_name": name},
                        "photo": [{"file_id": "small", "file_unique_id": "s", "width": 90, "height": 90},
                                  {"file_id": "big", "file_unique_id": "b", "width": 800, "height": 600}]},
        })


def start(port=0):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, server.server_address[1]
