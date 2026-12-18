import base64
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from sphdl.auth import save_cookie
from sphdl.cdp import chrome_process_kwargs
from sphdl.cli import main
from sphdl.download import sanitize_filename, save_media
from sphdl.errors import InvalidLink, LoginExpired, LoginRequired, SphError
from sphdl.qr_login import cookie_header_from_list, public_error, qr_path_from_html
from sphdl.resolve import Resolved, parse_count, parse_share_id, resolve_link
from sphdl.web import App, _public_qr, make_handler
from http.server import ThreadingHTTPServer


MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xd9" + b"\x00" * 16
SECRET = "super-secret-token"


class FakeResponse:
    def __init__(self, payload: bytes, headers=None):
        self._payload = payload
        self.headers = headers or {}
        self._offset = 0

    def read(self, amount=-1):
        if amount is None or amount < 0:
            data = self._payload[self._offset :]
            self._offset = len(self._payload)
            return data
        data = self._payload[self._offset : self._offset + amount]
        self._offset += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def feed(author="甲", title="文案", videos=None, images=None, cover=None):
    info = {"description": title}
    if videos:
        info.update(videos)
    if images is not None:
        info["picInfo"] = [{"url": url} for url in images]
    if cover:
        info["coverUrl"] = cover
    body = {
        "errCode": 0,
        "data": {
            "authorInfo": {"nickname": author},
            "feedInfo": info,
        },
    }
    return json.dumps(body).encode("utf-8")


class ParseTests(unittest.TestCase):
    def test_share_text_and_preview_url(self):
        text = "我发现一个视频号 https://weixin.qq.com/sph/AbcdEF12 ，复制打开"
        self.assertEqual(parse_share_id(text), "AbcdEF12")
        preview = "https://channels.weixin.qq.com/finder-preview/pages/sph?foo=1&id=Zz99Qq"
        self.assertEqual(parse_share_id(preview), "Zz99Qq")
        self.assertEqual(parse_share_id("AbcdEF12"), "AbcdEF12")

    def test_rejects_junk_without_network(self):
        with self.assertRaises(InvalidLink):
            parse_share_id("看这个 https://example.com/a")
        with self.assertRaises(InvalidLink):
            parse_share_id("")

    def test_follows_one_qq_redirect(self):
        with mock.patch("sphdl.resolve.peek_location", return_value="https://weixin.qq.com/sph/FromHop1"):
            self.assertEqual(parse_share_id("https://weixin.qq.com/s/abc"), "FromHop1")

    def test_counts_and_filenames(self):
        self.assertEqual(parse_count("1.2万"), 12000)
        self.assertEqual(parse_count("10万+"), 100000)
        self.assertNotIn("/", sanitize_filename("../../etc/passwd"))
        self.assertTrue(sanitize_filename("正常作者"))


class ResolveTests(unittest.TestCase):
    def test_public_video_does_not_call_yuanbao(self):
        def urlopen(req, timeout):
            if "get_parse_result" in req.full_url:
                raise AssertionError("不应请求元宝")
            if "get_feed_info" in req.full_url:
                return FakeResponse(feed(videos={"videoUrl": "https://finder.video.qq.com/a.mp4"}))
            raise AssertionError(req.full_url)

        with mock.patch("sphdl.net.urlopen", urlopen):
            resolved = resolve_link("https://weixin.qq.com/sph/AbcdEF12", None)
        self.assertEqual(resolved.video_url, "https://finder.video.qq.com/a.mp4")
        self.assertEqual(resolved.author, "甲")
        self.assertNotIn("video_url", resolved.to_public_dict())

    def test_yuanbao_exchange_quotes_export_id(self):
        referer = {}

        def urlopen(req, timeout):
            if "get_parse_result" in req.full_url:
                cookie = req.get_header("Cookie")
                self.assertIn("hy_token", cookie)
                payload = {
                    "data": {
                        "wx_export_id": "export/abc",
                        "playable_url": "https://channels.weixin.qq.com/finder-preview/pages/feed?token=tok%2B1&eid=export%2Fabc",
                    }
                }
                return FakeResponse(json.dumps(payload).encode())
            if "get_feed_info" in req.full_url:
                body = json.loads(req.data.decode())
                if body.get("shortUri"):
                    return FakeResponse(feed())
                referer["value"] = req.get_header("Referer")
                videos = {
                    "h264VideoInfo": {"videoUrl": "https://finder.video.qq.com/h264.mp4"},
                    "h265VideoInfo": {"videoUrl": "https://finder.video.qq.com/h265.mp4"},
                }
                return FakeResponse(feed(title="完整文案", videos=videos))
            raise AssertionError(req.full_url)

        cookie = "hy_user=user1; hy_token=" + SECRET
        with mock.patch("sphdl.net.urlopen", urlopen):
            resolved = resolve_link("https://weixin.qq.com/sph/AbcdEF12", cookie, "h265")
        self.assertEqual(resolved.video_url, "https://finder.video.qq.com/h265.mp4")
        self.assertEqual(resolved.title, "完整文案")
        self.assertIn("eid=export%2Fabc", referer["value"])
        self.assertIn("token=tok%2B1", referer["value"])
        self.assertNotIn(SECRET, referer["value"])

    def test_expired_login_does_not_echo_cookie(self):
        def urlopen(req, timeout):
            if "get_parse_result" in req.full_url:
                return FakeResponse(json.dumps({"error": {"code": "20000"}}).encode())
            if "get_feed_info" in req.full_url:
                return FakeResponse(feed())
            raise AssertionError(req.full_url)

        cookie = "hy_user=user1; hy_token=" + SECRET
        with mock.patch("sphdl.net.urlopen", urlopen):
            with self.assertRaises(LoginExpired) as caught:
                resolve_link("https://weixin.qq.com/sph/AbcdEF12", cookie)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn("hy_token", str(caught.exception))

    def test_download_mp4_and_flag_bad_header(self):
        urls = {"video": "https://finder.video.qq.com/h264.mp4"}

        def urlopen(req, timeout):
            if "get_feed_info" in req.full_url:
                return FakeResponse(feed(videos={"h264VideoInfo": {"videoUrl": urls["video"]}}, cover="https://finder.video.qq.com/cover.jpg"))
            if req.full_url.endswith("cover.jpg"):
                return FakeResponse(JPEG, {"Content-Length": str(len(JPEG))})
            if req.full_url.endswith(".mp4"):
                body = MP4 if urls["video"].endswith("h264.mp4") else b"not-a-video"
                return FakeResponse(body, {"Content-Length": str(len(body))})
            raise AssertionError(req.full_url)

        with tempfile.TemporaryDirectory() as tmp, mock.patch("sphdl.net.urlopen", urlopen):
            resolved = resolve_link("https://weixin.qq.com/sph/AbcdEF12", None)
            saved = save_media(resolved, Path(tmp))
            video = next(item for item in saved["files"] if item["kind"] == "video")
            self.assertTrue(video["rel"].endswith("video.mp4"))
            self.assertIsNone(video["warning"])
            meta = json.loads((Path(saved["directory"]) / "meta.json").read_text(encoding="utf-8"))
            self.assertNotIn(SECRET, json.dumps(meta))
            self.assertNotIn("h264.mp4", json.dumps(meta))

            urls["video"] = "https://finder.video.qq.com/bad.mp4"
            resolved = resolve_link("https://weixin.qq.com/sph/AbcdEF12", None)
            saved = save_media(resolved, Path(tmp))
            video = next(item for item in saved["files"] if item["kind"] == "video")
            self.assertTrue(video["name"].endswith(".bin"))
            self.assertTrue(saved["warnings"])


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SPH_YUANBAO_COOKIE": ""})
        self.env.start()
        self.app = App(
            self.root / "downloads",
            self.root / "yuanbao.cookie",
            resolver=self.resolve,
            saver=self.save,
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.env.stop()
        self.tmp.cleanup()

    def resolve(self, text, cookie, quality="h264"):
        if "坏" in text:
            raise InvalidLink("没有找到视频号分享链接")
        has_media = bool(cookie)
        return Resolved(
            short_id="AbcdEF12",
            share_url="https://weixin.qq.com/sph/AbcdEF12",
            author="甲",
            title="一条视频",
            cover_url=None,
            video_url="https://finder.video.qq.com/a.mp4" if has_media else None,
            video_codec="h264" if has_media else None,
            images=[],
            audio_url=None,
            duration=3,
            interactions={"like": 1, "fav": 0, "forward": 0, "comment": 0},
            create_time=None,
            notice=None,
            source="yuanbao" if has_media else "preview",
        )

    def save(self, resolved, dest_root, on_progress=None, max_bytes=1):
        if not resolved.video_url:
            raise LoginRequired("公开预览没有视频地址。请先保存你自己的腾讯元宝登录态，再下载")
        if on_progress:
            on_progress("视频", 4, 4)
        folder = dest_root / "甲_AbcdEF12"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "video.mp4").write_bytes(MP4)
        return {
            "directory": str(folder),
            "files": [{"kind": "video", "name": "video.mp4", "rel": "甲_AbcdEF12/video.mp4", "bytes": len(MP4), "warning": None}],
            "warnings": [],
            "meta": resolved.to_public_dict(),
        }

    def request(self, path, payload=None, method=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                body = resp.read()
                return resp.status, body
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def test_page_status_cookie_and_download(self):
        code, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn("视频号下载".encode(), body)
        self.assertIn("微信扫码登录".encode(), body)
        self.assertIn(b"(png|jpeg)", body)
        self.assertNotIn(b"cdn.jsdelivr", body)

        code, body = self.request("/api/status")
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(body)["ready"])

        code, body = self.request("/api/cookie", {"cookie": "hy_token=" + SECRET})
        self.assertEqual(code, 400)
        self.assertNotIn(SECRET.encode(), body)
        self.assertFalse((self.root / "yuanbao.cookie").exists())

        code, body = self.request("/api/cookie", {"cookie": "hy_user=user1; hy_token=" + SECRET})
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ready"])
        self.assertNotIn(SECRET.encode(), body)
        mode = stat.S_IMODE((self.root / "yuanbao.cookie").stat().st_mode)
        self.assertEqual(mode, 0o600)

        code, body = self.request("/api/preview", {"text": "坏链接"})
        self.assertEqual(code, 400)
        self.assertIn("没有找到".encode(), body)

        code, body = self.request("/api/download", {"text": "https://weixin.qq.com/sph/AbcdEF12", "quality": "h264"})
        self.assertEqual(code, 200)
        job_id = json.loads(body)["id"]
        snapshot = None
        for _ in range(50):
            code, raw = self.request("/api/job?id=" + job_id)
            snapshot = json.loads(raw)
            if snapshot["status"] in {"done", "error"}:
                break
            time.sleep(0.02)
        self.assertEqual(snapshot["status"], "done")
        self.assertNotIn(SECRET, json.dumps(snapshot))

        code, file_body = self.request("/files/" + urllib.parse.quote("甲_AbcdEF12/video.mp4", safe="/"))
        self.assertEqual(code, 200)
        self.assertEqual(file_body, MP4)
        ranged = urllib.request.Request(
            self.base + "/files/" + urllib.parse.quote("甲_AbcdEF12/video.mp4", safe="/"),
            headers={"Range": "bytes=0-3"},
        )
        with urllib.request.urlopen(ranged, timeout=3) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.read(), MP4[:4])
            self.assertIn("bytes 0-3/", resp.headers["Content-Range"])
            self.assertIn("inline", resp.headers["Content-Disposition"].lower())

        code, _ = self.request("/files/..%2f..%2fetc/passwd")
        self.assertEqual(code, 404)
        code, _ = self.request("/files/%2e%2e/%2e%2e/etc/passwd")
        self.assertEqual(code, 404)

    def test_cli_help_and_login_file(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([]), 0)
        cookie = self.root / "in.cookie"
        cookie.write_text("hy_user=user1; hy_token=abc\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"SPH_STATE_DIR": str(self.root), "SPH_YUANBAO_COOKIE": ""}):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(main(["login", "--file", str(cookie)]), 0)
            saved = self.root / "yuanbao.cookie"
            self.assertTrue(saved.is_file())
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(main(["download"]), 1)
        self.assertIn("分享链接", err.getvalue())

    def test_qr_route_hides_secrets_and_saves_cookie(self):
        created = []

        class FakeQr:
            def __init__(self, on_success):
                self.on_success = on_success
                self.status = "idle"
                self.message = "尚未开始"
                self.image = None
                self.cancelled = False
                self.started = 0

            def start(self):
                self.started += 1
                self.status = "waiting"
                self.message = "请用微信扫描二维码"
                self.image = "data:image/png;base64,aaaa"

            def snapshot(self):
                data = {
                    "status": self.status,
                    "message": self.message,
                    "cookie": "hy_token=" + SECRET,
                    "nonce": "https://open.weixin.qq.com/connect/qrconnect?nonce=sekret",
                }
                if self.image and self.status in {"starting", "waiting"}:
                    data["image"] = self.image
                return data

            def cancel(self):
                self.cancelled = True

        def factory(on_success):
            login = FakeQr(on_success)
            created.append(login)
            return login

        self.app.login_factory = factory
        code, body = self.request("/api/login/qr")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "idle")
        self.assertNotIn(SECRET.encode(), body)

        code, body = self.request("/api/login/qr", {})
        payload = json.loads(body)
        self.assertEqual(code, 200)
        self.assertEqual(payload["status"], "waiting")
        self.assertTrue(payload["image"].startswith("data:image/png;base64,"))
        self.assertNotIn(SECRET.encode(), body)
        self.assertNotIn(b"sekret", body)
        self.assertNotIn(b"hy_token", body)
        self.assertNotIn(b"nonce", body)

        code, body = self.request("/api/login/qr", {})
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].cancelled)
        self.assertEqual(created[0].started, 1)

        created[0].on_success("hy_user=user1; hy_token=" + SECRET)
        created[0].status = "success"
        created[0].message = "已登录，登录态已保存"
        created[0].image = "data:image/png;base64," + SECRET
        code, body = self.request("/api/login/qr")
        payload = json.loads(body)
        self.assertEqual(payload["status"], "success")
        self.assertNotIn("image", payload)
        self.assertNotIn(SECRET.encode(), body)
        code, body = self.request("/api/status")
        self.assertTrue(json.loads(body)["ready"])
        self.assertNotIn(SECRET.encode(), body)

        code, body = self.request("/api/login/qr", {})
        self.assertEqual(code, 200)
        self.assertTrue(created[0].cancelled)
        self.assertEqual(len(created), 2)
        self.assertEqual(json.loads(body)["status"], "waiting")
        self.assertNotIn(SECRET.encode(), body)


class QrHelperTests(unittest.TestCase):
    def test_chrome_process_kwargs_follow_the_platform(self):
        kwargs = chrome_process_kwargs()
        if os.name == "nt":
            self.assertIn("creationflags", kwargs)
        else:
            self.assertTrue(kwargs.get("start_new_session"))

    def test_path_cookie_and_redaction(self):
        html = '<img class="js_qrcode_img web_qrcode_img" src="/connect/qrcode/0419ch734f7FHa1Q-"/>'
        self.assertEqual(qr_path_from_html(html), "/connect/qrcode/0419ch734f7FHa1Q-")
        self.assertIsNone(qr_path_from_html("<html></html>"))

        header = cookie_header_from_list([
            {"name": "hy_user", "value": "other", "domain": ".qq.com"},
            {"name": "hy_user", "value": "me", "domain": ".yuanbao.tencent.com"},
            {"name": "hy_token", "value": "tok", "domain": "yuanbao.tencent.com"},
            {"name": "hy_source", "value": "nope", "domain": "evil.example"},
            {"name": "hy_source", "value": "web", "domain": "yuanbao.tencent.com"},
            {"name": "session", "value": "drop-me", "domain": "yuanbao.tencent.com"},
        ])
        self.assertEqual(header, "hy_user=me; hy_token=tok; hy_source=web")
        self.assertNotIn("drop-me", header)
        self.assertIsNone(cookie_header_from_list([
            {"name": "hy_user", "value": "me", "domain": "yuanbao.tencent.com"},
            {"name": "hy_token", "value": "", "domain": "yuanbao.tencent.com"},
        ]))

        text = public_error(SphError("失败 https://open.weixin.qq.com/connect/qrconnect?nonce=sekret hy_token=sekret"))
        self.assertNotIn("sekret", text)
        self.assertNotIn("http", text)
        self.assertIn("hy_token=***", text)

        hidden = _public_qr({
            "status": "error",
            "message": "失败 https://open.weixin.qq.com/x?nonce=sekret hy_user=sekret",
            "image": "data:image/svg+xml;base64,aaaa",
            "cookie": "hy_token=" + SECRET,
        })
        dumped = json.dumps(hidden)
        self.assertNotIn("sekret", dumped)
        self.assertNotIn(SECRET, dumped)
        self.assertNotIn("image", hidden)
        self.assertNotIn("cookie", hidden)

    def test_cli_qr_saves_cookie_without_printing_it(self):
        token = "qr-token-value"
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8).decode()

        class Scripted:
            def __init__(self, on_success):
                self.on_success = on_success
                self.calls = 0
                self.cancelled = False

            def start(self):
                return None

            def snapshot(self):
                self.calls += 1
                image = "data:image/png;base64," + png
                if self.calls == 1:
                    return {"status": "waiting", "message": "请扫码", "image": image, "cookie": "hy_token=" + token}
                self.on_success("hy_user=user1; hy_token=" + token)
                return {"status": "success", "message": "已登录，登录态已保存", "image": image}

            def cancel(self):
                self.cancelled = True

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.dict(os.environ, {"SPH_STATE_DIR": str(state), "SPH_YUANBAO_COOKIE": ""}):
                with mock.patch("sphdl.cli.QrLogin", Scripted), mock.patch("sphdl.cli.time.sleep"), mock.patch("sphdl.cli.subprocess.run") as opened:
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(main(["login"]), 0)
            text = out.getvalue() + err.getvalue()
            self.assertNotIn(token, text)
            self.assertNotIn("data:image", text)
            self.assertNotIn("yuanbao.tencent.com", text)
            saved = state / "yuanbao.cookie"
            self.assertTrue(saved.is_file())
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
            self.assertIn("hy_token=" + token, saved.read_text(encoding="utf-8"))
            self.assertFalse((state / "login-qr.png").exists())
            if os.uname().sysname == "Darwin":
                opened.assert_called()
                self.assertTrue(str(opened.call_args[0][0][1]).endswith("login-qr.png"))
            else:
                opened.assert_not_called()

    def test_cli_qr_error_redacts_and_keeps_paste(self):
        class Boom:
            def __init__(self, on_success):
                self.cancelled = False

            def start(self):
                return None

            def snapshot(self):
                return {"status": "error", "message": "失败 https://open.weixin.qq.com/connect/qrconnect?nonce=sekret hy_token=sekret"}

            def cancel(self):
                self.cancelled = True

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with mock.patch.dict(os.environ, {"SPH_STATE_DIR": str(state), "SPH_YUANBAO_COOKIE": ""}):
                with mock.patch("sphdl.cli.QrLogin", Boom), mock.patch("sphdl.cli.time.sleep"), mock.patch("sphdl.cli.subprocess.run") as opened:
                    with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(main(["login"]), 1)
            text = out.getvalue() + err.getvalue()
            self.assertNotIn("sekret", text)
            self.assertNotIn("http", text)
            self.assertIn("--paste", text)
            self.assertFalse((state / "yuanbao.cookie").exists())
            self.assertFalse((state / "login-qr.png").exists())
            opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
