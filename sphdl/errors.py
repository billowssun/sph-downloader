class SphError(Exception):
    """解析或下载失败。异常文本不应包含登录态。"""


class InvalidLink(SphError):
    """输入里没有视频号分享链接。"""


class LoginRequired(SphError):
    """需要元宝登录态才能拿到媒体地址。"""


class LoginExpired(SphError):
    """登录态缺失或已失效。"""


class Unavailable(SphError):
    """链接有效，但视频不可用。"""


class DownloadError(SphError):
    """文件下载失败。"""
