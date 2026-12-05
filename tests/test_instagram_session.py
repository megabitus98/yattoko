import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest
import yt_dlp
from yt_dlp.utils import DownloadError

from database.model import get_state, set_state
from engine import generic, instagram_session
from fakes import fake_downloader

SESSION = {
    "device_settings": {"model": "a phone"},
    "authorization_data": {"ds_user_id": "42", "sessionid": "42%3Asecret"},
    "cookies": {"csrftoken": "token", "ds_user_id": "42", "sessionid": "42%3Asecret"},
}


@pytest.fixture
def auto(monkeypatch, tmp_path):
    # auto-login on, with its session file in tmp_path and no login tried yet
    monkeypatch.setattr(instagram_session, "INSTAGRAM_USERNAME", "spare")
    monkeypatch.setattr(instagram_session, "INSTAGRAM_PASSWORD", "pw")
    monkeypatch.setattr(instagram_session, "INSTAGRAM_TOTP_SEED", "ABCD EFGH")
    monkeypatch.setattr(instagram_session, "SESSION_FILE", tmp_path / "instagram-session.json")
    set_state(instagram_session._STATE_KEY, "0")
    return tmp_path / "instagram-session.json"


@pytest.fixture
def instagrapi(monkeypatch):
    # a stand-in instagrapi module; .calls records what refresh() did, .fail makes login() raise
    calls, fake = [], types.ModuleType("instagrapi")

    class Client:
        fail = None

        def load_settings(self, path):
            calls.append(("load", json.loads(Path(path).read_text())["device_settings"]["model"]))

        def set_proxy(self, proxy):
            calls.append(("proxy", proxy))

        @staticmethod
        def totp_generate_code(seed):
            calls.append(("totp", seed))
            return "123456"

        def login(self, username, password, verification_code=""):
            calls.append(("login", username, verification_code))
            if Client.fail:
                raise Client.fail

        def dump_settings(self, path):
            Path(path).write_text(json.dumps(SESSION | {"device_settings": {"model": "renewed"}}))

    fake.Client, fake.calls = Client, calls
    monkeypatch.setitem(sys.modules, "instagrapi", fake)
    return fake


def test_session_becomes_cookies_for_yt_dlp(auto):
    assert instagram_session.cookie_options() == {}  # no session yet
    auto.write_text(json.dumps(SESSION))
    options = instagram_session.cookie_options()
    with yt_dlp.YoutubeDL({"quiet": True, **options}) as ydl:
        jar = {c.name: c.value for c in ydl.cookiejar.get_cookies_for_url("https://www.instagram.com/")}
    assert jar == {"sessionid": "42%3Asecret", "ds_user_id": "42", "csrftoken": "token"}


def test_no_cookies_without_auto_login_or_a_good_file(auto, monkeypatch):
    auto.write_text("{half a file")
    assert instagram_session.cookie_options() == {}
    auto.write_text(json.dumps({"cookies": {"csrftoken": "token"}}))  # logged out: no sessionid
    assert instagram_session.cookie_options() == {}
    auto.write_text(json.dumps(SESSION))
    monkeypatch.setattr(instagram_session, "INSTAGRAM_PASSWORD", None)
    assert instagram_session.cookie_options() == {}


def test_refresh_keeps_the_device_and_logs_in_with_the_totp_code(auto, instagrapi):
    auto.write_text(json.dumps(SESSION))
    assert instagram_session.refresh(notify=pytest.fail)
    # the saved device first, then login() (which keeps a session Instagram still takes), the seed without spaces
    assert instagrapi.calls == [("load", "a phone"), ("totp", "ABCDEFGH"), ("login", "spare", "123456")]
    assert json.loads(auto.read_text())["device_settings"]["model"] == "renewed"
    assert list(auto.parent.glob("*.tmp")) == []


def test_refresh_at_most_once_in_a_while(auto, instagrapi):
    assert instagram_session.refresh(notify=pytest.fail)
    assert not instagram_session.refresh(notify=pytest.fail)
    assert [c for c in instagrapi.calls if c[0] == "login"] == [("login", "spare", "123456")]
    # the time is stored before the try, so a crash or a restart does not let the next job log in again at once
    assert time.time() - float(get_state(instagram_session._STATE_KEY)) < 60
    set_state(instagram_session._STATE_KEY, str(time.time() - instagram_session.LOGIN_EVERY - 1))
    assert instagram_session.refresh(notify=pytest.fail)


def test_failed_login_tells_the_owners_and_never_raises(auto, instagrapi):
    told = []
    instagrapi.Client.fail = RuntimeError("challenge_required")
    assert not instagram_session.refresh(notify=told.append)
    assert told == ["Instagram auto-login failed: RuntimeError: challenge_required"]
    assert not auto.exists()
    # a notice that fails is logged, not raised
    set_state(instagram_session._STATE_KEY, "0")
    assert not instagram_session.refresh(notify=lambda details: 1 / 0)


def test_one_refresh_at_a_time(auto, instagrapi):
    with instagram_session._lock:
        assert not instagram_session.refresh(notify=pytest.fail)
    assert instagrapi.calls == []


def test_refresh_off_without_credentials(auto, instagrapi, monkeypatch):
    monkeypatch.setattr(instagram_session, "INSTAGRAM_USERNAME", None)
    assert not instagram_session.refresh(notify=pytest.fail)
    instagram_session.refresh_later(notify=pytest.fail)  # no thread either
    assert instagrapi.calls == []
    assert not any(t.name == "instagram-login" for t in threading.enumerate())


@pytest.fixture
def attempts(monkeypatch):
    # generic.attempt() stood in for: each call is recorded with its login flag and takes the next outcome
    calls, outcomes, refreshes = [], [], []

    def fake_attempt(url, site, exit, opts, tmpdir, on_cookies_expired=None, choose=None, login=True):
        calls.append(login)
        (tmpdir / f"partial{len(calls)}.part").write_text("x")
        outcome = outcomes.pop(0)
        if outcome == "expired":
            on_cookies_expired()
            return {}
        if isinstance(outcome, Exception):
            raise outcome
        return {}

    monkeypatch.setattr(generic, "attempt", fake_attempt)
    monkeypatch.setattr(instagram_session, "refresh_later", lambda notify: refreshes.append(notify))
    return types.SimpleNamespace(calls=calls, outcomes=outcomes, refreshes=refreshes)


def instagram_job(tmp_path):
    downloader, _ = fake_downloader("https://www.instagram.com/p/ABC/")
    return downloader, tmp_path / "job"


def test_failed_read_with_the_login_tried_once_without_it(auto, attempts, tmp_path):
    auto.write_text(json.dumps(SESSION))
    downloader, job = instagram_job(tmp_path)
    job.mkdir()
    attempts.outcomes[:] = [DownloadError("ERROR: [Instagram] ABC: challenge_required"), None]
    downloader._attempt("instagram", "direct", {}, job)
    assert attempts.calls == [True, False]
    assert len(attempts.refreshes) == 1  # the session may be what failed
    assert [p.name for p in job.iterdir()] == ["partial2.part"]  # the retry started from an empty dir


def test_failed_retry_does_not_carry_the_logged_in_error(auto, attempts, tmp_path):
    auto.write_text(json.dumps(SESSION))
    downloader, job = instagram_job(tmp_path)
    job.mkdir()
    attempts.outcomes[:] = [DownloadError("ERROR: [Instagram] ABC: checkpoint_required, log in"), DownloadError("ERROR: gone")]
    with pytest.raises(DownloadError, match="gone") as failed:
        downloader._attempt("instagram", "direct", {}, job)
    assert attempts.calls == [True, False]
    assert failed.value.__context__ is None


def test_without_auto_login_a_failure_goes_up(attempts, tmp_path):
    downloader, job = instagram_job(tmp_path)
    job.mkdir()
    attempts.outcomes[:] = [DownloadError("ERROR: [Instagram] ABC: gone")]
    with pytest.raises(DownloadError):
        downloader._attempt("instagram", "direct", {}, job)
    assert attempts.calls == [True] and attempts.refreshes == []


def test_dead_or_missing_session_renewed_in_the_background(auto, attempts, tmp_path, monkeypatch):
    told = []
    monkeypatch.setattr(generic, "tell_owners", lambda *args: told.append(args[2]))
    downloader, job = instagram_job(tmp_path)
    job.mkdir()
    attempts.outcomes[:] = [None]
    downloader._attempt("instagram", "direct", {}, job)  # no session file yet
    assert len(attempts.refreshes) == 1
    auto.write_text(json.dumps(SESSION))
    attempts.outcomes[:] = ["expired"]
    downloader._attempt("instagram", "direct", {}, job)
    assert len(attempts.refreshes) == 2
    assert told == []  # no "export fresh cookies" notice: the bot logs in again itself
    # the notice a failed login sends
    attempts.refreshes[-1]("Instagram auto-login failed: x")
    assert told == ["login_failed"]


def test_attempt_hands_the_session_to_yt_dlp(auto, monkeypatch, tmp_path):
    auto.write_text(json.dumps(SESSION))
    # a cookies file as well: the session beats it, and the retry uses neither
    (tmp_path / "cookies").mkdir()
    (tmp_path / "cookies" / "instagram.txt").write_text(
        "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tfromfile\n"
    )
    monkeypatch.setattr(generic, "COOKIES_DIR", str(tmp_path / "cookies"))
    seen = []

    class FakeYDL:
        def __init__(self, params):
            seen.append(params.get("cookiefile"))
            raise DownloadError("stop here")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    for login in (True, False):
        with pytest.raises(DownloadError):
            generic.attempt("https://www.instagram.com/p/ABC/", "instagram", "direct", {}, tmp_path, login=login)
    assert "42%3Asecret" in seen[0].getvalue() and "fromfile" not in seen[0].getvalue()
    assert seen[1] is None  # the retry goes without any cookies
