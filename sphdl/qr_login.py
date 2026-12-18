"""用微信扫描元宝登录二维码，成功后只把 hy_user / hy_token 存到本机。"""

from __future__ import annotations

import base64
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from sphdl.cdp import DevTools, free_port, launch_chrome, stop_chrome, wait_page
from sphdl.errors import SphError
from sphdl.net import USER_AGENT

QR_PATH_RE = re.compile(r"/connect/qrcode/[A-Za-z0-9_-]+")
LOGIN_TIMEOUT = 180


def qr_path_from_html(html: str) -> str | None:
    match = QR_PATH_RE.search(html or "")
    return match.group(0) if match else None


def cookie_header_from_list(cookies: list[dict]) -> str | None:
    picked: dict[str, str] = {}
    for name in ("hy_user", "hy_token", "hy_source"):
        same = [item for item in cookies if item.get("name") == name and item.get("value")]
        yuanbao = [item for item in same if "yuanbao" in str(item.get("domain") or "")]
        chosen = (yuanbao or same)
        if chosen:
            picked[name] = str(chosen[0]["value"])
    if "hy_user" not in picked or "hy_token" not in picked:
        return None
    picked.setdefault("hy_source", "web")
    return "; ".join(f"{name}={picked[name]}" for name in ("hy_user", "hy_token", "hy_source"))


def public_error(exc: BaseException) -> str:
    text = str(exc).replace("\n", " ").replace("\r", " ")
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"(hy_token|hy_user)=[^\s;]+", r"\1=***", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return (text or "扫码登录失败")[:180]


class QrLogin:
    def __init__(self, on_success):
        self.on_success = on_success
        self._lock = threading.Lock()
        self._status = "idle"
        self._message = "尚未开始"
        self._image: str | None = None
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._proc = None
        self._profile: Path | None = None

    def start(self) -> None:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
        if running:
            return
        self._cancel.clear()
        self._set(status="starting", message="正在打开登录二维码", image=None)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            data = {"status": self._status, "message": self._message}
            if self._image and self._status in {"starting", "waiting"}:
                data["image"] = self._image
            return data

    def cancel(self) -> None:
        self._cancel.set()
        stop_chrome(self._proc)
        self._proc = None

    def _set(self, **fields) -> None:
        with self._lock:
            if "status" in fields:
                self._status = fields["status"]
            if "message" in fields:
                self._message = fields["message"]
            if "image" in fields:
                self._image = fields["image"]

    def _run(self) -> None:
        try:
            self._drive()
        except SphError as exc:
            if not self._cancel.is_set():
                self._set(status="error", message=public_error(exc), image=None)
        except Exception as exc:
            if not self._cancel.is_set():
                self._set(status="error", message=public_error(exc), image=None)
        finally:
            stop_chrome(self._proc)
            self._proc = None
            if self._profile is not None:
                shutil.rmtree(self._profile, ignore_errors=True)
                self._profile = None

    def _drive(self) -> None:
        profile = Path(tempfile.mkdtemp(prefix="sph-yb-"))
        self._profile = profile
        port = free_port()
        self._proc = launch_chrome(profile, port)
        devtools = DevTools(wait_page(port))
        try:
            devtools.send("Fetch.enable", {"patterns": [
                {"urlPattern": "*open.weixin.qq.com/connect/qrconnect*", "requestStage": "Response"},
            ]})
            devtools.send("Network.enable")
            devtools.send("Page.enable")
            devtools.send("Page.navigate", {"url": "https://yuanbao.tencent.com/"})
            deadline = time.time() + LOGIN_TIMEOUT
            last_path = ""
            last_cookie_check = 0.0
            opened_login = False
            while time.time() < deadline:
                if self._cancel.is_set():
                    return
                if not opened_login and time.time() > deadline - LOGIN_TIMEOUT + 8:
                    opened_login = True
                    devtools.send("Runtime.evaluate", {"expression": _CLICK_LOGIN})
                event = devtools.next_event(1.0)
                if event and event.get("method") == "Fetch.requestPaused":
                    path = self._take_qr_path(devtools, event)
                    if path and path != last_path:
                        last_path = path
                        self._publish_qr(path)
                if last_path and time.time() - last_cookie_check >= 1:
                    last_cookie_check = time.time()
                    header = cookie_header_from_list(
                        devtools.send("Network.getAllCookies").get("cookies") or []
                    )
                    if header:
                        self.on_success(header)
                        self._set(status="success", message="已登录，登录态已保存", image=None)
                        return
            self._set(status="expired", message="二维码超时了，请重新获取", image=None)
        finally:
            devtools.close()

    def _take_qr_path(self, devtools: DevTools, event: dict) -> str | None:
        params = event.get("params") or {}
        request_id = params.get("requestId")
        url = str((params.get("request") or {}).get("url") or "")
        path = None
        try:
            if request_id and "qrconnect" in url:
                body = devtools.send("Fetch.getResponseBody", {"requestId": request_id})
                raw = body.get("body") or ""
                if body.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", "replace")
                path = qr_path_from_html(raw)
        finally:
            if request_id:
                try:
                    devtools.send("Fetch.continueRequest", {"requestId": request_id})
                except SphError:
                    pass
        return path

    def _publish_qr(self, path: str) -> None:
        image = _download_qr(path)
        mime = "image/png" if image.startswith(b"\x89PNG") else "image/jpeg"
        encoded = base64.b64encode(image).decode()
        self._set(
            status="waiting",
            message="请用微信扫描二维码，并在手机上确认登录",
            image=f"data:{mime};base64,{encoded}",
        )


_CLICK_LOGIN = """(() => {
  if (document.querySelector('iframe')) return true;
  const btn = Array.from(document.querySelectorAll('button, a, div, span'))
    .find(el => /^(登录|Log In)$/i.test((el.innerText || '').trim()));
  if (btn) btn.click();
  return !!document.querySelector('iframe');
})()"""


def _download_qr(path: str) -> bytes:
    if not QR_PATH_RE.fullmatch(path):
        raise SphError("二维码地址不正确")
    request = urllib.request.Request(
        "https://open.weixin.qq.com" + path,
        headers={"User-Agent": USER_AGENT, "Referer": "https://open.weixin.qq.com/"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            data = resp.read()
    except Exception as exc:
        raise SphError(f"二维码图片下载失败：{exc.__class__.__name__}") from None
    if not data.startswith((b"\x89PNG", b"\xff\xd8")):
        raise SphError("二维码图片不是有效图片")
    return data
