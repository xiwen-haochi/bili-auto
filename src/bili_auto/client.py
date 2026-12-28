#!/usr/bin/env python3
"""Bilibili API 客户端：HTTP 请求、WBI 签名与常用接口封装。"""

from __future__ import annotations

import copy
import html
import math
import random
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from hashlib import md5
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

if TYPE_CHECKING:
    from .config import BiliConfig

API = "https://api.bilibili.com"
LIVE_API = "https://api.live.bilibili.com"
PASSPORT_API = "https://passport.bilibili.com"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bilibili.com/",
}
RETRYABLE_HTTP = frozenset({408, 412, 425, 429, 500, 502, 503, 504})
RETRYABLE_CODES = frozenset({-352, -412, -509, -504, -799})
VIDEO_STATUS_MAP = {
    0: ("normal", "正常"),
    -404: ("not_found", "视频不存在或已失效"),
    -403: ("forbidden", "无权限访问"),
    62002: ("invisible", "稿件不可见"),
    62004: ("reviewing", "稿件审核中"),
    62012: ("up_only", "仅 UP 主自己可见"),
}


def create_http_client(
    headers: dict,
    timeout: httpx.Timeout,
    *,
    follow_redirects: bool = True,
    limits: httpx.Limits | None = None,
    http2: bool = True,
) -> httpx.Client:
    """创建复用连接池的客户端；安装 h2 时优先启用 HTTP/2。"""
    kwargs = {
        "headers": headers,
        "follow_redirects": follow_redirects,
        "timeout": timeout,
        "limits": limits
        or httpx.Limits(max_connections=32, max_keepalive_connections=16),
    }
    if not http2:
        return httpx.Client(**kwargs)
    try:
        return httpx.Client(http2=True, **kwargs)
    except ImportError:
        return httpx.Client(**kwargs)

# WBI 签名固定混淆位序表，见 B 站前端 wbi 实现
_MIXIN_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

NAV_URL = f"{API}/x/web-interface/nav"
CARD_URL = f"{API}/x/web-interface/card"
ACC_INFO_URL = f"{API}/x/space/wbi/acc/info"
SPACE_SEARCH_URL = f"{API}/x/space/wbi/arc/search"
USER_SEARCH_URL = f"{API}/x/web-interface/search/type"
VIEW_URL = f"{API}/x/web-interface/view"
PLAYURL_URL = f"{API}/x/player/playurl"
QR_GENERATE_URL = f"{PASSPORT_API}/x/passport-login/web/qrcode/generate"
QR_POLL_URL = f"{PASSPORT_API}/x/passport-login/web/qrcode/poll"
DYNAMIC_FEED_URL = f"{API}/x/polymer/web-dynamic/v1/feed/space"
CREATED_FOLDERS_URL = f"{API}/x/v3/fav/folder/created/list-all"
COLLECTED_FOLDERS_URL = f"{API}/x/v3/fav/folder/collected/list"
FAV_RESOURCE_URL = f"{API}/x/v3/fav/resource/list"
FAV_DELETE_URL = f"{API}/x/v3/fav/resource/batch-del"
SEASONS_SERIES_LIST_URL = f"{API}/x/polymer/web-space/seasons_series_list"
SEASON_ARCHIVES_URL = f"{API}/x/polymer/web-space/seasons_archives_list"
LIVE_ROOM_URL = f"{LIVE_API}/room/v1/Room/getRoomInfoOld"
FOLLOWINGS_URL = f"{API}/x/relation/followings"
FINGERPRINT_URL = f"{API}/x/frontend/finger/spi"


def _to_int(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _clean_html(text: str) -> str:
    """去掉搜索结果中的关键词高亮标签并还原 HTML 实体。"""
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


def _parse_duration_text(text: str) -> int:
    """把 "mm:ss" 或 "h:mm:ss" 文本转成秒数，无法解析时返回 0。"""
    try:
        seconds = 0
        for part in str(text or "").strip().split(":"):
            seconds = seconds * 60 + int(part)
        return seconds
    except ValueError:
        return 0


def _map_video_info(data: dict, bvid: str) -> dict:
    owner = data.get("owner") or {}
    pages = data.get("pages") or []
    stat = data.get("stat") or {}
    return {
        "bvid": data.get("bvid") or bvid,
        "aid": _to_int(data.get("aid")),
        "cid": _to_int((pages[0] if pages else {}).get("cid")),
        "title": data.get("title", ""),
        "author": owner.get("name", ""),
        "author_mid": _to_int(owner.get("mid")),
        "duration": _to_int(data.get("duration")),
        "pubtime": _to_int(data.get("pubdate") or data.get("ctime")),
        "desc": data.get("desc", ""),
        "cover": data.get("pic", ""),
        "tid": _to_int(data.get("tid")),
        "tname": data.get("tname", ""),
        "copyright": _to_int(data.get("copyright")),
        "state": _to_int(data.get("state")),
        "available": True,
        "status": "normal",
        "status_code": 0,
        "status_message": "正常",
        "stat": {
            "view": _to_int(stat.get("view")),
            "danmaku": _to_int(stat.get("danmaku")),
            "reply": _to_int(stat.get("reply")),
            "favorite": _to_int(stat.get("favorite")),
            "coin": _to_int(stat.get("coin")),
            "share": _to_int(stat.get("share")),
            "like": _to_int(stat.get("like")),
            "dislike": _to_int(stat.get("dislike")),
            "now_rank": _to_int(stat.get("now_rank")),
            "his_rank": _to_int(stat.get("his_rank")),
            "evaluation": stat.get("evaluation", ""),
        },
        "rights": data.get("rights") or {},
        "pages": [
            {
                "page": _to_int(page.get("page") or index + 1),
                "cid": _to_int(page.get("cid")),
                "title": page.get("part") or "",
                "duration": _to_int(page.get("duration")),
            }
            for index, page in enumerate(pages)
        ],
    }


def _unavailable_video_result(bvid: str, code: int, message: str) -> dict:
    status, status_message = VIDEO_STATUS_MAP.get(
        code, ("error", message or f"接口错误 code={code}")
    )
    return {
        "bvid": bvid,
        "available": False,
        "status": status,
        "status_code": code,
        "status_message": status_message,
        "message": message,
    }


def _cookies_to_string(cookies: httpx.Cookies) -> str:
    """把 httpx 的 cookie 容器序列化成请求头格式，同名 cookie 保留最后一个值。"""
    cookie_map: dict[str, str] = {}
    for cookie in cookies.jar:
        if cookie.value is not None:
            cookie_map[cookie.name] = cookie.value
    return "; ".join(f"{key}={value}" for key, value in cookie_map.items())


def _parse_cookies(cookie: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in cookie.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip():
            cookies[key.strip()] = value.strip()
    return cookies


class BiliError(RuntimeError):
    """Bilibili 接口调用失败。"""


class BiliClient:
    PAGE_SIZE = 20
    SEASON_PAGE_SIZE = 30
    SEARCH_PAGE_SIZE = 50
    USER_PAGE_SIZE = 20
    SEARCH_MAX_PAGE = 50
    WBI_TTL = 6 * 3600
    SEARCH_MIN_INTERVAL = 0.2
    CACHE_MAX_SIZE = 128

    def __init__(
        self,
        cookie: str = "",
        *,
        max_retries: int = 3,
        cache_ttl: float = 60.0,
        max_workers: int = 4,
    ) -> None:
        # 包调用方式不读取任何本地文件或环境变量，Cookie 必须由调用方显式传入
        self.cookie = (cookie or "").strip()
        self.max_retries = max(0, max_retries)
        self.cache_ttl = cache_ttl
        self.max_workers = max(1, max_workers)
        headers = dict(DEFAULT_HEADERS)
        self._cookie_header = self.cookie
        if self._cookie_header:
            headers["Cookie"] = self._cookie_header
        self._client = create_http_client(
            headers, httpx.Timeout(30.0, connect=10.0, read=60.0)
        )
        self._nav: dict | None = None
        self._wbi_key = ""
        self._wbi_ts = 0.0
        self._nav_lock = threading.Lock()
        self._session_lock = threading.Lock()
        self._session_ready = False
        self._rate_lock = threading.Lock()
        self._last_search_ts = 0.0
        self._cache: OrderedDict[tuple, tuple[float, object]] = OrderedDict()
        self._cache_lock = threading.Lock()

    @classmethod
    def from_config(cls, config: "BiliConfig") -> "BiliClient":
        """从 BiliConfig 创建客户端。"""
        return cls(
            config.cookie,
            max_retries=config.max_retries,
            cache_ttl=config.cache_ttl,
            max_workers=config.max_workers,
        )

    def __enter__(self) -> "BiliClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # -----------------------------
    # 请求、会话与签名
    # -----------------------------
    def _bootstrap_session(self, refresh: bool = False) -> None:
        """补充 buvid3/buvid4 指纹 Cookie，显著降低无登录态请求触发 412 的概率。"""
        with self._session_lock:
            if self._session_ready and not refresh:
                return
            existing = _parse_cookies(self._cookie_header)
            if not refresh and "buvid3" in existing and "buvid4" in existing:
                self._session_ready = True
                return
            self._session_ready = True
            try:
                response = self._client.get(
                    FINGERPRINT_URL, headers={"Referer": "https://www.bilibili.com/"}
                )
                if response.status_code != 200:
                    return
                data = (response.json().get("data") or {})
            except (httpx.HTTPError, ValueError):
                return
            extra = {}
            if data.get("b_3"):
                extra["buvid3"] = str(data["b_3"])
            if data.get("b_4"):
                extra["buvid4"] = str(data["b_4"])
            if not extra:
                return
            cookies = _parse_cookies(self._cookie_header)
            for key, value in extra.items():
                if refresh or key not in cookies:
                    cookies[key] = value
            self._cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())
            self._client.headers["Cookie"] = self._cookie_header

    def _wait_search_slot(self) -> None:
        with self._rate_lock:
            wait = self._last_search_ts + self.SEARCH_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_search_ts = time.monotonic()

    def _sleep_backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = min(0.6 * (2**attempt), 8.0) + random.uniform(0, 0.25)
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after), 30.0))
            except ValueError:
                pass
        time.sleep(delay)

    def _get(
        self,
        url: str,
        params: dict | None = None,
        *,
        sign: bool = False,
        check: bool = True,
        action: str = "请求接口",
        referer: str | None = None,
    ) -> dict:
        base_params = dict(params or {})
        headers = {"Referer": referer} if referer else None
        attempts = self.max_retries + 1
        last_error: BiliError | None = None
        for attempt in range(attempts):
            if url in (USER_SEARCH_URL, SPACE_SEARCH_URL):
                self._wait_search_slot()
            self._bootstrap_session()
            current_params = self._sign(dict(base_params)) if sign else base_params
            try:
                response = self._client.get(url, params=current_params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = BiliError(f"{action}失败：{exc}")
                if attempt + 1 < attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise last_error from exc

            status = response.status_code
            if status in RETRYABLE_HTTP:
                last_error = BiliError(f"{action}失败：HTTP {status}")
                if attempt + 1 < attempts:
                    if status == 412:
                        self._bootstrap_session(refresh=True)
                    self._sleep_backoff(attempt, response.headers.get("Retry-After"))
                    continue
                raise last_error
            if status != 200:
                raise BiliError(f"{action}失败：HTTP {status}")
            try:
                resp = response.json()
            except ValueError as exc:
                last_error = BiliError(f"{action}失败：响应不是 JSON")
                if attempt + 1 < attempts:
                    self._sleep_backoff(attempt)
                    continue
                raise last_error from exc

            code = resp.get("code")
            if check and code in RETRYABLE_CODES:
                last_error = BiliError(f"{action}失败：{resp.get('message') or code}")
                if attempt + 1 < attempts:
                    if code == -352:
                        self._bootstrap_session(refresh=True)
                    self._sleep_backoff(attempt)
                    continue
                raise last_error
            if check and code != 0:
                message = resp.get("message") or resp.get("msg") or resp
                raise BiliError(f"{action}失败：{message}")
            return resp
        raise last_error or BiliError(f"{action}失败")

    def _cache_get(self, key: tuple):
        if self.cache_ttl <= 0:
            return None
        with self._cache_lock:
            item = self._cache.get(key)
            if item is None:
                return None
            expire_at, value = item
            if expire_at <= time.monotonic():
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return copy.deepcopy(value)

    def _cache_set(self, key: tuple, value) -> None:
        if self.cache_ttl <= 0:
            return
        with self._cache_lock:
            self._cache[key] = (time.monotonic() + self.cache_ttl, copy.deepcopy(value))
            self._cache.move_to_end(key)
            while len(self._cache) > self.CACHE_MAX_SIZE:
                self._cache.popitem(last=False)

    def _set_wbi_key(self, data: dict) -> None:
        wbi_img = data.get("wbi_img") or {}
        img = (wbi_img.get("img_url") or "").split("/")[-1].split(".")[0]
        sub = (wbi_img.get("sub_url") or "").split("/")[-1].split(".")[0]
        raw = img + sub
        if len(raw) >= 64:
            self._wbi_key = "".join(raw[i] for i in _MIXIN_TAB)[:32]
            self._wbi_ts = time.time()

    def _ensure_nav(self) -> dict:
        with self._nav_lock:
            if self._nav is None or time.time() - self._wbi_ts > self.WBI_TTL:
                resp = self._get(NAV_URL, check=False)
                self._nav = resp.get("data") or {}
                self._set_wbi_key(self._nav)
        return self._nav or {}

    def _sign(self, params: dict) -> dict:
        if not self._wbi_key or time.time() - self._wbi_ts > self.WBI_TTL:
            self._ensure_nav()
        if not self._wbi_key:
            raise BiliError("获取 WBI 签名密钥失败")
        signed = {
            k: "".join(ch for ch in str(v) if ch not in "!'()*")
            for k, v in params.items()
        }
        signed["wts"] = int(time.time())
        query = urlencode(sorted(signed.items()))
        signed["w_rid"] = md5((query + self._wbi_key).encode("utf-8")).hexdigest()
        return signed

    # -----------------------------
    # 账号
    # -----------------------------
    def account(self) -> dict:
        """检查 Cookie 并返回当前登录账号。"""
        resp = self._get(NAV_URL, check=False)
        data = resp.get("data") or {}
        if resp.get("code") != 0 or not data.get("mid"):
            message = resp.get("message") or resp.get("code") or resp
            raise BiliError(f"Cookie 无效或未登录：{message}")
        self._nav = data
        self._set_wbi_key(data)
        level = (data.get("level_info") or {}).get("current_level", "")
        return {
            "mid": int(data["mid"]),
            "uname": data.get("uname", ""),
            "level": level,
            "face": data.get("face", ""),
        }

    def followings(self, limit: int = 0) -> dict:
        """获取当前账号关注的 UP 主列表，limit=0 表示全部。"""
        acc = self.account()
        users: list[dict] = []
        total = 0
        page = 1
        page_size = 50
        while True:
            data = (
                self._get(
                    FOLLOWINGS_URL,
                    {
                        "vmid": acc["mid"],
                        "pn": page,
                        "ps": page_size,
                        "order": "desc",
                        "order_type": "attention",
                        "platform": "web",
                    },
                    sign=True,
                    action="获取关注列表",
                ).get("data")
                or {}
            )
            group = data.get("list") or []
            total = _to_int(data.get("total")) or total
            if not group:
                break
            for item in group:
                users.append(
                    {
                        "mid": _to_int(item.get("mid")),
                        "uname": item.get("uname") or "",
                        "face": item.get("face") or "",
                        "sign": item.get("sign") or "",
                        "mtime": _to_int(item.get("mtime")),
                    }
                )
            if limit > 0 and len(users) >= limit:
                users = users[:limit]
                break
            if total and len(users) >= total:
                break
            page += 1
        return {
            "mid": acc["mid"],
            "uname": acc["uname"],
            "total": total or len(users),
            "users": users,
        }

    def qr_login(
        self,
        on_qr: Callable[[str], None] | None = None,
        poll_interval: float = 2.0,
        max_polls: int = 120,
    ) -> str:
        """扫码登录并返回 Cookie 字符串；on_qr 用于展示二维码内容。"""
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.bilibili.com",
            "Origin": "https://www.bilibili.com",
        }
        timeout = httpx.Timeout(30.0, connect=10.0, read=60.0)
        with httpx.Client(
            headers=headers, follow_redirects=True, timeout=timeout
        ) as client:
            resp = client.get(QR_GENERATE_URL).json()
            data = resp.get("data") or {}
            qr_url = data.get("url") or ""
            qr_key = data.get("qrcode_key") or ""
            if resp.get("code") != 0 or not qr_url or not qr_key:
                raise BiliError(f"获取登录二维码失败：{resp.get('message') or resp}")
            if on_qr:
                on_qr(qr_url)

            last_code: int | None = None
            for _ in range(max_polls):
                try:
                    poll = client.get(QR_POLL_URL, params={"qrcode_key": qr_key}).json()
                except (httpx.HTTPError, ValueError) as exc:
                    print(f"轮询登录状态异常，稍后重试：{exc}")
                    time.sleep(poll_interval)
                    continue
                poll_data = poll.get("data") or {}
                code = poll_data.get("code")
                if code != last_code:
                    if code in (-2, 86101):
                        print("等待扫码...")
                    elif code in (-4, 86090):
                        print("已扫码，请在手机上确认")
                    last_code = code
                if code == 0:
                    login_url = poll_data.get("url") or ""
                    if login_url:
                        client.get(login_url)
                    cookie = _cookies_to_string(client.cookies)
                    if not cookie:
                        raise BiliError("登录成功但未获取到 Cookie")
                    return cookie
                if code in (-5, 86038):
                    raise BiliError("二维码已过期，请重新运行 login")
                time.sleep(poll_interval)
        raise BiliError("等待扫码超时，请重新运行 login")

    # -----------------------------
    # UP 主信息与投稿
    # -----------------------------
    def up_info(self, mid: int) -> dict:
        """查询 UP 主名片、空间信息与直播间信息。"""
        with ThreadPoolExecutor(max_workers=3) as pool:
            card_future = pool.submit(
                self._get, CARD_URL, {"mid": mid}, action="获取 UP 主名片"
            )
            acc_future = pool.submit(
                self._get,
                ACC_INFO_URL,
                {"mid": mid, "platform": "web", "web_location": "1550101"},
                sign=True,
                check=False,
            )
            room_future = pool.submit(
                self._get, LIVE_ROOM_URL, {"mid": mid}, check=False
            )
            card_resp = card_future.result()
            acc_resp = acc_future.result()
            room_resp = room_future.result()

        card_data = card_resp.get("data") or {}
        card = card_data.get("card") or {}
        if not card:
            raise BiliError(f"未查到 UID 为 {mid} 的 UP 主")

        acc = (acc_resp.get("data") or {}) if acc_resp.get("code") == 0 else {}
        room = (room_resp.get("data") or {}) if room_resp.get("code") == 0 else {}
        room_id = _to_int(room.get("roomid") or room.get("room_id"))

        live = None
        if room_id:
            live = {
                "room_id": room_id,
                "title": room.get("title", ""),
                "status": _to_int(room.get("liveStatus")),
                "url": room.get("url") or f"https://live.bilibili.com/{room_id}",
            }
        return {
            "mid": int(mid),
            "name": acc.get("name") or card.get("name", ""),
            "sex": acc.get("sex") or card.get("sex", ""),
            "level": acc.get("level", ""),
            "sign": acc.get("sign") or card.get("sign", ""),
            "official": (acc.get("official") or {}).get("title") or "",
            "face": acc.get("face") or card.get("face", ""),
            "fans": card_data.get("follower", 0),
            "videos": card_data.get("archive_count", 0),
            "articles": card_data.get("article_count", 0),
            "likes": card_data.get("like_num", 0),
            "live": live,
        }

    def _search_type_data(
        self,
        search_type: str,
        keyword: str,
        *,
        page: int,
        order: str = "",
        action: str = "搜索视频",
    ) -> dict:
        params = {
            "search_type": search_type,
            "keyword": keyword,
            "page": page,
            "page_size": self.USER_PAGE_SIZE,
            "platform": "web",
            "web_location": "1430654",
        }
        if order:
            params["order"] = order
        return (
            self._get(
                USER_SEARCH_URL,
                params,
                sign=True,
                referer="https://search.bilibili.com",
                action=action,
            ).get("data")
            or {}
        )

    def _wanted_pages(self, first: dict, group: list, limit: int) -> int:
        total_pages = _to_int(first.get("numPages"))
        if not total_pages:
            total = _to_int(first.get("numResults"))
            if total:
                total_pages = math.ceil(total / self.USER_PAGE_SIZE)
            elif len(group) >= self.USER_PAGE_SIZE:
                total_pages = self.SEARCH_MAX_PAGE
            else:
                total_pages = 1
        if limit > 0:
            total_pages = min(total_pages, math.ceil(limit / self.USER_PAGE_SIZE))
        return max(1, min(total_pages, self.SEARCH_MAX_PAGE))

    def _fetch_search_pages(
        self,
        search_type: str,
        keyword: str,
        pages: Iterable[int],
        *,
        order: str = "",
        action: str = "搜索视频",
    ) -> dict[int, list]:
        page_list = list(pages)
        if not page_list:
            return {}

        def fetch(page: int) -> list:
            return (
                self._search_type_data(
                    search_type,
                    keyword,
                    page=page,
                    order=order,
                    action=action,
                ).get("result")
                or []
            )

        if len(page_list) == 1:
            page = page_list[0]
            return {page: fetch(page)}
        workers = min(self.max_workers, len(page_list))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {page: pool.submit(fetch, page) for page in page_list}
            return {page: future.result() for page, future in futures.items()}

    @staticmethod
    def _map_search_user(item: dict) -> dict:
        face = item.get("upic") or ""
        if face.startswith("//"):
            face = "https:" + face
        return {
            "mid": _to_int(item.get("mid")),
            "uname": _clean_html(item.get("uname") or ""),
            "fans": _to_int(item.get("fans")),
            "videos": _to_int(item.get("videos")),
            "face": face,
        }

    def search_ups(self, keyword: str, limit: int = 20) -> list[dict]:
        """按关键词搜索 UP 主，limit 为最多返回条数，0 表示不限制。"""
        cache_key = ("search_ups", keyword, limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        first = self._search_type_data(
            "bili_user", keyword, page=1, action="搜索 UP 主"
        )
        group = first.get("result") or []
        users: list[dict] = []
        if group:
            wanted_pages = self._wanted_pages(first, group, limit)
            pages = {1: group}
            if wanted_pages > 1:
                pages.update(
                    self._fetch_search_pages(
                        "bili_user",
                        keyword,
                        range(2, wanted_pages + 1),
                        action="搜索 UP 主",
                    )
                )
            for page in range(1, wanted_pages + 1):
                for item in pages.get(page, []):
                    users.append(self._map_search_user(item))
                    if limit > 0 and len(users) >= limit:
                        break
                if limit > 0 and len(users) >= limit:
                    break
        result = users[:limit] if limit > 0 else users
        self._cache_set(cache_key, result)
        return result

    def search_videos(
        self, keyword: str, *, order: str = "totalrank", limit: int = 20
    ) -> list[dict]:
        """按关键词全局搜索视频；order 为排序方式，limit 为最多条数（0 不限制）。"""
        cache_key = ("search_videos", keyword, order, limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        first = self._search_type_data(
            "video", keyword, page=1, order=order, action="搜索视频"
        )
        group = first.get("result") or []
        videos: list[dict] = []
        if group:
            wanted_pages = self._wanted_pages(first, group, limit)
            pages = {1: group}
            if wanted_pages > 1:
                pages.update(
                    self._fetch_search_pages(
                        "video",
                        keyword,
                        range(2, wanted_pages + 1),
                        order=order,
                        action="搜索视频",
                    )
                )
            for page in range(1, wanted_pages + 1):
                for item in pages.get(page, []):
                    videos.append(self._map_search_video(item))
                    if limit > 0 and len(videos) >= limit:
                        break
                if limit > 0 and len(videos) >= limit:
                    break
        result = videos[:limit] if limit > 0 else videos
        self._cache_set(cache_key, result)
        return result

    @staticmethod
    def _map_search_video(item: dict) -> dict:
        cover = item.get("pic") or item.get("cover") or ""
        if cover.startswith("//"):
            cover = "https:" + cover
        desc = _clean_html(item.get("description") or "")
        if desc.strip() == "-":
            desc = ""
        raw_duration = item.get("duration")
        return {
            "title": _clean_html(item.get("title") or ""),
            "bvid": item.get("bvid") or "",
            "aid": _to_int(item.get("aid") or item.get("id")),
            "author": item.get("author") or "",
            "author_mid": _to_int(item.get("mid")),
            "duration": (
                _parse_duration_text(raw_duration)
                if ":" in str(raw_duration or "")
                else _to_int(raw_duration)
            ),
            "pubtime": _to_int(item.get("pubdate") or item.get("senddate")),
            "play": _to_int(item.get("play")),
            "danmaku": _to_int(item.get("video_review") or item.get("danmaku")),
            "favorites": _to_int(item.get("favorites")),
            "like": _to_int(item.get("like")),
            "desc": desc,
            "cover": cover,
        }

    def _search_space_page(self, mid: int, keyword: str, page: int) -> dict:
        params = {
            "mid": mid,
            "order": "pubdate",
            "pn": page,
            "ps": self.SEARCH_PAGE_SIZE,
            "platform": "web",
            "web_location": "1550101",
        }
        if keyword:
            params["keyword"] = keyword
        return (
            self._get(SPACE_SEARCH_URL, params, sign=True, action="搜索投稿视频").get(
                "data"
            )
            or {}
        )

    @staticmethod
    def _map_up_video(item: dict) -> dict:
        raw = item.get("length")
        return {
            "title": _clean_html(item.get("title") or ""),
            "bvid": item.get("bvid") or "",
            # 空间搜索接口的 length 是 "mm:ss" 文本，兼容纯秒数
            "duration": (
                _parse_duration_text(raw) if ":" in str(raw or "") else _to_int(raw)
            ),
            "pubtime": _to_int(item.get("created")),
        }

    def search_up_videos(
        self, mid: int, keyword: str = "", start: int = 1, end: int = 0
    ) -> list[dict]:
        """搜索 UP 主空间投稿；keyword 为空不过滤，start/end 为序号范围。"""
        page_size = self.SEARCH_PAGE_SIZE
        start = max(1, start)
        if end and end < start:
            return []
        cache_key = ("search_up_videos", mid, keyword, start, end)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        first_page = (start - 1) // page_size + 1
        first = self._search_space_page(mid, keyword, first_page)
        first_list = (first.get("list") or {}).get("vlist") or []
        videos: list[dict] = []
        if first_list:
            if end:
                last_page = (end - 1) // page_size + 1
            else:
                total = _to_int((first.get("page") or {}).get("count"))
                if total:
                    last_page = math.ceil(total / page_size)
                elif len(first_list) >= page_size:
                    last_page = self.SEARCH_MAX_PAGE
                else:
                    last_page = first_page
            last_page = min(last_page, self.SEARCH_MAX_PAGE)
            pages = {first_page: first_list}
            remaining = range(first_page + 1, last_page + 1)
            if remaining:
                if len(remaining) <= 1 or self.max_workers <= 1:
                    for page in remaining:
                        data = self._search_space_page(mid, keyword, page)
                        pages[page] = (data.get("list") or {}).get("vlist") or []
                else:
                    workers = min(self.max_workers, len(remaining))
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        futures = {
                            page: pool.submit(
                                self._search_space_page, mid, keyword, page
                            )
                            for page in remaining
                        }
                        for page, future in futures.items():
                            data = future.result()
                            pages[page] = (data.get("list") or {}).get("vlist") or []
            for page in range(first_page, last_page + 1):
                base_index = (page - 1) * page_size
                for offset, item in enumerate(pages.get(page) or []):
                    index = base_index + offset + 1
                    if index < start:
                        continue
                    if end and index > end:
                        self._cache_set(cache_key, videos)
                        return videos
                    videos.append(self._map_up_video(item))
        self._cache_set(cache_key, videos)
        return videos

    # -----------------------------
    # UP 主动态
    # -----------------------------
    def up_dynamics(self, uid: int, *, all_pages: bool = False) -> list[dict]:
        """获取 UP 主视频与图文动态（新到旧）；all_pages=True 时翻页拉取全部。"""
        results: list[dict] = []
        offset = ""
        while True:
            data = (
                self._get(
                    DYNAMIC_FEED_URL,
                    {"host_mid": int(uid), "offset": offset},
                    sign=True,
                    action="获取 UP 主动态",
                ).get("data")
                or {}
            )
            items = data.get("items") or []
            for item in items:
                parsed = self._parse_dynamic(item, int(uid))
                if parsed:
                    results.append(parsed)
            if not all_pages:
                break
            next_offset = data.get("offset") or ""
            if not items or not next_offset or not data.get("has_more", True):
                break
            time.sleep(random.uniform(0.25, 0.5))
            offset = next_offset
        return results

    @staticmethod
    def _parse_dynamic(item: dict, uid: int) -> dict | None:
        """把一条动态解析为视频或图文结构，其余类型返回 None。"""
        dyn_type = item.get("type")
        modules = item.get("modules") or {}
        author = modules.get("module_author") or {}
        major = (modules.get("module_dynamic") or {}).get("major") or {}
        base = {
            "dynamic_id": item.get("id_str", ""),
            "up_mid": uid,
            "author": author.get("name", ""),
            "pubtime": _to_int(author.get("pub_ts")),
        }

        if dyn_type == "DYNAMIC_TYPE_AV":
            archive = major.get("archive") or {}
            if not archive:
                return None
            duration = archive.get("duration")
            if not isinstance(duration, (int, float)) or duration <= 0:
                duration = _parse_duration_text(archive.get("duration_text"))
            return {
                **base,
                "type": "video",
                "title": archive.get("title", ""),
                "bv": archive.get("bvid", ""),
                "desc": archive.get("desc", ""),
                "cover": archive.get("cover", ""),
                "duration": int(duration),
            }

        if dyn_type in ("DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_OPUS"):
            opus = major.get("opus") or {}
            if opus:
                title = opus.get("title") or ""
                desc = (opus.get("summary") or {}).get("text") or ""
                pics = [
                    p.get("url", "")
                    for p in opus.get("pics") or []
                    if p.get("url")
                ]
            else:
                draw = major.get("draw") or {}
                title, desc = "", ""
                pics = [
                    i.get("src", "")
                    for i in draw.get("items") or []
                    if i.get("src")
                ]
            if not pics:
                return None
            return {
                **base,
                "type": "image",
                "title": title or desc[:50] or "图片动态",
                "desc": desc,
                "pics": pics,
            }

        return None

    # -----------------------------
    # 视频与收藏
    # -----------------------------
    def bv_info(self, bvid: str) -> dict:
        """查询 BV 号视频信息与状态（正常/不存在/不可见/审核中等）。"""
        bvid = (bvid or "").strip()
        cache_key = ("bv_info", bvid)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        resp = self._get(VIEW_URL, {"bvid": bvid}, check=False, action="获取视频信息")
        code = _to_int(resp.get("code"))
        if code != 0:
            result = _unavailable_video_result(
                bvid,
                code,
                str(resp.get("message") or resp.get("msg") or ""),
            )
        else:
            data = resp.get("data") or {}
            result = _map_video_info(data, bvid)
        self._cache_set(cache_key, result)
        return result

    def video(self, bvid: str) -> dict:
        """按 BV 号查询视频信息；视频不可用时抛出 BiliError。"""
        info = self.bv_info(bvid)
        if not info.get("available", True):
            raise BiliError(
                f"获取视频信息失败：{info.get('status_message') or info.get('message') or info.get('status')}"
            )
        return info

    def playurl(
        self, bvid: str, cid: int, fnval: int = 16, *, qn: int = 127
    ) -> dict:
        """获取播放地址，遇到 87008 风控时退避重试，返回 data 部分。"""
        for attempt in range(1, 4):
            resp = self._get(
                PLAYURL_URL,
                {"bvid": bvid, "cid": cid, "qn": qn, "fourk": 1, "fnval": fnval},
                check=False,
                action="获取播放地址",
            )
            code = resp.get("code", 0)
            if code == 0:
                return resp.get("data") or {}
            if code != 87008 or attempt == 3:
                raise BiliError(f"获取播放地址失败：{resp.get('message') or resp}")
            time.sleep(5 * attempt)
        raise BiliError("获取播放地址失败")

    def _folder_by_id(self, media_id: int) -> dict:
        """按收藏夹 media_id 翻页拉取全部视频。"""
        videos: list[dict] = []
        title = ""
        owner = ""
        owner_mid = 0
        page = 1
        while True:
            data = (
                self._get(
                    FAV_RESOURCE_URL,
                    {
                        "media_id": media_id,
                        "pn": page,
                        "ps": self.PAGE_SIZE,
                        "platform": "web",
                    },
                    sign=True,
                    action="获取收藏夹内容",
                ).get("data")
                or {}
            )
            info = data.get("info") or {}
            if info:
                title = info.get("title") or title
                upper = info.get("upper") or {}
                owner = upper.get("name") or owner
                owner_mid = _to_int(upper.get("mid")) or owner_mid
            medias = data.get("medias") or []
            if not medias:
                break
            for media in medias:
                bv = media.get("bv_id") or media.get("bvid")
                if not bv:
                    continue
                upper = media.get("upper") or {}
                videos.append(
                    {
                        "bvid": bv,
                        "aid": _to_int(media.get("id")),
                        "title": media.get("title") or "",
                        "author": upper.get("name") or "",
                        "duration": _to_int(media.get("duration")),
                        "pubtime": _to_int(media.get("pubtime") or media.get("ctime")),
                    }
                )
            if not data.get("has_more"):
                break
            page += 1
        return {
            "source": "folder",
            "id": media_id,
            "title": title,
            "owner": owner,
            "owner_mid": owner_mid,
            "videos": videos,
        }

    def fav_folders(self) -> list[dict]:
        """列出当前账号创建的收藏夹。"""
        acc = self.account()
        data = (
            self._get(
                CREATED_FOLDERS_URL,
                {"up_mid": acc["mid"]},
                action="获取收藏夹列表",
            ).get("data")
            or {}
        )
        return [
            self._normalize_collect(item, "created_folder", acc["mid"])
            for item in data.get("list") or []
        ]

    def _find_created_folder(self, name: str) -> tuple[dict, dict]:
        acc = self.account()
        data = (
            self._get(
                CREATED_FOLDERS_URL,
                {"up_mid": acc["mid"]},
                action="获取收藏夹列表",
            ).get("data")
            or {}
        )
        target = next(
            (f for f in data.get("list") or [] if f.get("title") == name), None
        )
        if target is None:
            raise BiliError(f"未找到名称为《{name}》的收藏夹")
        return acc, target

    def fav_info(self, name: str) -> dict:
        """查询指定收藏夹的基本信息（不拉取全部视频）。"""
        acc, target = self._find_created_folder(name)
        info = self._normalize_collect(target, "created_folder", acc["mid"])
        info["source"] = "folder"
        if not info.get("owner"):
            info["owner"] = acc["uname"]
        if not info.get("owner_mid"):
            info["owner_mid"] = acc["mid"]
        return info

    def folder_videos(self, name: str) -> dict:
        """按名称拉取当前账号指定收藏夹内的全部视频。"""
        acc, target = self._find_created_folder(name)
        result = self._folder_by_id(int(target["id"]))
        if not result["owner"]:
            result["owner"] = acc["uname"]
            result["owner_mid"] = acc["mid"]
        return result

    def delete_folder_items(self, media_id: int, rids: list[int]) -> None:
        """从收藏夹中批量删除指定视频（每批 20 条）。"""
        csrf = ""
        for part in self.cookie.split(";"):
            key, _, value = part.strip().partition("=")
            if key == "bili_jct":
                csrf = value
                break
        if not csrf:
            raise BiliError("Cookie 中缺少 bili_jct，无法删除收藏内容")
        for start in range(0, len(rids), 20):
            batch = rids[start : start + 20]
            response = self._client.post(
                FAV_DELETE_URL,
                data={
                    "media_id": media_id,
                    "resources": ",".join(f"{rid}:2" for rid in batch),
                    "platform": "web",
                    "csrf": csrf,
                },
            )
            if response.status_code != 200:
                raise BiliError(f"删除收藏内容失败：HTTP {response.status_code}")
            try:
                resp = response.json()
            except ValueError as exc:
                raise BiliError("删除收藏内容失败：响应不是 JSON") from exc
            if resp.get("code") != 0:
                message = resp.get("message") or resp.get("msg") or resp
                raise BiliError(f"删除收藏内容失败：{message}")

    def collection_videos(self, target_id: int) -> dict:
        """按 id 查询合集或收藏夹内的全部视频（自动识别类型）。"""
        probe = self._get(
            SEASON_ARCHIVES_URL,
            {
                "season_id": target_id,
                "page_num": 1,
                "page_size": self.SEASON_PAGE_SIZE,
                "sort_reverse": "false",
            },
            sign=True,
            check=False,
        )
        data = probe.get("data") or {}
        # 合集名为 season，收藏夹为 folder；第一页探测结果直接复用，避免重复请求
        if probe.get("code") == 0 and (data.get("archives") or data.get("meta")):
            return self._season_videos(target_id, data)
        return self._folder_by_id(target_id)

    def _season_videos(self, season_id: int, first_data: dict) -> dict:
        videos: list[dict] = []
        meta = first_data.get("meta") or {}
        title = meta.get("title") or meta.get("name") or ""
        owner_mid = _to_int(meta.get("mid"))
        total = _to_int(
            meta.get("total") or (first_data.get("page") or {}).get("total")
        )
        page = 1
        data = first_data
        while True:
            archives = data.get("archives") or []
            for arc in archives:
                videos.append(
                    {
                        "bvid": arc.get("bvid") or "",
                        "aid": _to_int(arc.get("aid")),
                        "title": arc.get("title") or "",
                        "author": "",
                        "duration": _to_int(arc.get("duration")),
                        "pubtime": _to_int(arc.get("pubdate") or arc.get("ctime")),
                    }
                )
            if len(archives) < self.SEASON_PAGE_SIZE or (total and len(videos) >= total):
                break
            page += 1
            data = (
                self._get(
                    SEASON_ARCHIVES_URL,
                    {
                        "season_id": season_id,
                        "page_num": page,
                        "page_size": self.SEASON_PAGE_SIZE,
                        "sort_reverse": "false",
                    },
                    sign=True,
                    action="获取合集内容",
                ).get("data")
                or {}
            )
        return {
            "source": "season",
            "id": season_id,
            "title": title,
            "owner": "",
            "owner_mid": owner_mid,
            "videos": videos,
        }

    # -----------------------------
    # 收藏夹 / 合集列表
    # -----------------------------
    @staticmethod
    def _normalize_collect(item: dict, kind: str, mid: int) -> dict:
        meta = item.get("meta") or {}
        upper = item.get("upper") or {}
        return {
            "kind": kind,
            "id": _to_int(
                item.get("season_id") or item.get("id") or meta.get("season_id")
            ),
            "title": (
                item.get("title")
                or item.get("name")
                or meta.get("name")
                or meta.get("title")
                or ""
            ),
            "owner": upper.get("name")
            or item.get("author")
            or meta.get("author")
            or "",
            "owner_mid": _to_int(
                upper.get("mid") or item.get("mid") or meta.get("mid") or mid
            ),
            "count": _to_int(
                item.get("media_count") or meta.get("total") or item.get("total")
            ),
            "created_at": _to_int(item.get("ctime") or meta.get("ptime")),
            "cover": item.get("cover") or meta.get("cover") or "",
            "link": item.get("link") or "",
        }

    def collected_folders(self) -> dict:
        """查询当前账号收藏的收藏夹与合集。"""
        acc = self.account()
        mid = acc["mid"]
        items: list[dict] = []
        page = 1
        while True:
            data = (
                self._get(
                    COLLECTED_FOLDERS_URL,
                    {
                        "up_mid": mid,
                        "pn": page,
                        "ps": self.PAGE_SIZE,
                        "platform": "web",
                    },
                    action="获取收藏的收藏夹",
                ).get("data")
                or {}
            )
            group = data.get("list") or []
            if not group:
                break
            for item in group:
                # platform=web 时收藏的合集 type=21，link 里带 is_from_ugc_season=1
                is_season = (
                    item.get("type") == 21
                    or bool(item.get("season_id"))
                    or "is_from_ugc_season=1" in (item.get("link") or "")
                )
                kind = "collected_season" if is_season else "collected"
                items.append(self._normalize_collect(item, kind, mid))
            if not data.get("has_more"):
                break
            page += 1
        return {"mid": mid, "uname": acc["uname"], "items": items}

    def up_collections(self, mid: int) -> dict:
        """查询指定 UP 创建的收藏夹与合集。"""
        card_resp = self._get(CARD_URL, {"mid": mid}, check=False)
        author = ((card_resp.get("data") or {}).get("card") or {}).get("name") or ""

        folders_data = (
            self._get(
                CREATED_FOLDERS_URL,
                {"up_mid": mid},
                action="获取 UP 创建的收藏夹",
            ).get("data")
            or {}
        )
        folders = [
            self._normalize_collect(item, "created_folder", mid)
            for item in folders_data.get("list") or []
        ]

        seasons: list[dict] = []
        page = 1
        while True:
            data = (
                self._get(
                    SEASONS_SERIES_LIST_URL,
                    {"mid": mid, "page_num": page, "page_size": self.PAGE_SIZE},
                    action="获取 UP 创建的合集",
                ).get("data")
                or {}
            )
            items_lists = data.get("items_lists") or {}
            group = items_lists.get("seasons_list") or []
            for item in group:
                meta = item.get("meta") or {}
                seasons.append(
                    {
                        "kind": "created_season",
                        "id": _to_int(meta.get("season_id")),
                        "title": meta.get("title") or meta.get("name") or "",
                        "owner": "",
                        "owner_mid": _to_int(meta.get("mid") or mid),
                        "count": _to_int(meta.get("total")),
                        "created_at": _to_int(meta.get("ptime")),
                        "cover": meta.get("cover") or "",
                        "link": "",
                    }
                )
            total = _to_int((items_lists.get("page") or {}).get("total"))
            if not group or (total and len(seasons) >= total):
                break
            page += 1

        return {
            "mid": int(mid),
            "author": author,
            "folders": folders,
            "seasons": seasons,
        }

    # -----------------------------
    # 下载（内部封装 Downloader，直接使用 Downloader 类的方式仍然保留）
    # -----------------------------
    def downloader(
        self,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> "Downloader":
        """创建绑定当前客户端的 Downloader；关闭下载器不会关闭当前客户端。"""
        from .downloader import Downloader

        return Downloader(self, out_dir, progress=progress, **options)

    def download(
        self,
        target: str,
        *,
        title: str = "",
        subject: str = "",
        parts=None,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> Path | list[Path]:
        """按 BV 号、视频链接或 b23 短链下载视频。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_bvid(
                dl.resolve_bvid(target),
                title=title,
                subject=subject,
                parts=parts,
            )

    def download_bvid(
        self,
        bvid: str,
        *,
        title: str = "",
        subject: str = "",
        parts=None,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> Path | list[Path]:
        """按 BV 号下载视频；默认只下载第一 P，返回 Path；多 P 返回 Path 列表。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_bvid(
                bvid, title=title, subject=subject, parts=parts
            )

    def download_parts(
        self,
        bvid: str,
        *,
        title: str = "",
        subject: str = "",
        parts=None,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> list[Path]:
        """按 BV 号下载指定分 P，返回 Path 列表。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_parts(
                bvid, title=title, subject=subject, parts=parts
            )

    def download_videos(
        self,
        videos: list[dict],
        *,
        subject: str = "",
        parts=None,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> list[Path]:
        """批量下载视频列表（条目需含 bvid/title），结果路径写回条目。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_videos(videos, subject=subject, parts=parts)

    def download_dynamic(
        self,
        item: dict,
        *,
        subject: str = "",
        parts=None,
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> list[Path]:
        """下载一条动态：视频下载到本地，图文下载全部图片。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_dynamic(item, subject=subject, parts=parts)

    def download_images(
        self,
        item: dict,
        *,
        subject: str = "",
        out_dir: str | Path = "./downloads",
        progress: Callable[[str], None] | None = None,
        **options,
    ) -> list[Path]:
        """下载图文动态中的全部图片到本地。"""
        with self.downloader(out_dir, progress, **options) as dl:
            return dl.download_images(item, subject=subject)
