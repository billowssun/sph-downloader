"""元宝网页登录态的读取和保存。函数不会把 Cookie 值写进异常或返回说明。"""

from __future__ import annotations

import os
from pathlib import Path

from sphdl.errors import LoginExpired

ENV_COOKIE = "SPH_YUANBAO_COOKIE"
ENV_COOKIE_FILE = "SPH_COOKIE_FILE"
REQUIRED_FIELDS = ("hy_user", "hy_token")
MAX_COOKIE_CHARS = 16384


def state_dir() -> Path:
    custom = os.environ.get("SPH_STATE_DIR", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    base = os.environ.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".config"
    return root / "sph-dl"


def default_cookie_file() -> Path:
    chosen = os.environ.get(ENV_COOKIE_FILE, "").strip()
    if chosen:
        return Path(chosen).expanduser().resolve()
    return state_dir() / "yuanbao.cookie"


def parse_cookie(cookie: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in (cookie or "").split(";"):
        item = item.strip()
        if "=" not in item:
            continue
        key, value = item.split("=", 1)
        out[key.strip()] = value.strip()
    return out


def missing_fields(cookie: str) -> list[str]:
    found = parse_cookie(cookie)
    return [key for key in REQUIRED_FIELDS if not found.get(key)]


def validate_cookie(cookie: str) -> str:
    text = (cookie or "").strip()
    if any(char in text for char in "\r\n"):
        raise LoginExpired("登录态里有换行，请粘贴成一行")
    if len(text) > MAX_COOKIE_CHARS:
        raise LoginExpired("登录态太长，不像元宝 Cookie")
    missing = missing_fields(text)
    if missing:
        raise LoginExpired("登录态缺少 " + "、".join(missing) + "。请从元宝网页的 Cookie 里复制这两个字段")
    user = parse_cookie(text)["hy_user"]
    if any(char in user for char in "\r\n"):
        raise LoginExpired("hy_user 含有非法字符")
    return text


def read_cookie_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text or None


def load_cookie(cli_path: str | None = None) -> tuple[str | None, str]:
    """返回 (cookie 或 None, 来源说明)。来源说明不含值。"""
    if cli_path:
        path = Path(cli_path).expanduser().resolve()
        return read_cookie_file(path), str(path)
    env_val = os.environ.get(ENV_COOKIE, "").strip()
    if env_val:
        return env_val, f"环境变量 {ENV_COOKIE}"
    path = default_cookie_file()
    return read_cookie_file(path), str(path)


def save_cookie(cookie: str, path: Path | None = None) -> Path:
    text = validate_cookie(cookie)
    dest = path or default_cookie_file()
    dest.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    dest.write_text(text + "\n", encoding="utf-8")
    os.chmod(dest, 0o600)
    return dest


def cookie_status(cookie: str | None) -> dict:
    if not cookie:
        return {"ready": False, "missing": list(REQUIRED_FIELDS)}
    missing = missing_fields(cookie)
    return {"ready": not missing, "missing": missing}
