import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yt_dlp

from config import BotText
from database.model import init_user, set_user_settings
from engine import generic, tiktok
from engine.errors import classify
from engine.jobs import JobTimeout, TooLarge
from engine.sites import site_for_url
from yt_dlp.networking.exceptions import TransportError
from fakes import fake_downloader

PHOTO_LINK = "https://www.tiktok.com/@someone/photo/123?_r=1"
# what TikTok's web page holds for a photo post, cut to the fields yt-dlp reads (made up, no real account)
POST = {
    "id": "123",
    "desc": "three photos",
    "createTime": 1700000000,
    "author": {"uniqueId": "someone", "id": "1"},
    "music": {"title": "a sound", "playUrl": "https://sound.example/a.mp3", "duration": 6},
    "video": {"duration": 0},
    "imagePost": {
        "images": [
            {"imageURL": {"urlList": [f"https://photo.example/{n}.jpeg", "https://mirror.example/x.jpeg"]}}
            for n in (1, 2, 3)
        ]
    },
}
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"x" * 20
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


def test_photo_link_is_tiktok():
    # decides the cookies file and the proxy pin
    assert site_for_url(PHOTO_LINK) == "tiktok"
    assert site_for_url("https://www.tiktokv.com/share/photo/123/") == "tiktok"


@pytest.fixture
def web_page(monkeypatch):
    # yt-dlp's own TikTok parsing runs, only the page fetch is replaced; the links asked for are recorded
    page = SimpleNamespace(post=POST, asked=[])

    def fetch(self, url, video_id, fatal=True):
        page.asked.append(url)
        return page.post, 0

    monkeypatch.setattr(tiktok.TikTokIE, "_extract_web_data_and_status", fetch)
    return page


def test_photo_post_read_by_the_replacement_extractor(web_page):
    # This drives yt-dlp's real TikTok extractor: a yt-dlp update that renames what tiktok.py hooks fails here.
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        order = list(ydl._ies)
        ydl.add_info_extractor(tiktok.TikTokIE())
        assert list(ydl._ies) == order  # in the stock extractor's place, before the generic one
        info = ydl.extract_info(PHOTO_LINK, download=False, process=False)
        assert web_page.asked == ["https://www.tiktok.com/@someone/video/123"]
        assert info["extractor_key"] == "TikTok"
        # each photo's URLs, TikTok's first choice then its mirror
        assert info["_photos"] == [[f"https://photo.example/{n}.jpeg", "https://mirror.example/x.jpeg"] for n in (1, 2, 3)]
        # the sound is the download; with no mime_type in its URL the extension comes from the path, not "m4a"
        assert [(f["format_id"], f["ext"], f["acodec"]) for f in info["formats"]] == [("audio", "mp3", "mp3")]


def test_video_post_has_no_photos(web_page):
    web_page.post = {k: v for k, v in POST.items() if k != "imagePost"}
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        ydl.add_info_extractor(tiktok.TikTokIE())
        info = ydl.extract_info("https://www.tiktok.com/@someone/video/123", download=False, process=False)
    assert "_photos" not in info


class Photos:
    # stands in for YoutubeDL.urlopen: each body is returned in turn, an exception is raised
    def __init__(self, *bodies):
        self.bodies, self.requests = list(bodies), []

    def urlopen(self, request):
        self.requests.append(request)
        body = self.bodies.pop(0)
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(body)


def test_save_photos(tmp_path):
    ydl = Photos(JPEG, PNG)
    saved = tiktok.save_photos(ydl, [["https://photo.example/1"], ["https://photo.example/2"]], tmp_path / "photos", referer="https://www.tiktok.com/")
    assert [p.name for p in saved] == ["01.jpg", "02.png"]
    assert saved[1].read_bytes() == PNG
    assert ydl.requests[0].headers["Referer"] == "https://www.tiktok.com/"


def test_failed_photo_url_falls_back_to_its_mirror(tmp_path):
    ydl = Photos(TransportError("reset"), JPEG)
    tiktok.save_photos(ydl, [["https://photo.example/1", "https://mirror.example/1"]], tmp_path / "photos", referer="https://www.tiktok.com/")
    assert [r.url for r in ydl.requests] == ["https://photo.example/1", "https://mirror.example/1"]
    with pytest.raises(TransportError):  # every URL of a photo failed: the last error goes up
        tiktok.save_photos(Photos(TransportError("a"), TransportError("b")), [["https://a.example/1", "https://b.example/1"]], tmp_path / "again", referer="https://www.tiktok.com/")


def test_oversized_photo_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(tiktok, "MAX_PHOTO_BYTES", 10)
    with pytest.raises(TooLarge):
        tiktok.save_photos(Photos(JPEG), [["https://photo.example/1"]], tmp_path / "photos", referer="https://www.tiktok.com/")


@pytest.fixture
def photo_post_ydl(monkeypatch):
    # Stands in for yt_dlp.YoutubeDL on a photo post of two photos: the sound is "downloaded" into the job dir
    # and named in requested_downloads, as yt-dlp does; the photos come from urlopen.
    instances = []

    class FakeYDL(Photos):
        def __init__(self, params=None):
            super().__init__(JPEG, JPEG)
            self.params, self.extractors = params or {}, []
            instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def add_info_extractor(self, ie):
            self.extractors.append(type(ie))

        def extract_info(self, url, download=True, ie_key=None, extra_info=None, process=True):
            # the raw result names the sound as a format, as yt-dlp's TikTok extractor does
            formats = [{"format_id": "audio", "url": "https://sound.example/a.mp3"}]
            return {"id": "123", "title": "x", "formats": formats, "_photos": [["https://photo.example/1"], ["https://photo.example/2"]]}

        def process_ie_result(self, info, download=True, extra_info=None):
            sound = Path(self.params["outtmpl"]).parent / "post.mp3"
            sound.write_bytes(b"sound")
            return info | {"requested_downloads": [{"filepath": str(sound)}]}

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    return instances


def test_attempt_saves_the_photos_through_the_same_instance(photo_post_ydl, tmp_path):
    generic.attempt(PHOTO_LINK, "tiktok", "direct", {}, tmp_path)
    [ydl] = photo_post_ydl
    assert tiktok.TikTokIE in ydl.extractors
    assert len(ydl.requests) == 2
    assert sorted(p.name for p in (tmp_path / tiktok.PHOTO_DIR).iterdir()) == ["01.jpg", "02.jpg"]


class Telegram:
    # records what is sent, in order, and answers like kurigram with file_ids
    def __init__(self, events):
        self.events = events

    @staticmethod
    def _message(kind, media):
        empty = dict.fromkeys(("document", "video", "audio", "animation", "photo"))
        return SimpleNamespace(**empty | {kind: SimpleNamespace(file_id=f"{kind}:{Path(str(media)).name}")})

    def send_chat_action(self, *args, **kwargs):
        pass

    def send_media_group(self, chat_id, media):
        self.events.append(("album", [Path(m.media).name for m in media]))
        return [self._message("photo", m.media) for m in media]

    def send_photo(self, chat_id, photo, **kwargs):
        self.events.append(("photo", Path(photo).name))
        return self._message("photo", photo)

    def send_video(self, chat_id, video, **kwargs):
        self.events.append(("video", Path(str(video)).name))
        return self._message("video", video)

    send_audio = send_document = send_animation = None


def photo_post_job(user_id, url, events, photos=11):
    # a downloader whose download leaves what attempt() leaves for a photo post
    downloader, edits = fake_downloader(url, user_id=user_id)
    downloader._client = Telegram(events)
    job = Path(downloader._tempdir.name)

    def download():
        sound = job / "post.mp3"
        sound.write_bytes(b"sound")
        (job / tiktok.PHOTO_DIR).mkdir()
        for n in range(1, photos + 1):
            (job / tiktok.PHOTO_DIR / f"{n:02d}.jpg").write_bytes(JPEG)
        downloader._result = {"requested_downloads": [{"filepath": str(sound)}]}
        return list(job.iterdir())

    downloader._download_fitting = download
    return downloader, edits


@pytest.fixture
def slideshow(monkeypatch):
    events = []

    def render(photos, sound, out, timeout, **kwargs):
        events.append(("render", len(photos), sound.name))
        out.write_bytes(b"video")

    monkeypatch.setattr(generic.transcode, "slideshow", render)
    monkeypatch.setattr(generic.BaseDownloader, "get_metadata", lambda self: {"caption": "post"})
    return events


def test_photo_post_made_first_then_photos_then_video(slideshow):
    init_user(901)
    downloader, edits = photo_post_job(901, "https://vm.tiktok.com/ZMphotos/", slideshow)
    downloader.start()
    album = [f"{n:02d}.jpg" for n in range(1, 11)]
    assert slideshow == [("render", 11, "post.mp3"), ("album", album), ("photo", "11.jpg"), ("video", "post.mp4")]
    assert edits[0] == BotText.slideshow and edits[-1] == BotText.done

    # the same link again: the photos and the video from the cache, nothing made
    slideshow.clear()
    downloader, _ = photo_post_job(901, "https://vm.tiktok.com/ZMphotos/", slideshow)
    downloader.start()
    assert slideshow == [
        ("album", [f"photo:{name}" for name in album]),
        ("photo", "photo:11.jpg"),
        ("video", "video:post.mp4"),
    ]


def test_photo_post_with_the_audio_setting_sends_the_sound(slideshow, monkeypatch):
    init_user(902)
    set_user_settings(902, "format", "audio")
    sent = []
    monkeypatch.setattr(generic.BaseDownloader, "_upload", lambda self: sent.append(sorted(p.name for p in Path(self._tempdir.name).iterdir())))
    downloader, _ = photo_post_job(902, "https://vm.tiktok.com/ZMaudio/", slideshow)
    downloader._start()
    assert slideshow == []  # nothing made, no photos
    assert sent == [["post.mp3"]]


def test_slideshow_timeout_sends_nothing(slideshow, monkeypatch):
    def slow(photos, sound, out, timeout, **kwargs):
        raise subprocess.TimeoutExpired(["ffmpeg", "-i", "/tmp/x/How to sign in to Gmail.mp3"], timeout)

    monkeypatch.setattr(generic.transcode, "slideshow", slow)
    init_user(903)
    downloader, _ = photo_post_job(903, "https://vm.tiktok.com/ZMslow/", slideshow)
    with pytest.raises(JobTimeout) as stopped:
        downloader._start()
    assert slideshow == []
    # the ffmpeg command holds the title; it must not decide the reply
    assert stopped.value.__context__ is None
    assert classify(stopped.value) == "other"


def test_cache_entry_holds_the_photos(slideshow):
    init_user(904)
    downloader, _ = photo_post_job(904, "https://vm.tiktok.com/ZMcache/", slideshow, photos=2)
    downloader.start()
    cached = downloader._get_video_cache()
    assert json.loads(cached["photos"]) == ["photo:01.jpg", "photo:02.jpg"]
    assert json.loads(cached["file_id"]) == ["video:post.mp4"]


def test_photo_post_through_the_real_download(photo_post_ydl, slideshow):
    # nothing stubbed between start() and yt-dlp: _attempt() must hand the sound's path on in self._result
    init_user(905)
    downloader, _ = fake_downloader("https://vm.tiktok.com/ZMreal/", user_id=905)
    downloader._client = Telegram(slideshow)
    downloader.start()
    assert slideshow == [("render", 2, "post.mp3"), ("album", ["01.jpg", "02.jpg"]), ("video", "post.mp4")]


def test_flood_on_the_video_reruns_the_job(slideshow, monkeypatch):
    # with the default video setting the send fallback must not swallow the wait: main.submit_download() re-runs
    from pyrogram import errors

    def flood(self, chat_id, video, **kwargs):
        raise errors.FloodWait(value=30)

    monkeypatch.setattr(Telegram, "send_video", flood)
    init_user(906)
    downloader, edits = photo_post_job(906, "https://vm.tiktok.com/ZMflood/", slideshow, photos=2)
    with pytest.raises(errors.FloodWait):
        downloader.start()
    assert BotText.error not in edits


def test_failed_slideshow_is_not_read_by_its_title(slideshow, monkeypatch):
    # ffmpeg's command line holds the title; "How to sign in" must not become a login reply and an owner notice
    told = []

    def broken(photos, sound, out, timeout, **kwargs):
        try:
            raise subprocess.CalledProcessError(1, ["ffmpeg", "-i", "/tmp/x/How to sign in to Gmail.mp3"])
        except subprocess.CalledProcessError:
            raise generic.transcode.ConversionFailed("Invalid data found when processing input") from None

    monkeypatch.setattr(generic.transcode, "slideshow", broken)
    monkeypatch.setattr("engine.base.tell_owners", lambda *args, **kwargs: told.append(args))
    init_user(907)
    downloader, edits = photo_post_job(907, "https://vm.tiktok.com/ZMbroken/", slideshow, photos=2)
    downloader.start()
    assert edits[-1] == BotText.error
    assert told == []
    assert slideshow == []  # nothing sent
