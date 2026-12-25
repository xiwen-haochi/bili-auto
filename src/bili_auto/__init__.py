"""Bilibili API 客户端与本地下载工具。

导入包使用时不会读取或写入任何本地配置/Cookie 文件，所有配置与 Cookie
均通过显式参数或 BiliConfig 传入；本地持久化仅由 CLI 管理。
"""

from .async_client import AsyncBiliClient
from .client import BiliClient, BiliError
from .config import BiliConfig
from .downloader import Downloader

__all__ = [
    "AsyncBiliClient",
    "BiliClient",
    "BiliConfig",
    "BiliError",
    "Downloader",
]
__version__ = "0.4.0"
