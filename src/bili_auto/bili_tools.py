#!/usr/bin/env python3
"""
B 站常用功能单文件脚本（完全独立，不依赖本项目其他模块）。

包含四个功能：
    login     终端扫码登录，Cookie 保存到与脚本同目录的 bili_cookie.txt
    dynamic   查看指定 UP 主的视频动态
    fav       查看自己的收藏夹（不带 --folder 时列出全部自建收藏夹）
    download  下载指定 BV 视频（DASH 自动合并音视频，durl 分段自动拼接）

第三方依赖：httpx、qrcode、tqdm；下载另需系统安装 ffmpeg。

用法示例：
    python bili_tools.py login
    python bili_tools.py dynamic 123456 --count 10
    python bili_tools.py dynamic 123456 --search 教程|合集 --json
    python bili_tools.py fav
    python bili_tools.py fav --folder 默认收藏夹
    python bili_tools.py download BV1xx411c7mD
    python bili_tools.py download https://b23.tv/xxxxxxx
"""

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path

import httpx
import qrcode
from tqdm import tqdm

# -----------------------------
# 基础配置
# -----------------------------
# Cookie 固定保存在脚本同目录，无论从哪个工作目录运行都能读到同一份登录态
SCRIPT_DIR = Path(__file__).resolve().parent
COOKIE_FILE = SCRIPT_DIR / "bili_cookie.txt"

# 视频输出目录，可用环境变量 DOWNLOAD_DIR 覆盖，默认是当前工作目录下的 downloads
DOWNLOAD_DIR = Path(os.getenv("DOWNLOAD_DIR", "./downloads"))

BASE_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://www.bilibili.com",
}
AUTH_HEADERS = {
    **BASE_HEADERS,
    "Origin": "https://www.bilibili.com",
}

# API 请求超时：限制 read 时间，避免接口 hang 住
API_TIMEOUT = httpx.Timeout(30.0, connect=10.0, read=60.0)
# 下载超时：read 不设限制，支持几十 GB 的大文件
DOWNLOAD_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=30.0)

# 登录轮询：每 2 秒查询一次扫码状态，最多 120 次（约 4 分钟）
LOGIN_POLL_INTERVAL = 2
LOGIN_MAX_POLLS = 120

# 单个媒体文件下载失败后的重试次数
MAX_DOWNLOAD_RETRIES = 5
# 外层重试：download_file 重试耗尽后，重新请求 playurl 换取新的 CDN 地址再试
MAX_PLAY_URL_RETRIES = 3
# playurl 触发风控（错误码 87008）时的指数退避参数
PLAYURL_BACKOFF_BASE = 8
PLAYURL_MAX_DELAY = 120


# -----------------------------
# 通用工具函数
# -----------------------------
async def fetch_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict | None = None,
) -> dict:
    """发送 GET 请求并解析 JSON。

    Args:
        client: 共享的 httpx 异步客户端。
        url: 请求地址。
        params: URL 查询参数。

    Returns:
        解析后的 JSON 字典。

    Raises:
        httpx.HTTPStatusError: HTTP 状态码非 2xx 时抛出。
    """
    response = await client.get(url, params=params)
    response.raise_for_status()
    return response.json()


async def get_wbi_key(client: httpx.AsyncClient) -> str:
    """获取 WBI 签名所需的 img_key + sub_key。

    B 站部分接口要求带 w_rid / wts 签名参数，密钥来自 nav 接口返回的
    两张图片地址（取文件名即可）。

    Args:
        client: 共享的 httpx 异步客户端。

    Returns:
        img_key 与 sub_key 拼接后的字符串。
    """
    resp = await client.get("https://api.bilibili.com/x/web-interface/nav")
    data = resp.json()
    img_url = data["data"]["wbi_img"]["img_url"]
    sub_url = data["data"]["wbi_img"]["sub_url"]

    img_key = img_url.split("/")[-1].split(".")[0]
    sub_key = sub_url.split("/")[-1].split(".")[0]
    return img_key + sub_key


def wbi_sign(params: dict, wbi_key: str) -> dict:
    """对请求参数做 WBI 签名（原地修改并返回）。

    流程：加时间戳 wts → 参数按 key 排序拼接 → 拼上密钥算 MD5 → 写入 w_rid。

    Args:
        params: 待签名的参数字典（会被原地修改）。
        wbi_key: get_wbi_key() 返回的密钥。

    Returns:
        同一个参数字典（已带上 wts / w_rid）。
    """
    params["wts"] = int(time.time())
    sorted_params = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    md5 = hashlib.md5()
    md5.update((sorted_params + wbi_key).encode("utf-8"))
    params["w_rid"] = md5.hexdigest()
    return params


def cookies_to_string(cookies: httpx.Cookies) -> str:
    """把 httpx 的 cookie 容器序列化成请求头格式的字符串。

    httpx 在同名 cookie 存在于不同 domain/path 时直接按名称读取会抛异常，
    这里遍历底层 cookie jar，按名称只保留最后一个值。

    Args:
        cookies: httpx 客户端上的 cookies 属性。

    Returns:
        "key1=val1; key2=val2" 形式的字符串。
    """
    cookie_map: dict[str, str] = {}
    for cookie in cookies.jar:
        if cookie.value is not None:
            cookie_map[cookie.name] = cookie.value
    return "; ".join(f"{key}={value}" for key, value in cookie_map.items())


def sanitize_title(text: str) -> str:
    """把标题/作者名转成安全文件名。

    非字母数字与中文的字符替换为下划线，去掉首尾下划线并合并连续下划线。

    Args:
        text: 原始文本。

    Returns:
        安全文件名，无法得到有效字符时返回 "unknown"。
    """
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]", "_", text)
    cleaned = cleaned.strip("_")
    cleaned = re.sub(r"_+", "_", cleaned)
    return cleaned or "unknown"


async def extract_bvid(url: str) -> str | None:
    """从 BV 号、完整链接或 b23 短链中提取 BV 号。

    Args:
        url: 用户输入的字符串。

    Returns:
        形如 "BV1xx411c7mD" 的 BV 号，未匹配到返回 None。
    """
    if "b23.tv" in url:
        async with httpx.AsyncClient(
            headers=BASE_HEADERS,
            follow_redirects=True,
            timeout=API_TIMEOUT,
        ) as client:
            resp = await client.get(url)
        url = str(resp.url)

    match = re.search(r"BV([a-zA-Z0-9]{10})", url)
    return "BV" + match.group(1) if match else None


def parse_duration_text(duration_text: str) -> int:
    """把 "mm:ss" 或 "hh:mm:ss" 格式的时长转成整秒数。

    Args:
        duration_text: B 站动态接口返回的时长文本。

    Returns:
        整秒数，解析失败返回 0。
    """
    try:
        parts = duration_text.strip().split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        return 0
    except (ValueError, AttributeError):
        return 0


def get_stream_url(stream: dict) -> str | None:
    """兼容 B 站字段大小写差异，取出流的下载地址。"""
    return stream.get("baseUrl") or stream.get("base_url")


def select_best_video_stream(videos: list[dict]) -> dict:
    """按清晰度 ID、分辨率、码率挑出最高可用的视频流。"""
    return max(
        videos,
        key=lambda item: (
            int(item.get("id", 0)),
            int(item.get("height", 0)),
            int(item.get("bandwidth", 0)),
        ),
    )


def select_best_audio_stream(audios: list[dict]) -> dict:
    """按码率挑出最高可用的音频流。"""
    return max(audios, key=lambda item: int(item.get("bandwidth", 0)))


# -----------------------------
# Cookie 本地读写
# -----------------------------
def save_cookie(cookie: str) -> None:
    """把 Cookie 字符串写入脚本同目录的 bili_cookie.txt。"""
    COOKIE_FILE.write_text(cookie, encoding="utf-8")


def load_cookie() -> str | None:
    """读取本地保存的 Cookie，不存在或为空时返回 None。"""
    if not COOKIE_FILE.exists():
        return None
    cookie = COOKIE_FILE.read_text(encoding="utf-8").strip()
    return cookie or None


def require_cookie() -> str | None:
    """取 Cookie，未登录时打印统一提示并返回 None。"""
    cookie = load_cookie()
    if not cookie:
        print("未找到登录 Cookie，请先运行：python bili_tools.py login")
    return cookie


# -----------------------------
# 功能一：登录
# -----------------------------
async def login() -> None:
    """终端二维码登录，成功后把 Cookie 保存到本地文件。"""
    async with httpx.AsyncClient(
        headers=AUTH_HEADERS,
        follow_redirects=True,
        timeout=API_TIMEOUT,
    ) as client:
        resp = await fetch_json(
            client,
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
        )

    if resp.get("code") != 0:
        print(f"获取二维码失败：{resp}")
        return

    qrcode_url = resp["data"]["url"]
    qrcode_key = resp["data"]["qrcode_key"]

    # 直接在终端打印二维码，无需打开浏览器
    qr = qrcode.QRCode(border=1)
    qr.add_data(qrcode_url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)

    print("请使用 B 站手机客户端扫码登录")
    print(f"二维码内容：{qrcode_url}")
    print(f"最长等待 {LOGIN_MAX_POLLS * LOGIN_POLL_INTERVAL} 秒\n")

    poll_url = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
    last_code: int | None = None

    for _ in range(LOGIN_MAX_POLLS):
        async with httpx.AsyncClient(
            headers=AUTH_HEADERS,
            follow_redirects=True,
            timeout=API_TIMEOUT,
        ) as client:
            try:
                data = await fetch_json(
                    client, poll_url, params={"qrcode_key": qrcode_key}
                )
            except Exception as exc:
                # 网络抖动时打印一次并继续下一轮，不中断登录
                print(f"轮询异常，稍后重试：{exc}")
                await asyncio.sleep(LOGIN_POLL_INTERVAL)
                continue

        poll_code = data.get("data", {}).get("code")

        if poll_code != last_code:
            # 只在状态变化时提示，避免每 2 秒重复刷屏
            if poll_code in (-2, 86101):
                print("等待扫码...")
            elif poll_code in (-4, 86090):
                print("已扫码，请在手机上确认")
            last_code = poll_code

        if poll_code == 0:
            # 轮询结果为成功时，再请求一次跳转地址拿到 Set-Cookie
            login_url = data["data"]["url"]
            async with httpx.AsyncClient(
                headers=AUTH_HEADERS,
                follow_redirects=True,
                timeout=API_TIMEOUT,
            ) as client:
                await client.get(login_url)
                cookie_str = cookies_to_string(client.cookies)

            save_cookie(cookie_str)
            print(f"\n登录成功，Cookie 已保存到：{COOKIE_FILE}")
            return

        if poll_code in (-5, 86038):
            print("\n二维码已过期，请重新运行 login 获取新二维码")
            return

        await asyncio.sleep(LOGIN_POLL_INTERVAL)

    print("\n等待超时，请重新运行 login 获取新的二维码")


# -----------------------------
# 功能二：查看指定 UP 主视频动态
# -----------------------------
async def fetch_up_dynamics(uid: int, cookie: str, max_count: int = 0) -> list[dict]:
    """获取指定 UP 主的视频动态（自动翻页，只保留视频类动态）。

    Args:
        uid: UP 主的 B 站 UID。
        cookie: 登录 Cookie。
        max_count: 最多返回多少条，0 表示不限制。

    Returns:
        动态列表，每条包含 dynamic_id、title、bv、cover、desc、pubtime、duration。
    """
    headers = {
        "Cookie": cookie,
        "User-Agent": "Mozilla/5.0",
        "Referer": f"https://space.bilibili.com/{uid}/dynamic",
        "Origin": "https://www.bilibili.com",
    }

    results: list[dict] = []
    offset = ""

    async with httpx.AsyncClient(headers=headers, timeout=10) as client:
        wbi_key = await get_wbi_key(client)

        while True:
            params = wbi_sign({"host_mid": uid, "offset": offset}, wbi_key)
            data = await fetch_json(
                client,
                "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
                params=params,
            )

            if data.get("code") != 0:
                print(f"获取动态失败：{data}")
                break

            items = data["data"]["items"]
            if not items:
                break

            for item in items:
                # 只保留视频类动态（DYNAMIC_TYPE_AV），转发/图文/专栏全部跳过
                if item["type"] != "DYNAMIC_TYPE_AV":
                    continue

                archive = item["modules"]["module_dynamic"]["major"]["archive"]
                results.append(
                    {
                        "dynamic_id": item["id_str"],
                        "title": archive["title"],
                        "bv": archive["bvid"],
                        "cover": archive["cover"],
                        "desc": archive.get("desc", ""),
                        "pubtime": item["modules"]["module_author"]["pub_ts"],
                        "duration": parse_duration_text(
                            archive.get("duration_text", "")
                        ),
                    }
                )

                if max_count > 0 and len(results) >= max_count:
                    break

            if max_count > 0 and len(results) >= max_count:
                break

            offset = data["data"]["offset"]
            if not offset:
                break

    return results


async def run_dynamic(uid: int, count: int, search: str | None, as_json: bool) -> None:
    """查询并打印指定 UP 主的视频动态。

    Args:
        uid: UP 主的 B 站 UID。
        count: 最多获取多少条，0 表示全部。
        search: 标题关键字，多个用 "|" 分隔，None 表示不过滤。
        as_json: 是否以 JSON 输出。
    """
    cookie = require_cookie()
    if not cookie:
        return

    items = await fetch_up_dynamics(uid, cookie, max_count=count)

    if search:
        keywords = search.split("|")
        items = [item for item in items if any(k in item["title"] for k in keywords)]

    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return

    print(f"UID {uid} 共获取 {len(items)} 条视频动态：")
    for idx, item in enumerate(items, 1):
        pubtime = datetime.fromtimestamp(item["pubtime"]).strftime("%Y-%m-%d %H:%M")
        print(
            f"{idx:>3}. [{pubtime}] {item['bv']} "
            f"({item['duration']} 秒) {item['title']}"
        )


# -----------------------------
# 功能三：查看自己的收藏夹
# -----------------------------
async def fetch_my_fav_folders(cookie: str) -> dict:
    """获取当前登录账号的自建收藏夹列表。

    Args:
        cookie: 登录 Cookie。

    Returns:
        {"uid": 用户ID, "uname": 昵称, "folders": [{id, title, media_count}]}；
        获取失败时 uid/uname 为空，folders 为空列表。
    """
    headers = {"Cookie": cookie, **BASE_HEADERS}

    async with httpx.AsyncClient(headers=headers, timeout=API_TIMEOUT) as client:
        nav = await fetch_json(
            client, "https://api.bilibili.com/x/web-interface/nav"
        )
        if nav.get("code") != 0:
            print(f"获取当前账号信息失败：{nav}")
            return {"uid": 0, "uname": "", "folders": []}

        uid = nav["data"]["mid"]
        uname = nav["data"]["uname"]

        resp = await fetch_json(
            client,
            f"https://api.bilibili.com/x/v3/fav/folder/created/list-all?up_mid={uid}",
        )
        if resp.get("code") != 0:
            print(f"获取收藏夹列表失败：{resp}")
            return {"uid": uid, "uname": uname, "folders": []}

        folders = resp["data"]["list"] or []
        return {
            "uid": uid,
            "uname": uname,
            "folders": [
                {
                    "id": folder["id"],
                    "title": folder["title"],
                    "media_count": folder.get("media_count", 0),
                }
                for folder in folders
            ],
        }


async def fetch_fav_videos(cookie: str, folder_name: str) -> list[dict] | None:
    """按名称获取自己某个收藏夹里的全部视频（自动翻页）。

    Args:
        cookie: 登录 Cookie。
        folder_name: 收藏夹名称。

    Returns:
        视频列表 [{bv, rid, title}]；收藏夹不存在时返回 None。
    """
    headers = {"Cookie": cookie, **BASE_HEADERS}

    async with httpx.AsyncClient(headers=headers, timeout=API_TIMEOUT) as client:
        wbi_key = await get_wbi_key(client)

        nav = await fetch_json(
            client, "https://api.bilibili.com/x/web-interface/nav"
        )
        uid = nav["data"]["mid"]

        # 先在自己的自建收藏夹里按名称精确匹配，拿到 media_id
        fav_resp = await fetch_json(
            client,
            f"https://api.bilibili.com/x/v3/fav/folder/created/list-all?up_mid={uid}",
        )
        folders = fav_resp["data"]["list"] or []
        target = next((f for f in folders if f["title"] == folder_name), None)
        if target is None:
            return None

        media_id = target["id"]
        results: list[dict] = []
        page = 1

        while True:
            params = wbi_sign(
                {"media_id": media_id, "pn": page, "ps": 20}, wbi_key
            )
            resp = await fetch_json(
                client,
                "https://api.bilibili.com/x/v3/fav/resource/list",
                params=params,
            )

            if resp.get("code") != 0:
                print(f"获取收藏夹内容失败：{resp}")
                break

            data = resp.get("data") or {}
            medias = data.get("medias") or []
            if not medias:
                break

            for media in medias:
                bv = media.get("bv_id") or media.get("bvid")
                if bv:
                    results.append(
                        {"bv": bv, "rid": media.get("id"), "title": media.get("title")}
                    )

            if not data.get("has_more"):
                break
            page += 1

        return results


async def run_fav(folder_name: str | None, as_json: bool) -> None:
    """列出自己的全部收藏夹，或打印指定收藏夹的视频列表。

    Args:
        folder_name: 收藏夹名称，None 表示列出全部收藏夹。
        as_json: 是否以 JSON 输出。
    """
    cookie = require_cookie()
    if not cookie:
        return

    if not folder_name:
        result = await fetch_my_fav_folders(cookie)
        if as_json:
            print(json.dumps(result["folders"], ensure_ascii=False, indent=2))
            return

        print(
            f"账号 {result['uname']} (UID {result['uid']}) "
            f"共 {len(result['folders'])} 个收藏夹："
        )
        for idx, folder in enumerate(result["folders"], 1):
            print(
                f"{idx:>3}. {folder['title']}  "
                f"media_id={folder['id']}  视频数={folder['media_count']}"
            )
        return

    items = await fetch_fav_videos(cookie, folder_name)
    if items is None:
        print(f"未找到名称为《{folder_name}》的收藏夹")
        return

    if as_json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return

    print(f"收藏夹《{folder_name}》共 {len(items)} 个视频：")
    for idx, item in enumerate(items, 1):
        print(f"{idx:>3}. {item['bv']}  rid={item['rid']}  {item['title']}")


# -----------------------------
# 功能四：下载视频
# -----------------------------
async def download_file(client: httpx.AsyncClient, url: str, dest: Path) -> None:
    """下载单个媒体文件，支持断点续传与失败重试。

    Args:
        client: 共享的 httpx 异步客户端。
        url: 媒体文件地址。
        dest: 本地目标文件路径。

    Raises:
        httpx.TransportError: 重试次数耗尽后抛出。
    """
    for attempt in range(1, MAX_DOWNLOAD_RETRIES + 1):
        # 已存在部分文件时从断点继续
        downloaded = dest.stat().st_size if dest.exists() else 0

        extra_headers = {
            "Range": f"bytes={downloaded}-",
            "Connection": "close",
            "User-Agent": "Mozilla/5.0",
            "Accept": "*/*",
            "Referer": "https://www.bilibili.com",
        }

        try:
            async with client.stream("GET", url, headers=extra_headers) as resp:
                # 416 表示服务端认为已下载完整，直接结束
                if resp.status_code == 416:
                    return

                if resp.status_code in (429, 503):
                    await asyncio.sleep(5)
                    continue

                resp.raise_for_status()

                total = downloaded + int(resp.headers.get("content-length", 0))

                with (
                    dest.open("ab" if downloaded > 0 else "wb") as file_obj,
                    tqdm(
                        total=total,
                        initial=downloaded,
                        unit="B",
                        unit_scale=True,
                        desc=dest.name,
                    ) as progress_bar,
                ):
                    async for chunk in resp.aiter_bytes(chunk_size=16384):
                        if chunk:
                            file_obj.write(chunk)
                            progress_bar.update(len(chunk))

            return

        except httpx.TransportError as exc:
            if attempt == MAX_DOWNLOAD_RETRIES:
                raise

            wait = min(2**attempt, 60)
            print(f"下载中断（第 {attempt}/{MAX_DOWNLOAD_RETRIES} 次），{wait} 秒后续传：{exc}")
            await asyncio.sleep(wait)


async def merge_av(video_file: Path, audio_file: Path, output_file: Path) -> None:
    """调用 ffmpeg 把分离的音视频流合并为 mp4（不重新编码）。

    Raises:
        RuntimeError: ffmpeg 执行失败时抛出。
    """
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i",
        str(video_file),
        "-i",
        str(audio_file),
        "-c",
        "copy",
        str(output_file),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.communicate()
    if process.returncode != 0:
        raise RuntimeError("ffmpeg 合并失败，请确认本机已安装 ffmpeg")


async def merge_durl_segments(segment_files: list[Path], output_file: Path) -> None:
    """用 ffmpeg concat 协议把多段 durl 片段拼成一个 mp4（不重新编码）。

    Args:
        segment_files: 按播放顺序排列的分段文件。
        output_file: 合并后的输出文件。

    Raises:
        RuntimeError: ffmpeg 执行失败时抛出。
    """
    concat_input = "|".join(str(path) for path in segment_files)
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-i",
        f"concat:{concat_input}",
        "-c",
        "copy",
        str(output_file),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await process.communicate()
    if process.returncode != 0:
        raise RuntimeError("ffmpeg 合并 durl 分段失败，请确认本机已安装 ffmpeg")


async def fetch_playurl(
    client: httpx.AsyncClient,
    bvid: str,
    cid: int,
    params: dict | None = None,
) -> dict:
    """请求 playurl 接口，对 87008 风控错误做指数退避重试。

    Args:
        client: 共享的 httpx 异步客户端。
        bvid: 视频 BV 号（仅用于日志提示）。
        cid: 视频分 P 的 cid。
        params: 额外查询参数（例如 fnval）。

    Returns:
        playurl 接口的完整 JSON 响应。

    Raises:
        RuntimeError: 非 87008 错误，或风控重试次数耗尽时抛出。
    """
    base_params = {"bvid": bvid, "cid": cid, "qn": 127, "fourk": 1}
    if params:
        base_params.update(params)

    for attempt in range(1, 6):
        resp = await fetch_json(
            client,
            "https://api.bilibili.com/x/player/playurl",
            params=base_params,
        )

        code = resp.get("code", 0)
        if code == 0:
            return resp

        if code == 87008:
            if attempt == 5:
                raise RuntimeError(f"获取播放地址失败（87008 风控已重试 5 次）：{resp}")

            delay = min(PLAYURL_BACKOFF_BASE * (2 ** (attempt - 1)), PLAYURL_MAX_DELAY)
            # 加随机抖动，避免多个任务同时重试造成再次触发风控
            total_delay = delay + random.uniform(0, delay * 0.3)
            print(f" BV {bvid} 触发 87008 风控，第 {attempt}/5 次重试，等待 {total_delay:.1f} 秒")
            await asyncio.sleep(total_delay)
            continue

        raise RuntimeError(f"获取播放地址失败：{resp}")

    raise RuntimeError("获取播放地址失败：重试次数耗尽")


async def download_bv(bvid: str, cookie: str) -> None:
    """下载指定 BV 视频（只下载第一 P），自动选择最高画质。

    Args:
        bvid: 视频 BV 号。
        cookie: 登录 Cookie。

    Raises:
        RuntimeError: 获取视频信息或播放地址失败时抛出。
    """
    print(f"开始下载 BV: {bvid}")
    headers = {"Cookie": cookie, **BASE_HEADERS}
    is_dash = False
    video_file: Path | None = None
    audio_file: Path | None = None

    async with httpx.AsyncClient(
        headers=headers,
        follow_redirects=True,
        timeout=DOWNLOAD_TIMEOUT,
    ) as client:
        view_resp = await fetch_json(
            client,
            "https://api.bilibili.com/x/web-interface/view",
            params={"bvid": bvid},
        )
        if view_resp.get("code") != 0:
            raise RuntimeError(f"获取视频信息失败：{view_resp}")

        view = view_resp["data"]
        title = view["title"]
        author = view["owner"]["name"]
        cid = view["pages"][0]["cid"]

        # 输出到 DOWNLOAD_DIR/作者名/视频标题.mp4
        video_dir = DOWNLOAD_DIR / sanitize_title(author)
        video_dir.mkdir(parents=True, exist_ok=True)
        output_file = video_dir / f"{sanitize_title(title)}.mp4"

        play_resp = await fetch_playurl(client, bvid, cid, params={"fnval": 16})
        dash = play_resp.get("data", {}).get("dash", {})
        videos = dash.get("video") or []
        audios = dash.get("audio") or []

        if videos and audios:
            # DASH 模式：音视频分离，分别下载后用 ffmpeg 合并
            is_dash = True
            for play_attempt in range(1, MAX_PLAY_URL_RETRIES + 1):
                video_url = get_stream_url(select_best_video_stream(videos))
                audio_url = get_stream_url(select_best_audio_stream(audios))
                if not video_url or not audio_url:
                    raise RuntimeError(f"无法解析 DASH 音视频地址：{play_resp}")

                video_file = video_dir / f"{bvid}_video.m4s"
                audio_file = video_dir / f"{bvid}_audio.m4s"

                try:
                    await download_file(client, video_url, video_file)
                    await download_file(client, audio_url, audio_file)
                    break
                except httpx.TransportError:
                    if play_attempt == MAX_PLAY_URL_RETRIES:
                        raise

                    print(f"BV {bvid} DASH 下载失败（第 {play_attempt}/{MAX_PLAY_URL_RETRIES} 次），重新获取播放地址")
                    # 删除半成品，重新请求 playurl 换 CDN 地址
                    video_file.unlink(missing_ok=True)
                    audio_file.unlink(missing_ok=True)

                    play_resp = await fetch_playurl(
                        client, bvid, cid, params={"fnval": 16}
                    )
                    dash = play_resp.get("data", {}).get("dash", {})
                    videos = dash.get("video") or []
                    audios = dash.get("audio") or []
                    if not videos or not audios:
                        raise RuntimeError("重新获取播放地址后仍无 DASH 流")
        else:
            # durl 回退模式：部分视频没有 DASH 流，只能拿传统 mp4 直链
            # 注意 fnval=16 下 durl 可能只是预览片段，需用 fnval=1 重新请求
            print(f"BV {bvid} 无 DASH 流，切换 durl 模式下载")

            durl_resp = await fetch_playurl(client, bvid, cid, params={"fnval": 1})
            durl_list = durl_resp.get("data", {}).get("durl") or []
            if not durl_list:
                raise RuntimeError("当前视频既无 DASH 流也无 durl 直链")

            if len(durl_list) == 1:
                # 单段直链：下载下来就是完整 mp4
                for play_attempt in range(1, MAX_PLAY_URL_RETRIES + 1):
                    video_url = durl_list[0].get("url")
                    if not video_url:
                        raise RuntimeError("无法解析 durl 下载地址")
                    try:
                        await download_file(client, video_url, output_file)
                        break
                    except httpx.TransportError:
                        if play_attempt == MAX_PLAY_URL_RETRIES:
                            raise
                        print(f"BV {bvid} durl 下载失败（第 {play_attempt}/{MAX_PLAY_URL_RETRIES} 次），重新获取播放地址")
                        output_file.unlink(missing_ok=True)
                        durl_resp = await fetch_playurl(
                            client, bvid, cid, params={"fnval": 1}
                        )
                        durl_list = durl_resp.get("data", {}).get("durl") or []
                        if not durl_list:
                            raise RuntimeError("重新获取后无 durl 直链")
            else:
                # 多段直链：逐段下载后用 ffmpeg concat 合并
                segment_files: list[Path] = []
                for index, segment in enumerate(durl_list, 1):
                    segment_url = segment.get("url")
                    if not segment_url:
                        print(f"durl 第 {segment.get('order', index)} 段无有效地址，跳过")
                        continue
                    segment_file = video_dir / f"{bvid}_seg_{index:03d}.mp4"
                    await download_file(client, segment_url, segment_file)
                    segment_files.append(segment_file)

                if not segment_files:
                    raise RuntimeError("durl 分段均无有效下载地址")

                await merge_durl_segments(segment_files, output_file)
                for segment_file in segment_files:
                    segment_file.unlink(missing_ok=True)

    # DASH 模式需要在退出 client 上下文后合并，随后清理临时文件
    if is_dash and video_file and audio_file:
        await merge_av(video_file, audio_file, output_file)
        video_file.unlink(missing_ok=True)
        audio_file.unlink(missing_ok=True)

    print(f"下载完成：{output_file}")


async def run_download(target: str) -> None:
    """解析视频地址并下载。

    Args:
        target: BV 号、完整视频链接或 b23 短链。
    """
    cookie = require_cookie()
    if not cookie:
        return

    bvid = await extract_bvid(target)
    if not bvid:
        print(f"无法从输入中解析出 BV 号：{target}")
        return

    await download_bv(bvid, cookie)


# -----------------------------
# 命令行入口
# -----------------------------
def build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器（四个功能对应四个子命令）。"""
    parser = argparse.ArgumentParser(
        description="B 站常用功能单文件脚本：登录 / UP 动态 / 收藏夹 / 下载"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="扫码登录，Cookie 保存到脚本同目录的 bili_cookie.txt")

    p_dynamic = sub.add_parser("dynamic", help="查看指定 UP 主的视频动态")
    p_dynamic.add_argument("uid", type=int, help="UP 主的 B 站 UID")
    p_dynamic.add_argument("--count", type=int, default=0, help="最多获取多少条，0 表示全部")
    p_dynamic.add_argument("--search", default=None, help="标题关键字，多个用 | 分隔")
    p_dynamic.add_argument("--json", action="store_true", help="以 JSON 输出")

    p_fav = sub.add_parser("fav", help="查看自己的收藏夹")
    p_fav.add_argument(
        "--folder",
        default=None,
        help="收藏夹名称；不传则列出自己全部自建收藏夹",
    )
    p_fav.add_argument("--json", action="store_true", help="以 JSON 输出")

    p_download = sub.add_parser("download", help="下载指定 BV 视频")
    p_download.add_argument("target", help="BV 号、完整视频链接或 b23 短链")

    return parser


def main() -> None:
    """根据子命令执行对应功能。"""
    args = build_parser().parse_args()

    if args.command == "login":
        asyncio.run(login())
    elif args.command == "dynamic":
        asyncio.run(run_dynamic(args.uid, args.count, args.search, args.json))
    elif args.command == "fav":
        asyncio.run(run_fav(args.folder, args.json))
    elif args.command == "download":
        asyncio.run(run_download(args.target))


if __name__ == "__main__":
    main()
