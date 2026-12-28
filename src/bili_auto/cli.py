#!/usr/bin/env python3
"""Bilibili 命令行工具入口。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import httpx

from . import __version__
from .cli_config import (
    CONFIG_KEYS,
    config_file_path,
    config_or_env,
    env_value,
    load_config,
    load_cookie,
    parse_bool,
    parse_int,
    save_cookie,
    set_config_value,
    unset_config_value,
)
from .client import BiliClient, BiliError
from .downloader import Downloader

LIVE_STATUS_TEXT = {0: "未开播", 1: "直播中", 2: "轮播中"}


def _bool_setting(key: str, env_name: str, default: bool = False) -> bool:
    return parse_bool(config_or_env(key, env_name, default), default)


def _int_setting(key: str, env_name: str, default: int) -> int:
    return parse_int(config_or_env(key, env_name, default), default)


def _str_setting(key: str, env_name: str, default=None):
    return config_or_env(key, env_name, default)


def make_downloader(args, client: BiliClient) -> Downloader:
    # JSON 模式下进度写 stderr，避免污染 stdout 的 JSON 结果
    log = (lambda msg: print(msg, file=sys.stderr)) if args.json else print
    return Downloader(
        client,
        args.out,
        progress=log,
        ffmpeg_path=args.ffmpeg,
        quality=args.quality,
        codec=args.codec,
        audio_quality=args.audio_quality,
        audio_only=args.audio_only,
        parts=args.part,
        save_metadata=args.save_metadata,
        save_cover=args.save_cover,
        save_danmaku=args.save_danmaku,
        show_progress=args.progress,
        shard_workers=args.shard_workers,
        failures_file=Path(args.out) / ".failures.json",
    )


def mark_failures(args, downloader: Downloader) -> None:
    if downloader.failures:
        args.had_failures = True
        print(
            f"有 {len(downloader.failures)} 个任务下载失败，"
            f"已记录到：{downloader.failures_file}",
            file=sys.stderr,
        )


def fmt_time(ts) -> str:
    ts = int(ts or 0)
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else ""


def fmt_duration(seconds) -> str:
    total = int(seconds or 0)
    hours, remain = divmod(total, 3600)
    minutes, secs = divmod(remain, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def parse_range(text: str) -> tuple[int, int]:
    """解析序号范围：N 表示前 N 个，A-B 表示第 A 到第 B 个。"""
    text = (text or "").strip()
    if not text:
        return 1, 0
    left, sep, right = text.partition("-")
    left, right = left.strip(), right.strip()
    if sep and left.isdigit() and right.isdigit():
        start, end = int(left), int(right)
    elif not sep and text.isdigit():
        start, end = 1, int(text)
    else:
        raise ValueError(f"序号范围格式应为 N 或 A-B：{text}")
    if start < 1 or (end and end < start):
        raise ValueError(f"序号范围无效：{text}（起始需 ≥1 且不大于结束）")
    return start, end


def parse_date_arg(text: str) -> int:
    text = text.strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            continue
    raise ValueError(f"日期格式应为 YYYY-MM-DD 或 YYYY-MM-DD HH:MM:SS：{text}")


def apply_video_filters(videos: list[dict], args) -> list[dict]:
    result = list(videos)
    keyword = (getattr(args, "keyword", "") or "").strip().casefold()
    if keyword:
        result = [
            v for v in result if keyword in str(v.get("title") or "").casefold()
        ]
    since = (getattr(args, "since", "") or "").strip()
    if since:
        since_ts = parse_date_arg(since)
        result = [v for v in result if int(v.get("pubtime") or 0) >= since_ts]
    before = (getattr(args, "before", "") or "").strip()
    if before:
        before_ts = parse_date_arg(before)
        result = [v for v in result if int(v.get("pubtime") or 0) < before_ts]
    min_seconds = float(getattr(args, "min_duration", 0) or 0) * 60
    if min_seconds > 0:
        result = [
            v for v in result if int(v.get("duration") or 0) >= min_seconds
        ]
    max_seconds = float(getattr(args, "max_duration", 0) or 0) * 60
    if max_seconds > 0:
        result = [
            v for v in result if int(v.get("duration") or 0) <= max_seconds
        ]
    range_text = (getattr(args, "filter_range", "") or "").strip()
    if range_text:
        start, end = parse_range(range_text)
        result = result[start - 1 : end if end else None]
    return result


def _add_filter_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--range", dest="filter_range", default="", help="筛选后按序号范围选择，如 20 或 20-100")
    parser.add_argument("--since", default="", help="起始日期 YYYY-MM-DD（含）")
    parser.add_argument("--before", default="", help="结束日期 YYYY-MM-DD（不含）")
    parser.add_argument("--min-duration", type=float, default=0, help="最小时长（分钟）")
    parser.add_argument("--max-duration", type=float, default=0, help="最大时长（分钟）")
    parser.add_argument("--keyword", default="", help="标题包含关键词")


def _add_shared_options(parser: argparse.ArgumentParser) -> None:
    """让公共选项在子命令前后都可使用，且不覆盖已解析的值。"""
    parser.add_argument(
        "--cookie",
        default=argparse.SUPPRESS,
        help="登录 Cookie，默认读取环境变量/当前目录 .env 的 BILI_COOKIE 或本地登录文件",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="以 JSON 格式输出",
    )
    parser.add_argument(
        "--out",
        default=argparse.SUPPRESS,
        help="下载保存目录，默认读取环境变量/.env/配置的 BILI_DOWNLOAD_DIR 或 ./downloads",
    )
    parser.add_argument(
        "--ffmpeg",
        default=argparse.SUPPRESS,
        help="ffmpeg 可执行文件路径，默认读取环境变量/.env/配置的 FFMPEG_PATH 或 ffmpeg",
    )
    parser.add_argument(
        "--quality",
        default=argparse.SUPPRESS,
        help="下载清晰度：best、360p、480p、720p、1080p、1080p+、1080p60、4k、hdr、dolby、8k 或 qn 数字",
    )
    parser.add_argument(
        "--codec",
        default=argparse.SUPPRESS,
        help="下载编码：auto、avc/h264、hevc/h265、av1",
    )
    parser.add_argument(
        "--audio-quality",
        default=argparse.SUPPRESS,
        help="音质：best、low、medium、high、dolby、hires 或数字 id",
    )
    parser.add_argument(
        "--audio-only",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="只下载音频并保存为 m4a",
    )
    parser.add_argument(
        "--part",
        default=argparse.SUPPRESS,
        help="分P选择：all、1、1,2,3 或 1-3，默认只下载第 1 P",
    )
    parser.add_argument(
        "--save-metadata",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="下载视频时保存 .info.json 元数据",
    )
    parser.add_argument(
        "--save-cover",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="下载视频时保存封面图",
    )
    parser.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="显示下载进度",
    )
    parser.add_argument(
        "--shard-workers",
        type=int,
        default=argparse.SUPPRESS,
        help="大文件分片下载并发数，1 表示关闭分片，默认 4",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili",
        description="Bilibili 命令行操作工具",
    )
    parser.add_argument(
        "--cookie",
        default=env_value("BILI_COOKIE") or load_cookie(),
        help="登录 Cookie，默认读取环境变量/当前目录 .env 的 BILI_COOKIE 或本地登录文件",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    parser.add_argument(
        "--out",
        default=_str_setting("out", "BILI_DOWNLOAD_DIR", "./downloads"),
        help="下载保存目录，默认读取环境变量/.env/配置的 BILI_DOWNLOAD_DIR 或 ./downloads",
    )
    parser.add_argument(
        "--ffmpeg",
        default=_str_setting("ffmpeg", "FFMPEG_PATH", "ffmpeg"),
        help="ffmpeg 可执行文件路径，默认读取环境变量/.env/配置的 FFMPEG_PATH 或 ffmpeg",
    )
    parser.add_argument(
        "--quality",
        default=_str_setting("quality", "BILI_QUALITY", None),
        help="下载清晰度：best、360p、480p、720p、1080p、1080p+、1080p60、4k、hdr、dolby、8k 或 qn 数字",
    )
    parser.add_argument(
        "--codec",
        default=_str_setting("codec", "BILI_CODEC", None),
        help="下载编码：auto、avc/h264、hevc/h265、av1",
    )
    parser.add_argument(
        "--audio-quality",
        default=_str_setting("audio_quality", "BILI_AUDIO_QUALITY", None),
        help="音质：best、low、medium、high、dolby、hires 或数字 id",
    )
    parser.add_argument(
        "--audio-only",
        action=argparse.BooleanOptionalAction,
        default=_bool_setting("audio_only", "BILI_AUDIO_ONLY", False),
        help="只下载音频并保存为 m4a",
    )
    parser.add_argument(
        "--part",
        default=_str_setting("parts", "BILI_PARTS", None),
        help="分P选择：all、1、1,2,3 或 1-3，默认只下载第 1 P",
    )
    parser.add_argument(
        "--save-metadata",
        action=argparse.BooleanOptionalAction,
        default=_bool_setting("save_metadata", "BILI_SAVE_METADATA", False),
        help="下载视频时保存 .info.json 元数据",
    )
    parser.add_argument(
        "--save-cover",
        action=argparse.BooleanOptionalAction,
        default=_bool_setting("save_cover", "BILI_SAVE_COVER", False),
        help="下载视频时保存封面图",
    )
    parser.add_argument(
        "--save-danmaku",
        action=argparse.BooleanOptionalAction,
        default=_bool_setting("save_danmaku", "BILI_SAVE_DANMAKU", False),
        help="下载视频时保存同名弹幕 XML（默认不下载）",
    )
    parser.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=_bool_setting("progress", "BILI_PROGRESS", True),
        help="显示下载进度",
    )
    parser.add_argument(
        "--shard-workers",
        type=int,
        default=_int_setting("shard_workers", "BILI_SHARD_WORKERS", 8),
        help="大文件分片下载并发数，1 表示关闭分片，默认 8",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_sub(name: str, **kwargs) -> argparse.ArgumentParser:
        p = sub.add_parser(name, **kwargs)
        _add_shared_options(p)
        return p

    add_sub("login", help="扫码登录，Cookie 保存到本地文件")
    add_sub("account", help="检查 Cookie 并输出当前登录账号")

    p = add_sub("followings", help="列出当前账号关注的 UP 主")
    p.add_argument("--limit", type=int, default=0, help="最多返回条数，0 不限制（默认 0）")

    p = add_sub("up", help="查询 UP 主信息，可选查询其投稿视频")
    p.add_argument("mid", type=int, help="UP 主 UID")
    p.add_argument("keyword", nargs="?", default="", help="按关键词搜索投稿视频")
    p.add_argument("--all", action="store_true", help="不过滤关键词，列出全部投稿")
    p.add_argument(
        "--range",
        dest="range_",
        default="",
        help="配合 --all 指定序号范围，如 20 或 20-100",
    )
    p.add_argument("--download", action="store_true", help="下载查到的视频到本地")

    p = add_sub("search", help="按关键词搜索 B 站视频")
    p.add_argument("keyword", help="搜索关键词")
    p.add_argument(
        "--order",
        choices=("totalrank", "click", "pubdate", "dm", "stow"),
        default="totalrank",
        help="排序：totalrank 综合、click 播放、pubdate 最新、dm 弹幕、stow 收藏",
    )
    p.add_argument("--limit", type=int, default=20, help="最多返回条数，0 不限制（默认 20）")
    p.add_argument("--download", action="store_true", help="下载搜索结果视频到本地")

    p = add_sub("search-up", help="按关键词搜索 UP 主")
    p.add_argument("keyword")
    p.add_argument("--limit", type=int, default=20, help="最多返回条数，0 不限制（默认 20）")

    p = add_sub("dynamics", help="获取 UP 主的视频与图文动态")
    p.add_argument("uids", nargs="+", type=int, help="UP 主 UID，可传多个")
    p.add_argument("--all", action="store_true", help="翻页获取全部动态，默认只取最近一页")
    p.add_argument(
        "--type",
        choices=("all", "video", "image"),
        default="all",
        help="筛选动态类型，默认 all",
    )
    p.add_argument(
        "--max-duration",
        type=float,
        default=0,
        help="过滤超过该分钟数的视频动态，0 不限制",
    )
    p.add_argument("--limit", type=int, default=0, help="每个 UP 最多返回的条数，0 不限制")
    p.add_argument("--download", action="store_true", help="下载筛选后的视频与图文到本地")

    p = add_sub("bv", help="按 BV 号查询视频信息与状态")
    p.add_argument("bvid")

    p = add_sub("bv-info", aliases=["bv_info"], help="查询 BV 号视频信息与状态")
    p.add_argument("bvid")

    p = add_sub("up-info", aliases=["up_info"], help="查询 UP 主信息")
    p.add_argument("mid", type=int)

    p = add_sub("download", help="下载指定 BV 视频到本地")
    p.add_argument("target", nargs="*", help="BV 号、视频链接或 b23 短链")
    p.add_argument("--retry-failed", action="store_true", help="重试上次记录的失败下载任务")

    p = add_sub("folders", help="列出自己创建的收藏夹")

    p = add_sub("fav-info", aliases=["fav_info"], help="查询指定收藏夹的基本信息")
    p.add_argument("name", help="收藏夹名称")

    p = add_sub("fav", help="查询自己收藏夹内的视频")
    p.add_argument("name", help="收藏夹名称")
    p.add_argument("--delete", action="store_true", help="查询后从收藏夹中删除查出的视频")
    p.add_argument("--download", action="store_true", help="下载视频到本地（先下载再删除）")
    _add_filter_options(p)

    p = add_sub("collection", help="按 id 查询合集或收藏夹内的视频")
    p.add_argument("id", help="合集 / 收藏夹 id，可带 collect 前缀")
    p.add_argument("--download", action="store_true", help="下载查到的视频到本地")
    _add_filter_options(p)

    add_sub("collected", help="查询自己收藏的收藏夹与合集")

    p = add_sub("author", help="查询指定 UP 创建的收藏夹与合集")
    p.add_argument("mid", type=int)

    p = add_sub("config", help="查看或修改本地持久化配置")
    p.add_argument("action", choices=("show", "get", "set", "unset", "path"))
    p.add_argument("key", nargs="?", help=f"配置项：{', '.join(CONFIG_KEYS)}")
    p.add_argument("value", nargs="?", help="配置值")
    return parser


# -----------------------------
# 命令实现
# -----------------------------
def cmd_login(args) -> dict:
    def show_qr(url: str) -> None:
        try:
            import qrcode
        except ImportError:
            qrcode = None
        if qrcode is not None:
            qr = qrcode.QRCode(border=1)
            qr.add_data(url)
            qr.make(fit=True)
            qr.print_ascii(invert=True)
        print("请使用 B 站手机客户端扫码登录")
        print(f"二维码内容：{url}")

    with BiliClient("") as client:
        cookie = client.qr_login(show_qr)
    path = save_cookie(cookie)
    with BiliClient(cookie) as client:
        acc = client.account()
    return {"cookie_file": str(path), "mid": acc["mid"], "uname": acc["uname"]}


def cmd_account(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.account()


def cmd_followings(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.followings(args.limit)


def cmd_up(args) -> dict:
    if args.all and args.keyword:
        raise ValueError("--all 与关键词不能同时使用")
    if args.range_ and not args.all:
        raise ValueError("--range 需配合 --all 使用")
    if args.download and not (args.all or args.keyword):
        raise ValueError("--download 需要配合关键词或 --all 使用")
    start, end = parse_range(args.range_) if args.all else (1, 0)
    with BiliClient(args.cookie) as client:
        info = client.up_info(args.mid)
        if args.all:
            videos = client.search_up_videos(args.mid, "", start, end)
        elif args.keyword:
            videos = client.search_up_videos(args.mid, args.keyword)
        else:
            videos = []
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(videos, subject=info["name"] or str(args.mid))
                mark_failures(args, downloader)
    return {"up": info, "videos": videos}


def cmd_search(args) -> list[dict]:
    with BiliClient(args.cookie) as client:
        videos = client.search_videos(args.keyword, order=args.order, limit=args.limit)
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(videos)
                mark_failures(args, downloader)
    return videos


def cmd_search_up(args) -> list[dict]:
    with BiliClient(args.cookie) as client:
        return client.search_ups(args.keyword, limit=args.limit)


def cmd_dynamics(args) -> list[dict]:
    items: list[dict] = []
    max_seconds = args.max_duration * 60
    with BiliClient(args.cookie) as client:
        for uid in args.uids:
            selected: list[dict] = []
            for item in client.up_dynamics(uid, all_pages=args.all):
                if args.type != "all" and item["type"] != args.type:
                    continue
                if (
                    item["type"] == "video"
                    and max_seconds > 0
                    and item["duration"] > max_seconds
                ):
                    continue
                selected.append(item)
                if args.limit > 0 and len(selected) >= args.limit:
                    break
            items.extend(selected)
        if args.download:
            with make_downloader(args, client) as downloader:
                for item in items:
                    downloader.download_dynamic(
                        item, subject=item.get("author") or str(item["up_mid"])
                    )
                mark_failures(args, downloader)
    return items


def cmd_bv(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.bv_info(args.bvid.strip())


def cmd_up_info(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.up_info(args.mid)


def cmd_fav_info(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.fav_info(args.name)


def _download_result(bvid: str, paths) -> dict:
    item = {"bvid": bvid}
    if len(paths) == 1:
        item["path"] = str(paths[0])
    else:
        item["paths"] = [str(path) for path in paths]
    return item


def cmd_download(args) -> list[dict]:
    if not args.target and not args.retry_failed:
        raise ValueError("请提供 BV 号/链接，或使用 --retry-failed")
    results: list[dict] = []
    with BiliClient(args.cookie) as client, make_downloader(args, client) as downloader:
        if args.retry_failed:
            for record in downloader.load_failures():
                if record.get("type") == "image":
                    item = record.get("item") or {}
                    try:
                        paths = downloader.download_images(
                            item, subject=record.get("subject", "")
                        )
                    except Exception as exc:
                        downloader.record_failure(
                            title=record.get("title", ""),
                            subject=record.get("subject", ""),
                            error=str(exc),
                            item=item,
                        )
                        print(
                            f"重试失败：{record.get('dynamic_id', '')} {exc}",
                            file=sys.stderr,
                        )
                        continue
                    downloader.clear_failure(
                        dynamic_id=str(record.get("dynamic_id") or "")
                    )
                    results.append(
                        {
                            "type": "image",
                            "dynamic_id": record.get("dynamic_id", ""),
                            "paths": [str(path) for path in paths],
                        }
                    )
                else:
                    bvid = str(record.get("bvid") or "")
                    try:
                        paths = downloader.download_parts(
                            bvid,
                            title=record.get("title", ""),
                            subject=record.get("subject", ""),
                            parts=record.get("parts"),
                        )
                    except Exception as exc:
                        print(f"重试失败：{bvid} {exc}", file=sys.stderr)
                        continue
                    results.append(_download_result(bvid, paths))
        for target in args.target:
            try:
                bvid = downloader.resolve_bvid(target)
                paths = downloader.download_parts(bvid)
                results.append(_download_result(bvid, paths))
            except (BiliError, ValueError) as exc:
                print(f"下载失败：{target} {exc}", file=sys.stderr)
                args.had_failures = True
        mark_failures(args, downloader)
    return results


def cmd_folders(args) -> list[dict]:
    with BiliClient(args.cookie) as client:
        return client.fav_folders()


def cmd_fav(args) -> dict:
    with BiliClient(args.cookie) as client:
        result = client.folder_videos(args.name)
        videos = apply_video_filters(result["videos"], args)
        result["videos"] = videos
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(
                    videos, subject=result["title"] or args.name
                )
                mark_failures(args, downloader)
        if args.delete:
            rids = [v["aid"] for v in videos if v["aid"]]
            if rids:
                client.delete_folder_items(result["id"], rids)
            result["deleted"] = len(rids)
    return result


def cmd_collection(args) -> dict:
    raw = args.id.strip()
    target = raw[len("collect") :] if raw.startswith("collect") else raw
    if not target.isdigit():
        raise ValueError(f"无效的收藏夹/合集 id：{args.id}")
    with BiliClient(args.cookie) as client:
        result = client.collection_videos(int(target))
        videos = apply_video_filters(result["videos"], args)
        result["videos"] = videos
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(
                    videos, subject=result["title"] or str(result["id"])
                )
                mark_failures(args, downloader)
    return result


def cmd_collected(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.collected_folders()


def cmd_author(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.up_collections(args.mid)


def cmd_config(args) -> dict:
    path = str(config_file_path())
    if args.action == "show":
        return {"path": path, "config": load_config()}
    if args.action == "path":
        return {"path": path}
    if not args.key:
        raise ValueError(f"config {args.action} 需要指定配置项")
    if args.action == "get":
        if args.key not in CONFIG_KEYS:
            raise ValueError(
                f"未知配置项：{args.key}；可选：{', '.join(CONFIG_KEYS)}"
            )
        return {"key": args.key, "value": load_config().get(args.key), "path": path}
    if args.action == "set":
        if args.value is None:
            raise ValueError("config set 需要同时指定 key 和 value")
        _, value = set_config_value(args.key, args.value)
        return {"key": args.key, "value": value, "path": path}
    if args.action == "unset":
        unset_config_value(args.key)
        return {"key": args.key, "unset": True, "path": path}
    raise ValueError(f"未知操作：{args.action}")


# -----------------------------
# 文本输出
# -----------------------------
def render_login(data: dict, args) -> None:
    print(f"登录成功：{data['uname']}（UID {data['mid']}）")
    print(f"Cookie 已保存到：{data['cookie_file']}")


def render_account(data: dict, args) -> None:
    print(f"登录账号：{data['uname']}（UID {data['mid']}）")


def render_followings(data: dict, args) -> None:
    users = data["users"]
    print(
        f"账号：{data['uname']}（mid={data['mid']}） "
        f"关注 UP 主：共 {data['total']} 个，列出 {len(users)} 个"
    )
    for idx, user in enumerate(users, 1):
        print(f"{idx}. {user['uname']}（UID {user['mid']}）")
        print(f"   头像：{user['face']}")
        if user.get("sign"):
            print(f"   签名：{user['sign']}")


def _print_up_info(info: dict) -> None:
    print(f"UID        : {info['mid']}")
    print(f"昵称       : {info['name']}")
    print(f"性别       : {info['sex']}")
    print(f"等级       : {info['level']}")
    print(f"签名       : {info['sign']}")
    print(f"认证       : {info['official']}")
    print(f"粉丝数     : {info['fans']}")
    print(f"投稿数     : {info['videos']}")
    print(f"专栏数     : {info['articles']}")
    print(f"获赞数     : {info['likes']}")
    print(f"头像       : {info['face']}")
    live = info["live"]
    if live:
        print(f"直播间号   : {live['room_id']}")
        print(f"直播间标题 : {live['title']}")
        print(f"直播状态   : {LIVE_STATUS_TEXT.get(live['status'], live['status'])}")
        print(f"直播间地址 : {live['url']}")
    else:
        print("直播间号   : 无（未开通直播间）")


def render_up_info(info: dict, args) -> None:
    _print_up_info(info)


def render_up(data: dict, args) -> None:
    info = data["up"]
    _print_up_info(info)

    if not (args.all or args.keyword):
        return
    videos = data["videos"]
    print()
    if args.all:
        start, end = parse_range(args.range_)
        if end and start > 1:
            print(f"全部视频（第 {start} 到第 {end} 个，实际 {len(videos)} 个）：")
        elif end:
            print(f"全部视频（最多列出 {end} 个，实际 {len(videos)} 个）：")
        else:
            print(f"全部视频（共 {len(videos)} 个）：")
        first_index = start
    else:
        print(f"关键词“{args.keyword}”相关视频（共 {len(videos)} 个）：")
        first_index = 1
    for offset, video in enumerate(videos):
        print(f"{first_index + offset}. {video['title']}")
        print(
            f"   时长：{fmt_duration(video['duration'])}  "
            f"BV号：{video['bvid']}  发布时间：{fmt_time(video['pubtime'])}"
        )


def render_search_videos(videos: list[dict], args) -> None:
    print(f"关键词“{args.keyword}”搜索结果（共 {len(videos)} 个）：")
    for idx, video in enumerate(videos, 1):
        print(f"{idx}. {video['title']}")
        print(
            f"   BV号：{video['bvid']}  UP：{video['author']}"
            f"（mid={video['author_mid']}）"
        )
        print(
            f"   时长：{fmt_duration(video['duration'])}  播放：{video['play']}"
            f"  弹幕：{video['danmaku']}  收藏：{video['favorites']}"
            f"  发布：{fmt_time(video['pubtime'])}"
        )
        if video.get("desc"):
            print(f"   简介：{video['desc'][:80]}")
        if video.get("path"):
            print(f"   已保存：{video['path']}")


def render_search_up(users: list[dict], args) -> None:
    print(f"搜索 UP 主“{args.keyword}”结果（共 {len(users)} 个）：")
    for idx, user in enumerate(users, 1):
        print(f"{idx}. {user['uname']}")
        print(
            f"   UID：{user['mid']}  粉丝数：{user['fans']}"
            f"  投稿数：{user['videos']}"
        )
        print(f"   头像：{user['face']}")


def render_dynamics(items: list[dict], args) -> None:
    if not items:
        print("未获取到符合条件的动态")
        return
    groups: dict[int, list[dict]] = {}
    for item in items:
        groups.setdefault(item["up_mid"], []).append(item)
    for group_index, (uid, group) in enumerate(groups.items()):
        author = group[0]["author"]
        print(f"== UP {uid} {author}（{len(group)} 条）==")
        for idx, item in enumerate(group, 1):
            time_text = fmt_time(item["pubtime"])
            if item["type"] == "video":
                print(
                    f"{idx}. [{time_text}] 视频：{item['title']}  "
                    f"{item['bv']}  时长 {fmt_duration(item['duration'])}"
                )
            else:
                print(
                    f"{idx}. [{time_text}] 图文：{item['title']}"
                    f"（{len(item['pics'])} 张）"
                )
                for url in item["pics"]:
                    print(f"   {url}")
            if item.get("error"):
                print(f"   下载失败：{item['error']}")
        if group_index < len(groups) - 1:
            print()


def render_bv(data: dict, args) -> None:
    print(f"BV         : {data.get('bvid', '')}")
    if data.get("available") is False:
        print(f"状态       : {data.get('status', 'unavailable')}")
        print(f"状态码     : {data.get('status_code', '')}")
        print(f"说明       : {data.get('status_message') or data.get('message', '')}")
        return
    print(f"状态       : {data.get('status_message', '正常')}")
    print(f"AID        : {data['aid']}")
    print(f"标题       : {data['title']}")
    print(f"UP         : {data['author']}（mid={data['author_mid']}）")
    print(f"分区       : {data.get('tname', '')}（tid={data.get('tid', 0)}）")
    print(f"时长       : {fmt_duration(data['duration'])}")
    print(f"发布时间   : {fmt_time(data['pubtime'])}")
    stat = data.get("stat") or {}
    print(
        f"数据       : 播放={stat.get('view', 0)} 弹幕={stat.get('danmaku', 0)} "
        f"点赞={stat.get('like', 0)} 投币={stat.get('coin', 0)} "
        f"收藏={stat.get('favorite', 0)} 分享={stat.get('share', 0)} "
        f"评论={stat.get('reply', 0)}"
    )
    print(f"封面       : {data['cover']}")
    print(f"简介       : {data['desc']}")
    pages = data.get("pages") or []
    if len(pages) > 1:
        print(f"分P数      : {len(pages)}")
        for page in pages:
            print(
                f"   P{page['page']:02d}  {page['title'] or '未命名'}"
                f"（{fmt_duration(page['duration'])}）"
            )


def render_fav_info(data: dict, args) -> None:
    print(f"收藏夹     : {data.get('title', '')}")
    print(f"ID         : {data.get('id', '')}")
    print(f"创建者     : {data.get('owner', '')}（mid={data.get('owner_mid', 0)}）")
    print(f"视频数     : {data.get('count', 0)}")
    if data.get("created_at"):
        print(f"创建时间   : {fmt_time(data['created_at'])}")
    if data.get("cover"):
        print(f"封面       : {data['cover']}")


def render_download(results: list[dict], args) -> None:
    for item in results:
        if item.get("paths"):
            label = item.get("bvid") or item.get("dynamic_id") or ""
            for path in item["paths"]:
                print(f"{label} -> {path}")
        else:
            print(f"{item.get('bvid', '')} -> {item.get('path', '')}")


def render_folders(folders: list[dict], args) -> None:
    print(f"共 {len(folders)} 个收藏夹：")
    for idx, item in enumerate(folders, 1):
        print(f"{idx}. id={item['id']}  标题={item['title']}  视频数={item['count']}")


def render_videos(result: dict, args) -> None:
    source_name = "合集" if result["source"] == "season" else "收藏夹"
    print(
        f"== {source_name}《{result['title']}》 id={result['id']} "
        f"共 {len(result['videos'])} 个视频 =="
    )
    if result["source"] == "season":
        if result.get("owner_mid"):
            print(f"合集创建者 mid：{result['owner_mid']}")
    elif result.get("owner"):
        print(f"创建者：{result['owner']}")
    for idx, video in enumerate(result["videos"], 1):
        line = (
            f"{idx}. {video['bvid']}  aid={video['aid']}  {video['title']}  "
            f"时长={fmt_duration(video['duration'])}  "
            f"发布={fmt_time(video['pubtime'])}"
        )
        if video.get("author"):
            line += f"  UP={video['author']}"
        print(line)
        if video.get("path"):
            print(f"   已保存：{video['path']}")
        elif video.get("paths"):
            for path in video["paths"]:
                print(f"   已保存：{path}")
        if video.get("error"):
            print(f"   下载失败：{video['error']}")
    if result.get("deleted") is not None:
        print(f"已从收藏夹删除 {result['deleted']} 个视频")


def render_collected(data: dict, args) -> None:
    print(f"账号：{data['uname']}（mid={data['mid']}）")
    for kind, name in (
        ("collected", "收藏的收藏夹"),
        ("collected_season", "收藏的合集"),
    ):
        group = [it for it in data["items"] if it["kind"] == kind]
        if kind == "collected_season" and not group:
            continue
        print(f"\n== {name}（{len(group)} 个）==")
        for it in group:
            line = (
                f"id={it['id']}  标题={it['title']}  视频数={it['count']}  "
                f"创建者={it['owner'] or data['uname']}（mid={it['owner_mid']}）"
            )
            if it["created_at"]:
                line += f"  创建时间={fmt_time(it['created_at'])}"
            print(line)


def render_author(data: dict, args) -> None:
    print(f"UP：{data['author'] or '未知'}（mid={data['mid']}）")
    print(f"\n== 创建的收藏夹（{len(data['folders'])} 个）==")
    for it in data["folders"]:
        print(
            f"id={it['id']}  标题={it['title']}  视频数={it['count']}"
        )
    print(f"\n== 创建的合集（{len(data['seasons'])} 个）==")
    for it in data["seasons"]:
        line = f"id={it['id']}  标题={it['title']}  视频数={it['count']}"
        if it["created_at"]:
            line += f"  创建时间={fmt_time(it['created_at'])}"
        print(line)


def render_config(data: dict, args) -> None:
    if "config" in data:
        print(f"配置文件：{data['path']}")
        config = data["config"]
        if not config:
            print("（空）")
        for key, value in config.items():
            print(f"{key} = {value}")
    elif data.get("unset"):
        print(f"已删除配置项：{data['key']}（{data['path']}）")
    elif "value" in data:
        print(f"{data['key']} = {data['value']}")
    else:
        print(data["path"])


_COMMANDS = {
    "login": (cmd_login, render_login),
    "account": (cmd_account, render_account),
    "followings": (cmd_followings, render_followings),
    "up": (cmd_up, render_up),
    "up-info": (cmd_up_info, render_up_info),
    "up_info": (cmd_up_info, render_up_info),
    "search": (cmd_search, render_search_videos),
    "search-up": (cmd_search_up, render_search_up),
    "dynamics": (cmd_dynamics, render_dynamics),
    "bv": (cmd_bv, render_bv),
    "bv-info": (cmd_bv, render_bv),
    "bv_info": (cmd_bv, render_bv),
    "download": (cmd_download, render_download),
    "folders": (cmd_folders, render_folders),
    "fav-info": (cmd_fav_info, render_fav_info),
    "fav_info": (cmd_fav_info, render_fav_info),
    "fav": (cmd_fav, render_videos),
    "collection": (cmd_collection, render_videos),
    "collected": (cmd_collected, render_collected),
    "author": (cmd_author, render_author),
    "config": (cmd_config, render_config),
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler, renderer = _COMMANDS[args.command]
    try:
        data = handler(args)
    except (BiliError, httpx.HTTPError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        renderer(data, args)
    return 1 if getattr(args, "had_failures", False) else 0


if __name__ == "__main__":
    raise SystemExit(main())
