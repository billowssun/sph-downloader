"""命令行入口。"""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import subprocess
import sys
import time
from pathlib import Path

from sphdl import __version__
from sphdl.auth import cookie_status, load_cookie, save_cookie, state_dir, validate_cookie
from sphdl.download import save_media
from sphdl.errors import SphError
from sphdl.qr_login import QrLogin, public_error
from sphdl.resolve import resolve_link
from sphdl.web import App, serve

COMMANDS = {"download", "meta", "login", "status", "serve", "help"}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS and not argv[0].startswith("-"):
        argv = ["download", *argv]
    parser = argparse.ArgumentParser(prog="sph.py", description="下载微信视频号分享链接里的视频")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    download = sub.add_parser("download", help="解析并下载")
    _add_inputs(download)
    download.add_argument("-o", "--output", default="downloads", help="保存目录，默认 ./downloads")
    download.add_argument("--quality", choices=("h264", "h265"), default="h264")
    download.add_argument("--cookie", help="元宝 Cookie 文件路径")
    download.add_argument("--max-mb", type=int, default=2048, help="单个文件上限，默认 2048 MB")
    download.set_defaults(func=cmd_download)

    meta = sub.add_parser("meta", help="只查看文案和作者，不下载")
    _add_inputs(meta)
    meta.add_argument("--cookie", help="元宝 Cookie 文件路径")
    meta.set_defaults(func=cmd_meta)

    login = sub.add_parser("login", help="微信扫码保存腾讯元宝登录态")
    login.add_argument("--file", help="从已有的 Cookie 文件导入")
    login.add_argument("--paste", action="store_true", help="改为手动粘贴 Cookie")
    login.set_defaults(func=cmd_login)

    status = sub.add_parser("status", help="查看登录态是否齐全")
    status.add_argument("--cookie", help="元宝 Cookie 文件路径")
    status.set_defaults(func=cmd_status)

    web = sub.add_parser("serve", help="打开本机网页")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument("--dir", default="downloads", help="保存目录，默认 ./downloads")
    web.add_argument("--cookie", help="登录态文件路径")
    web.set_defaults(func=cmd_serve)

    if not argv or argv[0] in {"-h", "--help", "help"}:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        return 130
    except SphError as exc:
        print(exc, file=sys.stderr)
        return 1


def _add_inputs(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("links", nargs="*", help="分享链接、短码，或包含链接的文字")
    parser.add_argument("-f", "--from-file", help="每行一条链接的文本文件")


def cmd_download(args: argparse.Namespace) -> int:
    cookie, source = load_cookie(args.cookie)
    if cookie:
        try:
            cookie = validate_cookie(cookie)
        except SphError as exc:
            print(f"{exc}（{source}）", file=sys.stderr)
            return 1
    items = _collect_links(args)
    output = Path(args.output)
    failed = 0
    for text in items:
        try:
            resolved = resolve_link(text, cookie, args.quality)
            print(f"解析：{resolved.author or '未知作者'} {resolved.title or resolved.short_id}", file=sys.stderr)

            def progress(label: str, done: int, total: int) -> None:
                if total:
                    sys.stderr.write(f"\r{label} {done * 100 // total:3d}%")
                else:
                    sys.stderr.write(f"\r{label} {done // 1024} KB")
                sys.stderr.flush()

            result = save_media(resolved, output, on_progress=progress, max_bytes=args.max_mb * 1024 * 1024)
            sys.stderr.write("\n")
            print(result["directory"])
            for warning in result["warnings"]:
                print(warning, file=sys.stderr)
        except SphError as exc:
            sys.stderr.write("\n")
            print(exc, file=sys.stderr)
            failed += 1
    return 1 if failed else 0


def cmd_meta(args: argparse.Namespace) -> int:
    cookie, _source = load_cookie(args.cookie)
    failed = 0
    for text in _collect_links(args):
        try:
            resolved = resolve_link(text, cookie, "h264")
            info = resolved.to_public_dict()
            bits = [
                info["author"] or "未知作者",
                info["title"] or "无文案",
                "有视频" if info["has_video"] else f"{info['image_count']} 张图片" if info["image_count"] else "没有媒体地址",
            ]
            print(" | ".join(bits))
            print(info["share_url"])
        except SphError as exc:
            print(exc, file=sys.stderr)
            failed += 1
    return 1 if failed else 0


def cmd_login(args: argparse.Namespace) -> int:
    if args.file or args.paste:
        return _paste_login(args)
    return _qr_login()


def _paste_login(args: argparse.Namespace) -> int:
    if sys.platform == "darwin" and not args.file and sys.stdin.isatty():
        subprocess.run(["open", "https://yuanbao.tencent.com/"], check=False)
    print("在腾讯元宝网页登录后，从 Cookie 里复制 hy_user 和 hy_token。", file=sys.stderr)
    print("格式：hy_user=...; hy_token=...", file=sys.stderr)
    if args.file:
        raw = Path(args.file).expanduser().read_text(encoding="utf-8")
    elif sys.stdin.isatty():
        raw = getpass.getpass("粘贴登录态（不回显）后回车：")
    else:
        raw = sys.stdin.read()
    path = save_cookie(raw)
    print(f"已保存到 {path}")
    return 0


def _qr_login() -> int:
    saved: dict[str, Path | None] = {"path": None}

    def on_success(header: str) -> None:
        saved["path"] = save_cookie(header)

    login = QrLogin(on_success)
    image_path = state_dir() / "login-qr.png"
    shown = ""
    try:
        print("正在获取微信登录二维码…", file=sys.stderr)
        login.start()
        deadline = time.time() + 200
        while time.time() < deadline:
            snap = login.snapshot()
            status = snap.get("status")
            image = snap.get("image") or ""
            if status in {"starting", "waiting"} and image.startswith("data:image/") and image != shown:
                _write_login_qr(image_path, image)
                shown = image
                print(f"请用微信扫描：{image_path}", file=sys.stderr)
                if sys.platform == "darwin":
                    subprocess.run(["open", str(image_path)], check=False)
            if status == "success":
                print(f"已保存到 {saved['path']}")
                return 0
            if status in {"error", "expired"}:
                print(public_error(SphError(str(snap.get("message") or ""))), file=sys.stderr)
                print("也可以改用：python3 sph.py login --paste", file=sys.stderr)
                return 1
            time.sleep(0.4)
        print("二维码超时了，请重新获取", file=sys.stderr)
        print("也可以改用：python3 sph.py login --paste", file=sys.stderr)
        return 1
    finally:
        login.cancel()
        if image_path.is_file():
            image_path.unlink()


def _write_login_qr(path: Path, data_url: str) -> None:
    marker = ";base64,"
    if not data_url.startswith("data:image/") or marker not in data_url:
        raise SphError("二维码图片无效")
    try:
        raw = base64.b64decode(data_url.split(marker, 1)[1], validate=True)
    except ValueError:
        raise SphError("二维码图片无效") from None
    if not raw.startswith((b"\x89PNG", b"\xff\xd8")):
        raise SphError("二维码图片无效")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def cmd_status(args: argparse.Namespace) -> int:
    cookie, source = load_cookie(args.cookie)
    info = cookie_status(cookie)
    if info["ready"]:
        print(f"登录态齐全，来源：{source}")
        return 0
    print(f"登录态不可用，来源：{source}")
    print("缺少：" + "、".join(info["missing"]))
    return 1


def cmd_serve(args: argparse.Namespace) -> int:
    if not 1 <= args.port <= 65535:
        print("端口不正确", file=sys.stderr)
        return 1
    cookie_path = Path(args.cookie).expanduser() if args.cookie else None
    app = App(Path(args.dir).resolve(), cookie_path)
    serve(app, args.port)
    return 0


def _collect_links(args: argparse.Namespace) -> list[str]:
    items = [item.strip() for item in args.links if item.strip()]
    if args.from_file:
        file_text = Path(args.from_file).expanduser().read_text(encoding="utf-8")
        items.extend(line.strip() for line in file_text.splitlines() if line.strip() and not line.strip().startswith("#"))
    if not items:
        raise SphError("请提供至少一条分享链接")
    return items
