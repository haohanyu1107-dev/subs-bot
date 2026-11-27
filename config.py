from __future__ import annotations

import os
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        # .env 里常见的 FOO="bar" / FOO='bar' 写法要剥掉引号，否则带引号的值会被原样使用
        # （比如 TOKEN 两侧多一对引号，请求就全部 401）。
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except ValueError:
        return default
    if value < minimum:
        return default
    return min(value, maximum) if maximum is not None else value


ROOT = Path(__file__).resolve().parent
_load_dotenv(ROOT / ".env")

BOT_TOKEN = os.environ["BOT_TOKEN"]
BOT_USERNAME = os.environ.get("BOT_USERNAME", "your_bot_username").lstrip("@")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
ALLOWED_USER_IDS = {
    int(x.strip())
    for x in os.environ.get("ALLOWED_USER_IDS", "").split(",")
    if x.strip().isdigit()
}
# 2026-11-27：管理员与「被授权用户」分家。ADMIN_IDS 未配置时沿用 ALLOWED_USER_IDS
# （历史部署行为不变），但「名单为空」不再等于「人人可用」——见 bot.allowed()。
ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", os.environ.get("ALLOWED_USER_IDS", "")).split(",")
    if x.strip().isdigit()
}
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8787").rstrip("/")
# 默认只监听本机：对外一律由 nginx 反代，漏配 HTTP_HOST 时也不会把端口直接暴露到公网。
HTTP_HOST = os.environ.get("HTTP_HOST", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HTTP_PORT", "8787"))
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
DB_PATH = Path(os.environ.get("DB_PATH", str(DATA_DIR / "subs.db")))
MAX_DOCUMENT_BYTES = _env_int("MAX_DOCUMENT_BYTES", 10 * 1024 * 1024, 1, 50 * 1024 * 1024)
MAX_IMPORTED_NODES = _env_int("MAX_IMPORTED_NODES", 500, 1, 5000)
MAX_IMPORTED_SUBSCRIPTIONS = _env_int("MAX_IMPORTED_SUBSCRIPTIONS", 20, 1, 100)
AUTO_FLOW_REFRESH = _env_int("AUTO_FLOW_REFRESH", 1, 0, 1) == 1
AUTO_FLOW_REFRESH_MINUTES = _env_int("AUTO_FLOW_REFRESH_MINUTES", 10080, 15, 10080)
DATA_DIR.mkdir(parents=True, exist_ok=True)

# 2026-11-22：Sub-Store 引擎接入（py 端渲染走 127.0.0.1:8789，自动吃到引擎升级）。
# SUBSTORE_ENGINE_FMT=0 可一键关闭（回退纯 convert.py 本地渲染，行为与历史版本一致）。
SUBSTORE_ENGINE_URL = os.environ.get("SUBSTORE_ENGINE_URL", "http://127.0.0.1:8789").rstrip("/")
SUBSTORE_ENGINE_FMT = _env_int("SUBSTORE_ENGINE_FMT", 1, 0, 1) == 1
SUBSTORE_ENGINE_TIMEOUT = _env_int("SUBSTORE_ENGINE_TIMEOUT", 25, 5, 120)
