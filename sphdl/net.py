"""很小的 HTTP 封装。测试可以替换 urlopen。"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

from sphdl.errors import DownloadError, SphError

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

API_TIMEOUT = 25
DOWNLOAD_TIMEOUT = 60


def urlopen(req: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(req, timeout=timeout)


def safe_text(raw: bytes, limit: int = 180) -> str:
    text = raw.decode("utf-8", errors="replace")
    text = text.replace("\n", " ").replace("\r", " ")
    return text[:limit]


def post_json(url: str, payload: dict, headers: dict, timeout: float = API_TIMEOUT) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urlopen(req, timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp else b""
        raise SphError(f"接口返回 HTTP {exc.code}：{safe_text(body)}") from None
    except urllib.error.URLError as exc:
        raise SphError(f"网络请求失败：{exc.reason}") from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SphError("接口没有返回 JSON") from None
    if not isinstance(parsed, dict):
        raise SphError("接口返回的不是对象")
    return parsed


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def peek_location(url: str, timeout: float = 15) -> str | None:
    """只看第一跳重定向，不继续访问。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    if host != "qq.com" and not host.endswith(".qq.com") and not host.endswith(".wechat.com"):
        return None
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    try:
        opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        location = exc.headers.get("Location") if exc.headers else None
        return location or None
    except (urllib.error.URLError, OSError):
        return None
    return None


def download_stream(url: str, dest, headers: dict, on_progress=None, max_bytes: int = 2 * 1024**3, timeout: float = DOWNLOAD_TIMEOUT) -> int:
    """把 URL 流式写入 dest。返回字节数。"""
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        resp_ctx = urlopen(req, timeout)
    except urllib.error.HTTPError as exc:
        raise DownloadError(f"下载失败，HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise DownloadError(f"下载失败：{exc.reason}") from None

    written = 0
    try:
        with resp_ctx as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            if total > max_bytes:
                raise DownloadError(f"文件有 {total} 字节，超过 {max_bytes} 字节上限")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise DownloadError(f"文件超过 {max_bytes} 字节上限")
                    out.write(chunk)
                    if on_progress:
                        on_progress(written, total)
    except DownloadError:
        dest.unlink(missing_ok=True)
        raise
    except urllib.error.URLError as exc:
        dest.unlink(missing_ok=True)
        raise DownloadError(f"下载中断：{exc.reason}") from None
    except OSError as exc:
        dest.unlink(missing_ok=True)
        raise DownloadError(f"写入失败：{exc.strerror or exc}") from None

    if written <= 0:
        dest.unlink(missing_ok=True)
        raise DownloadError("下载结果是空文件")
    return written
