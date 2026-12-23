# Anker A210C AI Dock

把你的 **Anker Desktop USB-C Hub (`A210C`)** 桌面小屏变成专属 AI 状态与额度副屏！  
原生直连 USB CDC 串口（**零第三方串口依赖**、**零后台常驻进程**），支持 **Antigravity / Claude Code / OpenAI Codex CLI / 任意自定义 AI**。

<p align="center">
  <img src="assets/preview_quota_codex.jpg" width="130" alt="GPT 额度页" />
  <img src="assets/preview_quota.jpg" width="130" alt="Gemini 额度页" />
  <img src="assets/preview_radar.jpg" width="130" alt="统一 Tasks 雷达" />
  <img src="assets/preview_done.jpg" width="130" alt="已完成" />
  <img src="assets/preview_waiting.jpg" width="130" alt="等你决定" />
  <img src="assets/preview_on_air.jpg" width="130" alt="会议中 ON AIR" />
</p>

---

## ✨ 特性

- **统一多任务状态雷达（AI Tasks）**：在一个统一 `Tasks` 视图中同时追踪 GPT 与 Gemini 等最近活跃任务（左侧实心圆徽章直接区分来源：星云紫六瓣花标识 GPT，安克青四角星芒标识 Gemini，暖橘星芒标识 Claude）：
  - **开始任务** → 若当前空闲则静默切至统一 `Tasks` 雷达页；若正在播报状态/额度则仅后台更新状态，**绝不打断或跳屏**；
  - **结束任务** → 单例聚合队列（1.5 秒合并窗口），自动将**同一状态的多个完成任务合并为一张卡**（例如 `API Server、Web UI 已完成`），随后固定按 **GPT → Gemini** 顺序展示活跃平台额度页，最后切回统一 `Tasks` 雷达。
- **30 分钟活跃门控**：若某个已配置的 AI 超过 30 分钟（`1800s`）无任何会话或 Hook 活动，将自动隐藏其额度页与过期任务，仅展示当前真正在使用的 AI 数据。
- **分状态居中画报提醒（支持同状态多任务合并）**：
  - 🟢 **已完成 (`done`)**：薄荷翠绿笑眼圆宝 + 超大项目名（自动去掉日期前缀；同状态多任务自动顿号合并并智能居中换行）
  - 🟠 **等你决定 (`waiting`)**：琥珀金好奇圆宝 + `?` 气泡（提问/审批时自动亮屏提醒）
  - 🟠 **待推进 (`pending`)**：琥珀金圆宝 + `…` 气泡（后台任务挂起等你点链接授权/填验证码/手动推进时亮屏提醒）
  - 🔴 **出错了 (`error`)**：珊瑚红 `× ×` 圆宝 + `!` 警示
- **双平台固定顺序轮切（支持 GPT + Gemini 实时额度）**：
  - **OpenAI Codex (GPT)**：纯本地只读解析 `~/.codex/sessions/**/*.jsonl` 中的 `rate_limits` 与 `session_index.jsonl`（**零凭证、零网络**）；
  - **Antigravity (Gemini)**：通过官方 `agy usage --json` 自动获取 5H / Weekly 额度与重置时间；
  - 启用 `--providers antigravity,codex` 后，任务结束会自动依次轮切「合并状态卡 → GPT 额度页 (6s) → Gemini 额度页 (6s) → 统一 `Tasks` 雷达页」（不活跃或未启用的平台自动跳过），剩余额度 **低于 20%** 自动变安克告警橙（`#EB4F00`）。
- **会议中 `ON AIR` 防打扰状态牌**：支持飞书会议 / 腾讯会议 / Zoom，开会时一键或自动亮起红框 **`ON AIR · 飞书会议中`**。
- **无操作 2 分钟真正硬件熄屏**：通过 `0x0211 00` + `0x021F 00` 触发 MCU 彻底关断 LCD 背光（零背光漏光、零常驻守护进程），下次发消息自动 `0x021F 01` 唤醒亮屏。

---

## 🤖 一句话交给你的 AI 自动安装（For AI Agents）

> **人类用户只需把本仓库链接发给你的 AI（Antigravity / Claude Code / Codex / Cursor 等），说一句：**
> **「帮我把这款 Anker A210C 桌面副屏装上，并适配我现在用的 AI。」**

### AI Agent 自动安装指令（请 AI 按以下 4 步执行）

1. **检查硬件与串口占用**：
   - 确认 Anker `A210C`（VID `0x291a`, PID `0x010c`）已连接，macOS 串口为 `/dev/cu.usbmodem*`，Linux 为 `/dev/ttyACM*`。
   - 若 macOS 后台正在运行 `AnkerDockManager.app`，请先提示或退出它（否则会占用 CDC 串口）：
     ```bash
     osascript -e 'tell application "AnkerDockManager" to quit' 2>/dev/null || true
     ```
2. **安装唯一依赖（Pillow）**：
   ```bash
   python3 -m pip install -r requirements.txt
   ```
3. **判断当前运行的 AI 环境并运行一键安装脚本**：
   - 如果你是 **Google Antigravity**（可同时开启 Codex 双平台额度轮切）：
     ```bash
     python3 setup_ai.py --ai antigravity --providers antigravity,codex
     ```
     *(若需自动读取实时额度，可顺手安装官方 `agy` CLI：`curl -fsSL https://antigravity.google/cli/install.sh | bash`，之后每次任务完成都会自动通过 `agy usage --json` 刷新额度)*
   - 如果你是 **Claude Code**：
     ```bash
     python3 setup_ai.py --ai claude
     ```
   - 如果你是 **OpenAI Codex CLI**：
     ```bash
     python3 setup_ai.py --ai codex
     ```
   - 如果你是 **其他 AI / 自定义环境**：
     ```bash
     python3 setup_ai.py --ai generic --brand "YourAI"
     ```
     然后按你自身环境的 Hook / 回调机制，在对应时机调用下方 CLI 命令即可。
4. **验证生效**：
   ```bash
   python3 -m anker_a210c.dock notify --project "HelloDock" --status done --hold 4
   ```
   若拓展坞屏幕亮起薄荷绿「已完成 · HelloDock」并在 4 秒后切回双进度条额度页，即安装成功！

---

## 🛠 通用 CLI 命令（适配任意 AI 或自定义脚本）

```bash
# 1. 初始化常驻槽位（支持双平台 GPT + Gemini 或自定义品牌）
python3 -m anker_a210c.dock init --providers antigravity,codex
python3 -m anker_a210c.dock init --ai generic --brand "Claude"

# 2. 开始任务时：空闲则静默切至统一 Tasks 雷达页，播报中仅后台更新不打断
python3 -m anker_a210c.dock working --project "MyProject" --source antigravity

# 3. 弹出状态提醒（done / waiting / pending / error）
#    同状态多任务 1.5s 内自动合并为一张卡 -> 固定 GPT -> Gemini 展示活跃额度 -> 切回统一 Tasks 雷达 -> 2 分钟硬件熄屏
python3 -m anker_a210c.dock notify --project "MyProject" --status done --hold 8 --quota-sec 6 --idle 120
python3 -m anker_a210c.dock notify --project "MyProject" --status waiting --hold 12 --idle 120
python3 -m anker_a210c.dock notify --project "MyProject" --status pending --hold 8 --idle 120
python3 -m anker_a210c.dock notify --project "MyProject" --status error --hold 8 --idle 120

# 4. 手动更新指定平台额度百分比与重置倒计时（任意一条 < 20% 自动变橙色）
python3 -m anker_a210c.dock quota --5h 68 --week 45 --h-reset "2h 30m" --w-reset "4d 12h" --provider antigravity

# 5. 立即同步所有已启用平台的实时额度
python3 -m anker_a210c.dock sync

# 6. 会议防打扰状态牌（ON AIR）
python3 -m anker_a210c.dock on-air --app "飞书会议"
python3 -m anker_a210c.dock on-air --off
python3 -m anker_a210c.dock watch-meeting --interval 5
```

### 为 Claude / Codex 接入自定义额度数据源

在本地生成的 `state.json` 中设置 `"quota_cmd"` 为任意一条输出以下 JSON 格式的命令，每次任务完成后就会自动拉取并刷新额度页：

```json
{"five_hour_pct": 78, "weekly_pct": 54, "five_hour_reset": "3h 15m", "weekly_reset": "4d 10h"}
```

---

## 📡 Anker A210C USB CDC 协议速查

- **设备**：Anker A210C（VID `0x291a` / PID `0x010c`），USB CDC ACM 虚拟串口（`115200 8N1`）
- **画面规格**：`320 × 240` Baseline JPEG（4:4:4，≤ `65520` bytes），MCU Flash 内置 **8 个槽位**，按 **CRC-16/CCITT-FALSE** 索引
- **核心指令**：
  - `02 38 02` / `02 38 00`：连接心跳 / 断开
  - `02 11 <0..5>`：设置锁屏时长档位（`0=30s`、`1=1min`、`2=5min`、`3=10min`、`4=30min`、`5=3h`）
  - `02 1F <00|01>`：开关自定义屏保；`02 12 <10..100>`：设置亮度
  - `02 20 <TLV 32B>` → `0A 20 00` → `02 21 <seq:u32BE> <chunk<=55B>` → `0A 21 10 ...`：上传单张 JPEG
  - `02 19 <crc16_BE>`：按 CRC16 切换当前显示槽位
  - `02 1A <crc16_BE>`：按 CRC16 删除单个槽位

---

## 📄 License

[MIT License](LICENSE)
