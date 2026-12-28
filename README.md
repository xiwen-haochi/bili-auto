# bili-auto

Bilibili API 客户端与本地下载工具，支持扫码登录、UP 主信息与投稿查询、视频/UP 搜索、动态获取、收藏夹与合集查询，以及视频、音频、多 P 视频和图文动态的本地下载。

## 免责声明

本项目仅供学习与个人技术研究使用，请勿用于任何商业用途或违反相关法律法规、平台服务条款的场景。使用本项目产生的一切后果（包括但不限于账号受限、数据丢失、法律风险等）均由使用者自行承担，作者不承担任何责任。请合理控制请求频率，尊重平台规则。

支持两种使用方式：

- Python 导入调用（推荐作为库使用）
- 命令行调用（安装后提供 `bili` 命令，也支持 `python -m bili_auto`）

> 使用边界：通过 Python 导入调用时，本包不会读取或写入任何本地文件（包括 `.env`、`config.json`、`cookie.txt`），所有配置与 Cookie 通过 `BiliConfig` 或构造参数显式传入；环境变量、`.env`、配置文件与 Cookie 文件的读取/持久化仅由命令行 `bili` 使用。

## 特性

- 扫码登录（命令行模式提供 Cookie 本地持久化）
- 账号信息检查
- UP 主信息（`up_info` / `up-info`）、直播状态、空间投稿搜索
- BV 号信息与状态查询（`bv_info` / `bv-info`，包含正常/不存在/不可见/审核中及统计数据）
- 收藏夹基本信息查询（`fav_info` / `fav-info`）与收藏夹视频列表
- 全站关键词视频搜索、UP 主搜索（支持排序、分页聚合）
- UP 主视频与图文动态获取
- BV 号视频信息查询
- 收藏夹列表、收藏夹查询与批量删除、合集/收藏夹视频查询
- 收藏的收藏夹/合集列表、指定 UP 创建的收藏夹/合集列表
- 支持按日期、时长、关键词、序号范围过滤收藏夹/合集视频后批量下载
- 多 P 视频支持：`--part all` / `--part 1,2,3` / `--part 1-3`
- 清晰度、编码与音质选择：`--quality`、`--codec`、`--audio-quality`
- 仅下载音频并保存为 `.m4a`：`--audio-only`
- 视频本地下载：DASH 音视频流自动用 ffmpeg 合并，无 DASH 时自动回退 durl 直链/分段拼接，支持断点续传与失败重试
- 大文件自动 Range 分片并发下载，支持分片数配置（默认 8 并发，动态分块均衡）
- 可选下载弹幕 XML（`--save-danmaku`，默认不下载）
- 下载进度显示、批量并发、DASH 音视频并行、durl 分段并行，已存在文件直接跳过
- 下载失败自动记录到本地失败文件，支持 `--retry-failed` 重试
- 可选保存视频元数据 `.info.json` 与封面图
- 图文动态图片下载，支持多图序号命名
- 命令行配置持久化（包调用使用 `BiliConfig` 显式配置）：默认下载目录、清晰度、编码、ffmpeg 路径等
- 列表命令支持 `--download` 直接下载查到的内容
- 支持 `--json` 机器可读输出
- 提供同步 `BiliClient` 与异步 `AsyncBiliClient`
- 自动补充 buvid 指纹 Cookie，降低 412 与风控概率
- 搜索请求自动限速、遇 412/-352/429 等自动刷新指纹并退避重试
- 相同搜索参数默认缓存 60 秒，多页搜索并发请求

## 安装

要求 Python >= 3.10，视频合并需要系统安装 `ffmpeg` 并加入 `PATH`。

```bash
pip install bili-auto
```

默认使用 HTTP/1.1，功能完整；如需 HTTP/2 多路复用提升并发性能，可安装可选依赖：

```bash
pip install "bili-auto[http2]"
```

未安装 `h2` 时会自动回退到 HTTP/1.1，不影响任何功能。

## 命令行使用

```bash
bili --help
# 未安装时也可以：
python -m bili_auto --help
```

### 登录与账号

```bash
bili login       # 终端显示二维码，手机 B 站扫码登录，Cookie 保存到本地文件
bili account     # 检查 Cookie 并输出当前登录账号
```

使用命令行时，Cookie 默认保存在当前用户主目录下的 `~/.config/bili-auto/cookie.txt`（绝对路径，与执行命令时所在目录无关），后续命令会自动读取。

命令行 Cookie 读取优先级：

1. 命令行显式传入 `--cookie`
2. 进程环境变量 `BILI_COOKIE`
3. 当前执行目录 `.env` 文件中的 `BILI_COOKIE`
4. 本地 Cookie 文件（`BILI_COOKIE_FILE` 指定；未设置时为 `~/.config/bili-auto/cookie.txt`）

`BILI_COOKIE_FILE` 如果写相对路径，会按执行命令时的当前目录解析成绝对路径。

也可以不扫码，直接显式传入 Cookie：

```bash
bili --cookie "SESSDATA=...; bili_jct=..." account
# 或写在子命令后面
bili account --cookie "SESSDATA=...; bili_jct=..."
```

或在当前执行目录创建 `.env` 文件：

```dotenv
BILI_COOKIE="SESSDATA=...; bili_jct=..."
BILI_COOKIE_FILE=./cookie.txt
BILI_DOWNLOAD_DIR=./downloads
```

`.env` 只会读取当前执行目录下的文件，不会向上级目录查找；进程环境变量优先级高于 `.env`。

### 搜索

```bash
# 按关键词搜索视频（默认综合排序前 20 条）
bili search 美景

# 排序：totalrank 综合、click 播放、pubdate 最新、dm 弹幕、stow 收藏
bili search 美景 --order pubdate --limit 30

# 搜索视频并下载到本地
bili search 美景 --order pubdate --limit 1 --download --out ./downloads

# 搜索 UP 主
bili search-up 美景 --limit 5
```

### UP 主信息与投稿

```bash
# UP 主信息（up / up-info / up_info）
bili up 123456
bili up-info 123456
bili up_info 123456

# 搜索该 UP 主空间内包含关键词的投稿
bili up 123456 美景

# 列出全部投稿，支持序号范围 N 或 A-B
bili up 123456 --all
bili up 123456 --all --range 20-100

# 查到的投稿直接下载
bili up 123456 --all --range 1-5 --download
```

### 动态

```bash
# 获取最近一页动态；--all 翻页获取全部（每页间隔 1~2 秒）
bili dynamics 123456
bili dynamics 123456 --all --limit 20

# 只取视频或图文
bili dynamics 123456 --type video --max-duration 30 --limit 5
bili dynamics 123456 --type image --limit 3

# 获取并下载视频、图片到本地
bili dynamics 123456 --type video --limit 2 --download
```

### 视频信息与下载

```bash
# 查询视频信息与状态（bv / bv-info / bv_info）
bili bv BV1234567890
bili bv-info BV1234567890
bili bv_info BV1234567890

# 下载指定 BV、视频链接或 b23.tv 短链，可一次传多个
bili download BV1234567890
bili download "https://www.bilibili.com/video/BV1234567890" --out ./downloads

# 多 P 视频：下载全部/指定分P
bili download BV1234567890 --part all
bili download BV1234567890 --part 1,3
bili download BV1234567890 --part 1-3

# 清晰度、编码与音质
bili download BV1234567890 --quality 1080p
bili download BV1234567890 --quality 4k --codec avc --audio-quality high
bili download BV1234567890 --codec hevc

# 仅下载音频（保存为 .m4a）
bili --audio-only download BV1234567890

# 保存元数据与封面
bili --save-metadata --save-cover download BV1234567890

# 同时保存弹幕 XML（默认不下载）
bili --save-danmaku download BV1234567890

# 分片并发数（默认 8，1 表示关闭分片）
bili --shard-workers 8 download BV1234567890

# 关闭进度显示
bili --no-progress download BV1234567890

# 重试上次失败的下载任务（失败记录默认在下载目录的 .failures.json）
bili download --retry-failed
```

### 关注列表

```bash
# 列出自己关注的 UP 主（自动翻页，默认全部）
bili followings

# 只列出前 20 个
bili followings --limit 20
```

### 收藏夹与合集

```bash
# 列出自己创建的收藏夹
bili folders

# 查看指定收藏夹基本信息（fav-info / fav_info）
bili fav-info 默认收藏夹
bili fav_info 默认收藏夹

# 查询自己收藏夹内的视频
bili fav 默认收藏夹

# 下载收藏夹视频
bili fav 默认收藏夹 --download

# 过滤后批量下载或删除
bili fav 默认收藏夹 --since 2025-01-01 --before 2026-01-01 --min-duration 1 --max-duration 60 --keyword 美景 --range 1-20 --download

# 下载并从收藏夹删除（先下载，下载失败时不会执行删除）
bili fav 默认收藏夹 --download --delete

# 按 id 查询合集或收藏夹内全部视频（自动识别类型）
bili collection 100000
bili collection 100000 --range 1-10 --download

# 查询自己收藏的收藏夹与合集
bili collected

# 查询指定 UP 创建的收藏夹与合集
bili author 123456
```

### 配置持久化（仅 CLI）

配置文件默认位于 `~/.config/bili-auto/config.json`，可通过 `BILI_CONFIG_FILE` 指定其他路径。该持久化仅由命令行使用；Python 导入调用请使用 `BiliConfig` 显式传参。

```bash
bili config path
bili config show
bili config set out ./downloads
bili config set quality 1080p
bili config set audio_only true
bili config get quality
bili config unset audio_only
```

可配置项：`out`、`ffmpeg`、`quality`、`codec`、`audio_quality`、`parts`、`shard_workers`、`audio_only`、`save_metadata`、`save_cover`、`save_danmaku`、`progress`。

优先级：命令行参数 > 进程环境变量 / 当前目录 `.env` > 配置文件 > 默认值。

### 全局参数

| 参数 | 说明 |
|---|---|
| `--cookie COOKIE` | 登录 Cookie，默认读取 `BILI_COOKIE` 环境变量或本地 Cookie 文件 |
| `--json` | 以 JSON 格式输出（下载进度写入 stderr） |
| `--out DIR` | 下载保存目录，默认读取 `BILI_DOWNLOAD_DIR`、配置或 `./downloads` |
| `--ffmpeg PATH` | ffmpeg 可执行文件路径，默认读取 `FFMPEG_PATH`、配置或 `ffmpeg` |
| `--quality QUALITY` | 清晰度：`best`、`360p`、`480p`、`720p`、`1080p`、`1080p+`、`1080p60`、`4k`、`hdr`、`dolby`、`8k` 或 qn 数字 |
| `--codec CODEC` | 视频编码：`auto`、`avc`/`h264`、`hevc`/`h265`、`av1` |
| `--audio-quality QUALITY` | 音质：`best`、`low`、`medium`、`high`、`dolby`、`hires` 或数字 id |
| `--audio-only` | 仅下载音频，保存为 `.m4a`；支持 `--no-audio-only` 覆盖配置 |
| `--part PART` | 分 P：`all`、`1`、`1,2,3`、`1-3`，默认只下载第 1 P |
| `--save-metadata` | 下载视频时保存 `.info.json` 元数据，支持 `--no-save-metadata` |
| `--save-cover` | 下载视频时保存封面图，支持 `--no-save-cover` |
| `--save-danmaku` | 下载视频时保存同名 `.xml` 弹幕文件，默认不下载；支持 `--no-save-danmaku` |
| `--progress` | 显示下载进度，支持 `--no-progress` |
| `--shard-workers N` | 大文件分片下载并发数，1 表示关闭分片，默认 8 |
| `--version` | 显示版本号 |

`download` 命令额外支持 `--retry-failed`。

## Python 导入使用

导入调用不会自动读取环境变量、`.env`、配置文件或本地 Cookie 文件，下面的配置与 Cookie 均为显式传入。

### 配置类 BiliConfig（可选）

`BiliConfig` 是可选的统一配置方式，适合需要复用同一组 Cookie/下载参数的场景；不使用 `BiliConfig` 时，直接构造 `BiliClient(cookie)`、`AsyncBiliClient(cookie)`、`Downloader(client, ...)` 的原有方式完全保留，两种方式等价，按需选择。

使用 `BiliConfig` 时，Cookie 和所有下载配置都在代码中传入：

```python
from bili_auto import BiliClient, BiliConfig, Downloader

config = BiliConfig(
    cookie="SESSDATA=...; bili_jct=...",  # 不需要登录态时传 ""
    out="./downloads",
    ffmpeg_path="/opt/homebrew/bin/ffmpeg",
    quality="1080p",
    codec="avc",
    audio_quality="high",
    audio_only=False,
    parts=None,
    save_metadata=False,
    save_cover=False,
    save_danmaku=False,
    show_progress=True,
    max_workers=4,
    shard_workers=8,
    failures_file="./downloads/.failures.json",
    max_retries=3,
    cache_ttl=60.0,
)

# 客户端和下载器统一通过 from_config 读取同一份配置
with BiliClient.from_config(config) as client:
    account = client.account()
    with Downloader.from_config(config, client, progress=print) as dl:
        dl.download_parts("BV1234567890", parts="all")

# 也可以不传 client，由下载器自行创建客户端并在退出时关闭
with Downloader.from_config(config, progress=print) as dl:
    dl.download_parts("BV1234567890", parts="all")

# 异步客户端同样支持
# async with AsyncBiliClient.from_config(config) as client: ...
```

`config.client()`、`config.async_client()`、`config.downloader(...)` 是上述 `from_config` 的等价快捷方式。

不使用 `BiliConfig` 时，直接使用构造函数显式传参（原有用法保持不变）：

### 客户端调用

```python
from bili_auto import BiliClient, BiliError

with BiliClient("SESSDATA=...; bili_jct=...") as client:
    account = client.account()

    # UP 主信息与投稿
    info = client.up_info(123456)
    videos = client.search_up_videos(123456, "美景", start=1, end=20)
    all_videos = client.search_up_videos(123456)

    # 视频信息与状态（不可用时 video() 抛错，bv_info() 返回状态）
    video_info = client.bv_info("BV1234567890")
    status = video_info.get("status")  # normal / not_found / invisible / reviewing / up_only
    video = client.video("BV1234567890")

    # 搜索
    users = client.search_ups("美景", limit=5)
    result = client.search_videos("美景", order="pubdate", limit=10)

    # 动态（返回新到旧）
    dynamics = client.up_dynamics(123456, all_pages=False)

    # 收藏夹基本信息与合集
    folders = client.fav_folders()
    folder_meta = client.fav_info("默认收藏夹")
    folder = client.folder_videos("默认收藏夹")
    collection = client.collection_videos(100000)
    collected = client.collected_folders()
    author_collections = client.up_collections(123456)
```

### 异步客户端

```python
import asyncio
from bili_auto import AsyncBiliClient

async def main():
    # 与同步客户端一致：Cookie 必须显式传入
    async with AsyncBiliClient("SESSDATA=...; bili_jct=...") as client:
        users, videos, info = await asyncio.gather(
            client.search_ups("美景", limit=5),
            client.search_videos("美景", order="pubdate", limit=10),
            client.video("BV1234567890"),
        )
        dynamics = await client.up_dynamics(123456)
        folders = await client.fav_folders()
        return users, videos, info, dynamics, folders

result = asyncio.run(main())
```

`AsyncBiliClient` 与同步 `BiliClient` 保持相同的方法名、返回结构和缓存/重试策略。

需要指定 Cookie 时：

```python
from bili_auto import BiliClient

# 需要登录态时显式传入 Cookie（包调用不会读取环境变量或本地文件）
with BiliClient("SESSDATA=...; bili_jct=...") as client:
    print(client.account())

# 不使用 Cookie 访问公开接口
with BiliClient("") as client:
    print(client.video("BV1234567890"))
```

除 JSON/列表结果外，接口统一使用常见字段：

- 视频条目：`bvid`、`aid`、`title`、`author`、`duration`（秒）、`pubtime`（时间戳）
- 动态条目：`type`（`video` / `image`）、`dynamic_id`、`up_mid`、`author`、`pubtime`
- 收藏夹/合集：`source`、`id`、`title`、`owner`、`owner_mid`、`videos`

接口失败统一抛出 `BiliError`。

### 扫码登录

```python
from bili_auto import BiliClient

with BiliClient("") as client:
    cookie = client.qr_login(on_qr=print)  # on_qr 收到二维码内容，可按需自行渲染

print(cookie)  # 仅返回 Cookie 字符串，由调用方自行保存或传入 BiliClient/BiliConfig
```

包调用方式不会自动写入任何 Cookie 文件；需要本地 Cookie 持久化时使用命令行 `bili login`。

### 下载

可以直接在 `BiliClient` 上调用下载方法（内部自动创建并关闭 `Downloader`，无需额外导入下载类）：

```python
from bili_auto import BiliClient

with BiliClient("SESSDATA=...; bili_jct=...") as client:
    # 按 BV、视频链接或 b23 短链下载
    path = client.download_bvid("BV1234567890", out_dir="./downloads")
    path = client.download("https://www.bilibili.com/video/BV1234567890")

    # 多 P、清晰度、仅音频、元数据/封面等参数与 Downloader 构造参数一致
    paths = client.download_parts("BV1234567890", parts="all", quality="1080p")
    client.download_bvid("BV1234567890", audio_only=True, out_dir="./downloads")

    # 批量下载视频列表
    videos = client.search_videos("美景", limit=2)
    client.download_videos(videos, subject="美景", out_dir="./downloads")

    # 下载动态 / 图文图片
    dynamics = client.up_dynamics(123456)
    client.download_dynamic(dynamics[0], out_dir="./downloads")
    client.download_images(
        {"dynamic_id": "1234567890123456789", "title": "图片动态", "pics": ["https://i0.hdslb.com/bfs/new_dyn/xxx.png"]},
        subject="测试作者",
    )

    # 需要失败记录、重试等更底层能力时，可直接获取下载器
    with client.downloader("./downloads", quality="1080p") as dl:
        dl.download_bvid("BV1234567890")
        records = dl.load_failures()
```

直接使用 `Downloader` 类的方式：

```python
from bili_auto import BiliClient, Downloader

with BiliClient("SESSDATA=...; bili_jct=...") as client:
    with Downloader(
        client,
        "./downloads",
        progress=print,
        ffmpeg_path="/opt/homebrew/bin/ffmpeg",  # 可显式指定 ffmpeg 路径
        max_workers=4,
        shard_workers=8,
        quality="1080p",
        codec="avc",
        audio_quality="high",
        audio_only=False,
        parts=None,
        save_metadata=True,
        save_cover=True,
        save_danmaku=True,
        show_progress=True,
        failures_file="./downloads/.failures.json",  # 显式指定后才会持久化失败记录
    ) as dl:
        # 按 BV、视频链接或 b23 短链下载单个视频（默认第一 P，返回 Path）
        bvid = dl.resolve_bvid("https://www.bilibili.com/video/BV1234567890")
        path = dl.download_bvid(bvid)

        # 多 P：返回 Path 列表
        parts = dl.download_parts("BV1234567890", parts="all")
        one_part = dl.download_parts("BV1234567890", parts="2")
        selected = dl.download_parts("BV1234567890", parts=[1, 3])

        # 仅下载音频：构造 Downloader 时设置 audio_only=True，输出为 .m4a
        # audio_paths = dl.download_parts("BV1234567890", parts=1, subject="测试作者")

        # 批量下载视频列表（条目含 bvid、title，下载后写回 path/paths）
        videos = client.search_videos("美景", order="pubdate", limit=2)
        paths = dl.download_videos(videos, subject="美景")

        # 下载动态（视频自动识别，图文下载全部图片）
        dynamics = client.up_dynamics(123456, all_pages=False)
        dl.download_dynamic(dynamics[0])

        # 单独下载图文动态图片
        dl.download_images(
            {
                "dynamic_id": "1234567890123456789",
                "title": "图片动态",
                "pics": ["https://i0.hdslb.com/bfs/new_dyn/xxx.png"],
            },
            subject="测试作者",
        )

        # 查看和重试失败记录（传入了 failures_file 才从文件读取）
        records = dl.load_failures()
        for record in records:
            if record.get("type") == "video":
                dl.download_parts(
                    record["bvid"],
                    title=record.get("title", ""),
                    subject=record.get("subject", ""),
                    parts=record.get("parts"),
                )
```

下载目录结构：

```text
downloads/
├── .failures.json                  # 下载失败记录（有失败时生成）
├── 作者或收藏夹名/
│   ├── 视频标题.mp4                 # 默认第一 P
│   ├── 视频标题 - P02 第二课.mp4    # 多 P 文件名自动追加分 P 序号与标题
│   ├── 视频标题.m4a                 # --audio-only 音频
│   ├── 视频标题.info.json           # --save-metadata
│   ├── 视频标题.jpg                 # --save-cover
│   ├── 视频标题.xml                 # --save-danmaku 弹幕
│   └── 动态ID_标题[_序号].jpg
```

已存在的非空目标文件会自动跳过；图片先写入 `.part` 临时文件，完成后重命名；视频先下载到临时目录，合并成功后再移动到目标路径。大文件媒体流会自动探测 Range 支持并按分片并发下载。批量下载时单个任务失败不会中断其他任务：包调用需显式传入 `failures_file` 才会写入文件（否则仅保存在内存 `downloader.failures` 中），命令行会写入下载目录 `.failures.json`，并可用 `download --retry-failed` 重试。

包调用方式的配置统一通过 `BiliConfig` 显式传入，不会读写配置文件或 Cookie 文件；配置文件与 Cookie 文件的持久化只由命令行管理。

## 环境变量、`.env` 与配置文件（仅 CLI）

以下配置仅对命令行 `bili` 生效：优先从进程环境变量读取，其次读取当前执行目录 `.env`，再读取 `~/.config/bili-auto/config.json`（可通过 `BILI_CONFIG_FILE` 指定），最后使用默认值。通过 Python 导入调用时不会读取这些配置，也不会读写 Cookie 文件，请使用 `BiliConfig` 或构造参数显式传入。

| 变量 | 说明 |
|---|---|
| `BILI_COOKIE` | 登录 Cookie；未使用 `--cookie` 时读取 |
| `BILI_COOKIE_FILE` | 自定义本地 Cookie 文件路径；默认 `~/.config/bili-auto/cookie.txt`，相对路径按当前执行目录解析 |
| `BILI_CONFIG_FILE` | 自定义配置文件路径；默认 `~/.config/bili-auto/config.json` |
| `BILI_DOWNLOAD_DIR` | 默认下载保存目录；未传 `--out` 时使用，默认 `./downloads`，相对路径按当前执行目录解析 |
| `FFMPEG_PATH` | ffmpeg 可执行文件路径；未传 `--ffmpeg` 时使用，默认 `ffmpeg`；裸命令名走 `PATH`，含路径分隔符的相对路径按当前执行目录解析 |
| `BILI_QUALITY` | 默认清晰度 |
| `BILI_CODEC` | 默认编码 |
| `BILI_AUDIO_QUALITY` | 默认音质 |
| `BILI_AUDIO_ONLY` | 默认是否仅下载音频（布尔值） |
| `BILI_PARTS` | 默认分 P 选择 |
| `BILI_SAVE_METADATA` | 默认是否保存元数据（布尔值） |
| `BILI_SAVE_COVER` | 默认是否保存封面（布尔值） |
| `BILI_SAVE_DANMAKU` | 默认是否保存弹幕 XML（布尔值，默认 false） |
| `BILI_PROGRESS` | 默认是否显示进度（布尔值） |
| `BILI_SHARD_WORKERS` | 默认分片下载并发数 |

## 注意事项

- 通过包导入调用时不会读取 `BILI_*` 环境变量、`.env`、`config.json` 或 `cookie.txt`，也不会写入任何配置文件；所有配置与 Cookie 均需通过 `BiliConfig` 或构造参数显式传入。只有命令行 `bili` 会自动使用这些持久化配置。
- 部分接口（收藏夹、个人账号、空间投稿搜索等）需要有效登录 Cookie。
- 搜索接口已内置自动补充 buvid 指纹、请求间隔控制和指数退避重试；如仍遇到 412/风控，可稍后重试或使用登录 Cookie。
- 相同搜索参数的查询结果默认缓存 60 秒，可通过 `BiliClient(cache_ttl=0)` 关闭，通过 `max_retries=0` 关闭自动重试。
- 下载默认并发数为 4，可通过 `Downloader(..., max_workers=4)` 调整；媒体下载请求不携带登录 Cookie。
- 大文件分片下载默认 8 路并发，按约 1MB 最小分块动态切分均衡负载（总大小低于 2MB 时走单连接），可通过 `--shard-workers` 或 `Downloader(..., shard_workers=...)` 调整；设为 1 可关闭分片。
- 弹幕下载失败不会影响视频下载，仅记录日志；某些视频没有弹幕时不会生成 `.xml`。
- 下载高清晰度视频通常需要登录 Cookie；ffmpeg 缺失时 DASH 合并、仅音频转封装会报错。
- 批量下载失败的任务记录在下载目录的 `.failures.json`，成功重试后会自动移除；也可通过 `Downloader(..., failures_file=...)` 自定义路径。

## License

MIT
