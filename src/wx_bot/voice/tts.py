"""贾维斯语音合成（TTS）与 Mac 扬声器播报引擎。

双引擎自动降级设计：
1. 优先使用微软免费高拟真神经网络男声 edge-tts（默认 zh-CN-YunjianNeural，沉稳磁性男管家风格）
2. 若尚未安装 edge-tts 或断网失败，自动无感降级为 macOS 原生离线 say + ffmpeg 转 mp3，确保永不哑巴
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading

logger = logging.getLogger(__name__)

# 沉稳、有磁性的中文男管家推荐音色（也可改为 zh-CN-YunxiNeural 偏年轻阳光男声）
DEFAULT_EDGE_VOICE = "zh-CN-YunjianNeural"
DEFAULT_EDGE_RATE = "+4%"
DEFAULT_SAY_VOICE = "Tingting"

_SPEAK_LOCK = threading.Lock()
_CLEAN_MD_RE = re.compile(r"[#*`_~>\[\]]+")


@dataclass(slots=True)
class TTSResult:
    ok: bool
    audio_path: Path | None
    engine: str
    detail: str = ""


def clean_text_for_speech(text: str) -> str:
    """清理不适合朗读的零宽字符、URL 与 Markdown 符号。"""
    s = text.replace("\u200b", "").strip()
    s = re.sub(r"https?://\S+", "相关链接", s)
    s = _CLEAN_MD_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:800]


class JarvisTTS:
    """支持合成 MP3 文件与 Mac 扬声器直接朗读的双引擎 TTS。"""

    def __init__(
        self,
        project_root: Path,
        *,
        edge_voice: str = DEFAULT_EDGE_VOICE,
        edge_rate: str = DEFAULT_EDGE_RATE,
        say_voice: str = DEFAULT_SAY_VOICE,
    ) -> None:
        self.project_root = project_root
        self.edge_voice = edge_voice
        self.edge_rate = edge_rate
        self.say_voice = say_voice

    def _find_edge_tts_bin(self) -> str | None:
        env_venv = os.environ.get("WXBOT_TTS_VENV", "").strip()
        cands: list[Path] = []
        if env_venv:
            cands.append(Path(env_venv).expanduser() / "bin" / "edge-tts")
        cands.append(self.project_root / ".tts-venv" / "bin" / "edge-tts")
        for p in cands:
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        return shutil.which("edge-tts")

    def has_edge_tts(self) -> bool:
        return self._find_edge_tts_bin() is not None

    def synthesize(self, text: str, output_mp3: Path) -> TTSResult:
        """将文本合成为 MP3 音频文件（优先 edge-tts 磁性男声，失败自动降级原生 say）。"""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return TTSResult(ok=False, audio_path=None, engine="none", detail="待朗读文本为空")

        output_mp3.parent.mkdir(parents=True, exist_ok=True)

        # 1. 优先尝试微软 edge-tts 神经网络男声
        edge_bin = self._find_edge_tts_bin()
        if edge_bin:
            try:
                proc = subprocess.run(
                    [
                        edge_bin,
                        "--voice",
                        self.edge_voice,
                        "--rate",
                        self.edge_rate,
                        "--text",
                        spoken,
                        "--write-media",
                        str(output_mp3),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=25,
                    check=False,
                )
                if proc.returncode == 0 and output_mp3.exists() and output_mp3.stat().st_size > 200:
                    return TTSResult(ok=True, audio_path=output_mp3, engine="edge-tts")
                logger.warning("edge-tts 合成失败，自动降级离线 say: %s", (proc.stderr or "")[:160])
            except Exception as exc:
                logger.warning("edge-tts 异常，自动降级离线 say: %s", exc)

        # 2. 离线兜底：macOS 原生 say -> aiff -> ffmpeg mp3（若无 ffmpeg 则直接留 aiff）
        try:
            with tempfile.NamedTemporaryFile(suffix=".aiff", delete=False) as tf:
                aiff_path = Path(tf.name)
            try:
                proc = subprocess.run(
                    ["/usr/bin/say", "-v", self.say_voice, "-o", str(aiff_path), spoken],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0 or not aiff_path.exists():
                    return TTSResult(ok=False, audio_path=None, engine="say", detail=proc.stderr or "say 失败")

                ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
                if Path(ffmpeg).is_file():
                    conv = subprocess.run(
                        [ffmpeg, "-y", "-loglevel", "error", "-i", str(aiff_path), "-b:a", "96k", str(output_mp3)],
                        capture_output=True,
                        text=True,
                        timeout=25,
                        check=False,
                    )
                    if conv.returncode == 0 and output_mp3.exists() and output_mp3.stat().st_size > 200:
                        return TTSResult(ok=True, audio_path=output_mp3, engine="macos-say")

                # 无 ffmpeg 时直接拷贝为 aiff 文件返回
                fallback_aiff = output_mp3.with_suffix(".aiff")
                shutil.copyfile(aiff_path, fallback_aiff)
                return TTSResult(ok=True, audio_path=fallback_aiff, engine="macos-say-aiff")
            finally:
                try:
                    aiff_path.unlink(missing_ok=True)
                except OSError:
                    pass
        except Exception as exc:
            return TTSResult(ok=False, audio_path=None, engine="error", detail=str(exc))

    def play_audio(self, audio_path: Path, block: bool = True) -> bool:
        """通过 Mac 扬声器播放音频文件（单锁防多句重叠吵闹）。"""
        if not audio_path.exists():
            return False

        def _do_play() -> bool:
            with _SPEAK_LOCK:
                proc = subprocess.run(
                    ["/usr/bin/afplay", str(audio_path)],
                    capture_output=True,
                    check=False,
                )
                return proc.returncode == 0

        if block:
            return _do_play()
        t = threading.Thread(target=_do_play, name="jarvis-afplay", daemon=True)
        t.start()
        return True

    def speak(self, text: str, *, save_to: Path | None = None, block: bool = True) -> TTSResult:
        """合成文本并直接通过 Mac 扬声器朗读。"""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return TTSResult(ok=False, audio_path=None, engine="none", detail="待朗读文本为空")

        # 若未装 edge-tts 且不需要落盘音频，直接调用系统原生 say 零延迟播报
        if save_to is None and not self.has_edge_tts():
            def _direct_say() -> bool:
                with _SPEAK_LOCK:
                    p = subprocess.run(["/usr/bin/say", "-v", self.say_voice, spoken], check=False)
                    return p.returncode == 0

            if block:
                ok = _direct_say()
                return TTSResult(ok=ok, audio_path=None, engine="macos-say-direct")
            threading.Thread(target=_direct_say, name="jarvis-say", daemon=True).start()
            return TTSResult(ok=True, audio_path=None, engine="macos-say-direct")

        temp_file: Path | None = None
        if save_to is None:
            fd, raw = tempfile.mkstemp(prefix="jarvis_tts_", suffix=".mp3")
            os.close(fd)
            target = Path(raw)
            temp_file = target
        else:
            target = save_to

        res = self.synthesize(spoken, target)
        if not res.ok or res.audio_path is None:
            if temp_file:
                temp_file.unlink(missing_ok=True)
            return res

        if block:
            self.play_audio(res.audio_path, block=True)
            if temp_file:
                res.audio_path.unlink(missing_ok=True)
        else:
            def _bg_play(path: Path, cleanup: bool) -> None:
                self.play_audio(path, block=True)
                if cleanup:
                    path.unlink(missing_ok=True)

            threading.Thread(
                target=_bg_play,
                args=(res.audio_path, temp_file is not None),
                name="jarvis-speak",
                daemon=True,
            ).start()
        return res
