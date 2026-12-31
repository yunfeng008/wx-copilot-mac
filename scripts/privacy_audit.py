#!/usr/bin/env python3
"""wx-bot 发布前强隐私与密钥审计门禁。

用法：
  python3 scripts/privacy_audit.py
  WXBOT_FORBIDDEN_WORDS="真名,群名,域名" python3 scripts/privacy_audit.py
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", "data", "logs", "bin", "dist", ".tts-venv", ".venv", ".pytest_cache"}
FORBIDDEN_FILENAMES = {"config.toml", ".env"}
FORBIDDEN_SUFFIXES = (".bak", ".env", ".key", ".pem", ".log")

FORBIDDEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("硬编码个人绝对路径", re.compile(r"/Users/[A-Za-z0-9_.-]+/")),
    ("疑似私钥", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("疑似 API Key", re.compile(r"\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b")),
    ("疑似 Bearer 令牌", re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-]{16,}")),
    ("疑似公网 IPv4", re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b|192\.168\.\d+\.\d+\b|10\.\d+\.\d+\.\d+\b)(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b")),
    ("疑似中国大陆手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("疑似邮箱地址", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("疑似微信 AppID", re.compile(r"\bwx[0-9a-f]{16}\b")),
]

# 仅对单元测试里明确的合成假数据放行，防止误报掩盖真实泄露
SYNTHETIC_ALLOWLIST = {
    ("tests/test_config_ui.py", "sk-super-secret-keep-intact-12345"),
    ("tests/test_freefall_hardening.py", "13812345678"),
    ("tests/test_freefall_hardening.py", "-----BEGIN RSA PRIVATE KEY-----"),
}


def _git_ignored_paths() -> set[str]:
    """在 Git 仓库内获取被 .gitignore 屏蔽的文件，避免误报本机私有配置（如 config.toml）。"""
    if not (REPO_ROOT / ".git").exists():
        return set()
    try:
        out = subprocess.check_output(
            ["git", "-C", str(REPO_ROOT), "ls-files", "--others", "--ignored", "--exclude-standard"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return {line.strip().replace("\\", "/") for line in out.splitlines() if line.strip()}
    except Exception:
        return set()


def scan_repo(extra_forbidden_words: list[str] | None = None) -> list[str]:
    findings: list[str] = []
    words = [w.strip() for w in (extra_forbidden_words or []) if w.strip()]
    ignored = _git_ignored_paths()

    for dp, dirnames, fnames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in sorted(fnames):
            fp = Path(dp) / fn
            rel = fp.relative_to(REPO_ROOT).as_posix()
            if rel == "scripts/privacy_audit.py" or rel in ignored:
                continue
            if fn in FORBIDDEN_FILENAMES or fn.endswith(FORBIDDEN_SUFFIXES):
                findings.append(f"{rel} [禁止入库的敏感/备份文件]")
                continue
            if fp.suffix in (".pyc", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp3", ".wav", ".aiff", ".tar", ".gz", ".zip"):
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                for label, pat in FORBIDDEN_PATTERNS:
                    for m in pat.finditer(line):
                        matched = m.group(0)
                        # 跳过明显是软件版本号（如 4.2.0.80）的误报
                        if label == "疑似公网 IPv4" and re.match(r"^\d\.\d\.\d\.\d+$", matched):
                            continue
                        if (rel, matched) in SYNTHETIC_ALLOWLIST:
                            continue
                        findings.append(f"{rel}:{lineno} [{label}] {line.strip()[:100]}")
                for w in words:
                    if w in line:
                        findings.append(f"{rel}:{lineno} [自定义敏感词:{w}] {line.strip()[:100]}")
    return findings


def main() -> int:
    extra = [x for x in os.environ.get("WXBOT_FORBIDDEN_WORDS", "").split(",") if x.strip()]
    findings = scan_repo(extra)
    if findings:
        print("PRIVACY AUDIT FAILED:", file=sys.stderr)
        for item in findings:
            print("  -", item, file=sys.stderr)
        return 1
    print("PRIVACY AUDIT PASSED (0 findings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
