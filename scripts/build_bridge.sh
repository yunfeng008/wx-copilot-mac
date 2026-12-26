#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "${ROOT_DIR}/bin"
swiftc -O \
  -module-cache-path /tmp/swift-module-cache \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework IOKit \
  -framework ScreenCaptureKit \
  -framework Vision \
  "${ROOT_DIR}/native/wx_macos_bridge.swift" \
  -o "${ROOT_DIR}/bin/wx-macos-bridge"
echo "已编译原生桥接器: ${ROOT_DIR}/bin/wx-macos-bridge"
