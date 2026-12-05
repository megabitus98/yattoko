import json
from pathlib import Path

import pytest
import yt_dlp
from yt_dlp.utils import ExtractorError

from config import BotText
from database.model import init_user, set_user_settings
from engine import generic, instagram, tiktok
from fakes import fake_downloader
from test_tiktok import JPEG, Photos, Telegram

# what Instagram's logged-out post data holds, cut to the fields yt-dlp reads (made up, no real account)
USER = {"username": "someone", "pk": "1"}


def photo(n):
    # Instagram lists a photo's sizes biggest first
    return {"pk": str(n), "media_type": 1, "image_versions2": {"candidates": [
        {"url": f"https://photo.example/{n}-1080.jpg"}, {"url": f"https://photo.example/{n}-640.jpg"}]}}


def video(n):
    return photo(n) | {"media_type": 2, "video_versions": [{"url": f"https://video.example/{n}.mp4", "type": 101}]}


def product(*media):
    if len(media) == 1:
        return media[0] | {"user": USER}
    return {"pk": "9", "media_type": 8, "user": USER, "carousel_media": list(media)}


def extract(product_info):
    # as _real_extract() does after the post data came: the product, then the no-video check
    ie = instagram.InstagramIE()
    info = ie._extract_product(product_info, video_id="ABC", get_comments=False)
    if info.get("_type") != "playlist" and not info.get("formats"):
        ie.raise_no_formats("There is no video in this post", expected=True)
    return info


def test_single_photo_post_gives_its_photo():
    info = extract(product(photo(1)))
    assert info["_photos"] == [["https://photo.example/1-1080.jpg", "https://photo.example/1-640.jpg"]]
    assert not info["formats"]


def test_photo_sizes_biggest_first_when_known():
    # logged-in post data gives the sizes, and Instagram's order is not promised
    item = product({"pk": "1", "media_type": 1, "image_versions2": {"candidates": [
        {"url": "https://photo.example/640.jpg", "width": 640, "height": 800},
        {"url": "https://photo.example/1440.jpg", "width": 1440, "height": 1800},
        {"url": "https://photo.example/150.jpg", "width": 150, "height": 150},
    ]}})
    assert extract(item)["_photos"] == [
        ["https://photo.example/1440.jpg", "https://photo.example/640.jpg", "https://photo.example/150.jpg"]
    ]


def test_carousel_of_photos_is_one_post():
    info = extract(product(photo(1), photo(2), photo(3)))
    assert [urls[0] for urls in info["_photos"]] == [f"https://photo.example/{n}-1080.jpg" for n in (1, 2, 3)]
    assert "_type" not in info and "entries" not in info


def test_videos_read_as_before():
    info = extract(product(video(1)))
    assert "_photos" not in info and info["formats"]
    # a carousel with a video stays a playlist, which attempt() refuses
    info = extract(product(photo(1), video(2)))
    assert info["_type"] == "playlist" and "_photos" not in info


def test_post_without_photos_or_video_still_fails():
    with pytest.raises(ExtractorError, match="no video"):
        extract(product({"pk": "1", "media_type": 1}))


def test_next_post_on_the_same_extractor_is_checked_again(monkeypatch):
    # the extractor instance lives as long as the YoutubeDL: a photo post must not let a later empty post through
    ie = instagram.InstagramIE()
    ie._extract_product(product(photo(1)), video_id="ABC", get_comments=False)
    monkeypatch.setattr(
        instagram.StockInstagramIE, "_real_extract", lambda self, url: self.raise_no_formats("There is no video in this post")
    )
    with pytest.raises(ExtractorError, match="no video"):
        ie._real_extract("https://www.instagram.com/p/EMPTY/")


def test_extractor_takes_the_stock_ones_place():
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        ydl.add_info_extractor(instagram.InstagramIE())
        assert type(ydl.get_info_extractor("Instagram")) is instagram.InstagramIE


@pytest.fixture
def photos_only_ydl(monkeypatch):
    # Stands in for yt_dlp.YoutubeDL on an Instagram post of two photos: no formats, so nothing to download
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
            return {"id": "ABC", "title": "x", "formats": [], "_photos": [["https://photo.example/1"], ["https://photo.example/2"]]}

        def process_ie_result(self, info, download=True, extra_info=None):
            raise AssertionError("nothing to download")

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    return instances


def test_attempt_saves_the_photos_with_the_instagram_referer(photos_only_ydl, tmp_path):
    generic.attempt("https://www.instagram.com/p/ABC/", "instagram", "direct", {}, tmp_path)
    [ydl] = photos_only_ydl
    assert instagram.InstagramIE in ydl.extractors
    assert [r.headers["Referer"] for r in ydl.requests] == ["https://www.instagram.com/"] * 2
    assert sorted(p.name for p in tmp_path.iterdir()) == [tiktok.PHOTO_DIR]


def test_photo_post_sends_its_photos_then_from_the_cache(photos_only_ydl):
    init_user(921)
    events = []
    downloader, edits = fake_downloader("https://www.instagram.com/p/ABC/", user_id=921)
    downloader._client = Telegram(events)
    downloader.start()
    assert events == [("album", ["01.jpg", "02.jpg"])]
    assert edits[-1] == BotText.done
    cached = downloader._get_video_cache()
    assert json.loads(cached["photos"]) == ["photo:01.jpg", "photo:02.jpg"] and "file_id" not in cached

    # the same link again: the photos from the cache, nothing downloaded
    events.clear()
    downloader, edits = fake_downloader("https://www.instagram.com/p/ABC/", user_id=921)
    downloader._client = Telegram(events)
    downloader.start()
    assert events == [("album", ["photo:01.jpg", "photo:02.jpg"])]
    assert edits[-1] == BotText.done
    assert len(photos_only_ydl) == 1


def test_photo_post_with_the_audio_setting_sends_the_photos(photos_only_ydl):
    # there is no sound to send instead
    init_user(922)
    set_user_settings(922, "format", "audio")
    events = []
    downloader, edits = fake_downloader("https://www.instagram.com/p/AUDIO/", user_id=922)
    downloader._client = Telegram(events)
    downloader.start()
    assert events == [("album", ["01.jpg", "02.jpg"])]
    assert edits[-1] == BotText.done
