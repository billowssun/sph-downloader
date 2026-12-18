"""只监听本机的下载页面。"""

from __future__ import annotations

import json
import mimetypes
import os
import signal
import threading
import traceback
import uuid
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sphdl.auth import ENV_COOKIE, cookie_status, default_cookie_file, read_cookie_file, save_cookie, validate_cookie
from sphdl.download import DEFAULT_MAX_BYTES, save_media
from sphdl.errors import SphError
from sphdl.qr_login import QrLogin, public_error
from sphdl.resolve import resolve_link

PAGE_PATH = Path(__file__).with_name("page.html")
MAX_BODY = 1_000_000


class App:
    def __init__(self, download_dir: Path, cookie_path: Path | None = None, resolver=None, saver=None, max_bytes: int = DEFAULT_MAX_BYTES, login_factory=None):
        self.download_dir = Path(download_dir)
        self.cookie_path = Path(cookie_path) if cookie_path else default_cookie_file()
        self.resolver = resolver or resolve_link
        self.saver = saver or save_media
        self.max_bytes = max_bytes
        self.login_factory = login_factory or QrLogin
        self.cookie_memory: str | None = None
        self.jobs: dict[str, Job] = {}
        self.job_order: list[str] = []
        self.lock = threading.Lock()
        self._login = None
        self._login_lock = threading.Lock()

    def cookie(self) -> str | None:
        if self.cookie_memory is not None:
            return self.cookie_memory or None
        filed = read_cookie_file(self.cookie_path)
        if filed:
            return filed
        env = os.environ.get(ENV_COOKIE, "").strip()
        return env or None

    def set_cookie(self, value: str) -> None:
        text = validate_cookie(value)
        save_cookie(text, self.cookie_path)
        self.cookie_memory = text

    def clear_cookie(self) -> None:
        self.cookie_memory = ""
        if self.cookie_path.is_file():
            self.cookie_path.unlink()

    def qr_view(self) -> dict:
        with self._login_lock:
            login = self._login
        if login is None:
            return _public_qr({"status": "idle", "message": "尚未开始"})
        return _public_qr(login.snapshot())

    def start_qr(self, restart: bool = False) -> dict:
        with self._login_lock:
            current = self._login
            if not restart and current is not None and current.snapshot().get("status") in {"starting", "waiting"}:
                return _public_qr(current.snapshot())
            if current is not None:
                current.cancel()
            login = self.login_factory(self.set_cookie)
            self._login = login
            login.start()
            return _public_qr(login.snapshot())

    def stop(self) -> None:
        with self._login_lock:
            login = self._login
        if login is not None:
            login.cancel()

    def status(self) -> dict:
        current = self.cookie()
        info = cookie_status(current)
        info["cookie_path"] = str(self.cookie_path)
        info["download_dir"] = str(self.download_dir)
        return info

    def preview(self, text: str) -> dict:
        return self.resolver(text, self.cookie(), "h264").to_public_dict()

    def start_download(self, text: str, quality: str) -> str:
        if quality not in {"h264", "h265", "auto"}:
            quality = "h264"
        if quality == "auto":
            quality = "h264"
        job = Job(uuid.uuid4().hex)
        with self.lock:
            self.jobs[job.id] = job
            self.job_order.append(job.id)
            while len(self.job_order) > 30:
                old = self.job_order.pop(0)
                self.jobs.pop(old, None)
        threading.Thread(target=self._run_job, args=(job, text, quality), daemon=True).start()
        return job.id

    def job_snapshot(self, job_id: str) -> dict | None:
        job = self.jobs.get(job_id)
        if not job:
            return None
        return job.snapshot()

    def _run_job(self, job: Job, text: str, quality: str) -> None:
        try:
            job.update(status="running", message="正在解析")
            resolved = self.resolver(text, self.cookie(), quality)
            job.update(meta=resolved.to_public_dict(), message="正在下载")

            def progress(label: str, done: int, total: int) -> None:
                if total:
                    message = f"{label} {done * 100 // total}%"
                else:
                    message = f"{label} {done // 1024} KB"
                job.update(message=message, bytes_done=done, bytes_total=total)

            result = self.saver(resolved, self.download_dir, on_progress=progress, max_bytes=self.max_bytes)
            job.update(status="done", message="已保存", result=_public_result(result), meta=result.get("meta"))
        except SphError as exc:
            job.update(status="error", message=str(exc), error=str(exc))
        except Exception:
            traceback.print_exc()
            job.update(status="error", message="下载失败", error="下载失败")


class Job:
    def __init__(self, job_id: str):
        self.id = job_id
        self.status = "queued"
        self.message = "排队中"
        self.error = None
        self.meta = None
        self.result = None
        self.bytes_done = 0
        self.bytes_total = 0
        self._lock = threading.Lock()

    def update(self, **fields) -> None:
        with self._lock:
            for key, value in fields.items():
                setattr(self, key, value)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "status": self.status,
                "message": self.message,
                "error": self.error,
                "meta": self.meta,
                "result": self.result,
                "bytes_done": self.bytes_done,
                "bytes_total": self.bytes_total,
            }


def _public_qr(payload: dict) -> dict:
    status = str(payload.get("status") or "idle")
    if status not in {"idle", "starting", "waiting", "success", "error", "expired"}:
        status = "error"
    message = public_error(SphError(str(payload.get("message") or "")))
    out = {"status": status, "message": message}
    image = payload.get("image")
    if (
        status in {"starting", "waiting"}
        and isinstance(image, str)
        and image.startswith(("data:image/png;base64,", "data:image/jpeg;base64,"))
        and len(image) <= 1_500_000
    ):
        out["image"] = image
    return out


def _public_result(result: dict) -> dict:
    return {
        "directory": result.get("directory"),
        "files": result.get("files") or [],
        "warnings": result.get("warnings") or [],
    }


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt: str, *args) -> None:
            return

        def do_GET(self) -> None:
            try:
                self._get()
            except Exception:
                traceback.print_exc()
                self._json(500, {"error": "服务器内部错误"})

        def do_HEAD(self) -> None:
            try:
                self._get()
            except Exception:
                traceback.print_exc()
                self._json(500, {"error": "服务器内部错误"})

        def do_POST(self) -> None:
            try:
                self._post()
            except _Handled:
                return
            except SphError as exc:
                self._json(400, {"error": str(exc)})
            except Exception:
                traceback.print_exc()
                self._json(500, {"error": "服务器内部错误"})

        def do_DELETE(self) -> None:
            try:
                path = urllib.parse.urlparse(self.path).path
                if path != "/api/cookie":
                    self._json(404, {"error": "没有这个地址"})
                    return
                app.clear_cookie()
                self._json(200, app.status())
            except Exception:
                traceback.print_exc()
                self._json(500, {"error": "服务器内部错误"})

        def _get(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/favicon.ico":
                self._bytes(204, b"", "image/x-icon")
                return
            if path in {"/", "/index.html"}:
                self._bytes(200, PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/api/status":
                self._json(200, app.status())
                return
            if path == "/api/login/qr":
                self._json(200, app.qr_view())
                return
            if path == "/api/job":
                job_id = (urllib.parse.parse_qs(parsed.query).get("id") or [""])[0]
                if not _job_id_ok(job_id):
                    self._json(400, {"error": "任务编号不正确"})
                    return
                snapshot = app.job_snapshot(job_id)
                if snapshot is None:
                    self._json(404, {"error": "任务不存在"})
                    return
                self._json(200, snapshot)
                return
            if path.startswith("/files/"):
                self._send_download(urllib.parse.unquote(path[len("/files/") :]))
                return
            self._json(404, {"error": "没有这个地址"})

        def _post(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            payload = self._read_json()
            if path == "/api/cookie":
                app.set_cookie(str(payload.get("cookie") or ""))
                self._json(200, app.status())
                return
            if path == "/api/login/qr":
                self._json(200, app.start_qr(bool(payload.get("restart"))))
                return
            if path == "/api/preview":
                self._json(200, app.preview(str(payload.get("text") or "")))
                return
            if path == "/api/download":
                text = str(payload.get("text") or "")
                quality = str(payload.get("quality") or "h264")
                job_id = app.start_download(text, quality)
                self._json(200, {"id": job_id})
                return
            self._json(404, {"error": "没有这个地址"})

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY:
                self._json(400, {"error": "请求体无效"})
                raise _Handled()
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._json(400, {"error": "请求不是 JSON"})
                raise _Handled()
            if not isinstance(payload, dict):
                self._json(400, {"error": "请求不是 JSON 对象"})
                raise _Handled()
            return payload

        def _send_download(self, rel: str) -> None:
            try:
                path = _safe_file(app.download_dir, rel)
            except (OSError, ValueError):
                self._json(404, {"error": "文件不存在"})
                return
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            size = path.stat().st_size
            filename = urllib.parse.quote(path.name)
            inline = ctype.startswith(("video/", "audio/", "image/"))
            start, end = 0, max(0, size - 1)
            status = 200
            if self.headers.get("Range"):
                if size <= 0:
                    self._range_not_satisfiable(size)
                    return
                parsed = _parse_range(self.headers.get("Range") or "", size)
                if parsed is None:
                    self._range_not_satisfiable(size)
                    return
                start, end = parsed
                status = 206
            length = 0 if size <= 0 else end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            disposition = "inline" if inline else "attachment"
            self.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{filename}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD" or length <= 0:
                return
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining:
                    chunk = handle.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return

        def _range_not_satisfiable(self, size: int) -> None:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._bytes(code, body, "application/json; charset=utf-8")

        def _bytes(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

    return Handler


class _Handled(Exception):
    """响应已经写完，用来跳出请求处理。"""


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    if size <= 0 or not header.startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_text, end_text = spec.split("-", 1)
    try:
        if start_text == "":
            count = int(end_text)
            if count <= 0:
                return None
            start = max(0, size - count)
            end = size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _job_id_ok(value: str) -> bool:
    return len(value) == 32 and all(char in "0123456789abcdef" for char in value)


def _safe_file(root: Path, rel: str) -> Path:
    if not rel or rel.startswith(("/", "\\")) or "\\" in rel or "\x00" in rel:
        raise ValueError("bad path")
    root_real = root.resolve()
    candidate = (root_real / rel).resolve()
    if candidate != root_real and root_real not in candidate.parents:
        raise ValueError("escape")
    if not candidate.is_file():
        raise ValueError("missing")
    return candidate


def serve(app: App, port: int) -> None:
    app.download_dir.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    print(f"视频号下载器：http://127.0.0.1:{port}")
    print(f"文件保存到：{app.download_dir}")
    print("只监听本机。按 Ctrl+C 停止。")

    def _stop(signum, frame):
        httpd.shutdown()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        app.stop()
        httpd.server_close()
