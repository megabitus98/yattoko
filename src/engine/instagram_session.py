#!/usr/bin/env python3
# coding: utf-8

# ytdlbot - instagram_session.py
# Modified 2026 by megabitus98 (fork): new file, Instagram auto-login: a spare account's instagrapi session on DATA_DIR handed to yt-dlp as cookies, logged in again in the background when it stops working

import io
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from config import (
    DATA_DIR,
    INSTAGRAM_PASSWORD,
    INSTAGRAM_TOTP_SEED,
    INSTAGRAM_USERNAME,
    PROXY_EXITS,
    PROXY_PIN,
)
from database.model import get_state, set_state
from engine.proxy import exits_for, ydl_proxy

# instagrapi's settings (device, cookies, authorization); seeded once by hand from the yattoko-instagram Secret
SESSION_FILE = Path(DATA_DIR) / "instagram-session.json"
# Every login is a risk for the account (Instagram locks accounts that log in often), so at most one try in this
# long, also across restarts: the time is stored before the try.
LOGIN_EVERY = 6 * 3600
_STATE_KEY = "instagram_login_at"
_lock = threading.Lock()


def enabled() -> bool:
    return bool(INSTAGRAM_USERNAME and INSTAGRAM_PASSWORD)


def cookie_options() -> dict:
    # The session's cookies as an in-memory Netscape file for one YoutubeDL; {} without auto-login or a session
    if not enabled():
        return {}
    try:
        settings = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    cookies = {**settings.get("authorization_data", {}), **settings.get("cookies", {})}
    if not cookies.get("sessionid"):
        return {}
    # yt-dlp checks the expiry; Instagram ends a session by refusing it, not by the date
    expires = int(time.time()) + 365 * 86400
    lines = ["# Netscape HTTP Cookie File"]
    for name in ("sessionid", "ds_user_id", "csrftoken"):
        if value := cookies.get(name):
            lines.append("\t".join((".instagram.com", "TRUE", "/", "TRUE", str(expires), name, str(value))))
    return {"cookiefile": io.StringIO("\n".join(lines) + "\n")}


def refresh_later(notify: Callable[[str], None]) -> None:
    # After a job saw the session fail, or found none: in the background, so the reply never waits for a login
    if enabled():
        threading.Thread(target=refresh, args=(notify,), name="instagram-login", daemon=True).start()


def refresh(notify: Callable[[str], None]) -> bool:
    # Loads the saved settings (same device, same session while Instagram still takes it) and calls login(): instagrapi
    # checks the saved session first and logs in again only when Instagram refuses it. Never raises.
    if not enabled() or not _lock.acquire(blocking=False):
        return False  # another job's refresh is running
    try:
        last = get_state(_STATE_KEY)
        if last and time.time() - float(last) < LOGIN_EVERY:
            logging.info("Instagram login tried %d min ago, not again yet", (time.time() - float(last)) // 60)
            return False
        set_state(_STATE_KEY, str(time.time()))
        # lazily: a broken instagrapi release must not stop the bot from starting
        from instagrapi import Client

        client = Client()
        if SESSION_FILE.exists():
            client.load_settings(SESSION_FILE)
        # the exit Instagram downloads use (PROXY_PIN), so the login and the downloads come from one address
        if proxy := ydl_proxy(exits_for("instagram", PROXY_EXITS, PROXY_PIN)[0]):
            client.set_proxy(proxy)
        code = Client.totp_generate_code(INSTAGRAM_TOTP_SEED.replace(" ", "")) if INSTAGRAM_TOTP_SEED else ""
        client.login(INSTAGRAM_USERNAME, INSTAGRAM_PASSWORD, verification_code=code)
        # written whole, then moved: a job reading it meanwhile sees the old or the new file, never half of one
        partial = SESSION_FILE.with_suffix(".tmp")
        client.dump_settings(partial)
        os.replace(partial, SESSION_FILE)
        logging.info("Instagram session checked or renewed")
        return True
    except Exception as e:
        # ponytail: a challenge (code by email or SMS) is only reported; a /igcode command can answer it if one comes
        logging.warning("Instagram login failed: %s", type(e).__name__)
        try:
            notify(f"Instagram auto-login failed: {type(e).__name__}: {e}")
        except Exception:
            logging.exception("Could not tell the owners about the Instagram login")
        return False
    finally:
        _lock.release()
