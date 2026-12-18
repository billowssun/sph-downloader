"""本机 Chrome 的最小调试客户端，只连 127.0.0.1。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import time
import urllib.request
from pathlib import Path

from sphdl.errors import SphError


class CdpError(SphError):
    """连不上本机 Chrome。"""


def _browser_candidates() -> list[str]:
    found = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
        shutil.which("chrome") or "",
        shutil.which("msedge") or "",
    ]
    if os.name == "nt":
        roots = [
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        relative = (
            ("Google", "Chrome", "Application", "chrome.exe"),
            ("Microsoft", "Edge", "Application", "msedge.exe"),
            ("Chromium", "Application", "chrome.exe"),
        )
        for root in roots:
            if not root:
                continue
            for parts in relative:
                found.append(os.path.join(root, *parts))
    return found


def find_chrome() -> str | None:
    custom = os.environ.get("CHROME_BIN", "").strip()
    if custom and os.path.isfile(custom):
        return custom
    for path in _browser_candidates():
        if path and os.path.isfile(path):
            return path
    return None


def chrome_process_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class DevTools:
    def __init__(self, url: str):
        if not url.startswith("ws://127.0.0.1:") and not url.startswith("ws://localhost:"):
            raise CdpError("只连接本机调试端口")
        rest = url[len("ws://") :]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1)
        self.sock = socket.create_connection((host, int(port)), timeout=15)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        key = "dGhlIHNhbXBsZSBub25jZQ=="
        request = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {hostport}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("调试连接被关闭")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise CdpError("调试握手失败")
        self._id = 0
        self.queue: list[dict] = []

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def send(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        self._id += 1
        want = self._id
        self._write({"id": want, "method": method, "params": params or {}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = self._read(max(0.1, deadline - time.time()))
            if msg is None:
                continue
            if msg.get("id") == want:
                if "error" in msg:
                    raise CdpError("浏览器调试命令失败")
                return msg.get("result") or {}
            if "method" in msg:
                self.queue.append(msg)
        raise CdpError("浏览器调试超时")

    def next_event(self, timeout: float) -> dict | None:
        if self.queue:
            return self.queue.pop(0)
        return self._read(timeout)

    def _write(self, payload: dict) -> None:
        data = json.dumps(payload).encode()
        mask = os.urandom(4)
        if len(data) < 126:
            header = bytes([0x81, 0x80 | len(data)])
        elif len(data) < 65536:
            header = bytes([0x81, 0xFE]) + struct.pack("!H", len(data))
        else:
            header = bytes([0x81, 0xFF]) + struct.pack("!Q", len(data))
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        self.sock.sendall(header + mask + masked)

    def _read(self, timeout: float) -> dict | None:
        self.sock.settimeout(timeout)
        fragments: list[bytes] = []
        opcode = None
        while True:
            try:
                first, payload = self._frame()
            except socket.timeout:
                return None
            kind = first & 0x0F
            if kind == 8:
                raise CdpError("调试连接已断开")
            if kind == 1:
                opcode = 1
                fragments = [payload]
            elif kind == 0 and opcode == 1:
                fragments.append(payload)
            else:
                continue
            if first & 0x80:
                return json.loads(b"".join(fragments).decode())

    def _frame(self) -> tuple[int, bytes]:
        while len(self.buf) < 2:
            self.buf += self._recv()
        first = self.buf[0]
        length = self.buf[1] & 0x7F
        offset = 2
        if length == 126:
            while len(self.buf) < 4:
                self.buf += self._recv()
            length = struct.unpack("!H", self.buf[2:4])[0]
            offset = 4
        elif length == 127:
            while len(self.buf) < 10:
                self.buf += self._recv()
            length = struct.unpack("!Q", self.buf[2:10])[0]
            offset = 10
        while len(self.buf) < offset + length:
            self.buf += self._recv()
        payload = self.buf[offset : offset + length]
        self.buf = self.buf[offset + length :]
        return first, payload

    def _recv(self) -> bytes:
        chunk = self.sock.recv(1 << 20)
        if not chunk:
            raise CdpError("调试连接已断开")
        return chunk


def launch_chrome(profile: Path, port: int) -> subprocess.Popen:
    binary = find_chrome()
    if not binary:
        raise CdpError("找不到 Chrome。请安装 Google Chrome，或用环境变量 CHROME_BIN 指定")
    profile.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [
            binary,
            "--headless=new",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1280,900",
            "--lang=zh-CN",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **chrome_process_kwargs(),
    )


def wait_page(port: int, timeout: float = 12) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1) as resp:
                tabs = json.loads(resp.read().decode())
            page = next(tab for tab in tabs if tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"))
            return page["webSocketDebuggerUrl"]
        except Exception:
            time.sleep(0.25)
    raise CdpError("Chrome 没有启动成功")


def stop_chrome(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        return
    try:
        os.killpg(proc.pid, 15)
    except (OSError, ProcessLookupError):
        proc.kill()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except (OSError, ProcessLookupError):
            proc.kill()
