#!/usr/bin/env python3
"""Bilibili 视频 / 图片本地下载：DASH 流合并、durl 分段、断点续传与并发下载。"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .client import DEFAULT_HEADERS, BiliClient, BiliError, create_http_client

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp", "gif")
B23_HOSTS = frozenset({"b23.tv", "www.b23.tv"})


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


def _run_ffmpeg(args: list[str]) -> None:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", *args],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise BiliError("未找到 ffmpeg，请先安装并加入 PATH") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "ignore")[-300:]
        raise BiliError(f"ffmpeg 执行失败：{detail}")


class Downloader:
    DOWNLOAD_RETRIES = 10
    CHUNK_SIZE = 4 * 1024 * 1024

    def __init__(
        self,
        client: BiliClient,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        *,
        max_workers: int = 4,
    ) -> None:
        self.client = client
        self.out_dir = Path(out_dir).expanduser()
        self.max_workers = max(1, max_workers)
        self._log = progress or (lambda _msg: None)
        # 媒体直链由 playurl/动态接口签发，下载只带 UA 与 Referer，不携带登录 Cookie，
        # 避免跟随 CDN 重定向时把 Cookie 泄露到第三方域名。
        self._http = create_http_client(
            dict(DEFAULT_HEADERS),
            httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
        )

    def __enter__(self) -> "Downloader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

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

    def _video_target(self, subject: str, title: str, bvid: str) -> Path:
        return (
            self.out_dir
            / sanitize_name(subject)
            / f"{sanitize_name(title, fallback=bvid)}.mp4"
        )

    def download_bvid(
        self, bvid: str, *, title: str = "", subject: str = ""
    ) -> Path:
        """下载单个视频到本地：out_dir/收藏夹或作者/标题.mp4。"""
        bvid = (bvid or "").strip()
        if not bvid:
            raise BiliError("缺少 BV 号")
        title = (title or "").strip()
        subject = (subject or "").strip()
        target: Path | None = None
        # 已知标题和分组时先检查本地文件，重复执行可完全跳过接口请求
        if title and subject:
            target = self._ensure_inside(self._video_target(subject, title, bvid))
            if target.exists() and target.stat().st_size > 0:
                self._log(f"已存在，跳过：{target}")
                return target

        info = self.client.video(bvid)
        cid = info["cid"]
        if not cid:
            raise BiliError(f"视频缺少 cid，无法下载：{bvid}")
        title = title or info["title"]
        subject = subject or info["author"] or "未知作者"
        if target is None:
            target = self._ensure_inside(self._video_target(subject, title, bvid))
            if target.exists() and target.stat().st_size > 0:
                self._log(f"已存在，跳过：{target}")
                return target

        self._log(f"开始下载：{bvid} {title}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="bili_auto_") as tmp:
            tmp_dir = Path(tmp)
            temp_output = tmp_dir / "output.mp4"
            self._download_video(bvid, cid, tmp_dir, temp_output)
            shutil.move(str(temp_output), str(target))
        self._log(f"保存完成：{target}")
        return target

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
        self, videos: list[dict], subject: str = ""
    ) -> list[Path]:
        """批量下载视频列表（条目需含 bvid、title），下载路径写回条目 path 字段。"""
        if not videos:
            return []

        def run(video: dict) -> Path:
            path = self.download_bvid(
                video["bvid"],
                title=video.get("title", ""),
                subject=subject or video.get("author", ""),
            )
            video["path"] = str(path)
            return path

        if len(videos) == 1 or self.max_workers <= 1:
            return [run(video) for video in videos]
        workers = min(self.max_workers, len(videos))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(run, video) for video in videos]
            return [future.result() for future in futures]

    def download_dynamic(self, item: dict, subject: str = "") -> list[Path]:
        """下载一条动态：视频下载到 mp4，图文下载全部图片，路径写回条目。"""
        if item.get("type") == "video":
            path = self.download_bvid(
                item["bv"],
                title=item.get("title", ""),
                subject=subject or item.get("author", ""),
            )
            item["path"] = str(path)
            return [path]
        paths = self.download_images(item, subject=subject)
        item["paths"] = [str(path) for path in paths]
        return paths

    # -----------------------------
    # 视频流下载
    # -----------------------------
    def _download_streams(self, streams: list[tuple[str, Path]]) -> None:
        if len(streams) == 1:
            url, dest = streams[0]
            self._download_file(url, dest)
            return
        with ThreadPoolExecutor(
            max_workers=min(self.max_workers, len(streams))
        ) as pool:
            futures = [
                pool.submit(self._download_file, url, dest) for url, dest in streams
            ]
            for future in futures:
                future.result()

    def _download_video(
        self, bvid: str, cid: int, tmp_dir: Path, output: Path
    ) -> None:
        play = self.client.playurl(bvid, cid, fnval=16)
        dash = play.get("dash") or {}
        videos = dash.get("video") or []
        audios = dash.get("audio") or []
        if videos and audios:
            best_video = max(
                videos,
                key=lambda s: (
                    int(s.get("id") or 0),
                    int(s.get("height") or 0),
                    int(s.get("bandwidth") or 0),
                ),
            )
            best_audio = max(audios, key=lambda s: int(s.get("bandwidth") or 0))
            video_url = _stream_url(best_video)
            audio_url = _stream_url(best_audio)
            if not video_url or not audio_url:
                raise BiliError(f"无法解析 DASH 下载地址：{bvid}")
            video_file = tmp_dir / "video.m4s"
            audio_file = tmp_dir / "audio.m4s"
            self._download_streams(
                [(video_url, video_file), (audio_url, audio_file)]
            )
            _run_ffmpeg(
                ["-i", str(video_file), "-i", str(audio_file), "-c", "copy", str(output)]
            )
            return

        durl_play = self.client.playurl(bvid, cid, fnval=1)
        durl_list = durl_play.get("durl") or []
        if not durl_list:
            raise BiliError(f"视频无 DASH 流也无 durl 直链：{bvid}")
        if len(durl_list) == 1:
            self._download_file(durl_list[0]["url"], output)
            return

        segments: list[tuple[str, Path]] = []
        for index, segment in enumerate(durl_list, 1):
            seg_file = tmp_dir / f"seg_{index:03d}.mp4"
            segments.append((segment["url"], seg_file))
        self._download_streams(segments)
        concat_input = "|".join(str(dest) for _, dest in segments)
        _run_ffmpeg(["-i", f"concat:{concat_input}", "-c", "copy", str(output)])

    def _download_file(self, url: str, dest: Path) -> None:
        """下载单个媒体流，失败重试并使用 Range 续传已下载部分。"""
        for attempt in range(1, self.DOWNLOAD_RETRIES + 1):
            written = dest.stat().st_size if dest.exists() else 0
            headers = {"Range": f"bytes={written}-"} if written else None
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
                    with dest.open("ab" if written else "wb") as handle:
                        for chunk in resp.iter_bytes(self.CHUNK_SIZE):
                            if chunk:
                                handle.write(chunk)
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
