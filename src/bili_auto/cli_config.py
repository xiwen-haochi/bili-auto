"""命令行专用配置持久化：环境变量/.env、Cookie 文件、config.json。

仅由 CLI 使用；通过包导入调用时不会读取或写入这里的任何本地文件。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

BOOL_KEYS = frozenset(
    {"audio_only", "save_metadata", "save_cover", "save_danmaku", "progress"}
)
INT_KEYS = frozenset({"shard_workers"})
CONFIG_KEYS = (
    "out",
    "ffmpeg",
    "quality",
    "codec",
    "audio_quality",
    "parts",
    "shard_workers",
    "audio_only",
    "save_metadata",
    "save_cover",
    "save_danmaku",
    "progress",
)


def _read_dotenv() -> dict[str, str]:
    """读取当前工作目录 .env 文件中的键值对，忽略空行和注释。"""
    try:
        lines = (Path.cwd() / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export ") :].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def env_value(name: str, default: str = "") -> str:
    """读取配置：进程环境变量优先，其次当前工作目录 .env，最后返回默认值。"""
    value = os.environ.get(name)
    if value:
        return value
    return _read_dotenv().get(name, default)


def cookie_file_path() -> Path:
    """本地 Cookie 保存路径，可用 BILI_COOKIE_FILE 覆盖，默认在用户主目录下。"""
    custom = env_value("BILI_COOKIE_FILE")
    if custom:
        path = Path(custom).expanduser()
        return path if path.is_absolute() else Path.cwd() / path
    return Path.home() / ".config" / "bili-auto" / "cookie.txt"


def load_cookie() -> str:
    """读取本地保存的 Cookie，不存在或为空时返回空字符串。"""
    try:
        return cookie_file_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def save_cookie(cookie: str) -> Path:
    """原子写入 Cookie 文件，创建时即限制为仅当前用户可读写。"""
    path = cookie_file_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(cookie.strip())
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def config_file_path() -> Path:
    """配置文件路径，可用 BILI_CONFIG_FILE 覆盖，默认在用户主目录下。"""
    custom = env_value("BILI_CONFIG_FILE")
    if custom:
        path = Path(custom).expanduser()
        return path if path.is_absolute() else Path.cwd() / path
    return Path.home() / ".config" / "bili-auto" / "config.json"


def load_config() -> dict:
    try:
        data = json.loads(config_file_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_config(config: dict) -> Path:
    path = config_file_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    try:
        tmp_path.chmod(0o600)
    except OSError:
        pass
    os.replace(tmp_path, path)
    return path


def parse_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def parse_int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def config_or_env(key: str, env_name: str, default=None):
    """配置优先级：进程环境变量 / 当前目录 .env > 配置文件 > 默认值。"""
    env = env_value(env_name)
    if env != "":
        return env
    return load_config().get(key, default)


def parse_config_value(key: str, raw):
    if key in BOOL_KEYS:
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        raise ValueError(f"{key} 需要布尔值（true/false）：{raw}")
    if key in INT_KEYS:
        try:
            value = int(str(raw).strip())
        except ValueError as exc:
            raise ValueError(f"{key} 需要整数：{raw}") from exc
        if key == "shard_workers" and value < 1:
            raise ValueError("shard_workers 需 >= 1")
        return value
    return str(raw)


def set_config_value(key: str, raw) -> tuple[dict, object]:
    if key not in CONFIG_KEYS:
        raise ValueError(f"未知配置项：{key}；可选：{', '.join(CONFIG_KEYS)}")
    value = parse_config_value(key, raw)
    config = load_config()
    config[key] = value
    save_config(config)
    return config, value


def unset_config_value(key: str) -> dict:
    if key not in CONFIG_KEYS:
        raise ValueError(f"未知配置项：{key}；可选：{', '.join(CONFIG_KEYS)}")
    config = load_config()
    config.pop(key, None)
    save_config(config)
    return config
