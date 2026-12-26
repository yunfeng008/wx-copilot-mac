#!/usr/bin/env bash
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# 默认安装到项目内 .tts-venv（可通过环境变量 WXBOT_TTS_VENV 自定义目录）
VENV_DIR="${WXBOT_TTS_VENV:-${ROOT_DIR}/.tts-venv}"
mkdir -p "$(dirname "${VENV_DIR}")"

PYTHON_BIN="${WXBOT_PYTHON:-$(command -v python3 || true)}"
if [ -z "${PYTHON_BIN}" ]; then
  echo "❌ 未找到 python3，请先安装 Python 3.11+。" >&2
  exit 1
fi

if [ ! -x "${VENV_DIR}/bin/python" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv "${VENV_DIR}" --python "${PYTHON_BIN}"
  else
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  fi
fi

install_with_index() {
  local idx="$1"
  echo "尝试安装 edge-tts（源：${idx}）..."
  if command -v uv >/dev/null 2>&1; then
    UV_HTTP_TIMEOUT=20 uv pip install --python "${VENV_DIR}/bin/python" -i "${idx}" edge-tts
  else
    "${VENV_DIR}/bin/pip" install --timeout 20 -i "${idx}" edge-tts
  fi
}

# 多源自动回退：官方源（走代理时最快）-> 阿里云源（直连最快）-> 清华源
INSTALLED=0
for idx in \
  "https://pypi.org/simple" \
  "https://mirrors.aliyun.com/pypi/simple" \
  "https://pypi.tuna.tsinghua.edu.cn/simple"; do
  if install_with_index "${idx}"; then
    INSTALLED=1
    break
  fi
done

if [ "${INSTALLED}" -ne 1 ]; then
  echo "❌ 所有 PyPI 源均安装失败，请检查网络或代理设置后重试。" >&2
  exit 1
fi

echo "✅ edge-tts 已安装完成: ${VENV_DIR}/bin/edge-tts"
echo "   测试发声: ${ROOT_DIR}/wxbot say '您好，语音引擎已上线。'"
