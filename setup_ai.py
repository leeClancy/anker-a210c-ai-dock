#!/usr/bin/env python3
"""
一键安装与多 AI 自动适配脚本（适合人类运行，也适合直接交给你的 AI 自动执行）
支持：
  python3 setup_ai.py --ai antigravity
  python3 setup_ai.py --ai claude
  python3 setup_ai.py --ai codex
  python3 setup_ai.py --ai generic --brand "MyAI"
"""

import argparse
import json
import os
import subprocess
import sys

REPO_DIR = os.path.dirname(os.path.abspath(__file__))


def run_cmd(cmd: str) -> str:
    return f"PYTHONPATH='{REPO_DIR}' '{sys.executable}' -m anker_a210c.dock {cmd}"


def setup_antigravity(hold: int, quota_sec: int, idle: int) -> None:
    cfg_path = os.path.expanduser("~/.gemini/config/hooks.json")
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    data = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    data["anker-dock-notify"] = {
        "PreInvocation": [
            {"type": "command", "command": run_cmd("hook-working"), "timeout": 3}
        ],
        "PreToolUse": [
            {
                "matcher": "ask_question",
                "hooks": [
                    {"type": "command", "command": run_cmd(f"hook-waiting --hold 12 --idle {idle}"), "timeout": 5}
                ],
            }
        ],
        "Stop": [
            {"type": "command", "command": run_cmd(f"hook-stop --hold {hold} --quota-sec {quota_sec} --idle {idle}"), "timeout": 5}
        ],
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"[OK] 已配置 Antigravity Hooks -> {cfg_path}")


def setup_claude(hold: int, idle: int) -> None:
    cfg_path = os.path.expanduser("~/.claude/settings.json")
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    data = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)

    hooks = data.setdefault("hooks", {})
    marker = "anker_a210c.dock"

    def upsert(event: str, cmd: str, matcher: str = ""):
        entries = [e for e in hooks.get(event, []) if marker not in json.dumps(e)]
        entry = {"hooks": [{"type": "command", "command": cmd}]}
        if matcher:
            entry["matcher"] = matcher
        entries.append(entry)
        hooks[event] = entries

    upsert("UserPromptSubmit", run_cmd("hook-working"))
    upsert("Notification", run_cmd(f"hook-waiting --hold 15 --idle {idle}"))
    upsert("Stop", run_cmd(f"hook-stop --hold {hold} --idle {idle}"))

    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"[OK] 已配置 Claude Code Hooks -> {cfg_path}")


def setup_codex(hold: int, quota_sec: int, idle: int) -> None:
    """将 notify 写入 ~/.codex/config.toml 顶层（所有 [section] 之前），避免 TOML 作用域错误"""
    cfg_path = os.path.expanduser("~/.codex/config.toml")
    os.makedirs(os.path.dirname(cfg_path), exist_ok=True)
    notify_line = (
        f'notify = ["{sys.executable}", "-c", '
        f'"import sys; sys.path.insert(0, \'{REPO_DIR}\'); '
        f'from anker_a210c.dock import cmd_hook_codex; '
        f'cmd_hook_codex(sys.argv[1:], {hold}, {quota_sec}, {idle})"]\n'
    )
    lines = []
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.readlines() if not ln.lstrip().startswith("notify =")]
    new_content = notify_line + "".join(lines)
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(new_content)
    print(f"[OK] 已配置 OpenAI Codex CLI notify (top-level) -> {cfg_path}")


def main():
    parser = argparse.ArgumentParser(description="一键为你的 AI 配置 Anker A210C 桌面副屏")
    parser.add_argument("--ai", choices=["antigravity", "claude", "codex", "generic"], required=True)
    parser.add_argument("--brand", default=None, help="自定义显示在顶部的 AI 名称")
    parser.add_argument("--providers", default=None, help="逗号分隔启用的双平台额度页，如 antigravity,codex")
    parser.add_argument("--hold", type=int, default=8, help="任务完成卡片停留秒数 (默认 8)")
    parser.add_argument("--quota-sec", type=int, default=6, help="每页额度停留秒数 (默认 6)")
    parser.add_argument("--idle", type=int, default=120, help="无操作自动息屏秒数 (默认 120)")
    parser.add_argument("--skip-init", action="store_true", help="仅写 Hook 配置，暂不连接设备初始化")
    args = parser.parse_args()

    if args.ai == "antigravity":
        setup_antigravity(args.hold, args.quota_sec, args.idle)
    elif args.ai == "claude":
        setup_claude(args.hold, args.idle)
    elif args.ai == "codex":
        setup_codex(args.hold, args.quota_sec, args.idle)
    else:
        print("[OK] 通用模式：请直接调用 `python3 -m anker_a210c.dock working|notify|quota`")

    if not args.skip_init:
        cmd = [sys.executable, "-m", "anker_a210c.dock", "init", "--ai", args.ai, "--idle", str(args.idle)]
        if args.brand:
            cmd += ["--brand", args.brand]
        if args.providers:
            cmd += ["--providers", args.providers]
        subprocess.run(cmd, cwd=REPO_DIR, check=True)


if __name__ == "__main__":
    main()
