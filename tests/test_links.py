"""
Link zinda rehne ke tests.

Asli problem: Render par service sleep/restart hoti hai aur purane links "Invalid or Expired"
dikhne lagte the. Ab link ke andar hi uska data + signature hota hai (signed token), isliye
naye process (restart) ke baad bhi wahi link khulta hai.
"""
import os
import subprocess
import sys
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable

CLEAN_KEYS = (
    "BOT_TOKEN", "DISABLE_BOT", "WEBHOOK_URL", "RENDER_EXTERNAL_URL", "TELEGRAM_API_BASE_URL",
    "LINK_STORE", "LINK_DB_PATH", "LINK_EXPIRY_MINUTES", "LINK_WAKE_GRACE_SECONDS", "SECRET_KEY",
)


def run_py(code, env_extra=None, timeout=60):
    env = {k: v for k, v in os.environ.items() if k not in CLEAN_KEYS}
    env["PYTHONPATH"] = ROOT + os.pathsep + os.path.join(ROOT, "tests")
    env["WEBHOOK_URL"] = "https://my-app.onrender.com"
    env.setdefault("BOT_RESTART_COOLDOWN", "1")
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [PY, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=timeout,
        env=env, cwd=ROOT,
    )


def _line(out, prefix):
    for line in out.splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip()
    raise AssertionError(f"'{prefix}' nahi mila:\n{out}")


def test_signed_link_works_after_restart_without_any_disk():
    """Pehla process link banata hai (memory store, koi file nahi). Doosra process (restart) link kholta hai."""
    secret = {"LINK_STORE": "memory", "SECRET_KEY": "test-secret-123"}
    first = run_py(
        """
        import os
        os.environ['DISABLE_BOT'] = '1'
        import bot, config
        link, uid = bot.create_link_record(555, 'Sunita', 'https://api.telegram.org/file/bot1/photos/a.jpg')
        print('UID', uid)
        print('LINK', link)
        print('STORE', config.storage_status()['kind'])
        """,
        env_extra=secret,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert _line(first.stdout, "LINK").startswith("https://my-app.onrender.com/cam/"), first.stdout
    assert _line(first.stdout, "STORE") == "memory", first.stdout
    token = _line(first.stdout, "LINK").split("/cam/", 1)[1]

    second = run_py(
        f"""
        import os
        os.environ['DISABLE_BOT'] = '1'
        import config, web_app
        c = web_app.app.test_client()
        page = c.get('/cam/{token}')
        html = page.get_data(as_text=True)
        print('CAM', page.status_code, 'id="video"' in html and 'background: #ffffff' in html)
        print('PHOTO_ROUTE', f'/photo/{token}' in html)
        print('STATUS', c.get('/status/{token}').status_code, c.get('/status/{token}').get_json()['status'])
        print('RELOADED', len(config.LINKS))
        """,
        env_extra=secret,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "CAM 200 True" in second.stdout, second.stdout + second.stderr
    assert "PHOTO_ROUTE True" in second.stdout, second.stdout
    assert "STATUS 200 camera_opened" in second.stdout, second.stdout
    assert "RELOADED 1" in second.stdout, second.stdout


def test_wrong_secret_or_changed_token_is_invalid():
    """Signature galat ho (doosra SECRET_KEY / token mein chhed-chhad) to 404 'invalid'."""
    first = run_py(
        """
        import os
        os.environ['DISABLE_BOT'] = '1'
        import bot
        link, uid = bot.create_link_record(1, 'x', None)
        print('TOKEN', link.split('/cam/', 1)[1])
        """,
        env_extra={"LINK_STORE": "memory", "SECRET_KEY": "secret-A"},
    )
    assert first.returncode == 0, first.stdout + first.stderr
    token = _line(first.stdout, "TOKEN")

    other = run_py(
        f"""
        import os
        os.environ['DISABLE_BOT'] = '1'
        import web_app
        c = web_app.app.test_client()
        r = c.get('/cam/{token}')
        print('OTHER_SECRET', r.status_code, 'Link Invalid or Expired' in r.get_data(as_text=True))
        """,
        env_extra={"LINK_STORE": "memory", "SECRET_KEY": "secret-B"},
    )
    assert "OTHER_SECRET 404 True" in other.stdout, other.stdout + other.stderr


def test_expired_and_tampered_tokens():
    r = run_py(
        """
        import os
        from datetime import datetime, timedelta
        os.environ['DISABLE_BOT'] = '1'
        import config, web_app
        c = web_app.app.test_client()
        base = {"unique_id": "abcd1234", "user_id": 1, "user_name": "x", "photo": None}
        old = dict(base, expires_at=(datetime.now() - timedelta(seconds=5)).isoformat())
        expired = config.make_link_token(old)
        page = c.get('/cam/' + expired)
        print('EXPIRED', page.status_code, 'Link Expired' in page.get_data(as_text=True))
        print('EXPIRED_STATUS', c.get('/status/' + expired).status_code)
        fresh = config.make_link_token(dict(base, expires_at=(datetime.now() + timedelta(minutes=5)).isoformat()))
        print('FRESH', c.get('/cam/' + fresh).status_code)
        tail = '0' if fresh[-1] != '0' else '1'
        changed = c.get('/cam/' + fresh[:-1] + tail)
        print('TAMPERED', changed.status_code, 'Link Invalid or Expired' in changed.get_data(as_text=True))
        print('GARBAGE', c.get('/cam/not-a-token').status_code)
        """,
        env_extra={"LINK_STORE": "memory", "LINK_WAKE_GRACE_SECONDS": "0", "SECRET_KEY": "s"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "EXPIRED 410 True" in r.stdout, r.stdout
    assert "EXPIRED_STATUS 410" in r.stdout, r.stdout
    assert "FRESH 200" in r.stdout, r.stdout
    assert "TAMPERED 404 True" in r.stdout, r.stdout
    assert "GARBAGE 404" in r.stdout, r.stdout


def test_link_survives_restart_even_without_secret_key():
    """SECRET_KEY set na ho (sirf BOT_TOKEN) to bhi restart ke baad link chale - random key nahi."""
    env = {"LINK_STORE": "memory", "BOT_TOKEN": "987654:STABLE-TOKEN"}
    env.pop("SECRET_KEY", None)
    first = run_py(
        """
        import os
        os.environ['DISABLE_BOT'] = '1'
        import bot
        link, uid = bot.create_link_record(5, 'x', None)
        print('TOKEN', link.split('/cam/', 1)[1])
        """,
        env_extra=env,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    token = _line(first.stdout, "TOKEN")

    second = run_py(
        f"""
        import os
        os.environ['DISABLE_BOT'] = '1'
        import web_app
        print('CAM', web_app.app.test_client().get('/cam/{token}').status_code)
        """,
        env_extra=env,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "CAM 200" in second.stdout, second.stdout


def test_disk_store_keeps_old_style_ids_after_restart(tmp_path):
    """LINK_STORE=disk ho to purane /cam/<8-char id> links bhi restart ke baad chalte hain."""
    db = str(tmp_path / "links.db")
    env = {"LINK_STORE": "disk", "LINK_DB_PATH": db, "SECRET_KEY": "s"}
    first = run_py(
        """
        import os
        os.environ['DISABLE_BOT'] = '1'
        import bot
        link, uid = bot.create_link_record(777, 'Ravi', None)
        print('UID', uid)
        """,
        env_extra=env,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    uid = _line(first.stdout, "UID")

    second = run_py(
        f"""
        import os
        os.environ['DISABLE_BOT'] = '1'
        import config, web_app
        c = web_app.app.test_client()
        print('STORE', config.storage_status()['kind'])
        print('DB_PATH_OK', config.DB_PATH == {db!r})
        print('LOADED', config.startup_loaded)
        print('CAM', c.get('/cam/{uid}').status_code)
        print('STATUS', c.get('/status/{uid}').status_code)
        """,
        env_extra=env,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "DB_PATH_OK True" in second.stdout, second.stdout
    assert "LOADED 1" in second.stdout, second.stdout
    assert "CAM 200" in second.stdout, second.stdout
    assert "STATUS 200" in second.stdout, second.stdout


def test_fixlink_understands_new_and_old_links():
    r = run_py(
        """
        import bot, config
        token = config.make_link_token({"unique_id": "aa11bb22", "user_id": 9, "user_name": "n",
                                        "expires_at": "2099-01-01T00:00:00", "photo": None})
        print('FROM_URL', bot._uid_from_link_part(bot._link_part_from_text('https://app.onrender.com/cam/' + token)))
        print('FROM_TOKEN', bot._uid_from_link_part(bot._link_part_from_text(token)))
        print('FROM_OLD', bot._uid_from_link_part(bot._link_part_from_text(
            'https://app.onrender.com/webhook/cam/0FA53855')))
        print('GARBAGE', bot._uid_from_link_part(bot._link_part_from_text('kya haal hai')))
        print('TAMPERED', bot._uid_from_link_part(token[:-2] + 'zz'))
        """,
        env_extra={"LINK_STORE": "memory", "SECRET_KEY": "s"},
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "FROM_URL aa11bb22" in r.stdout, r.stdout
    assert "FROM_TOKEN aa11bb22" in r.stdout, r.stdout
    assert "FROM_OLD 0fa53855" in r.stdout, r.stdout
    assert "GARBAGE None" in r.stdout, r.stdout
    assert "TAMPERED None" in r.stdout, r.stdout
