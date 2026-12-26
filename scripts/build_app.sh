#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="${ROOT_DIR}/dist/WxBot.app"
CONTENTS_DIR="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"

# 1. 确保底层 wx-macos-bridge 已编译为最新版
"${ROOT_DIR}/scripts/build_bridge.sh"

# 2. 创建标准 macOS .app Bundle 目录结构
rm -rf "${APP_DIR}"
mkdir -p "${MACOS_DIR}"

# 3. 编译原生顶部菜单栏主程序
swiftc -O \
  -module-cache-path /tmp/swift-module-cache \
  -framework AppKit \
  -framework ApplicationServices \
  "${ROOT_DIR}/native/wx_menubar.swift" \
  -o "${MACOS_DIR}/WxBot"

# 4. 生成 Info.plist（LSUIElement=true 纯菜单栏不占 Dock，并记录项目路径）
cat > "${CONTENTS_DIR}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>zh-Hans</string>
    <key>CFBundleDisplayName</key>
    <string>WxBot</string>
    <key>CFBundleExecutable</key>
    <string>WxBot</string>
    <key>CFBundleIdentifier</key>
    <string>com.wxbot.menubar</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>WxBot</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.1.0</string>
    <key>CFBundleVersion</key>
    <string>1</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>WxBotProjectRoot</key>
    <string>${ROOT_DIR}</string>
</dict>
</plist>
EOF

# 5. 本地 ad-hoc 签名，保证 macOS 辅助功能权限清单稳定识别 Bundle 身份
codesign --force --deep --sign - "${APP_DIR}"

echo "✅ 已构建菜单栏应用: ${APP_DIR}"
echo "   启动方式: open \"${APP_DIR}\""
