#!/usr/bin/env python3
"""Bilibili 异步 API 客户端，基于 httpx.AsyncClient 实现并发请求。"""

from __future__ import annotations

import asyncio
import copy
import math
import random
import time
from collections import OrderedDict
from collections.abc import Callable
from hashlib import md5
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx

if TYPE_CHECKING:
    from .config import BiliConfig

from .client import (
    ACC_INFO_URL,
    CARD_URL,
    COLLECTED_FOLDERS_URL,
    CREATED_FOLDERS_URL,
    DEFAULT_HEADERS,
    DYNAMIC_FEED_URL,
    FAV_DELETE_URL,
    FAV_RESOURCE_URL,
    FINGERPRINT_URL,
    FOLLOWINGS_URL,
    LIVE_ROOM_URL,
    NAV_URL,
    PLAYURL_URL,
    QR_GENERATE_URL,
    QR_POLL_URL,
    RETRYABLE_CODES,
    RETRYABLE_HTTP,
    SEASON_ARCHIVES_URL,
    SEASONS_SERIES_LIST_URL,
    SPACE_SEARCH_URL,
    USER_SEARCH_URL,
    VIEW_URL,
    BiliClient,
    BiliError,
    _MIXIN_TAB,
    _map_video_info,
    _parse_cookies,
    _to_int,
    _cookies_to_string,
    _unavailable_video_result,
)


def _create_async_http_client(headers: dict) -> httpx.AsyncClient:
    kwargs = {
        "headers": headers,
        "follow_redirects": True,
        "timeout": httpx.Timeout(30.0, connect=10.0, read=60.0),
        "limits": httpx.Limits(max_connections=32, max_keepalive_connections=16),
    }
    try:
        return httpx.AsyncClient(http2=True, **kwargs)
    except ImportError:
        return httpx.AsyncClient(**kwargs)


class AsyncBiliClient:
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
        self._client = _create_async_http_client(headers)
        self._nav: dict | None = None
        self._wbi_key = ""
        self._wbi_ts = 0.0
        self._nav_lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._session_ready = False
        self._rate_lock = asyncio.Lock()
        self._last_search_ts = 0.0
        self._cache: OrderedDict[tuple, tuple[float, object]] = OrderedDict()

    @classmethod
    def from_config(cls, config: "BiliConfig") -> "AsyncBiliClient":
        """从 BiliConfig 创建异步客户端。"""
        return cls(
            config.cookie,
            max_retries=config.max_retries,
            cache_ttl=config.cache_ttl,
            max_workers=config.max_workers,
        )

    async def __aenter__(self) -> "AsyncBiliClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # -----------------------------
    # 请求、会话与签名
    # -----------------------------
    async def _bootstrap_session(self, refresh: bool = False) -> None:
        async with self._session_lock:
            if self._session_ready and not refresh:
                return
            existing = _parse_cookies(self._cookie_header)
            if not refresh and "buvid3" in existing and "buvid4" in existing:
                self._session_ready = True
                return
            self._session_ready = True
            try:
                response = await self._client.get(
                    FINGERPRINT_URL, headers={"Referer": "https://www.bilibili.com/"}
                )
                if response.status_code != 200:
                    return
                data = response.json().get("data") or {}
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

    async def _wait_search_slot(self) -> None:
        async with self._rate_lock:
            wait = self._last_search_ts + self.SEARCH_MIN_INTERVAL - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_search_ts = time.monotonic()

    async def _sleep_backoff(self, attempt: int, retry_after: str | None = None) -> None:
        delay = min(0.6 * (2**attempt), 8.0) + random.uniform(0, 0.25)
        if retry_after:
            try:
                delay = max(delay, min(float(retry_after), 30.0))
            except ValueError:
                pass
        await asyncio.sleep(delay)

    async def _get(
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
                await self._wait_search_slot()
            await self._bootstrap_session()
            current_params = await self._sign(dict(base_params)) if sign else base_params
            try:
                response = await self._client.get(url, params=current_params, headers=headers)
            except httpx.HTTPError as exc:
                last_error = BiliError(f"{action}失败：{exc}")
                if attempt + 1 < attempts:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc
            status = response.status_code
            if status in RETRYABLE_HTTP:
                last_error = BiliError(f"{action}失败：HTTP {status}")
                if attempt + 1 < attempts:
                    if status == 412:
                        await self._bootstrap_session(refresh=True)
                    await self._sleep_backoff(attempt, response.headers.get("Retry-After"))
                    continue
                raise last_error
            if status != 200:
                raise BiliError(f"{action}失败：HTTP {status}")
            try:
                resp = response.json()
            except ValueError as exc:
                last_error = BiliError(f"{action}失败：响应不是 JSON")
                if attempt + 1 < attempts:
                    await self._sleep_backoff(attempt)
                    continue
                raise last_error from exc
            code = resp.get("code")
            if check and code in RETRYABLE_CODES:
                last_error = BiliError(f"{action}失败：{resp.get('message') or code}")
                if attempt + 1 < attempts:
                    if code == -352:
                        await self._bootstrap_session(refresh=True)
                    await self._sleep_backoff(attempt)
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

    async def _ensure_nav(self) -> dict:
        async with self._nav_lock:
            if self._nav is None or time.time() - self._wbi_ts > self.WBI_TTL:
                resp = await self._get(NAV_URL, check=False)
                self._nav = resp.get("data") or {}
                self._set_wbi_key(self._nav)
        return self._nav or {}

    async def _sign(self, params: dict) -> dict:
        if not self._wbi_key or time.time() - self._wbi_ts > self.WBI_TTL:
            await self._ensure_nav()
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
    # 账号与登录
    # -----------------------------
    async def qr_login(
        self,
        on_qr: Callable[[str], None] | None = None,
        poll_interval: float = 2.0,
        max_polls: int = 120,
    ) -> str:
        headers = {
            "User-Agent": DEFAULT_HEADERS["User-Agent"],
            "Referer": "https://www.bilibili.com",
            "Origin": "https://www.bilibili.com",
        }
        timeout = httpx.Timeout(30.0, connect=10.0, read=60.0)
        async with httpx.AsyncClient(
            headers=headers, follow_redirects=True, timeout=timeout
        ) as client:
            resp = (await client.get(QR_GENERATE_URL)).json()
            data = resp.get("data") or {}
            qr_url = data.get("url") or ""
            qr_key = data.get("qrcode_key") or ""
            if resp.get("code") != 0 or not qr_url or not qr_key:
                raise BiliError(f"获取登录二维码失败：{resp.get('message') or resp}")
            if on_qr:
                on_qr(qr_url)
            last_code = None
            for _ in range(max_polls):
                try:
                    poll = (
                        await client.get(QR_POLL_URL, params={"qrcode_key": qr_key})
                    ).json()
                except (httpx.HTTPError, ValueError) as exc:
                    print(f"轮询登录状态异常，稍后重试：{exc}")
                    await asyncio.sleep(poll_interval)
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
                        await client.get(login_url)
                    cookie = _cookies_to_string(client.cookies)
                    if not cookie:
                        raise BiliError("登录成功但未获取到 Cookie")
                    return cookie
                if code in (-5, 86038):
                    raise BiliError("二维码已过期，请重新运行 login")
                await asyncio.sleep(poll_interval)
        raise BiliError("等待扫码超时，请重新运行 login")

    async def account(self) -> dict:
        resp = await self._get(NAV_URL, check=False)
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

    # -----------------------------
    # UP 主与搜索
    # -----------------------------
    async def up_info(self, mid: int) -> dict:
        card_resp, acc_resp, room_resp = await asyncio.gather(
            self._get(CARD_URL, {"mid": mid}, action="获取 UP 主名片"),
            self._get(
                ACC_INFO_URL,
                {"mid": mid, "platform": "web", "web_location": "1550101"},
                sign=True,
                check=False,
            ),
            self._get(LIVE_ROOM_URL, {"mid": mid}, check=False),
        )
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

    async def _search_type_data(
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
            await self._get(
                USER_SEARCH_URL,
                params,
                sign=True,
                referer="https://search.bilibili.com",
                action=action,
            )
        ).get("data") or {}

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

    async def _fetch_search_pages(
        self,
        search_type: str,
        keyword: str,
        pages: list[int],
        *,
        order: str = "",
        action: str = "搜索视频",
    ) -> dict[int, list]:
        if not pages:
            return {}
        sem = asyncio.Semaphore(self.max_workers)

        async def fetch(page: int) -> list:
            async with sem:
                return (
                    await self._search_type_data(
                        search_type,
                        keyword,
                        page=page,
                        order=order,
                        action=action,
                    )
                ).get("result") or []

        results = await asyncio.gather(*(fetch(page) for page in pages))
        return dict(zip(pages, results))

    async def search_ups(self, keyword: str, limit: int = 20) -> list[dict]:
        cache_key = ("search_ups", keyword, limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        first = await self._search_type_data(
            "bili_user", keyword, page=1, action="搜索 UP 主"
        )
        group = first.get("result") or []
        users: list[dict] = []
        if group:
            wanted_pages = self._wanted_pages(first, group, limit)
            pages = {1: group}
            if wanted_pages > 1:
                pages.update(
                    await self._fetch_search_pages(
                        "bili_user",
                        keyword,
                        list(range(2, wanted_pages + 1)),
                        action="搜索 UP 主",
                    )
                )
            for page in range(1, wanted_pages + 1):
                for item in pages.get(page, []):
                    users.append(BiliClient._map_search_user(item))
                    if limit > 0 and len(users) >= limit:
                        break
                if limit > 0 and len(users) >= limit:
                    break
        result = users[:limit] if limit > 0 else users
        self._cache_set(cache_key, result)
        return result

    async def search_videos(
        self, keyword: str, *, order: str = "totalrank", limit: int = 20
    ) -> list[dict]:
        cache_key = ("search_videos", keyword, order, limit)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        first = await self._search_type_data(
            "video", keyword, page=1, order=order, action="搜索视频"
        )
        group = first.get("result") or []
        videos: list[dict] = []
        if group:
            wanted_pages = self._wanted_pages(first, group, limit)
            pages = {1: group}
            if wanted_pages > 1:
                pages.update(
                    await self._fetch_search_pages(
                        "video",
                        keyword,
                        list(range(2, wanted_pages + 1)),
                        order=order,
                        action="搜索视频",
                    )
                )
            for page in range(1, wanted_pages + 1):
                for item in pages.get(page, []):
                    videos.append(BiliClient._map_search_video(item))
                    if limit > 0 and len(videos) >= limit:
                        break
                if limit > 0 and len(videos) >= limit:
                    break
        result = videos[:limit] if limit > 0 else videos
        self._cache_set(cache_key, result)
        return result

    async def _search_space_page(self, mid: int, keyword: str, page: int) -> dict:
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
            await self._get(
                SPACE_SEARCH_URL, params, sign=True, action="搜索投稿视频"
            )
        ).get("data") or {}

    async def search_up_videos(
        self, mid: int, keyword: str = "", start: int = 1, end: int = 0
    ) -> list[dict]:
        page_size = self.SEARCH_PAGE_SIZE
        start = max(1, start)
        if end and end < start:
            return []
        cache_key = ("search_up_videos", mid, keyword, start, end)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        first_page = (start - 1) // page_size + 1
        first = await self._search_space_page(mid, keyword, first_page)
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
            remaining = list(range(first_page + 1, last_page + 1))
            if remaining:
                sem = asyncio.Semaphore(self.max_workers)

                async def fetch(page: int) -> list:
                    async with sem:
                        data = await self._search_space_page(mid, keyword, page)
                        return (data.get("list") or {}).get("vlist") or []

                fetched = await asyncio.gather(*(fetch(p) for p in remaining))
                pages.update(dict(zip(remaining, fetched)))
            for page in range(first_page, last_page + 1):
                base_index = (page - 1) * page_size
                for offset, item in enumerate(pages.get(page) or []):
                    index = base_index + offset + 1
                    if index < start:
                        continue
                    if end and index > end:
                        self._cache_set(cache_key, videos)
                        return videos
                    videos.append(BiliClient._map_up_video(item))
        self._cache_set(cache_key, videos)
        return videos

    async def up_dynamics(self, uid: int, *, all_pages: bool = False) -> list[dict]:
        results: list[dict] = []
        offset = ""
        while True:
            data = (
                await self._get(
                    DYNAMIC_FEED_URL,
                    {"host_mid": int(uid), "offset": offset},
                    sign=True,
                    action="获取 UP 主动态",
                )
            ).get("data") or {}
            items = data.get("items") or []
            for item in items:
                parsed = BiliClient._parse_dynamic(item, int(uid))
                if parsed:
                    results.append(parsed)
            if not all_pages:
                break
            next_offset = data.get("offset") or ""
            if not items or not next_offset or not data.get("has_more", True):
                break
            await asyncio.sleep(random.uniform(0.25, 0.5))
            offset = next_offset
        return results

    # -----------------------------
    # 视频与收藏
    # -----------------------------
    async def bv_info(self, bvid: str) -> dict:
        """查询 BV 号视频信息与状态（正常/不存在/不可见/审核中等）。"""
        bvid = (bvid or "").strip()
        cache_key = ("bv_info", bvid)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        resp = await self._get(
            VIEW_URL, {"bvid": bvid}, check=False, action="获取视频信息"
        )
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

    async def video(self, bvid: str) -> dict:
        """按 BV 号查询视频信息；视频不可用时抛出 BiliError。"""
        info = await self.bv_info(bvid)
        if not info.get("available", True):
            raise BiliError(
                f"获取视频信息失败：{info.get('status_message') or info.get('message') or info.get('status')}"
            )
        return info

    async def playurl(
        self, bvid: str, cid: int, fnval: int = 16, *, qn: int = 127
    ) -> dict:
        for attempt in range(1, 4):
            resp = await self._get(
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
            await asyncio.sleep(5 * attempt)
        raise BiliError("获取播放地址失败")

    async def followings(self, limit: int = 0) -> dict:
        """获取当前账号关注的 UP 主列表，limit=0 表示全部。"""
        acc = await self.account()
        users: list[dict] = []
        total = 0
        page = 1
        page_size = 50
        while True:
            data = (
                await self._get(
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
                )
            ).get("data") or {}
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

    async def fav_folders(self) -> list[dict]:
        acc = await self.account()
        data = (
            await self._get(
                CREATED_FOLDERS_URL, {"up_mid": acc["mid"]}, action="获取收藏夹列表"
            )
        ).get("data") or {}
        return [
            BiliClient._normalize_collect(item, "created_folder", acc["mid"])
            for item in data.get("list") or []
        ]

    async def _folder_by_id(self, media_id: int) -> dict:
        videos: list[dict] = []
        title = ""
        owner = ""
        owner_mid = 0
        page = 1
        while True:
            data = (
                await self._get(
                    FAV_RESOURCE_URL,
                    {
                        "media_id": media_id,
                        "pn": page,
                        "ps": self.PAGE_SIZE,
                        "platform": "web",
                    },
                    sign=True,
                    action="获取收藏夹内容",
                )
            ).get("data") or {}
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

    async def _find_created_folder(self, name: str) -> tuple[dict, dict]:
        acc = await self.account()
        data = (
            await self._get(
                CREATED_FOLDERS_URL, {"up_mid": acc["mid"]}, action="获取收藏夹列表"
            )
        ).get("data") or {}
        target = next(
            (f for f in data.get("list") or [] if f.get("title") == name), None
        )
        if target is None:
            raise BiliError(f"未找到名称为《{name}》的收藏夹")
        return acc, target

    async def fav_info(self, name: str) -> dict:
        """查询指定收藏夹的基本信息（不拉取全部视频）。"""
        acc, target = await self._find_created_folder(name)
        info = BiliClient._normalize_collect(target, "created_folder", acc["mid"])
        info["source"] = "folder"
        if not info.get("owner"):
            info["owner"] = acc["uname"]
        if not info.get("owner_mid"):
            info["owner_mid"] = acc["mid"]
        return info

    async def folder_videos(self, name: str) -> dict:
        acc, target = await self._find_created_folder(name)
        result = await self._folder_by_id(int(target["id"]))
        if not result["owner"]:
            result["owner"] = acc["uname"]
            result["owner_mid"] = acc["mid"]
        return result

    async def delete_folder_items(self, media_id: int, rids: list[int]) -> None:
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
            response = await self._client.post(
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

    async def collection_videos(self, target_id: int) -> dict:
        probe = await self._get(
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
        if probe.get("code") == 0 and (data.get("archives") or data.get("meta")):
            return await self._season_videos(target_id, data)
        return await self._folder_by_id(target_id)

    async def _season_videos(self, season_id: int, first_data: dict) -> dict:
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
                await self._get(
                    SEASON_ARCHIVES_URL,
                    {
                        "season_id": season_id,
                        "page_num": page,
                        "page_size": self.SEASON_PAGE_SIZE,
                        "sort_reverse": "false",
                    },
                    sign=True,
                    action="获取合集内容",
                )
            ).get("data") or {}
        return {
            "source": "season",
            "id": season_id,
            "title": title,
            "owner": "",
            "owner_mid": owner_mid,
            "videos": videos,
        }

    async def collected_folders(self) -> dict:
        acc = await self.account()
        mid = acc["mid"]
        items: list[dict] = []
        page = 1
        while True:
            data = (
                await self._get(
                    COLLECTED_FOLDERS_URL,
                    {
                        "up_mid": mid,
                        "pn": page,
                        "ps": self.PAGE_SIZE,
                        "platform": "web",
                    },
                    action="获取收藏的收藏夹",
                )
            ).get("data") or {}
            group = data.get("list") or []
            if not group:
                break
            for item in group:
                is_season = (
                    item.get("type") == 21
                    or bool(item.get("season_id"))
                    or "is_from_ugc_season=1" in (item.get("link") or "")
                )
                kind = "collected_season" if is_season else "collected"
                items.append(BiliClient._normalize_collect(item, kind, mid))
            if not data.get("has_more"):
                break
            page += 1
        return {"mid": mid, "uname": acc["uname"], "items": items}

    async def _created_folders(self, mid: int) -> list[dict]:
        data = (
            await self._get(
                CREATED_FOLDERS_URL, {"up_mid": mid}, action="获取 UP 创建的收藏夹"
            )
        ).get("data") or {}
        return [
            BiliClient._normalize_collect(item, "created_folder", mid)
            for item in data.get("list") or []
        ]

    async def _created_seasons(self, mid: int) -> list[dict]:
        seasons: list[dict] = []
        page = 1
        while True:
            data = (
                await self._get(
                    SEASONS_SERIES_LIST_URL,
                    {"mid": mid, "page_num": page, "page_size": self.PAGE_SIZE},
                    action="获取 UP 创建的合集",
                )
            ).get("data") or {}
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
        return seasons

    async def up_collections(self, mid: int) -> dict:
        card_resp, folders, seasons = await asyncio.gather(
            self._get(CARD_URL, {"mid": mid}, check=False),
            self._created_folders(mid),
            self._created_seasons(mid),
        )
        author = ((card_resp.get("data") or {}).get("card") or {}).get("name") or ""
        return {
            "mid": int(mid),
            "author": author,
            "folders": folders,
            "seasons": seasons,
        }
