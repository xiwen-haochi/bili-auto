#!/usr/bin/env python3
"""Bilibili 命令行工具入口。"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

import httpx

from . import __version__
from .client import BiliClient, BiliError, env_value, save_cookie
from .downloader import Downloader

LIVE_STATUS_TEXT = {0: "未开播", 1: "直播中", 2: "轮播中"}


def make_downloader(args, client: BiliClient) -> Downloader:
    # JSON 模式下进度写 stderr，避免污染 stdout 的 JSON 结果
    log = (lambda msg: print(msg, file=sys.stderr)) if args.json else print
    return Downloader(client, args.out, progress=log)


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
        help="下载保存目录，默认读取环境变量/当前目录 .env 的 BILI_DOWNLOAD_DIR 或 ./downloads",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili",
        description="Bilibili 命令行操作工具",
    )
    parser.add_argument(
        "--cookie",
        default=None,
        help="登录 Cookie，默认读取环境变量/当前目录 .env 的 BILI_COOKIE 或本地登录文件",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    parser.add_argument(
        "--out",
        default=env_value("BILI_DOWNLOAD_DIR", "./downloads"),
        help="下载保存目录，默认读取环境变量/当前目录 .env 的 BILI_DOWNLOAD_DIR 或 ./downloads",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_sub(name: str, **kwargs) -> argparse.ArgumentParser:
        p = sub.add_parser(name, **kwargs)
        _add_shared_options(p)
        return p

    add_sub("login", help="扫码登录，Cookie 保存到本地文件")
    add_sub("account", help="检查 Cookie 并输出当前登录账号")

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

    p = add_sub("bv", help="按 BV 号查询视频信息")
    p.add_argument("bvid")

    p = add_sub("download", help="下载指定 BV 视频到本地")
    p.add_argument("target", nargs="+", help="BV 号、视频链接或 b23 短链")

    p = add_sub("fav", help="查询自己收藏夹内的视频")
    p.add_argument("name", help="收藏夹名称")
    p.add_argument("--delete", action="store_true", help="查询后从收藏夹中删除查出的视频")
    p.add_argument("--download", action="store_true", help="下载视频到本地（先下载再删除）")

    p = add_sub("collection", help="按 id 查询合集或收藏夹内的视频")
    p.add_argument("id", help="合集 / 收藏夹 id，可带 collect 前缀")
    p.add_argument("--download", action="store_true", help="下载查到的视频到本地")

    add_sub("collected", help="查询自己收藏的收藏夹与合集")

    p = add_sub("author", help="查询指定 UP 创建的收藏夹与合集")
    p.add_argument("mid", type=int)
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
    return {"up": info, "videos": videos}


def cmd_search(args) -> list[dict]:
    with BiliClient(args.cookie) as client:
        videos = client.search_videos(args.keyword, order=args.order, limit=args.limit)
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(videos)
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
    return items


def cmd_bv(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.video(args.bvid.strip())


def cmd_download(args) -> list[dict]:
    results: list[dict] = []
    with BiliClient(args.cookie) as client, make_downloader(args, client) as downloader:
        for target in args.target:
            bvid = downloader.resolve_bvid(target)
            path = downloader.download_bvid(bvid)
            results.append({"bvid": bvid, "path": str(path)})
    return results


def cmd_fav(args) -> dict:
    with BiliClient(args.cookie) as client:
        result = client.folder_videos(args.name)
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(
                    result["videos"], subject=result["title"] or args.name
                )
        if args.delete:
            rids = [v["aid"] for v in result["videos"] if v["aid"]]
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
        if args.download:
            with make_downloader(args, client) as downloader:
                downloader.download_videos(
                    result["videos"], subject=result["title"] or str(result["id"])
                )
    return result


def cmd_collected(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.collected_folders()


def cmd_author(args) -> dict:
    with BiliClient(args.cookie) as client:
        return client.up_collections(args.mid)


# -----------------------------
# 文本输出
# -----------------------------
def render_login(data: dict, args) -> None:
    print(f"登录成功：{data['uname']}（UID {data['mid']}）")
    print(f"Cookie 已保存到：{data['cookie_file']}")


def render_account(data: dict, args) -> None:
    print(f"登录账号：{data['uname']}（UID {data['mid']}）")


def render_up(data: dict, args) -> None:
    info = data["up"]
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
        if group_index < len(groups) - 1:
            print()


def render_bv(data: dict, args) -> None:
    print(f"BV         : {data['bvid']}")
    print(f"AID        : {data['aid']}")
    print(f"标题       : {data['title']}")
    print(f"UP         : {data['author']}（mid={data['author_mid']}）")
    print(f"时长       : {fmt_duration(data['duration'])}")
    print(f"发布时间   : {fmt_time(data['pubtime'])}")
    print(f"封面       : {data['cover']}")
    print(f"简介       : {data['desc']}")


def render_download(results: list[dict], args) -> None:
    for item in results:
        print(f"{item['bvid']} -> {item['path']}")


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


_COMMANDS = {
    "login": (cmd_login, render_login),
    "account": (cmd_account, render_account),
    "up": (cmd_up, render_up),
    "search": (cmd_search, render_search_videos),
    "search-up": (cmd_search_up, render_search_up),
    "dynamics": (cmd_dynamics, render_dynamics),
    "bv": (cmd_bv, render_bv),
    "download": (cmd_download, render_download),
    "fav": (cmd_fav, render_videos),
    "collection": (cmd_collection, render_videos),
    "collected": (cmd_collected, render_collected),
    "author": (cmd_author, render_author),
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
