# wx-bot

> **不关 SIP、不破解、不注入——挂在你真实 macOS 个人微信主号（WeChat 4.2.0）上的零入侵人机协同副驾。**
>
> 纯 Python 3.11+ 标准库（零第三方核心依赖） · 原生 Swift 菜单栏与桥接层 · 防抢鼠标 · 防社死 · 硬急停 · 自动脱敏 · GPL-3.0 开源。

<p align="center">
  <img src="./assets/demo.gif" alt="wx-copilot-mac 零入侵微信副驾与安全护栏演示" width="900" />
</p>

---

## 为什么做 wx-bot？

- **零入侵、不碰客户端**：不关闭 macOS SIP、不重签名微信、不做内存 Hook。读消息走 macOS `Notification Center` 通知横幅监听；发消息走拟人化激活 → `⌘F` 搜会话 → Unicode 字符注入防输入法干扰 → 剪贴板无损还原 → 聊天记录回查确认 → 自动切回原软件。
- **人机协同，绝不抢电脑、绝不社死**：
  - **空闲自动让路**：你正在打字或动鼠标时自动排队等待，停手后再发；
  - **鼠标急刹**：发送途中你主动大幅移动鼠标，立刻中止并归还控制权；
  - **本人发言自动接管**：检测到你在某群亲自发言，机器人在该群自动静默一段时间（默认 15 分钟）；
  - **防重复发送 + 配额持久化**：5 分钟内拦住同群重复出站文案，分钟/单日发送配额与指纹落盘 `data/state.json`，重启不丢；
  - **出站高危凭据硬门禁 + 日志脱敏**：私钥 / API Key / Bearer 令牌 / 显式密码 / Luhn 合法银行卡号发群前直接硬拦截；事件日志 `events.jsonl` 自动脱敏手机号、验证码、密钥；
  - **一键硬急停**：菜单栏 `⌘E` / `./wxbot stop` / `SIGUSR1` 立即暂停 + 取消所有重试定时器 + 清空排队发送；
  - **防回声死循环**：机器人消息默认附带零宽标记 + 近期发送指纹去重。
- **可独立使用，也能联动大脑**：
  - **单用**：自带白名单群规则自动回复、AI `@回复`、智能旁听裁判（`smart` 模式）、白名单本机脚本执行（`/bot run <脚本>`）、标准 5 位 Cron 定时群发、远程代发与 `@某人` / `@所有人`、原生顶部菜单栏 `WxBot.app`。
  - **合用**：可配置 `[chief]` 将群内识别到的真实 Bug / 需求上报给你的任务控制塔（例如 [agent-tower](https://github.com/yunfeng008/agent-tower)），由后台编码 Agent 排查并推送手机审批后，再通过本地 `127.0.0.1:8096` 回群。

---

## 环境要求

- **macOS 13+**（已在 Apple Silicon + WeChat 4.2.0 实测）
- **Python 3.11+**（核心零外部依赖）
- **Swift 命令行工具**（`xcode-select --install`，用于编译 `bin/wx-macos-bridge` 与菜单栏 `WxBot.app`）
- 需在 **系统设置 → 隐私与安全性 → 辅助功能** 授予 `WxBot.app`（或你运行命令的终端）权限；如需发送后聊天记录回查确认，同时授予 **屏幕录制** 权限；如需监听群消息，确保 **系统设置 → 通知 → 微信** 已开启且目标群未开“消息免打扰”。

---

## 5 分钟快速上手

### 1. 初始化配置并编译原生桥接与菜单栏应用
```bash
git clone https://github.com/yunfeng008/wx-copilot-mac.git
cd wx-copilot-mac

./wxbot init-config
./scripts/build_app.sh
```

打开生成的 `config.toml`，先保留默认的 `dry_run = true`（安全演练模式），填写：
- `self_name`：你的微信昵称
- `allowed_chats`：允许介入的白名单会话（建议先只填 `["文件传输助手"]`）
- `[llm]`（可选）：设置 `enabled = true`、`base_url`、`model`，API Key 推荐放环境变量或 macOS Keychain：
  ```bash
  export DEEPSEEK_API_KEY="your-key"
  # 或写入 macOS 登录钥匙串（不落盘明文 config.toml）
  security add-generic-password -U -s wx_bot -a llm_api_key -w "your-key"
  ```

### 2. 安全演练 → 实测发送
```bash
# 只读探测权限与微信状态
./wxbot doctor

# 演练模式测试（不会真正操作微信）
./wxbot test-send --chat "文件传输助手" --text "这是一条演练消息"

# 确认无误后实测真实发送
./wxbot test-send --chat "文件传输助手" --text "wx-bot 连通测试" --live --no-wait-idle
```

### 3. 启动顶部菜单栏常驻应用（推荐）
```bash
open ./dist/WxBot.app
```
菜单栏支持：
- 实时状态与健康行（`控制● 幕僚长● 声文●` 及今日发送计数）
- **`⌘E` 一键急停**（全局暂停 + 取消重试定时器 + 清空排队）
- **`⌘P` 暂停 / 恢复**
- **`⌘D` 一键健康体检**（含 LLM `--ping` 连通性探测）
- **`⌘T` 最近发送耗时回放**（`queue / idle / send / total` ms 与 `p50 / p95`）
- **`⌘,` 打开可视化网页配置台**（`http://127.0.0.1:8096`）
- 开机自动启动

---

## 常用 CLI 命令

```bash
./wxbot doctor [--ping] [--json]   # 一键体检（配置/权限/微信/端口/Key来源/LLM延迟）
./wxbot replay [--limit 20]        # 回放 events.jsonl 与分阶段耗时（p50 / p95）
./wxbot stop                       # 全局硬急停（暂停 + 清队列 + 取消重试）
./wxbot pause / resume / status    # 暂停 / 恢复 / 查看配额与接管状态
./wxbot run                        # 前台启动主循环（不使用菜单栏时）
./wxbot watch-notif --seconds 20   # 实时查看通知中心捕获格式
```

## 常用聊天指令（仅限本人 / 管理员）
- `/bot <问题>`：唤醒 AI 回答或总结
- `/bot scripts` / `/bot run <脚本名> [参数]`：仅执行 `config.toml` 白名单预注册脚本
- `/send 群名 | 内容`：远程代发消息
- `/at 群名 | 成员1,成员2 | 内容` / `/at 群名 | all | 内容`：精准 `@某人` 或 `@所有人`
- `/pause` / `/resume` / `/takeover 30` / `/status` / `/jobs`

---

## 可选语音能力
默认支持 macOS 原生 `say` 离线发声；如需神经网络男声，可按需安装 `edge-tts` 到独立 `.tts-venv`（支持 `WXBOT_TTS_VENV` 自定义）：
```bash
./scripts/install_tts.sh
./wxbot say "您好，语音引擎已就绪。"
```

---

## 本地安全与隐私自检

每次修改或发版前运行：
```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 scripts/privacy_audit.py
```

---

## 边界与免责声明

- **明确不做**：踢人/拉人入群、修改群公告、右键引用历史消息等高危动作；不向群聊开放任意 shell 执行；不支持也不鼓励批量营销群发、自动加好友等灰产用途。
- **使用定位**：当前版本主要面向熟悉终端与 macOS 权限机制的开发者及效率极客，暂不提供 1v1 微信环境排障。
- **合规提示**：本项目仅使用 macOS 官方辅助功能、通知与窗口能力进行个人效率与自动化研究，不修改、不破解、不注入微信客户端。**但本项目不承诺“免封号”**——任何自动化操作均可能涉及平台服务条款限制，请自行评估并承担全部风险；建议严格限定白名单会话并保持合理频控。

## 进阶联动
如果你还想实现「群里聊出 Bug → 自动派给你本机的 Codex / Claude / Gemini → 挂起期间零 Token 等待手机回个数字拍板 → 自动快照门禁与回滚 → 脱敏回群」，可以将 `wx-copilot-mac` 与控制塔大脑配合使用（默认已对齐 [agent-tower](https://github.com/yunfeng008/agent-tower) 的 `http://127.0.0.1:8099/api/wx_event`，如使用其他端口按需在 `[chief]` 中修改即可）。

## License

Copyright (c) 2026 yunfeng008

本项目采用 **GNU General Public License v3.0 ([GPL-3.0](./LICENSE))** 开源许可：
- 你可以自由使用、学习、修改和分发本项目；
- 若你修改了本项目代码并对外分发（包括重新打包为 `.app` / `.dmg` 或进行二次售卖），**必须同样以 GPL-3.0 开源全部修改后的源代码并保留原作者版权声明**；
- 如需闭源商业集成、定制打包或商业授权（Dual Licensing），请通过 GitHub（`@yunfeng008`）联系作者。
