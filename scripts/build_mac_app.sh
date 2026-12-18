#!/bin/bash
# 把当前源码打成可双击打开的 macOS 应用。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$ROOT/视频号下载.app"
RES="$APP/Contents/Resources"
MACOS="$APP/Contents/MacOS"
ICONSET="$(mktemp -d)/AppIcon.iconset"

rm -rf "$APP"
mkdir -p "$MACOS" "$RES" "$ICONSET"

cp "$ROOT/sph.py" "$RES/sph.py"
rsync -a --exclude '__pycache__' --exclude '*.pyc' "$ROOT/sphdl" "$RES/"
swiftc -O -o "$MACOS/视频号下载" \
  -framework Cocoa -framework WebKit \
  "$ROOT/macos/App.swift"

cat > "$APP/Contents/Info.plist" << 'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh-Hans</string>
  <key>CFBundleExecutable</key>
  <string>视频号下载</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.sph-dl</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>视频号下载</string>
  <key>CFBundleDisplayName</key>
  <string>视频号下载</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>1.0.0</string>
  <key>CFBundleVersion</key>
  <string>1</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
  <key>LSApplicationCategoryType</key>
  <string>public.app-category.utilities</string>
</dict>
</plist>
PLIST
printf 'APPL????' > "$APP/Contents/PkgInfo"

swift -e '
import AppKit
let size = 1024
let image = NSImage(size: NSSize(width: size, height: size))
image.lockFocus()
let rect = NSRect(x: 0, y: 0, width: size, height: size)
NSColor(calibratedRed: 0.102, green: 0.094, blue: 0.078, alpha: 1).setFill()
NSBezierPath(roundedRect: rect, xRadius: 224, yRadius: 224).fill()
let play = NSBezierPath()
play.move(to: NSPoint(x: 390, y: 300))
play.line(to: NSPoint(x: 390, y: 724))
play.line(to: NSPoint(x: 730, y: 512))
play.close()
NSColor(calibratedRed: 0.965, green: 0.953, blue: 0.933, alpha: 1).setFill()
play.fill()
image.unlockFocus()
guard let tiff = image.tiffRepresentation,
      let rep = NSBitmapImageRep(data: tiff),
      let png = rep.representation(using: .png, properties: [:]) else { exit(1) }
try png.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
' "$ICONSET/icon_512x512@2x.png"

for spec in "16:icon_16x16.png" "32:icon_16x16@2x.png" "32:icon_32x32.png" "64:icon_32x32@2x.png" "128:icon_128x128.png" "256:icon_128x128@2x.png" "256:icon_256x256.png" "512:icon_256x256@2x.png" "512:icon_512x512.png"; do
  px="${spec%%:*}"
  name="${spec##*:}"
  sips -z "$px" "$px" "$ICONSET/icon_512x512@2x.png" --out "$ICONSET/$name" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$RES/AppIcon.icns"
rm -rf "$(dirname "$ICONSET")"

xattr -cr "$APP"
codesign --force --sign - "$APP" >/dev/null
mkdir -p "$ROOT/dist"
ditto -c -k --keepParent "$APP" "$ROOT/dist/sph-downloader-macOS.zip"
echo "已生成：$APP"
echo "已生成：$ROOT/dist/sph-downloader-macOS.zip"
