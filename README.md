# bili-auto

Bilibili API 客户端与本地下载工具，支持扫码登录、UP 主信息与投稿查询、视频/UP 搜索、动态获取、收藏夹与合集查询，以及视频和图文动态的本地下载。

## 免责声明

本项目仅供学习与个人技术研究使用，请勿用于任何商业用途或违反相关法律法规、平台服务条款的场景。使用本项目产生的一切后果（包括但不限于账号受限、数据丢失、法律风险等）均由使用者自行承担，作者不承担任何责任。请合理控制请求频率，尊重平台规则。

支持两种使用方式：

- Python 导入调用（推荐作为库使用）
- 命令行调用（安装后提供 `bili` 命令，也支持 `python -m bili_auto`）

## 特性

- 扫码登录与 Cookie 本地持久化
- 账号信息检查
- UP 主信息、直播状态、空间投稿搜索
- 全站关键词视频搜索、UP 主搜索（支持排序、分页聚合）
- UP 主视频与图文动态获取
- BV 号视频信息查询
- 收藏夹查询与批量删除、合集/收藏夹视频查询
- 收藏的收藏夹/合集列表、指定 UP 创建的收藏夹/合集列表
- 视频本地下载：DASH 音视频流自动用 ffmpeg 合并，无 DASH 时自动回退 durl 直链/分段拼接，支持断点续传与失败重试
- 图文动态图片下载，支持多图序号命名
- 列表命令支持 `--download` 直接下载查到的内容
- 支持 `--json` 机器可读输出
- 自动补充 buvid 指纹 Cookie，降低 412 与风控概率
- 搜索请求自动限速、遇 412/-352/429 等自动刷新指纹并退避重试
- 相同搜索参数默认缓存 60 秒，多页搜索并发请求
- 下载支持批量并发、DASH 音视频并行、durl 分段并行，已存在文件直接跳过

## 安装

要求 Python >= 3.10，视频合并需要系统安装 `ffmpeg` 并加入 `PATH`。

```bash
pip install bili-auto
```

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

Cookie 默认保存在当前用户主目录下的 `~/.config/bili-auto/cookie.txt`（绝对路径，与执行命令时所在目录无关），后续命令会自动读取。

Cookie 读取优先级：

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
# UP 主信息
bili up 123456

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
# 查询视频信息
bili bv BV1234567890

# 下载指定 BV、视频链接或 b23.tv 短链，可一次传多个
bili download BV1234567890
bili download "https://www.bilibili.com/video/BV1234567890" --out ./downloads
```

### 收藏夹与合集

```bash
# 查询自己收藏夹内的视频
bili fav 默认收藏夹

# 下载收藏夹视频
bili fav 默认收藏夹 --download

# 下载并从收藏夹删除（先下载，下载失败时不会执行删除）
bili fav 默认收藏夹 --download --delete

# 按 id 查询合集或收藏夹内全部视频（自动识别类型）
bili collection 100000
bili collection 100000 --download

# 查询自己收藏的收藏夹与合集
bili collected

# 查询指定 UP 创建的收藏夹与合集
bili author 123456
```

### 全局参数

| 参数 | 说明 |
|---|---|
| `--cookie COOKIE` | 登录 Cookie，默认读取 `BILI_COOKIE` 环境变量或本地 Cookie 文件 |
| `--json` | 以 JSON 格式输出（下载进度写入 stderr） |
| `--out DIR` | 下载保存目录，默认读取 `BILI_DOWNLOAD_DIR` 或 `./downloads` |
| `--version` | 显示版本号 |

## Python 导入使用

### 客户端调用

```python
from bili_auto import BiliClient, BiliError

with BiliClient() as client:  # 自动读取 BILI_COOKIE 或本地 Cookie 文件
    account = client.account()

    # UP 主信息与投稿
    info = client.up_info(123456)
    videos = client.search_up_videos(123456, "美景", start=1, end=20)
    all_videos = client.search_up_videos(123456)

    # 搜索
    users = client.search_ups("美景", limit=5)
    result = client.search_videos("美景", order="pubdate", limit=10)

    # 动态（返回新到旧）
    dynamics = client.up_dynamics(123456, all_pages=False)

    # 视频信息
    video = client.video("BV1234567890")

    # 收藏夹与合集
    folder = client.folder_videos("默认收藏夹")
    collection = client.collection_videos(100000)
    collected = client.collected_folders()
    author_collections = client.up_collections(123456)
```

需要指定 Cookie 时：

```python
from bili_auto import BiliClient

# 显式传入
with BiliClient("SESSDATA=...; bili_jct=...") as client:
    print(client.account())

# 不传 cookie 时自动读取：BILI_COOKIE（进程环境变量或当前目录 .env）-> 本地 Cookie 文件
with BiliClient() as client:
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

### 扫码登录与 Cookie 文件

```python
from bili_auto import BiliClient, save_cookie

with BiliClient("") as client:
    cookie = client.qr_login(on_qr=print)  # on_qr 收到二维码内容，可按需自行渲染

path = save_cookie(cookie)  # 默认保存到 ~/.config/bili-auto/cookie.txt
print(path)
```

`save_cookie` 默认写入用户主目录下的 `~/.config/bili-auto/cookie.txt`，与当前工作目录无关；可通过 `BILI_COOKIE_FILE` 指定其他路径。

也可以直接使用 Cookie 文件辅助函数：

```python
from bili_auto import cookie_file_path, load_cookie, save_cookie

print(cookie_file_path())
cookie = load_cookie()
```

### 下载

```python
from bili_auto import BiliClient, Downloader

with BiliClient() as client:
    with Downloader(client, "./downloads", progress=print) as dl:
        # 按 BV、视频链接或 b23 短链下载单个视频
        bvid = dl.resolve_bvid("https://www.bilibili.com/video/BV1234567890")
        path = dl.download_bvid(bvid)

        # 批量下载视频列表（条目含 bvid、title，下载后自动补充 path 字段）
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
```

下载目录结构：

```text
downloads/
├── 作者或收藏夹名/
│   └── 视频标题.mp4
└── 作者或收藏夹名/
    └── 动态ID_标题[_序号].jpg
```

已存在的非空目标文件会自动跳过；图片先写入 `.part` 临时文件，完成后重命名；视频先下载到临时目录，合并成功后再移动到目标路径。

## 环境变量与 `.env`

以下配置既可以通过进程环境变量设置，也可以写在当前执行目录的 `.env` 文件中；进程环境变量优先于 `.env`。

| 变量 | 说明 |
|---|---|
| `BILI_COOKIE` | 登录 Cookie；未使用 `--cookie` 或显式传入 `BiliClient(cookie=...)` 时读取 |
| `BILI_COOKIE_FILE` | 自定义本地 Cookie 文件路径；默认 `~/.config/bili-auto/cookie.txt`，相对路径按当前执行目录解析 |
| `BILI_DOWNLOAD_DIR` | 默认下载保存目录；未传 `--out` 时使用，默认 `./downloads`，相对路径按当前执行目录解析 |

## 注意事项

- 部分接口（收藏夹、个人账号、空间投稿搜索等）需要有效登录 Cookie。
- 搜索接口已内置自动补充 buvid 指纹、请求间隔控制和指数退避重试；如仍遇到 412/风控，可稍后重试或使用登录 Cookie。
- 相同搜索参数的查询结果默认缓存 60 秒，可通过 `BiliClient(cache_ttl=0)` 关闭，通过 `max_retries=0` 关闭自动重试。
- 下载默认并发数为 4，可通过 `Downloader(..., max_workers=4)` 调整；媒体下载请求不携带登录 Cookie。
- 下载高清晰度视频通常需要登录 Cookie；ffmpeg 缺失时 DASH 合并会报错。

## License

MIT
