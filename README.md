# 视频号下载器

把微信视频号的分享链接保存到本机。支持命令行和本机网页。只用 Python 标准库。

公开预览页现在通常只有作者和封面，不给视频文件。工具会用你自己的腾讯元宝登录态，向元宝的解析接口换一个临时凭据，再向视频号预览接口要可播放的 MP4，然后下载。登录态只放在你这台电脑上。

## 准备登录态

在网页上用微信扫码：

```bash
python3 sph.py serve
```

打开 http://127.0.0.1:8765 。页面上会直接出现腾讯元宝的微信登录二维码，用手机微信扫这个页面上的码，并在手机上确认。登录态自动写入 `~/.config/sph-dl/yuanbao.cookie`，权限是 `600`。页面不显示 Cookie。大约三分钟内没确认就过期，点「刷新二维码」。需要已安装 Google Chrome，也可以用环境变量 `CHROME_BIN` 指定浏览器。页面只监听本机。

手动粘贴仍然可用。浏览器登录 yuanbao.tencent.com 后，从 Cookie 复制 `hy_user` 和 `hy_token`，合成一行 `hy_user=…; hy_token=…`，然后：

```bash
python3 sph.py login --paste
python3 sph.py login --file 已有的cookie文件
```

也可以写成环境变量 `SPH_YUANBAO_COOKIE`。不要把这个文件发给别人，也不要提交到 git。过期后回到网页，点「刷新二维码」。

## 直接打开

源码和安装包在 https://github.com/billowssun/sph-downloader 。安装包在 [Releases](https://github.com/billowssun/sph-downloader/releases)。

两个安装包都是软件自己的窗口，不会跳进浏览器。

- macOS：解压 `sph-downloader-macOS.zip`，双击 `视频号下载.app`。关掉窗口或按 Command-Q 即退出。视频在 `~/Movies/视频号下载`。
- Windows：解压 `sph-downloader-Windows.zip`，双击 `视频号下载.exe`。关掉窗口即退出。视频在「视频」文件夹里的「视频号下载」。需要已安装 [WebView2 运行库](https://developer.microsoft.com/microsoft-edge/webview2/)（Windows 11 的 Edge 一般已经带了）。

两边都需要本机的 Python 3 和 Google Chrome。登录态和下载的视频只留在你的电脑上，不会进这个仓库。

自己打包：

```bash
bash scripts/build_mac_app.sh
```

```powershell
pwsh -File scripts/build_windows.ps1
```

## 下载

```bash
python3 sph.py 'https://weixin.qq.com/sph/这里换成真实短码'
python3 sph.py download -f links.txt -o downloads
python3 sph.py meta '一段包含链接的分享文字'
python3 sph.py serve
```

`serve` 打开 http://127.0.0.1:8765 ，只监听本机。网页里可以扫码登录、粘贴链接、下载。文件默认在当前目录的 `downloads/`。

也支持预览页长链 `channels.weixin.qq.com/finder-preview/pages/sph?id=...`，以及分享文字里夹着的短链。图文会保存图片。有 H.265 时可用 `--quality h265`。

## 限制

- 私密、已删除、直播链接不能下。
- 播放地址有时效，解析后会马上下载，不要把地址存起来以后再用。
- 单个文件默认不超过 2048 MB，可用 `--max-mb` 调整。
- 如果保存出来的文件头不是 MP4，多半是地址过期了，重新解析一次。
