#!/usr/bin/env python3
# coding: utf-8

# ytdlbot - tiktok.py
# Modified 2026 by megabitus98 (fork): new file, TikTok photo posts: yt-dlp's TikTok extractor also for /photo/ links, keeping the photo URLs and their mirrors, the sound's extension from its URL when TikTok gives no mime_type, and the photo download (also for Instagram's photos)

from pathlib import Path

import filetype
from yt_dlp.extractor.tiktok import TikTokIE as StockTikTokIE
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import determine_ext, traverse_obj, url_or_none

from engine.jobs import TooLarge

# the job dir's subfolder for a photo post's photos (yt-dlp writes only files at the top level)
PHOTO_DIR = "photos"
# TikTok's photos have been under 1 MB
MAX_PHOTO_BYTES = 10 * 1024 * 1024


class TikTokIE(StockTikTokIE):
    """yt-dlp's TikTok extractor, also for /photo/ links; a photo post's photo URLs go to info["_photos"]
    (one list per photo: TikTok's first choice, then its mirrors).

    The same class name gives the same ie_key, so YoutubeDL.add_info_extractor() puts this one in the
    stock extractor's place, before the generic one. yt-dlp reads a photo post like a video (the stock
    _real_extract builds the /video/ link from the id) and offers only its sound as a format.
    """

    # the stock pattern with photo next to video
    _VALID_URL = r"https?://www\.tiktokv?\.com/(?:embed|(?:share|@(?P<user_id>[\w\.-]+)?)/(?:video|photo))/(?P<id>\d+)"

    def _parse_aweme_video_web(
        self, aweme_detail, webpage_url, video_id, extract_flat=False
    ):
        info = super()._parse_aweme_video_web(
            aweme_detail, webpage_url, video_id, extract_flat
        )
        # ponytail: web pages only; with tiktok:app_info set, yt-dlp reads the app API and photo posts stay sound-only
        photos = traverse_obj(
            aweme_detail,
            (
                "imagePost",
                "images",
                ...,
                "imageURL",
                "urlList",
                {lambda urls: [u for u in urls if url_or_none(u)] or None},
            ),
        )
        if photos:
            info["_photos"] = photos
            for audio in info.get("formats") or []:
                # Without a mime_type in the URL yt-dlp calls the sound m4a; an MP3 saved as .m4a then fails
                # FFmpegMetadata. The URL path's extension first, as yt-dlp's app API path does.
                if (
                    audio.get("format_id") == "audio"
                    and "mime_type=" not in audio["url"]
                ):
                    ext = determine_ext(audio["url"], default_ext="m4a")
                    audio.update(ext=ext, acodec="aac" if ext == "m4a" else ext)
        return info


def save_photos(ydl, photos: list[list[str]], folder: Path, *, referer: str) -> list[Path]:
    # A photo post's photos (TikTok, and Instagram through engine/instagram.py), the referer being the post's site.
    # Through the same YoutubeDL as the sound: same exit, cookies and socket timeout. When a URL fails
    # (urlopen does not retry), the photo's next mirror is tried; the last one's error goes up.
    folder.mkdir()
    saved = []
    for number, urls in enumerate(photos, 1):
        for url in urls:
            try:
                with ydl.urlopen(
                    Request(url, headers={"Referer": referer})
                ) as response:
                    data = response.read(MAX_PHOTO_BYTES + 1)
                break
            except RequestError as e:
                error = e
        else:
            raise error
        if len(data) > MAX_PHOTO_BYTES:
            raise TooLarge()
        path = folder / f"{number:02d}.{filetype.guess_extension(data) or 'jpg'}"
        path.write_bytes(data)
        saved.append(path)
    return saved
