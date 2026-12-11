import re
from typing import ClassVar

from httpx import AsyncClient

from ..base import Platform, BaseParser, PlatformEnum, handle, pconfig
from ..cookie import save_cookies_with_netscape
from ..data import VideoContent
from ..task import PathTask
from ...download import yt_dlp_downloader


class YouTubeParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name=PlatformEnum.YOUTUBE, display_name="油管")

    def __init__(self):
        super().__init__()
        self.cookies_file = pconfig.config_dir / "ytb_cookies.txt"
        if pconfig.ytb_ck:
            save_cookies_with_netscape(
                pconfig.ytb_ck,
                self.cookies_file,
                "youtube.com",
            )

    @handle("youtu", r"(?:www\.)?youtu\.be/[A-Za-z\d_-]+(?:\?[^\s]*)?")
    @handle(
        "youtube",
        r"(?:www\.|m\.)?youtube\.com/(?:watch\?v=|shorts/|live/|embed/)[A-Za-z\d_-]+(?:[^\s]*)?",
    )
    async def _parse_video(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_video(url)

    async def parse_video(self, url: str):
        video_info = await yt_dlp_downloader.extract_video_info(url, self.cookies_file)
        try:
            author = await self._fetch_author_info(video_info.channel_id)
        except Exception:
            author = self.create_author(video_info.channel)

        result = self.result(
            author=author,
            title=video_info.title,
            timestamp=video_info.timestamp,
        )

        result.video = VideoContent(
            path_task=None,
            cover=PathTask(self.downloader.download_img(video_info.thumbnail, ext_headers=self.headers)) if video_info.thumbnail else None,
            duration=video_info.duration,
        )
        if video_info.is_live or video_info.live_status == "is_live":
            result.extra["info"] = "正在直播"
        elif video_info.live_status == "is_upcoming":
            result.extra["info"] = "即将直播"

        return result

    async def _fetch_author_info(self, channel_id: str):
        from . import meta

        url = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
        payload = {
            "context": {
                "client": {
                    "hl": "zh-HK",
                    "gl": "US",
                    "deviceMake": "Apple",
                    "deviceModel": "",
                    "clientName": "WEB",
                    "clientVersion": "2.20251002.00.00",
                    "osName": "Macintosh",
                    "osVersion": "10_15_7",
                },
                "user": {"lockedSafetyMode": False},
                "request": {
                    "useSsl": True,
                    "internalExperimentFlags": [],
                    "consistencyTokenJars": [],
                },
            },
            "browseId": channel_id,
        }

        async with AsyncClient(headers=self.headers, timeout=self.timeout) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()

        browse = meta.decoder.decode(response.content)
        return self.create_author(browse.name, browse.avatar_url, browse.description)
