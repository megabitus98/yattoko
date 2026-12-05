#!/usr/bin/env python3
# coding: utf-8

# ytdlbot - instagram.py
# Modified 2026 by megabitus98 (fork): new file, Instagram posts of photos only: their photo URLs instead of yt-dlp's "There is no video in this post"

from yt_dlp.extractor.instagram import InstagramIE as StockInstagramIE
from yt_dlp.utils import traverse_obj, url_or_none


class InstagramIE(StockInstagramIE):
    """yt-dlp's Instagram extractor; a post of photos only (one photo, or a carousel without a video) gives
    info["_photos"] (one list per photo: its sizes, the biggest first) and no formats.

    The same class name puts it in the stock extractor's place, as tiktok.TikTokIE. Videos and carousels
    with a video are read as before. Without a login the post data holds no music, so no sound either.
    """

    _photos_only = False

    def _real_extract(self, url):
        self._photos_only = False
        return super()._real_extract(url)

    def _extract_product(self, product_info, video_id=None, get_comments=True):
        info = super()._extract_product(product_info, video_id, get_comments)
        item = product_info[0] if isinstance(product_info, list) else product_info
        media = traverse_obj(item, ("carousel_media", ..., {dict})) or [item]
        if any(m.get("video_versions") or m.get("video_dash_manifest") for m in media):
            return info
        photos = [
            urls
            for m in media
            if (urls := traverse_obj(m, ("image_versions2", "candidates", ..., "url", {url_or_none})))
        ]
        if not photos or len(photos) != len(media):
            return info
        self._photos_only = True
        # a carousel of photos becomes one post, not a playlist (attempt() refuses playlists)
        info.pop("_type", None)
        info.pop("entries", None)
        return info | {"_photos": photos}

    def raise_no_formats(self, msg, expected=False, video_id=None):
        # _real_extract() calls this for a post without a video: a post of photos is not an error here
        if not self._photos_only:
            super().raise_no_formats(msg, expected, video_id)
