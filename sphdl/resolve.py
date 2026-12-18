"""把视频号分享链接解析成可播放的媒体地址。

公开预览页现在通常只有作者和封面。视频地址要带上你自己的腾讯元宝登录态：
元宝的解析接口给出临时 token，再用它请求视频号预览接口，拿到未加密的 MP4 地址。
"""

from __future__ import annotations

import dataclasses
import datetime
import html
import random
import re
import time
import urllib.parse

from sphdl.auth import missing_fields, parse_cookie, validate_cookie
from sphdl.errors import InvalidLink, LoginExpired, SphError, Unavailable
from sphdl.net import USER_AGENT, peek_location, post_json

PREVIEW_HOST = "https://channels.weixin.qq.com"
PREVIEW_FEED_API = PREVIEW_HOST + "/finder-preview/api/feed/get_feed_info"
PREVIEW_PAGE = PREVIEW_HOST + "/finder-preview/pages/feed"
YUANBAO_HOST = "https://yuanbao.tencent.com"
YUANBAO_PARSE_API = YUANBAO_HOST + "/api/weixin/get_parse_result"
AUTH_ERROR_CODES = {"20000", "401", "1001", "20036"}

_SPH_RE = re.compile(r"weixin\.qq\.com/sph/([A-Za-z0-9_-]+)", re.I)
_PREVIEW_RE = re.compile(
    r"finder-preview/pages/sph\?[^#\s]*?\bid=([A-Za-z0-9_-]+)",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TRAILING = "，。！？、,.;:)）>」』\"'"


@dataclasses.dataclass
class Resolved:
    short_id: str
    share_url: str
    author: str
    title: str
    cover_url: str | None
    video_url: str | None
    video_codec: str | None
    images: list[str]
    audio_url: str | None
    duration: int | None
    interactions: dict
    create_time: str | None
    notice: str | None
    source: str

    def to_public_dict(self) -> dict:
        return {
            "short_id": self.short_id,
            "share_url": self.share_url,
            "author": self.author,
            "title": self.title,
            "cover_url": self.cover_url,
            "has_video": bool(self.video_url),
            "video_codec": self.video_codec,
            "image_count": len(self.images),
            "has_audio": bool(self.audio_url),
            "duration": self.duration,
            "interactions": self.interactions,
            "create_time": self.create_time,
            "notice": self.notice,
            "source": self.source,
        }


def parse_share_id(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        raise InvalidLink("没有输入链接")
    found = _find_id(raw)
    if found:
        return found
    if re.fullmatch(r"[A-Za-z0-9_-]{6,32}", raw):
        return raw
    for match in _URL_RE.finditer(raw):
        url = match.group(0).rstrip(_TRAILING)
        location = peek_location(url)
        if not location:
            continue
        found = _find_id(location)
        if found:
            return found
    raise InvalidLink("没有找到视频号分享链接。请粘贴 weixin.qq.com/sph/… 开头的链接，或整段分享文字")


def share_url_of(short_id: str) -> str:
    return f"https://weixin.qq.com/sph/{short_id}"


def parse_count(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().rstrip("+")
    if not text:
        return 0
    try:
        if text.endswith("万"):
            return int(round(float(text[:-1]) * 10000))
        if text.endswith("亿"):
            return int(round(float(text[:-1]) * 100000000))
        return int(float(text.replace(",", "")))
    except ValueError:
        return 0


def resolve_link(text: str, cookie: str | None = None, quality: str = "h264") -> Resolved:
    short_id = parse_share_id(text)
    share_url = share_url_of(short_id)
    public_view = _View()
    notice = None
    try:
        public_view = _view_from_feed(_fetch_public(short_id))
        notice = public_view.notice
    except Unavailable:
        raise
    except SphError:
        if not cookie:
            raise
        public_view = _View()

    chosen = public_view
    source = "preview"
    if cookie and not public_view.video_url:
        try:
            auth_view = _view_from_feed(_fetch_authed(share_url, cookie))
        except LoginExpired:
            if public_view.video_url or public_view.images:
                notice = _join_notice(notice, "登录态无效，已改用公开预览里的地址")
            else:
                raise
        else:
            chosen = _prefer_view(auth_view, public_view)
            source = "yuanbao"
            notice = auth_view.notice or notice
    elif not cookie and not any(
        (public_view.author, public_view.title, public_view.video_url, public_view.images, public_view.cover_url)
    ):
        raise Unavailable("没有解析到这条内容。请确认链接是视频号分享；下载视频还需要元宝登录态")

    video_url, codec = _pick_video(chosen, quality)

    return Resolved(
        short_id=short_id,
        share_url=share_url,
        author=chosen.author,
        title=chosen.title,
        cover_url=chosen.cover_url,
        video_url=video_url,
        video_codec=codec,
        images=list(chosen.images),
        audio_url=chosen.audio_url,
        duration=chosen.duration,
        interactions=dict(chosen.interactions),
        create_time=chosen.create_time,
        notice=notice,
        source=source,
    )


@dataclasses.dataclass
class _View:
    author: str = ""
    title: str = ""
    cover_url: str | None = None
    video_url: str | None = None
    video_codec: str | None = None
    videos: dict = dataclasses.field(default_factory=dict)
    images: list[str] = dataclasses.field(default_factory=list)
    audio_url: str | None = None
    duration: int | None = None
    interactions: dict = dataclasses.field(default_factory=dict)
    create_time: str | None = None
    notice: str | None = None


def _find_id(text: str) -> str | None:
    match = _SPH_RE.search(text) or _PREVIEW_RE.search(text)
    if match:
        return match.group(1)
    return None


def _fetch_public(short_id: str) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "identity",
        "User-Agent": USER_AGENT,
        "Origin": PREVIEW_HOST,
        "Referer": f"{PREVIEW_HOST}/finder-preview/pages/sph?id={short_id}",
    }
    try:
        payload = post_json(
            PREVIEW_FEED_API,
            {"baseReq": {"generalToken": ""}, "shortUri": short_id},
            headers,
        )
    except SphError as exc:
        raise SphError(f"公开预览请求失败：{exc}") from None
    _raise_if_bad_feed(payload, "公开预览")
    return payload


def _fetch_authed(share_url: str, cookie: str) -> dict:
    try:
        cookie = validate_cookie(cookie)
    except LoginExpired:
        raise
    token, export_id = _exchange_token(share_url, cookie)
    rid = f"{int(time.time()):x}-" + "".join(random.choice("0123456789abcdef") for _ in range(8))
    page_url = urllib.parse.quote(PREVIEW_PAGE, safe=":")
    api_url = f"{PREVIEW_FEED_API}?_rid={rid}&_pageUrl={page_url}"
    referer = (
        f"{PREVIEW_PAGE}?entry_card_type=48&comment_scene=39&appid=0"
        f"&token={urllib.parse.quote(token, safe='')}"
        f"&entry_scene=0&eid={urllib.parse.quote(export_id, safe='')}"
    )
    try:
        payload = post_json(
            api_url,
            {"baseReq": {"generalToken": token}, "exportId": export_id},
            {
                "Accept": "application/json, text/plain, */*",
                "Accept-Encoding": "identity",
                "Content-Type": "application/json",
                "Origin": PREVIEW_HOST,
                "Referer": referer,
                "User-Agent": USER_AGENT,
            },
        )
    except SphError as exc:
        raise SphError(f"视频信息请求失败：{exc}") from None
    _raise_if_bad_feed(payload, "视频信息")
    return payload


def _exchange_token(share_url: str, cookie: str) -> tuple[str, str]:
    lacking = missing_fields(cookie)
    if lacking:
        raise LoginExpired("登录态缺少 " + "、".join(lacking))
    user = parse_cookie(cookie)["hy_user"]
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "Origin": YUANBAO_HOST,
        "Referer": YUANBAO_HOST + "/",
        "User-Agent": USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
        "X-Source": "web",
        "X-Platform": "mac",
        "X-Language": "zh-CN",
        "X-Id": user,
        "T-Userid": user,
        "Cookie": cookie,
    }
    try:
        payload = post_json(
            YUANBAO_PARSE_API,
            {"type": "video_channel_url", "url": share_url, "scene": 1},
            headers,
        )
    except SphError as exc:
        message = str(exc)
        if "HTTP 401" in message or "HTTP 403" in message:
            raise LoginExpired("登录态已失效，请重新登录腾讯元宝网页版后保存 Cookie") from None
        raise

    error = payload.get("error") or {}
    code = str(error.get("code") or payload.get("code") or "")
    if code in AUTH_ERROR_CODES:
        raise LoginExpired(f"登录态已失效（错误码 {code}），请重新登录腾讯元宝网页版")

    data = payload.get("data") or {}
    if not isinstance(data, dict):
        data = {}
    playable = data.get("playable_url") or data.get("playableUrl") or ""
    export_id = str(data.get("wx_export_id") or data.get("exportId") or data.get("export_id") or "")
    token = str(data.get("token") or data.get("generalToken") or data.get("general_token") or "")
    if playable:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(str(playable)).query)
        token = (query.get("token") or [token])[0]
        export_id = (query.get("eid") or [export_id])[0]
    if not token or not export_id:
        message = str(payload.get("msg") or error.get("message") or "")[:80]
        raise Unavailable(f"没有拿到临时播放凭据。{message}".strip())
    return token, export_id


def _raise_if_bad_feed(payload: dict, label: str) -> None:
    code = payload.get("errCode")
    if code not in (None, 0, "0"):
        message = _plain(payload.get("errMsg"))[:120]
        raise SphError(f"{label}返回错误 {code} {message}".strip())
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        raise SphError(f"{label}没有返回数据")
    feed = _feed_of(data)
    err = data.get("errMsg") or {}
    if isinstance(err, str):
        err = {"title": err}
    if not isinstance(err, dict):
        err = {}
    if not feed and err.get("type"):
        blocked = _plain(err.get("title"))
        detail = _plain(err.get("content"))
        raise Unavailable(" ".join(part for part in (blocked, detail) if part) or "这条内容不可用")


def _feed_of(data: dict) -> dict:
    feed = data.get("feedInfo") or data.get("object") or {}
    return feed if isinstance(feed, dict) else {}


def _view_from_feed(payload: dict) -> _View:
    data = payload.get("data") or {}
    feed = _feed_of(data)
    author_info = data.get("authorInfo") or feed.get("authorInfo") or {}
    if not isinstance(author_info, dict):
        author_info = {}
    err = data.get("errMsg") or {}
    if isinstance(err, str):
        err = {"title": err}
    videos = {
        "h264": _nested_url(feed, "h264VideoInfo"),
        "h265": _nested_url(feed, "h265VideoInfo"),
        "generic": _http(feed.get("videoUrl")),
    }
    video_url = videos["h264"] or videos["generic"] or videos["h265"]
    codec = "h264" if videos["h264"] else "generic" if videos["generic"] else "h265" if videos["h265"] else None
    images = []
    for item in feed.get("picInfo") or []:
        url = _pick_url(item)
        if url and url not in images and url != video_url:
            images.append(url)
    created = feed.get("createtime") or feed.get("createTime")
    created_iso = None
    if isinstance(created, (int, float)) and created > 0:
        stamp = created / 1000 if created > 10_000_000_000 else created
        created_iso = datetime.datetime.fromtimestamp(
            stamp, datetime.timezone(datetime.timedelta(hours=8))
        ).isoformat()
    return _View(
        author=str(author_info.get("nickname") or author_info.get("nickName") or "").strip(),
        title=_plain(feed.get("description") or feed.get("desc") or feed.get("title") or ""),
        cover_url=_http(feed.get("coverUrl") or feed.get("fullCoverUrl") or feed.get("thumbUrl"))
        or next((url for url in images), None),
        video_url=video_url,
        video_codec=codec if video_url else None,
        videos=videos,
        images=images if not video_url else [],
        audio_url=_audio_url(feed),
        duration=_as_seconds(feed.get("videoPlayLen") or feed.get("duration") or feed.get("videoDuration")),
        interactions={
            "like": _interaction(feed, "likeCount"),
            "fav": _interaction(feed, "favCount"),
            "forward": _interaction(feed, "forwardCount"),
            "comment": _interaction(feed, "commentCount"),
        },
        create_time=created_iso,
        notice=(_plain(err.get("title")) or None) if isinstance(err, dict) else None,
    )


def _prefer_view(primary: _View, fallback: _View) -> _View:
    def pick(a, b):
        return a if a not in (None, "", [], {}) else b

    videos = dict(fallback.videos)
    videos.update({key: value for key, value in primary.videos.items() if value})
    return _View(
        author=pick(primary.author, fallback.author),
        title=pick(primary.title, fallback.title),
        cover_url=pick(primary.cover_url, fallback.cover_url),
        video_url=pick(primary.video_url, fallback.video_url),
        video_codec=pick(primary.video_codec, fallback.video_codec),
        videos=videos,
        images=primary.images or fallback.images,
        audio_url=pick(primary.audio_url, fallback.audio_url),
        duration=primary.duration if primary.duration is not None else fallback.duration,
        interactions=primary.interactions or fallback.interactions,
        create_time=pick(primary.create_time, fallback.create_time),
        notice=pick(primary.notice, fallback.notice),
    )


def _pick_video(view: _View, quality: str) -> tuple[str | None, str | None]:
    order = ("h265", "generic", "h264") if quality == "h265" else ("h264", "generic", "h265")
    for codec in order:
        url = view.videos.get(codec)
        if url:
            return url, codec
    return view.video_url, view.video_codec


def _interaction(feed: dict, key: str) -> int:
    raw = feed.get(key)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw)
    return parse_count(feed.get(key + "Fmt") if feed.get(key + "Fmt") is not None else raw)


def _as_seconds(value) -> int | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    seconds = float(value)
    if seconds > 24 * 3600:
        seconds /= 1000
    if seconds <= 0 or seconds > 24 * 3600:
        return None
    return int(seconds)


def _audio_url(feed: dict) -> str | None:
    for key in ("bgmInfo", "musicInfo"):
        info = feed.get(key) or {}
        if isinstance(info, dict):
            url = _http(info.get("bgmUrl") or info.get("musicUrl") or info.get("url"))
            if url:
                return url
    return _http(feed.get("audioUrl"))


def _nested_url(feed: dict, key: str) -> str | None:
    info = feed.get(key) or {}
    if not isinstance(info, dict):
        return None
    return _http(info.get("videoUrl") or info.get("url"))


def _pick_url(item) -> str | None:
    if isinstance(item, str):
        return _http(item)
    if not isinstance(item, dict):
        return None
    for key in ("url", "videoUrl", "fullUrl", "downloadUrl", "picUrl", "thumbUrl"):
        found = _http(item.get(key))
        if found:
            return found
    return None


def _http(value) -> str | None:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return None


def _plain(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        if isinstance(value, dict):
            return _plain(value.get("title") or value.get("content") or "")
        return str(value)
    text = re.sub(r"<br\s*/?>", " ", value, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _join_notice(*parts: str | None) -> str | None:
    text = " ".join(part for part in parts if part)
    return text or None
