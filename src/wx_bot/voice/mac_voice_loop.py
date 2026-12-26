"""Mac 本地免提语音对话循环：麦克风录音 → 本地声文 MOSS 极速转写 → DeepSeek 多轮对话 → 贾维斯开口朗读。"""

from __future__ import annotations

from pathlib import Path
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

from wx_bot.voice.jarvis_chat import JarvisDialog
from wx_bot.voice.tts import JarvisTTS

DEFAULT_SHENGWEN_BASE = "http://127.0.0.1:8765"


def transcribe_via_shengwen(audio_path: Path, base_url: str = DEFAULT_SHENGWEN_BASE, timeout_sec: int = 90) -> tuple[bool, str]:
    """直连本机声文 MOSS (8765) 极速转写短语音（每 0.8s 轮询，不苦等 20s）。"""
    boundary = f"----wxbot{uuid.uuid4().hex}"
    ctype = mimetypes.guess_type(str(audio_path))[0] or "audio/wav"
    file_bytes = audio_path.read_bytes()

    body_parts = [
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="domain"\r\n\r\ngeneral\r\n'.encode(),
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{audio_path.name}"\r\n'.encode(),
        f"Content-Type: {ctype}\r\n\r\n".encode(),
        file_bytes,
        f"\r\n--{boundary}--\r\n".encode(),
    ]
    payload = b"".join(body_parts)
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/jobs",
        data=payload,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            job = json.loads(resp.read().decode("utf-8"))
        job_id = str(job["id"])
    except Exception as exc:
        return False, f"无法连接本机声文服务 ({base_url})：{exc}"

    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        time.sleep(0.8)
        try:
            with urllib.request.urlopen(f"{base_url.rstrip('/')}/api/jobs/{job_id}", timeout=10) as resp:
                st = json.loads(resp.read().decode("utf-8"))
        except Exception:
            continue
        status = st.get("status", "")
        if status == "done":
            try:
                with urllib.request.urlopen(
                    f"{base_url.rstrip('/')}/api/jobs/{job_id}/download/txt", timeout=20
                ) as resp:
                    raw_txt = resp.read().decode("utf-8", errors="replace")
                lines = []
                for line in raw_txt.splitlines():
                    cleaned = re.sub(r"^讲话人\d+\s*[0-9:\.]*\s*", "", line.strip()).strip()
                    if cleaned:
                        lines.append(cleaned)
                return True, " ".join(lines).strip()
            except Exception as exc:
                return False, f"下载转写结果失败：{exc}"
        if status == "failed":
            return False, f"声文转写失败：{st.get('error', '未知错误')}"
    return False, "声文转写超时"


def record_mic_to_wav(output_wav: Path, audio_device: str = ":0") -> bool:
    """使用本机 ffmpeg (avfoundation) 录制麦克风 16kHz 单声道 WAV，按回车结束录音。"""
    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg).is_file():
        print("❌ 未找到 ffmpeg，请先安装 ffmpeg。", file=sys.stderr)
        return False

    cmd = [
        ffmpeg,
        "-y",
        "-loglevel",
        "error",
        "-f",
        "avfoundation",
        "-i",
        audio_device,
        "-ar",
        "16000",
        "-ac",
        "1",
        str(output_wav),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        input("🎙 正在录音中……说完请按【回车】停止 > ")
    except KeyboardInterrupt:
        pass
    finally:
        # 优先给 ffmpeg 发送 'q' 优雅写完 WAV 文件头，防止音频截断损坏
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=3)
            except Exception:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
    return output_wav.exists() and output_wav.stat().st_size > 1000


def run_interactive_voice_loop(
    dialog: JarvisDialog,
    tts: JarvisTTS,
    *,
    shengwen_url: str = DEFAULT_SHENGWEN_BASE,
    audio_device: str = ":0",
) -> None:
    """交互式语音+文字混合对话：直接按回车开始说话，或直接打字回车，贾维斯全程开口回复。"""
    voice_engine = f"edge-tts ({tts.edge_voice})" if tts.has_edge_tts() else f"离线原生 say ({tts.say_voice})"
    print("============================================================")
    print(f"🎙 贾维斯语音对话已启动 | 发声引擎：{voice_engine}")
    print("• 直接按【回车】开始用麦克风说话，说完再按【回车】发送")
    print("• 也可以直接打字后回车（贾维斯照样用声音读给你听）")
    print("• 输入「清空对话」重置记忆，输入 q 退出")
    print("============================================================")

    tts.speak("您好，语音助手已就绪，请讲。", block=True)

    while True:
        try:
            line = input("\n[回车说话 / 或直接打字 / q退出] > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出贾维斯语音对话。")
            break

        if line.lower() in ("q", "quit", "exit", "退出"):
            tts.speak("好的，有需要随时叫我。", block=True)
            break

        user_text = line
        if not user_text:
            with tempfile.NamedTemporaryFile(prefix="jarvis_mic_", suffix=".wav", delete=False) as tf:
                wav_path = Path(tf.name)
            try:
                ok_rec = record_mic_to_wav(wav_path, audio_device=audio_device)
                if not ok_rec:
                    print("⚠️ 录音失败，请检查「系统设置 → 隐私与安全性 → 麦克风」是否已勾选当前终端。")
                    continue
                print("⏳ 声文本地识别中…")
                ok_stt, text_or_err = transcribe_via_shengwen(wav_path, base_url=shengwen_url)
                if not ok_stt or not text_or_err:
                    print(f"⚠️ {text_or_err or '未听清内容，请再说一次。'}")
                    continue
                user_text = text_or_err
                print(f"🧑 你说：{user_text}")
            finally:
                wav_path.unlink(missing_ok=True)

        print("🧠 贾维斯思考中…")
        reply = dialog.ask(user_text)
        print(f"🤖 贾维斯：{reply}")
        res = tts.speak(reply, block=True)
        if not res.ok:
            print(f"⚠️ 语音播报失败：{res.detail}")
