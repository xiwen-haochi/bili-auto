"""包调用方式使用的显式配置类，不读写任何本地文件。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .async_client import AsyncBiliClient
from .client import BiliClient
from .downloader import Downloader


@dataclass
class BiliConfig:
    """通过包调用时的统一配置入口，所有值由代码显式传入。"""

    cookie: str = ""
    out: str | Path = "./downloads"
    ffmpeg_path: str | Path | None = None
    quality: str | int | None = None
    codec: str | int | None = None
    audio_quality: str | int | None = None
    audio_only: bool = False
    parts: str | int | list[int] | None = None
    save_metadata: bool = False
    save_cover: bool = False
    save_danmaku: bool = False
    show_progress: bool = True
    max_workers: int = 4
    shard_workers: int = 8
    shard_min_size: int = 2 * 1024 * 1024
    failures_file: str | Path | None = None
    max_retries: int = 3
    cache_ttl: float = 60.0

    def client(self) -> BiliClient:
        """从本配置创建同步客户端。"""
        return BiliClient.from_config(self)

    def async_client(self) -> AsyncBiliClient:
        """从本配置创建异步客户端。"""
        return AsyncBiliClient.from_config(self)

    def downloader(
        self,
        client: BiliClient | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> Downloader:
        """从本配置创建下载器；未传入 client 时会自动创建并交由下载器关闭。"""
        return Downloader.from_config(self, client, progress)
