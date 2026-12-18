"""把解析结果保存到本地目录。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from sphdl.errors import DownloadError, LoginRequired, Unavailable
from sphdl.net import USER_AGENT, download_stream
from sphdl.resolve import Resolved

DEFAULT_MAX_BYTES = 2 * 1024**3
MEDIA_HEADERS = {
    "User-Agent": USER_AGENT,
    "Referer": "https://channels.weixin.qq.com/",
    "Accept": "*/*",
    "Accept-Encoding": "identity",
}


def sanitize_filename(name: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name or "").strip(" .")
    cleaned = re.sub(r"_+", "_", cleaned)
    if not cleaned or cleaned in {".", ".."}:
        cleaned = fallback
    return cleaned[:80]


def save_media(resolved: Resolved, dest_root: Path, on_progress=None, max_bytes: int = DEFAULT_MAX_BYTES) -> dict:
    if not resolved.video_url and not resolved.images and not resolved.audio_url:
        if resolved.notice:
            raise Unavailable(resolved.notice)
        raise LoginRequired("公开预览没有视频地址。请先保存你自己的腾讯元宝登录态，再下载")

    folder = _allocate_dir(dest_root, _folder_name(resolved))
    files: list[dict] = []
    warnings: list[str] = []

    def report(label: str):
        def inner(done: int, total: int):
            if on_progress:
                on_progress(label, done, total)
        return inner

    if resolved.video_url:
        warning = _save_one(
            resolved.video_url,
            folder / "video.mp4",
            dest_root,
            "video",
            files,
            report("视频"),
            max_bytes,
            expect="video",
        )
        if warning:
            warnings.append(warning)
    else:
        saved_images = 0
        for index, url in enumerate(resolved.images, start=1):
            try:
                warning = _save_one(
                    url,
                    folder / "images" / f"{index:02d}.jpg",
                    dest_root,
                    "image",
                    files,
                    report(f"图片 {index}"),
                    max_bytes,
                    expect="image",
                )
                saved_images += 1
                if warning:
                    warnings.append(warning)
            except (DownloadError, OSError) as exc:
                warnings.append(f"第 {index} 张图片失败：{exc}")
        if resolved.images and saved_images == 0:
            raise DownloadError("图片都没有下载成功。" + " ".join(warnings))

    if resolved.audio_url:
        try:
            warning = _save_one(
                resolved.audio_url,
                folder / "audio.m4a",
                dest_root,
                "audio",
                files,
                report("音频"),
                max_bytes,
                expect="any",
            )
            if warning:
                warnings.append(warning)
        except (DownloadError, OSError) as exc:
            warnings.append(f"音频没下下来：{exc}")

    if resolved.cover_url:
        try:
            warning = _save_one(
                resolved.cover_url,
                folder / "cover.jpg",
                dest_root,
                "cover",
                files,
                report("封面"),
                max_bytes,
                expect="image",
            )
            if warning:
                warnings.append(warning)
        except (DownloadError, OSError) as exc:
            warnings.append(f"封面没下下来：{exc}")

    meta = resolved.to_public_dict()
    meta["files"] = [item["name"] for item in files]
    meta["warnings"] = warnings
    (folder / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "directory": str(folder),
        "files": files,
        "warnings": warnings,
        "meta": meta,
    }


def _folder_name(resolved: Resolved) -> str:
    author = sanitize_filename(resolved.author, "")
    if author:
        return sanitize_filename(f"{author}_{resolved.short_id}", resolved.short_id)
    return sanitize_filename(resolved.short_id, "sph")


def _allocate_dir(root: Path, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    candidate = root / name
    number = 2
    while candidate.exists():
        candidate = root / f"{name}-{number}"
        number += 1
    candidate.mkdir()
    return candidate


def _save_one(url, dest: Path, root: Path, kind: str, files: list, on_progress, max_bytes: int, expect: str) -> str | None:
    part = dest.with_name(dest.name + ".part")
    download_stream(url, part, MEDIA_HEADERS, on_progress=on_progress, max_bytes=max_bytes)
    warning, ext = _sniff(part, expect)
    if expect == "video" and warning:
        dest = dest.with_name("video.bin")
    elif ext:
        dest = dest.with_suffix(ext)
    os.replace(part, dest)
    files.append(
        {
            "kind": kind,
            "name": dest.name,
            "rel": dest.relative_to(root).as_posix(),
            "bytes": dest.stat().st_size,
            "warning": warning,
        }
    )
    return warning


def _sniff(path: Path, expect: str) -> tuple[str | None, str | None]:
    with path.open("rb") as handle:
        head = handle.read(4096)
    ext = _extension(head)
    if expect == "video":
        if b"ftyp" not in head[:64]:
            return "文件头不是 MP4。地址可能已过期，请重新解析后再下载", None
        return None, ext or ".mp4"
    if expect == "image":
        if ext in {".jpg", ".png", ".gif", ".webp"}:
            return None, ext
        if b"ftyp" in head[:64]:
            return None, ext
        return "文件不像图片，已按原样保存", None
    return None, ext


def _extension(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"GIF8"):
        return ".gif"
    if head.startswith(b"RIFF") and b"WEBP" in head[:16]:
        return ".webp"
    if b"ftyp" in head[:64]:
        return ".mp4"
    return None
