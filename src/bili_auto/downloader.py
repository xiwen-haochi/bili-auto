#!/usr/bin/env python3
"""Bilibili 视频 / 音频 / 图片本地下载：DASH 合并、分片并发、断点续传与失败重试。"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx

if TYPE_CHECKING:
    from .config import BiliConfig

from .client import DEFAULT_HEADERS, BiliClient, BiliError, create_http_client

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp", "gif")
B23_HOSTS = frozenset({"b23.tv", "www.b23.tv"})

QUALITY_MAP = {
    "360p": 16,
    "480p": 32,
    "720p": 64,
    "1080p": 80,
    "1080p+": 112,
    "1080p60": 116,
    "4k": 120,
    "hdr": 125,
    "dolby": 126,
    "8k": 127,
}
CODEC_MAP = {
    "avc": 7,
    "h264": 7,
    "hevc": 12,
    "h265": 12,
    "av1": 13,
}
AUDIO_QUALITY_MAP = {
    "low": 30216,
    "medium": 30232,
    "high": 30280,
    "dolby": 30250,
    "hires": 30251,
}


def sanitize_name(text: str, fallback: str = "未命名", max_len: int = 80) -> str:
    """清洗成安全的文件名 / 路径片段：去掉非法字符和控制字符，限制长度。"""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', "_", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    return cleaned[:max_len].strip() or fallback


def _image_ext(url: str) -> str:
    path = url.split("?")[0].split("@")[0].lower()
    for ext in IMAGE_EXTS:
        if path.endswith("." + ext):
            return ext
    return "jpg"


def _stream_url(stream: dict) -> str | None:
    return stream.get("baseUrl") or stream.get("base_url")


def _resolve_ffmpeg_path(value: str | Path) -> str:
    """解析 ffmpeg 路径：裸命令名交给 PATH 查找，含路径分隔符时按当前目录展开为绝对路径。"""
    text = str(value or "").strip()
    if not text:
        return "ffmpeg"
    if "/" not in text and "\\" not in text:
        return text
    path = Path(text).expanduser()
    return str(path if path.is_absolute() else Path.cwd() / path)


def _run_ffmpeg(executable: str, args: list[str]) -> None:
    try:
        proc = subprocess.run(
            [executable, "-y", *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise BiliError(
            f"未找到 ffmpeg：{executable}，请检查 ffmpeg_path / FFMPEG_PATH 配置"
        ) from exc
    except OSError as exc:
        raise BiliError(f"无法执行 ffmpeg：{executable}（{exc}）") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "ignore")[-300:]
        raise BiliError(f"ffmpeg 执行失败：{detail}")


def _parse_quality(value) -> int | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in ("best", "auto"):
        return None
    if text in QUALITY_MAP:
        return QUALITY_MAP[text]
    try:
        return int(text)
    except ValueError as exc:
        raise BiliError(
            f"无效清晰度：{value}（可选 best、360p、480p、720p、1080p、"
            f"1080p+、1080p60、4k、hdr、dolby、8k 或数字 qn）"
        ) from exc


def _parse_codec(value) -> int | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in ("best", "auto"):
        return None
    if text in CODEC_MAP:
        return CODEC_MAP[text]
    try:
        return int(text)
    except ValueError as exc:
        raise BiliError(f"无效编码：{value}（可选 avc/h264、hevc/h265、av1）") from exc


def _parse_audio_quality(value) -> int | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in ("best", "auto"):
        return None
    if text in AUDIO_QUALITY_MAP:
        return AUDIO_QUALITY_MAP[text]
    try:
        return int(text)
    except ValueError as exc:
        raise BiliError(
            f"无效音质：{value}（可选 best、low、medium、high、dolby、hires 或数字 id）"
        ) from exc


def _codec_matches(stream: dict, codec_id: int) -> bool:
    codecid = stream.get("codecid")
    if codecid is not None:
        return int(codecid or 0) == codec_id
    codecs = str(stream.get("codecs") or "").lower()
    if codec_id == 7:
        return codecs.startswith("avc") or "h264" in codecs
    if codec_id == 12:
        return codecs.startswith("hev") or "h265" in codecs
    if codec_id == 13:
        return codecs.startswith("av01") or "av1" in codecs
    return False


def _stream_rank(stream: dict) -> tuple[int, int, int]:
    return (
        int(stream.get("id") or 0),
        int(stream.get("height") or 0),
        int(stream.get("bandwidth") or 0),
    )


def _select_video_stream(videos: list[dict], qn: int | None, codec_id: int | None) -> dict:
    candidates = list(videos)
    if codec_id is not None:
        candidates = [v for v in candidates if _codec_matches(v, codec_id)]
        if not candidates:
            raise BiliError(f"视频没有指定编码的可用流（codec id={codec_id}）")
    if not candidates:
        raise BiliError("视频没有可用的视频流")
    if qn is None:
        return max(candidates, key=_stream_rank)
    exact = [v for v in candidates if int(v.get("id") or 0) == qn]
    if exact:
        return max(exact, key=_stream_rank)
    lower = [v for v in candidates if int(v.get("id") or 0) <= qn]
    if lower:
        return max(lower, key=_stream_rank)
    return min(candidates, key=lambda s: int(s.get("id") or 0))


def _select_audio_stream(audios: list[dict], quality_id: int | None) -> dict | None:
    if not audios:
        return None
    if quality_id is not None:
        exact = [a for a in audios if int(a.get("id") or 0) == quality_id]
        if exact:
            return max(exact, key=lambda s: int(s.get("bandwidth") or 0))
    return max(audios, key=lambda s: int(s.get("bandwidth") or 0))


def _parse_parts_text(text: str) -> list[int] | str:
    cleaned = text.strip().lower()
    if cleaned in ("all", "*"):
        return "ALL"
    numbers: list[int] = []
    for token in cleaned.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            left, _, right = token.partition("-")
            if not (left.strip().isdigit() and right.strip().isdigit()):
                raise BiliError(f"无效分P范围：{token}")
            start, end = int(left), int(right)
            if end < start:
                raise BiliError(f"无效分P范围：{token}")
            numbers.extend(range(start, end + 1))
        elif token.isdigit():
            numbers.append(int(token))
        else:
            raise BiliError(f"无效分P参数：{text}（可选 all、1、1,2,3 或 1-3）")
    return numbers


def _select_pages(parts, pages: list[dict]) -> list[dict]:
    """解析并选出要下载的分P列表，默认只选第 1 P。"""
    if not pages:
        return [{"page": 1, "cid": 0, "title": "", "duration": 0}]
    by_page = {int(p["page"]): p for p in pages}
    if parts is None or (isinstance(parts, str) and not parts.strip()):
        return [pages[0]]
    raw_numbers: list[int] = []
    if isinstance(parts, (list, tuple, set)):
        for item in parts:
            if isinstance(item, int):
                raw_numbers.append(item)
            else:
                parsed = _parse_parts_text(str(item))
                if parsed == "ALL":
                    raw_numbers.extend(by_page)
                else:
                    raw_numbers.extend(parsed)
    else:
        parsed = _parse_parts_text(str(parts))
        if parsed == "ALL":
            raw_numbers = list(by_page)
        else:
            raw_numbers = parsed
    if not raw_numbers:
        return [pages[0]]
    selected: list[dict] = []
    seen: set[int] = set()
    for number in raw_numbers:
        if number in seen:
            continue
        if number not in by_page:
            raise BiliError(f"视频不存在分P：{number}（共 {len(pages)} P）")
        seen.add(number)
        selected.append(by_page[number])
    return selected


def _parts_key(parts) -> str:
    if isinstance(parts, (list, tuple, set)):
        return json.dumps(list(parts), ensure_ascii=False)
    return str(parts)


class Downloader:
    DOWNLOAD_RETRIES = 10
    CHUNK_SIZE = 1024 * 1024
    SHARD_MIN_PART = 1024 * 1024
    SHARD_TARGET_SIZE = 4 * 1024 * 1024
    SHARD_MAX_PARTS = 128

    def __init__(
        self,
        client: BiliClient,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        *,
        max_workers: int = 4,
        ffmpeg_path: str | Path | None = None,
        quality: str | int | None = None,
        codec: str | int | None = None,
        audio_quality: str | int | None = None,
        audio_only: bool = False,
        parts: str | int | list[int] | None = None,
        save_metadata: bool = False,
        save_cover: bool = False,
        save_danmaku: bool = False,
        show_progress: bool = True,
        shard_workers: int = 8,
        shard_min_size: int = 2 * 1024 * 1024,
        failures_file: str | Path | None = None,
    ) -> None:
        self.client = client
        self.out_dir = Path(out_dir).expanduser()
        self.max_workers = max(1, max_workers)
        # 包调用不做隐式环境/文件读取，路径由调用方显式传入
        self.ffmpeg_path = _resolve_ffmpeg_path(ffmpeg_path or "ffmpeg")
        self.quality = quality
        self.codec = codec
        self.audio_quality = audio_quality
        self.audio_only = bool(audio_only)
        self.parts = parts
        self.save_metadata = bool(save_metadata)
        self.save_cover = bool(save_cover)
        self.save_danmaku = bool(save_danmaku)
        self.show_progress = bool(show_progress)
        self.shard_workers = max(1, int(shard_workers))
        self.shard_min_size = max(0, int(shard_min_size))
        # 失败文件仅在显式传入时持久化；CLI 会传入下载目录下的 .failures.json
        self.failures_file = (
            Path(failures_file).expanduser() if failures_file else None
        )
        self.failures: list[dict] = []
        self._failure_lock = threading.Lock()
        self._owned_client: BiliClient | None = None
        self._log = progress or (lambda _msg: None)
        # 媒体直链由 playurl/动态接口签发，下载只带 UA 与 Referer，不携带登录 Cookie，
        # 避免跟随 CDN 重定向时把 Cookie 泄露到第三方域名。
        # 下载连接池按“任务并发 × 分片并发 × 音视频双流”预留，避免批量下载时连接排队；
        # 分片下载禁用 HTTP/2，保证各 Range 分片使用独立 TCP 连接并行传输。
        pool_size = max(32, self.max_workers * max(2, self.shard_workers) * 2)
        self._http = create_http_client(
            dict(DEFAULT_HEADERS),
            httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
            limits=httpx.Limits(
                max_connections=pool_size,
                max_keepalive_connections=pool_size,
            ),
            http2=False,
        )

    @classmethod
    def from_config(
        cls,
        config: "BiliConfig",
        client: BiliClient | None = None,
        progress: Callable[[str], None] | None = None,
    ) -> "Downloader":
        """从 BiliConfig 创建下载器；未传入 client 时会自动创建并在 close 时关闭。"""
        owned_client = None
        if client is None:
            owned_client = BiliClient.from_config(config)
            client = owned_client
        downloader = cls(
            client,
            config.out,
            progress=progress,
            max_workers=config.max_workers,
            ffmpeg_path=config.ffmpeg_path,
            quality=config.quality,
            codec=config.codec,
            audio_quality=config.audio_quality,
            audio_only=config.audio_only,
            parts=config.parts,
            save_metadata=config.save_metadata,
            save_cover=config.save_cover,
            save_danmaku=config.save_danmaku,
            show_progress=config.show_progress,
            shard_workers=config.shard_workers,
            shard_min_size=config.shard_min_size,
            failures_file=config.failures_file,
        )
        downloader._owned_client = owned_client
        return downloader

    def __enter__(self) -> "Downloader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    # -----------------------------
    # 失败记录
    # -----------------------------
    @staticmethod
    def _failure_key(record: dict) -> tuple:
        if record.get("type") == "image":
            return ("image", str(record.get("dynamic_id") or ""))
        return (
            "video",
            str(record.get("bvid") or ""),
            _parts_key(record.get("parts")),
        )

    def load_failures(self) -> list[dict]:
        if self.failures_file is None:
            return []
        try:
            data = json.loads(self.failures_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def _save_failures(self, records: list[dict]) -> None:
        if self.failures_file is None:
            return
        self.failures_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.failures_file.with_name(
            f".{self.failures_file.name}.{os.getpid()}.tmp"
        )
        tmp_path.write_text(
            json.dumps(records, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.failures_file)

    def record_failure(
        self,
        bvid: str = "",
        title: str = "",
        subject: str = "",
        parts=None,
        error: str = "",
        item: dict | None = None,
    ) -> None:
        with self._failure_lock:
            records = self.load_failures()
            if item is not None:
                record = {
                    "type": "image",
                    "dynamic_id": str(item.get("dynamic_id") or ""),
                    "title": item.get("title", ""),
                    "subject": subject or item.get("author", ""),
                    "item": item,
                    "error": error,
                    "failed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                record = {
                    "type": "video",
                    "bvid": bvid,
                    "title": title,
                    "subject": subject,
                    "parts": parts,
                    "error": error,
                    "failed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            key = self._failure_key(record)
            records = [r for r in records if self._failure_key(r) != key]
            records.append(record)
            self._save_failures(records)
            self.failures.append(record)

    def clear_failure(self, bvid: str = "", parts=None, dynamic_id: str = "") -> None:
        key = (
            ("image", str(dynamic_id))
            if dynamic_id
            else ("video", str(bvid), _parts_key(parts))
        )
        with self._failure_lock:
            records = self.load_failures()
            kept = [r for r in records if self._failure_key(r) != key]
            if len(kept) != len(records):
                self._save_failures(kept)
            self.failures = [
                r for r in self.failures if self._failure_key(r) != key
            ]

    # -----------------------------
    # 下载入口
    # -----------------------------
    def resolve_bvid(self, text: str) -> str:
        """从 BV 号、视频链接或 b23 短链中提取 BV 号。"""
        text = (text or "").strip()
        if not text:
            raise BiliError("无法识别 BV 号：输入为空")
        candidate = text if "://" in text else "https://" + text
        host = urlparse(candidate).hostname or ""
        if host in B23_HOSTS:
            try:
                response = self._http.get(candidate)
                response.raise_for_status()
            except httpx.HTTPError as exc:
                raise BiliError(f"解析短链失败：{exc}") from exc
            text = str(response.url)
        match = re.search(r"BV[0-9A-Za-z]{10}", text)
        if not match:
            raise BiliError(f"无法识别 BV 号：{text}")
        return match.group(0)

    def _ensure_inside(self, path: Path) -> Path:
        base = self.out_dir.resolve()
        resolved = path.resolve()
        if resolved != base and base not in resolved.parents:
            raise BiliError(f"非法输出路径：{path}")
        return path

    def _target_path(
        self,
        subject: str,
        title: str,
        bvid: str,
        page: int,
        page_title: str,
        standalone: bool,
    ) -> Path:
        if standalone:
            name = f"{title} - P{page:02d}"
            if page_title and page_title != title:
                name += f" {page_title}"
        else:
            name = title
        ext = ".m4a" if self.audio_only else ".mp4"
        return self._ensure_inside(
            self.out_dir
            / sanitize_name(subject)
            / f"{sanitize_name(name, fallback=bvid)}{ext}"
        )

    def download_bvid(
        self,
        bvid: str,
        *,
        title: str = "",
        subject: str = "",
        parts=None,
    ) -> Path | list[Path]:
        """下载单个视频；默认只下载第一 P，返回 Path；多 P 时返回 Path 列表。"""
        paths = self.download_parts(
            bvid, title=title, subject=subject, parts=parts
        )
        return paths[0] if len(paths) == 1 else paths

    def download_parts(
        self,
        bvid: str,
        *,
        title: str = "",
        subject: str = "",
        parts=None,
    ) -> list[Path]:
        """下载指定视频的一个或多个分P，自动记录失败与清理成功记录。"""
        bvid = (bvid or "").strip()
        if not bvid:
            raise BiliError("缺少 BV 号")
        part_arg = self.parts if parts is None else parts
        try:
            paths = self._download_parts_impl(
                bvid, title=title, subject=subject, part_arg=part_arg
            )
        except Exception as exc:
            self.record_failure(
                bvid=bvid,
                title=title,
                subject=subject,
                parts=part_arg,
                error=str(exc),
            )
            raise
        self.clear_failure(bvid=bvid, parts=part_arg)
        return paths

    def _download_parts_impl(
        self, bvid: str, *, title: str, subject: str, part_arg
    ) -> list[Path]:
        title = (title or "").strip()
        subject = (subject or "").strip()
        default_single = part_arg is None or (
            isinstance(part_arg, str) and part_arg.strip() in ("", "1")
        ) or part_arg == 1
        if (
            default_single
            and title
            and subject
            and not (self.save_metadata or self.save_cover or self.save_danmaku)
        ):
            target = self._target_path(subject, title, bvid, 1, "", False)
            if target.exists() and target.stat().st_size > 0:
                self._log(f"已存在，跳过：{target}")
                return [target]

        info = self.client.video(bvid)
        title = title or info["title"]
        subject = subject or info["author"] or "未知作者"
        pages = info.get("pages") or [
            {
                "page": 1,
                "cid": info.get("cid", 0),
                "title": "",
                "duration": info.get("duration", 0),
            }
        ]
        selected = _select_pages(part_arg, pages)
        standalone = len(selected) > 1 or int(selected[0]["page"]) != int(pages[0]["page"])
        paths: list[Path] = []
        for page_info in selected:
            page = int(page_info["page"])
            cid = int(page_info.get("cid") or 0)
            if not cid:
                raise BiliError(f"视频 {bvid} 第 {page} P 缺少 cid")
            target = self._target_path(
                subject,
                title,
                bvid,
                page,
                str(page_info.get("title") or ""),
                standalone,
            )
            if target.exists() and target.stat().st_size > 0:
                self._log(f"已存在，跳过：{target}")
                if self.save_danmaku:
                    self._save_danmaku(cid, target)
                paths.append(target)
                continue
            label = f"{bvid} P{page} {title}" if standalone else f"{bvid} {title}"
            self._log(f"开始下载：{label}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="bili_auto_") as tmp:
                tmp_dir = Path(tmp)
                temp_output = tmp_dir / ("output.m4a" if self.audio_only else "output.mp4")
                if self.audio_only:
                    self._download_audio_only(bvid, cid, tmp_dir, temp_output)
                else:
                    self._download_video(bvid, cid, tmp_dir, temp_output)
                shutil.move(str(temp_output), str(target))
            self._log(f"保存完成：{target}")
            if self.save_danmaku:
                self._save_danmaku(cid, target)
            paths.append(target)
        self._save_extras(info, subject, title)
        return paths

    def _save_danmaku(self, cid: int, video_target: Path) -> None:
        """下载视频对应弹幕 XML 到同目录（与视频同名 .xml），失败不阻断视频下载。"""
        if not cid:
            return
        danmaku_path = self._ensure_inside(video_target.with_suffix(".xml"))
        if danmaku_path.exists() and danmaku_path.stat().st_size > 0:
            self._log(f"已存在，跳过弹幕：{danmaku_path}")
            return
        url = f"https://comment.bilibili.com/{cid}.xml"
        danmaku_path.parent.mkdir(parents=True, exist_ok=True)
        part = danmaku_path.with_name(danmaku_path.name + ".part")
        try:
            self._download_file(url, part)
            part.replace(danmaku_path)
            self._log(f"已保存弹幕：{danmaku_path}")
        except Exception as exc:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            self._log(f"弹幕下载失败（忽略）：{exc}")

    def _save_extras(self, info: dict, subject: str, title: str) -> None:
        if not (self.save_metadata or self.save_cover):
            return
        folder = self.out_dir / sanitize_name(subject)
        base = sanitize_name(title, fallback=info.get("bvid") or "video")
        if self.save_metadata:
            meta_path = self._ensure_inside(folder / f"{base}.info.json")
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = meta_path.with_name(f".{meta_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(
                json.dumps(info, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, meta_path)
            self._log(f"已保存元数据：{meta_path}")
        if self.save_cover:
            cover = info.get("cover") or ""
            if not cover:
                return
            if cover.startswith("//"):
                cover = "https:" + cover
            cover_path = self._ensure_inside(folder / f"{base}.{_image_ext(cover)}")
            if cover_path.exists() and cover_path.stat().st_size > 0:
                return
            cover_path.parent.mkdir(parents=True, exist_ok=True)
            part = cover_path.with_name(cover_path.name + ".part")
            self._download_file(cover, part)
            part.replace(cover_path)
            self._log(f"已保存封面：{cover_path}")

    def download_images(self, item: dict, subject: str = "") -> list[Path]:
        """下载图文动态的全部图片到本地：out_dir/作者/dynamic_id_标题[_序号].ext。"""
        pics = [p for p in item.get("pics") or [] if p]
        if not pics:
            raise BiliError(f"图片动态缺少 pics：{item.get('dynamic_id', '')}")
        folder = sanitize_name(subject or item.get("author") or "未知作者")
        dynamic_id = str(item.get("dynamic_id") or "图片").strip()
        title_source = item.get("title") or dynamic_id
        total = len(pics)
        self._log(
            f"开始下载图片动态：{dynamic_id} {item.get('title', '')}（{total} 张）"
        )

        targets: list[Path] = []
        tasks: list[tuple[str, Path]] = []
        for index, url in enumerate(pics, 1):
            ext = _image_ext(url)
            suffix = f"_{index}" if total > 1 else ""
            title = sanitize_name(title_source, max_len=80 - len(suffix))
            target = self._ensure_inside(
                self.out_dir
                / folder
                / f"{sanitize_name(dynamic_id, max_len=40)}_{title}{suffix}.{ext}"
            )
            targets.append(target)
            if target.exists() and target.stat().st_size > 0:
                self._log(f"已存在，跳过：{target}")
            else:
                tasks.append((url, target))

        def save_image(url: str, target: Path) -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(target.name + ".part")
            self._download_file(url, part)
            part.replace(target)
            self._log(f"保存完成：{target}")

        if len(tasks) == 1:
            save_image(*tasks[0])
        elif tasks:
            with ThreadPoolExecutor(
                max_workers=min(self.max_workers, len(tasks))
            ) as pool:
                futures = [
                    pool.submit(save_image, url, target) for url, target in tasks
                ]
                for future in futures:
                    future.result()
        return targets

    def download_videos(
        self, videos: list[dict], subject: str = "", parts=None
    ) -> list[Path]:
        """批量下载视频列表，单条失败记录后继续，下载路径写回条目 path/paths 字段。"""
        if not videos:
            return []

        def run(video: dict) -> list[Path]:
            try:
                paths = self.download_parts(
                    video["bvid"],
                    title=video.get("title", ""),
                    subject=subject or video.get("author", ""),
                    parts=parts,
                )
            except Exception as exc:
                video["error"] = str(exc)
                self._log(f"下载失败：{video.get('bvid', '')} {exc}")
                return []
            if len(paths) == 1:
                video["path"] = str(paths[0])
            else:
                video["paths"] = [str(path) for path in paths]
            return paths

        if len(videos) == 1 or self.max_workers <= 1:
            results = [run(video) for video in videos]
        else:
            workers = min(self.max_workers, len(videos))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(run, video) for video in videos]
                results = [future.result() for future in futures]
        return [path for paths in results for path in paths]

    def download_dynamic(
        self, item: dict, subject: str = "", parts=None
    ) -> list[Path]:
        """下载一条动态：视频下载到 mp4/m4a，图文下载全部图片，路径写回条目。"""
        if item.get("type") == "video":
            try:
                paths = self.download_parts(
                    item["bv"],
                    title=item.get("title", ""),
                    subject=subject or item.get("author", ""),
                    parts=parts,
                )
            except Exception as exc:
                item["error"] = str(exc)
                self._log(f"下载失败：{item.get('bv', '')} {exc}")
                return []
            if len(paths) == 1:
                item["path"] = str(paths[0])
            else:
                item["paths"] = [str(path) for path in paths]
            return paths
        try:
            paths = self.download_images(item, subject=subject)
        except Exception as exc:
            item["error"] = str(exc)
            self._log(f"下载失败：{item.get('dynamic_id', '')} {exc}")
            self.record_failure(
                title=item.get("title", ""),
                subject=subject or item.get("author", ""),
                error=str(exc),
                item=item,
            )
            return []
        item["paths"] = [str(path) for path in paths]
        self.clear_failure(dynamic_id=str(item.get("dynamic_id") or ""))
        return paths

    # -----------------------------
    # 视频 / 音频流下载
    # -----------------------------
    def _download_streams(self, streams: list[tuple[str, Path]]) -> None:
        labels = {"video.m4s": "视频", "audio.m4s": "音频", "source.mp4": "视频"}
        if len(streams) == 1:
            url, dest = streams[0]
            self._download_media(url, dest, labels.get(dest.name, ""))
            return
        with ThreadPoolExecutor(
            max_workers=min(self.max_workers, len(streams))
        ) as pool:
            futures = [
                pool.submit(self._download_media, url, dest, labels.get(dest.name, ""))
                for url, dest in streams
            ]
            for future in futures:
                future.result()

    def _download_video(
        self, bvid: str, cid: int, tmp_dir: Path, output: Path
    ) -> None:
        qn = _parse_quality(self.quality)
        codec_id = _parse_codec(self.codec)
        audio_quality = _parse_audio_quality(self.audio_quality)
        play = self.client.playurl(bvid, cid, fnval=4048, qn=qn or 127)
        dash = play.get("dash") or {}
        videos = dash.get("video") or []
        audios = dash.get("audio") or []
        if videos and audios:
            best_video = _select_video_stream(videos, qn, codec_id)
            best_audio = _select_audio_stream(audios, audio_quality)
            video_url = _stream_url(best_video)
            audio_url = _stream_url(best_audio) if best_audio else None
            if not video_url or not audio_url:
                raise BiliError(f"无法解析 DASH 下载地址：{bvid}")
            video_file = tmp_dir / "video.m4s"
            audio_file = tmp_dir / "audio.m4s"
            self._download_streams(
                [(video_url, video_file), (audio_url, audio_file)]
            )  # 两路在各自线程中同时下载，日志会带 [视频]/[音频] 前缀
            _run_ffmpeg(
                self.ffmpeg_path,
                ["-i", str(video_file), "-i", str(audio_file), "-c", "copy", str(output)],
            )
            return

        durl_play = self.client.playurl(bvid, cid, fnval=1, qn=qn or 127)
        durl_list = durl_play.get("durl") or []
        if not durl_list:
            raise BiliError(f"视频无 DASH 流也无 durl 直链：{bvid}")
        if len(durl_list) == 1:
            self._download_media(durl_list[0]["url"], output, "视频")
            return

        segments: list[tuple[str, Path]] = []
        for index, segment in enumerate(durl_list, 1):
            seg_file = tmp_dir / f"seg_{index:03d}.mp4"
            segments.append((segment["url"], seg_file))
        self._download_streams(segments)
        concat_input = "|".join(str(dest) for _, dest in segments)
        _run_ffmpeg(
            self.ffmpeg_path,
            ["-i", f"concat:{concat_input}", "-c", "copy", str(output)],
        )

    def _extract_audio(self, source: Path, output: Path) -> None:
        try:
            _run_ffmpeg(
                self.ffmpeg_path,
                ["-i", str(source), "-vn", "-c:a", "copy", str(output)],
            )
        except BiliError:
            _run_ffmpeg(
                self.ffmpeg_path,
                ["-i", str(source), "-vn", "-c:a", "aac", "-b:a", "192k", str(output)],
            )

    def _download_audio_only(
        self, bvid: str, cid: int, tmp_dir: Path, output: Path
    ) -> None:
        qn = _parse_quality(self.quality)
        audio_quality = _parse_audio_quality(self.audio_quality)
        play = self.client.playurl(bvid, cid, fnval=4048, qn=qn or 127)
        dash = play.get("dash") or {}
        audio_stream = _select_audio_stream(dash.get("audio") or [], audio_quality)
        if audio_stream:
            audio_url = _stream_url(audio_stream)
            if not audio_url:
                raise BiliError(f"无法解析音频下载地址：{bvid}")
            audio_file = tmp_dir / "audio.m4s"
            self._download_media(audio_url, audio_file, "音频")
            self._extract_audio(audio_file, output)
            return

        durl_play = self.client.playurl(bvid, cid, fnval=1, qn=qn or 127)
        durl_list = durl_play.get("durl") or []
        if not durl_list:
            raise BiliError(f"视频无音频流也无 durl 直链：{bvid}")
        source = tmp_dir / "source.mp4"
        if len(durl_list) == 1:
            self._download_media(durl_list[0]["url"], source, "视频")
        else:
            segments: list[tuple[str, Path]] = []
            for index, segment in enumerate(durl_list, 1):
                seg_file = tmp_dir / f"seg_{index:03d}.mp4"
                segments.append((segment["url"], seg_file))
            self._download_streams(segments)
            concat_input = "|".join(str(dest) for _, dest in segments)
            _run_ffmpeg(
                self.ffmpeg_path,
                ["-i", f"concat:{concat_input}", "-c", "copy", str(source)],
            )
        self._extract_audio(source, output)

    # -----------------------------
    # 媒体文件与分片下载
    # -----------------------------
    def _probe_media_size(self, url: str) -> int | None:
        try:
            with self._http.stream("GET", url, headers={"Range": "bytes=0-0"}) as resp:
                if resp.status_code != 206:
                    return None
                match = re.search(r"/(\d+)$", resp.headers.get("Content-Range") or "")
                if match:
                    return int(match.group(1))
                length = resp.headers.get("Content-Length")
                return int(length) if length and length.isdigit() else None
        except (httpx.HTTPError, ValueError):
            return None

    def _download_media(self, url: str, dest: Path, label: str = "") -> None:
        """下载媒体流文件；较大文件自动走 Range 分片并发下载。"""
        prefix = f"[{label}] " if label else ""
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.shard_workers <= 1 or (dest.exists() and dest.stat().st_size > 0):
            self._download_file(url, dest)
            return
        total = self._probe_media_size(url)
        if total is None or total < self.shard_min_size:
            self._download_file(url, dest)
            return
        # 目标块大小 4MB，且不少于并发数，避免单个慢分片拖住整体；
        # 同时每块不小于 SHARD_MIN_PART，控制小文件请求数量。
        max_by_min = max(1, math.ceil(total / self.SHARD_MIN_PART))
        target_count = math.ceil(total / self.SHARD_TARGET_SIZE)
        shard_count = min(
            self.SHARD_MAX_PARTS,
            max(1, min(max_by_min, max(self.shard_workers, target_count))),
        )
        chunk = math.ceil(total / shard_count)
        shards = [
            (
                start,
                min(total - 1, start + chunk - 1),
                dest.with_name(dest.name + f".shard{index}"),
                index,
            )
            for index, start in enumerate(range(0, total, chunk))
        ]
        if len(shards) <= 1:
            self._download_file(url, dest)
            return
        workers = min(self.shard_workers, len(shards))
        self._log(
            f"{prefix}开始分片下载（{workers} 并发，{len(shards)} 块，"
            f"{total / 1048576:.1f} MB）：{dest}"
        )
        started_at = time.monotonic()
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(
                        self._download_segment, url, start, end, part, prefix
                    )
                    for start, end, part, _ in shards
                ]
                completed = 0
                step = max(1, len(shards) // 10)
                for future in as_completed(futures):
                    future.result()
                    completed += 1
                    if completed == len(shards) or completed % step == 0:
                        percent = completed * 100 / len(shards)
                        self._log(
                            f"{prefix}分片 {completed}/{len(shards)} 完成"
                            f"（{percent:.0f}%）"
                        )
            with dest.open("wb") as out:
                for _, _, part, _ in shards:
                    with part.open("rb") as src:
                        shutil.copyfileobj(src, out, length=1024 * 1024)
            if dest.stat().st_size != total:
                raise BiliError("分片合并后文件大小不一致")
            elapsed = max(time.monotonic() - started_at, 0.001)
            self._log(
                f"{prefix}分片下载完成：{total / 1048576:.1f} MB，"
                f"耗时 {elapsed:.1f}s（平均 {total / elapsed / 1048576:.1f} MB/s）"
            )
        finally:
            for _, _, part, _ in shards:
                try:
                    part.unlink()
                except OSError:
                    pass

    def _download_segment(
        self,
        url: str,
        start: int,
        end: int,
        dest: Path,
        label: str = "",
    ) -> None:
        expected = end - start + 1
        if dest.exists() and dest.stat().st_size == expected:
            return
        for attempt in range(1, self.DOWNLOAD_RETRIES + 1):
            written = dest.stat().st_size if dest.exists() else 0
            if written >= expected:
                return
            headers = {"Range": f"bytes={start + written}-{end}"}
            try:
                with self._http.stream("GET", url, headers=headers) as resp:
                    if resp.status_code != 206:
                        if resp.status_code < 500 and resp.status_code not in (408, 429):
                            raise BiliError(
                                f"分片下载失败 HTTP {resp.status_code}: {url}"
                            )
                        resp.raise_for_status()
                        raise BiliError(f"分片下载失败 HTTP {resp.status_code}")
                    with dest.open("ab" if written else "wb") as handle:
                        for chunk in resp.iter_bytes(self.CHUNK_SIZE):
                            if chunk:
                                handle.write(chunk)
                size = dest.stat().st_size if dest.exists() else 0
                if size == expected:
                    return
                if size > expected:
                    dest.unlink(missing_ok=True)
                raise BiliError("分片下载不完整")
            except (httpx.HTTPError, OSError) as exc:
                if attempt == self.DOWNLOAD_RETRIES:
                    raise BiliError(f"分片下载失败：{exc}") from exc
                wait = min(2**attempt, 10)
                self._log(
                    f"{label}分片重试（{dest.name}，已下载 {written} 字节，"
                    f"{wait}s 后第 {attempt + 1} 次）：{exc}"
                )
                time.sleep(wait)
        raise BiliError("分片下载失败")

    def _download_file(self, url: str, dest: Path) -> None:
        """下载单个媒体流，失败重试并使用 Range 续传已下载部分。"""
        dest.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, self.DOWNLOAD_RETRIES + 1):
            written = dest.stat().st_size if dest.exists() else 0
            headers = {"Range": f"bytes={written}-"} if written else None
            attempt_start = time.monotonic()
            last_report = attempt_start
            done = written
            try:
                with self._http.stream("GET", url, headers=headers) as resp:
                    if resp.status_code >= 400:
                        # 4xx（408/429 除外）不可恢复，直接失败；5xx 等允许重试
                        if resp.status_code < 500 and resp.status_code not in (408, 429):
                            raise BiliError(
                                f"下载失败 HTTP {resp.status_code}: {url}"
                            )
                        resp.raise_for_status()
                    if written and resp.status_code != 206:
                        written = 0
                        done = 0
                    total: int | None = None
                    if resp.status_code == 206:
                        match = re.search(
                            r"/(\d+)$", resp.headers.get("Content-Range") or ""
                        )
                        if match:
                            total = int(match.group(1))
                    elif resp.status_code == 200:
                        length = resp.headers.get("Content-Length")
                        if length and length.isdigit():
                            total = int(length)
                    with dest.open("ab" if written else "wb") as handle:
                        for chunk in resp.iter_bytes(self.CHUNK_SIZE):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            done += len(chunk)
                            now = time.monotonic()
                            if self.show_progress and now - last_report >= 0.5:
                                elapsed = max(now - attempt_start, 0.001)
                                speed = (done - written) / elapsed / 1048576
                                if total:
                                    percent = min(done * 100 / total, 100.0)
                                    self._log(
                                        f"下载进度：{percent:5.1f}%（"
                                        f"{done / 1048576:.1f}/{total / 1048576:.1f} MB，"
                                        f"{speed:.1f} MB/s）"
                                    )
                                else:
                                    self._log(
                                        f"已下载：{done / 1048576:.1f} MB"
                                        f"（{speed:.1f} MB/s）"
                                    )
                                last_report = now
                if dest.stat().st_size == 0:
                    raise BiliError("下载到的文件为空")
                return
            except (httpx.HTTPError, OSError) as exc:
                if attempt == self.DOWNLOAD_RETRIES:
                    raise BiliError(f"下载失败：{exc}") from exc
                wait = min(2**attempt, 10)
                self._log(
                    f"下载中断（{exc}），已下载 {written} 字节，"
                    f"{wait} 秒后第 {attempt + 1} 次重试：{url[:100]}"
                )
                time.sleep(wait)
