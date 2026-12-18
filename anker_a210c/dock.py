#!/usr/bin/env python3
"""
Anker A210C AI Status, Quota & Multi-Task Radar Controller
支持 Antigravity / Claude Code / OpenAI Codex CLI / 任意自定义 AI。

完整工作流：
- 开始任务 (PreInvocation): 更新多任务雷达 -> 展示雷达 (3s) -> 切回双进度条额度页
- 结束任务 (Stop): 更新雷达 -> 展示卡通状态卡 (8s, 并行拉取最新额度) -> 展示最新额度页 (8s) -> 展示最新雷达 -> 无操作 2 分钟真正硬件熄屏 (0x021F 00)
- 会议防打扰: `on-air --app 飞书会议` / `on-air --off` / `watch-meeting`
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .protocol import A210CClient, crc16_ccitt_false, find_a210c_port
from .ui import (
    clean_project_name,
    render_on_air_card,
    render_quota_card,
    render_radar_card,
    render_status_card,
)

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(REPO_DIR, "state.json")
LOG_PATH = os.path.join(REPO_DIR, "dock.log")
LOCK_PATH = "/tmp/anker_a210c_ai_dock.lock"

AI_DEFAULTS = {
    "antigravity": {"brand": "Gemini", "top_label": "5H", "bottom_label": "WEEK"},
    "claude": {"brand": "Claude", "top_label": "5H", "bottom_label": "WEEK"},
    "codex": {"brand": "Codex", "top_label": "5H", "bottom_label": "WEEK"},
    "generic": {"brand": "AI", "top_label": "5H", "bottom_label": "WEEK"},
}

DEFAULT_STATE: Dict[str, Any] = {
    "ai": "antigravity",
    "brand": "Gemini",
    "top_label": "5H",
    "bottom_label": "WEEK",
    "quota_cmd": "",
    "quota": {
        "weekly_pct": 100,
        "five_hour_pct": 100,
        "weekly_reset": "--",
        "five_hour_reset": "--",
    },
    "tasks": [],  # 最近 4 个活跃项目 [{"project": ..., "status": ..., "updated_at": ...}]
    "quota_crc": None,
    "radar_crc": None,
    "on_air_crc": None,
    "on_air_active": False,
    "current_screen": "quota",
    "turn_working_shown": False,
    "activity_seq": 0,
}


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def load_state() -> Dict[str, Any]:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = json.loads(json.dumps(DEFAULT_STATE))
            merged.update(data)
            if isinstance(data.get("quota"), dict):
                merged["quota"].update(data["quota"])
            if not isinstance(merged.get("tasks"), list):
                merged["tasks"] = []
            return merged
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_STATE))


def save_state(state: Dict[str, Any]) -> None:
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


@contextmanager
def serial_lock(timeout: float = 25.0):
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o666)
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待 A210C 串口锁超时")
                time.sleep(0.1)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def wake_screen(dev: A210CClient) -> None:
    """从真正硬件熄屏唤醒：重新打开自定义屏保并恢复 100% 亮度"""
    dev.set_screensaver_switch(True)
    dev.set_brightness(100)


def update_task_list(state: Dict[str, Any], task_id: str, label: str, status: str) -> List[Dict[str, Any]]:
    """按 Agent/会话 ID 追踪最近 3 个活跃 Agent（同一工作区多并发 Agent 互不覆盖）"""
    name = clean_project_name(label)
    tid = (task_id or name).strip()
    tasks = [t for t in state.get("tasks", []) if t.get("id", t.get("project")) != tid]
    tasks.insert(0, {"id": tid, "project": name, "status": status, "updated_at": int(time.time())})
    state["tasks"] = tasks[:3]
    return state["tasks"]


def format_reset_delta(iso_str: str) -> str:
    if not iso_str or iso_str.startswith("1970-01-01"):
        return "Full"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        secs = int((dt - now).total_seconds())
        if secs <= 60:
            return "Soon"
        days = secs // 86400
        hours = (secs % 86400) // 3600
        mins = (secs % 3600) // 60
        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {mins}m"
        return f"{mins}m"
    except Exception:
        return "--"


def fetch_antigravity_quota(timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    agy_bin = os.path.expanduser("~/.local/bin/agy")
    agy_cmd = agy_bin if os.path.exists(agy_bin) else "agy"
    try:
        proc = subprocess.run([agy_cmd, "usage", "--json"], capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout)
        groups = data.get("command", {}).get("data", {}).get("groups", [])
        result: Dict[str, Any] = {}
        for g in groups:
            for b in g.get("buckets", []):
                bid = b.get("id", "")
                frac = b.get("remaining_fraction")
                rtime = b.get("reset_time", "")
                if bid == "gemini-weekly" and isinstance(frac, (int, float)):
                    result["weekly_pct"] = max(0, min(100, int(round(frac * 100))))
                    result["weekly_reset"] = format_reset_delta(rtime)
                elif bid == "gemini-5h" and isinstance(frac, (int, float)):
                    result["five_hour_pct"] = max(0, min(100, int(round(frac * 100))))
                    result["five_hour_reset"] = format_reset_delta(rtime)
        if "weekly_pct" in result and "five_hour_pct" in result:
            return result
        return None
    except Exception as e:
        log(f"agy usage 异常: {e}")
        return None


def fetch_live_quota(state: Dict[str, Any], timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    custom_cmd = (state.get("quota_cmd") or "").strip()
    if custom_cmd:
        try:
            proc = subprocess.run(custom_cmd, shell=True, capture_output=True, text=True, timeout=timeout)
            if proc.returncode == 0 and proc.stdout.strip():
                obj = json.loads(proc.stdout)
                if "five_hour_pct" in obj and "weekly_pct" in obj:
                    return obj
        except Exception as e:
            log(f"自定义 quota_cmd 异常: {e}")
        return None

    if state.get("ai") == "antigravity":
        return fetch_antigravity_quota(timeout=timeout)
    return None


def fetch_antigravity_title(conv_id: str) -> Optional[str]:
    """优先通过 ConversationService (annotations.title) 或本地只读 conversation_summaries.db 获取对话自定义标题"""
    if not conv_id:
        return None

    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if addr and csrf:
        try:
            req = urllib.request.Request(
                f"http://{addr}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": conv_id}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
            conv = obj.get("conversation", obj)
            title = (
                conv.get("annotations", {}).get("title")
                or conv.get("metadata", {}).get("title")
                or conv.get("title")
            )
            if title and str(title).strip():
                return str(title).strip()
        except Exception:
            pass

    # 本地只读兜底：直接从 Antigravity conversation_summaries.db 读取 title（不依赖环境变量）
    db_path = os.path.expanduser("~/.gemini/antigravity/conversation_summaries.db")
    if os.path.exists(db_path):
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                row = con.execute(
                    "SELECT title FROM conversation_summaries WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchone()
                if row and row[0] and str(row[0]).strip():
                    return str(row[0]).strip()
            finally:
                con.close()
        except Exception:
            pass
    return None


def resolve_project_name(payload: Dict[str, Any]) -> str:
    generic = {os.path.basename(os.path.expanduser("~")), "Desktop", "Documents", "Downloads", ""}

    ws_paths = payload.get("workspacePaths") or []
    if ws_paths and isinstance(ws_paths, list):
        folder = os.path.basename(str(ws_paths[0]).rstrip("/"))
        if folder and folder not in generic:
            return clean_project_name(folder)

    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        folder = os.path.basename(cwd.rstrip("/"))
        if folder and folder not in generic:
            return clean_project_name(folder)

    conv_id = str(payload.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    title = fetch_antigravity_title(conv_id)
    if title:
        return clean_project_name(title)

    if ws_paths and isinstance(ws_paths, list) and ws_paths[0]:
        return clean_project_name(os.path.basename(str(ws_paths[0]).rstrip("/")))
    if cwd:
        return clean_project_name(os.path.basename(cwd.rstrip("/")))
    return load_state().get("brand", "AI")


def render_current_quota(state: Dict[str, Any]) -> bytes:
    q = state["quota"]
    return render_quota_card(
        brand=str(state.get("brand", "Gemini")),
        five_hour_pct=int(q["five_hour_pct"]),
        weekly_pct=int(q["weekly_pct"]),
        five_hour_reset=str(q["five_hour_reset"]),
        weekly_reset=str(q["weekly_reset"]),
        top_label=str(state.get("top_label", "5H")),
        bottom_label=str(state.get("bottom_label", "WEEK")),
    )


def upload_and_replace_slot(dev: A210CClient, state: Dict[str, Any], key: str, jpg: bytes, force: bool = False) -> Optional[int]:
    new_crc = crc16_ccitt_false(jpg)
    old_crc = state.get(key)
    if not force and old_crc == new_crc:
        return old_crc
    ok, uploaded_crc, dt = dev.push_screensaver(jpg)
    if not ok:
        time.sleep(0.5)
        ok, uploaded_crc, dt = dev.push_screensaver(jpg)
    if ok:
        log(f"更新槽位 {key} ok, crc=0x{uploaded_crc:04X}, {dt:.2f}s")
        state[key] = uploaded_crc
        if old_crc and old_crc != uploaded_crc:
            time.sleep(0.35)
            dev.delete_screensaver_by_crc(old_crc)
        time.sleep(0.35)
        return uploaded_crc
    return old_crc


def spawn_bg(args_list) -> None:
    try:
        subprocess.Popen(
            [sys.executable, "-m", "anker_a210c.dock"] + args_list,
            cwd=REPO_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception as e:
        log(f"派发子进程失败: {e}")


def schedule_sleep_timer(expected_seq: int, idle_sec: float = 120.0) -> None:
    if idle_sec > 0:
        spawn_bg(["sleep-after", "--seq", str(expected_seq), "--delay", str(idle_sec)])


def cmd_init(ai: Optional[str], brand: Optional[str], idle_sec: float) -> None:
    state = load_state()
    if ai:
        state["ai"] = ai
        preset = AI_DEFAULTS.get(ai, AI_DEFAULTS["generic"])
        state["brand"] = brand or preset["brand"]
        state["top_label"] = preset["top_label"]
        state["bottom_label"] = preset["bottom_label"]
    elif brand:
        state["brand"] = brand

    live = fetch_live_quota(state)
    if live:
        state["quota"].update(live)
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        dev.set_lock_screen_time(0)  # 30s 硬件熄屏档，配合 0x021F 00 实现真正关背光

        # 清理旧版本遗留的 working_crc / black_crc
        for legacy_key in ("working_crc", "black_crc"):
            old_c = state.pop(legacy_key, None)
            if old_c:
                dev.delete_screensaver_by_crc(old_c)

        quota_crc = upload_and_replace_slot(dev, state, "quota_crc", render_current_quota(state), force=True)
        time.sleep(0.15)
        radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=True)

        if quota_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(quota_crc)

        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["on_air_active"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)

        carousel = dev.get_carousel_state()
        q = state["quota"]
        print(
            f"初始化完成！AI={state['ai']} ({state['brand']}), "
            f"5H={q['five_hour_pct']}% ({q['five_hour_reset']}), "
            f"WEEK={q['weekly_pct']}% ({q['weekly_reset']}), "
            f"quota=0x{quota_crc or 0:04X}, radar=0x{radar_crc or 0:04X}, "
            f"槽位占用={carousel['count'] if carousel else '?'}/8"
        )
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_sync(idle_sec: float) -> None:
    state = load_state()
    live = fetch_live_quota(state)
    if not live:
        print("当前 AI 未配置自动额度拉取或拉取失败")
        return
    state["quota"].update(live)
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        quota_crc = upload_and_replace_slot(dev, state, "quota_crc", render_current_quota(state), force=False)
        if quota_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(quota_crc)
        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_quota(five_h: int, week: int, h_reset: Optional[str], w_reset: Optional[str], idle_sec: float) -> None:
    state = load_state()
    state["quota"]["five_hour_pct"] = max(0, min(100, five_h))
    state["quota"]["weekly_pct"] = max(0, min(100, week))
    if h_reset is not None:
        state["quota"]["five_hour_reset"] = h_reset
    if w_reset is not None:
        state["quota"]["weekly_reset"] = w_reset
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        quota_crc = upload_and_replace_slot(dev, state, "quota_crc", render_current_quota(state), force=True)
        if quota_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(quota_crc)
        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def resolve_agent_label(conv_id: str, fallback_project: str) -> str:
    """优先使用 Agent 对话标题（区分同工作区多 Agent），无标题时回退项目名"""
    if conv_id:
        title = fetch_antigravity_title(conv_id)
        if title:
            return clean_project_name(title)
    return clean_project_name(fallback_project)


def cmd_working(project: str = "AI", task_id: str = "", hold_sec: float = 3.0) -> None:
    """开始任务：按 Agent ID 更新多任务雷达为 working -> 唤醒并展示雷达 (3s) -> 切回额度页"""
    try:
        port = find_a210c_port()
    except FileNotFoundError:
        return

    label = resolve_agent_label(task_id, project)
    tid = task_id or label
    my_seq = None
    try:
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            # 同一 Agent 在同一轮内不重复弹窗；但不同 Agent 启动时仍会更新雷达
            active_working_ids = {t.get("id") for t in state.get("tasks", []) if t.get("status") == "working"}
            if state.get("on_air_active") or tid in active_working_ids:
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            wake_screen(dev)

            update_task_list(state, tid, label, "working")
            radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=False)
            if not state.get("quota_crc"):
                upload_and_replace_slot(dev, state, "quota_crc", render_current_quota(state), force=True)

            if radar_crc:
                time.sleep(0.1)
                dev.set_screensaver_by_crc(radar_crc)
                state["current_screen"] = "working"
                state["turn_working_shown"] = True
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                my_seq = state["activity_seq"]
                save_state(state)
                log(f"Agent [{tid[:8]}:{label}] 开始 -> 展示雷达 0x{radar_crc:04X} ({hold_sec}s)")
    except Exception as e:
        log(f"working 异常: {e}")
        return

    if my_seq is None:
        return

    time.sleep(max(0.5, hold_sec))
    state = load_state()
    if int(state.get("activity_seq", 0)) != my_seq or state.get("on_air_active"):
        return
    try:
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            if int(state.get("activity_seq", 0)) != my_seq or state.get("on_air_active"):
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            if state.get("quota_crc"):
                dev.set_screensaver_by_crc(state["quota_crc"])
                state["current_screen"] = "quota"
                save_state(state)
                log(f"雷达 3s 结束 -> 切回额度页 0x{state['quota_crc']:04X}")
    except Exception as e:
        log(f"working 切回额度异常: {e}")


def cmd_sleep_after(expected_seq: int, delay_sec: float = 120.0) -> None:
    """真正硬件熄屏：等待 (delay_sec - 30) 秒后关闭自定义屏保 (0x021F 00) + 30s 锁屏，满 2 分钟彻底断电熄屏"""
    wait_before_hw_off = max(1.0, delay_sec - 30.0)
    time.sleep(wait_before_hw_off)
    state = load_state()
    if int(state.get("activity_seq", 0)) != expected_seq or state.get("on_air_active") or state.get("current_screen") in ("working", "sleep"):
        return
    try:
        port = find_a210c_port()
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            if int(state.get("activity_seq", 0)) != expected_seq or state.get("on_air_active") or state.get("current_screen") == "working":
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            dev.set_lock_screen_time(0)       # 30s 硬件自动关背光
            dev.set_screensaver_switch(False) # 退出常亮屏保，交由硬件彻底息屏
            state["current_screen"] = "sleep"
            save_state(state)
            log(f"无操作满 {delay_sec:.0f}s，已下发 0x021F 00 进入真正硬件熄屏")
    except Exception as e:
        log(f"硬件熄屏异常: {e}")


def cmd_notify(
    project: str,
    status: str = "done",
    task_id: str = "",
    hold_sec: float = 8.0,
    quota_sec: float = 8.0,
    idle_sec: float = 120.0,
) -> None:
    """
    结束任务完整节奏（按 Agent ID 独立追踪，优先显示 Agent 对话标题）：
    1) 展示卡通状态卡 (hold_sec)，后台并行拉取最新额度
    2) 展示最新双进度条额度页 (quota_sec)
    3) 展示最新多 Agent 状态雷达，并启动无操作 2 分钟真正硬件熄屏倒计时
    """
    clean_name = resolve_agent_label(task_id, project)
    tid = task_id or clean_name
    try:
        port = find_a210c_port()
    except FileNotFoundError:
        return

    init_state = load_state()
    if init_state.get("on_air_active"):
        update_task_list(init_state, tid, clean_name, status)
        init_state["turn_working_shown"] = False
        save_state(init_state)
        return

    live_box: Dict[str, Any] = {"data": None}

    def _fetch_worker():
        live_box["data"] = fetch_live_quota(init_state, timeout=10.0)

    t_fetch = threading.Thread(target=_fetch_worker, daemon=True)
    t_fetch.start()

    final_seq = None
    try:
        with serial_lock(timeout=35.0), A210CClient(port) as dev:
            dev.send_heartbeat()
            time.sleep(0.06)
            wake_screen(dev)

            state = load_state()
            update_task_list(state, tid, clean_name, status)
            state["turn_working_shown"] = False

            # 1) 上传并展示卡通状态卡
            card_jpg = render_status_card(clean_name, status=status)
            ok_card, card_crc, _ = dev.push_screensaver(card_jpg)
            t_card = time.monotonic()
            if ok_card:
                time.sleep(0.1)
                dev.set_screensaver_by_crc(card_crc)
                state["current_screen"] = "status"
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                save_state(state)
                log(f"阶段1: 显示 [{status}] {clean_name!r} (id={tid[:8]}) 0x{card_crc:04X} ({hold_sec}s)")
                time.sleep(0.45)

            # 趁状态卡停留期间：更新最新雷达图 + 等待最新额度并更新额度图
            radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=False)
            t_fetch.join(timeout=max(0.5, hold_sec - 2.0))
            if live_box["data"]:
                state["quota"].update(live_box["data"])
            quota_crc = upload_and_replace_slot(dev, state, "quota_crc", render_current_quota(state), force=False)
            save_state(state)

            remain_card = hold_sec - (time.monotonic() - t_card)
            if remain_card > 0:
                time.sleep(remain_card)

            # 2) 展示最新双进度条额度页 (quota_sec)
            state = load_state()
            if not state.get("on_air_active") and state.get("current_screen") != "working":
                if quota_crc:
                    dev.set_screensaver_by_crc(quota_crc)
                    state["current_screen"] = "quota"
                    save_state(state)
                    log(f"阶段2: 展示额度页 0x{quota_crc:04X} ({quota_sec}s)")
                time.sleep(0.25)
                if ok_card and card_crc not in (quota_crc, radar_crc):
                    dev.delete_screensaver_by_crc(card_crc)
                if quota_sec > 0.3:
                    time.sleep(quota_sec - 0.25)

            # 3) 展示最新多 Agent 状态雷达，并启动 2 分钟真正硬件熄屏倒计时
            state = load_state()
            if not state.get("on_air_active") and state.get("current_screen") != "working":
                if radar_crc:
                    dev.set_screensaver_by_crc(radar_crc)
                    log(f"阶段3: 展示雷达页 0x{radar_crc:04X}")
                state["current_screen"] = "radar"
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                final_seq = state["activity_seq"]
                save_state(state)
    except Exception as e:
        log(f"通知异常: {e}")

    if final_seq is not None and idle_sec > 0:
        schedule_sleep_timer(final_seq, idle_sec)


def cmd_on_air(app_name: str = "飞书会议", off: bool = False, idle_sec: float = 120.0) -> None:
    """开启或关闭会议防打扰状态牌 (ON AIR)"""
    port = find_a210c_port()
    with serial_lock(timeout=15.0), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.06)
        state = load_state()

        if off:
            state["on_air_active"] = False
            old_air = state.pop("on_air_crc", None)
            wake_screen(dev)
            target = state.get("radar_crc") or state.get("quota_crc")
            if target:
                dev.set_screensaver_by_crc(target)
                time.sleep(0.25)
            if old_air and old_air != target:
                dev.delete_screensaver_by_crc(old_air)
            state["current_screen"] = "radar"
            state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
            save_state(state)
            print("已退出 ON AIR 会议防打扰模式")
            schedule_sleep_timer(state["activity_seq"], idle_sec)
            return

        wake_screen(dev)
        air_crc = upload_and_replace_slot(dev, state, "on_air_crc", render_on_air_card(app_name), force=True)
        if air_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(air_crc)
        state["on_air_active"] = True
        state["current_screen"] = "on_air"
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
        print(f"已开启 ON AIR 防打扰牌：{app_name}中")


def detect_active_meeting() -> Optional[str]:
    """轻量检测飞书会议 / 腾讯会议 / Zoom 是否正在开会（无需辅助功能权限）"""
    try:
        out = subprocess.check_output(["ps", "-eo", "comm,args"], text=True, stderr=subprocess.DEVNULL)
        low = out.lower()
        # 腾讯会议通话子进程 / 飞书音视频 RTC 进程 / Zoom 会议进程
        if "wemeet" in low or "tencentmeeting" in low:
            if "wemeetapp" in low or "rtc" in low or "audiocapture" in low or "meeting" in low:
                # 进一步确认系统麦克风/音频输入有活跃占用或会议窗口存在
                if "tencentmeeting.app/contents/macos/tencentmeeting" in low:
                    return "腾讯会议"
        if "lark.app" in low and ("bytevc" in low or "rtc" in low or "meeting" in low or "vc_" in low):
            return "飞书会议"
        if "zoom.us" in low and "cpthost" in low:
            return "Zoom 会议"
    except Exception:
        pass
    return None


def cmd_watch_meeting(interval: float = 5.0) -> None:
    """按需前台运行的会议防打扰监听（Ctrl+C 退出，不驻留系统后台）"""
    print(f"开始监听飞书/腾讯会议/Zoom 会议状态（每 {interval:.0f}s 检测，Ctrl+C 退出）...")
    active_app: Optional[str] = None
    try:
        while True:
            detected = detect_active_meeting()
            if detected and detected != active_app:
                cmd_on_air(detected, off=False)
                active_app = detected
            elif not detected and active_app is not None:
                cmd_on_air(off=True)
                active_app = None
            time.sleep(interval)
    except KeyboardInterrupt:
        if active_app is not None:
            cmd_on_air(off=True)
        print("\n已停止会议监听")


def _read_stdin_json() -> Dict[str, Any]:
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def extract_task_id(payload: Dict[str, Any]) -> str:
    return str(
        payload.get("conversationId")
        or payload.get("session_id")
        or payload.get("thread-id")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or ""
    ).strip()


def is_subagent(conv_id: str) -> bool:
    """判断给定 conversationId 是否为子代理 / Swarm worker（只对顶层主对话发通知，避免子代理刷屏误报）"""
    if not conv_id:
        return False

    db_path = os.path.expanduser("~/.gemini/antigravity/conversation_summaries.db")
    if os.path.exists(db_path):
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                row = con.execute(
                    "SELECT parent_conversation_id, nesting_depth FROM conversation_summaries WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchone()
                if row is not None:
                    parent_id, depth = row[0] or "", int(row[1] or 0)
                    return bool(parent_id.strip()) or depth > 0
                prow = con.execute(
                    "SELECT parent_id FROM conversation_parents WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchone()
                if prow and prow[0]:
                    return True
            finally:
                con.close()
        except Exception:
            pass

    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if addr and csrf:
        try:
            req = urllib.request.Request(
                f"http://{addr}/product.v1.ConversationService/GetConversation",
                data=json.dumps({"conversationId": conv_id}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": csrf,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
            conv = obj.get("conversation", obj)
            meta = conv.get("metadata", {})
            root_id = str(meta.get("rootConversationId") or "").strip()
            parent_id = str(meta.get("parentConversationId") or "").strip()
            if parent_id or (root_id and root_id != conv_id):
                return True
        except Exception:
            pass

    return False


def cmd_hook_working() -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
    state = load_state()
    active_working_ids = {t.get("id") for t in state.get("tasks", []) if t.get("status") == "working"}
    if not state.get("on_air_active") and (tid not in active_working_ids if tid else not state.get("turn_working_shown")):
        proj = resolve_project_name(payload)
        spawn_bg(["working", "--project", proj, "--task-id", tid, "--hold", "3"])
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_waiting(hold_sec: float = 12.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
    proj = resolve_project_name(payload)
    spawn_bg(["notify", "--project", proj, "--task-id", tid, "--status", "waiting", "--hold", str(hold_sec), "--quota-sec", "6", "--idle", str(idle_sec)])
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_stop(hold_sec: float = 8.0, quota_sec: float = 8.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
    reason = str(payload.get("terminationReason") or "")
    fully_idle = payload.get("fullyIdle", True)

    status: Optional[str] = "done"
    if reason == "USER_CANCELED":
        status = None
    elif reason in ("ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"):
        status = "error"
    elif not fully_idle:
        status = "pending"
    else:
        tpath = str(payload.get("transcriptPath") or "")
        if tpath and os.path.isfile(tpath):
            try:
                with open(tpath, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    f.seek(max(0, f.tell() - 4096))
                    recent = "\n".join(f.read().decode("utf-8", errors="ignore").splitlines()[-2:])
                if '"RequestFeedback":true' in recent or '"requestFeedback":true' in recent:
                    status = "waiting"
            except Exception:
                pass

    if status:
        proj = resolve_project_name(payload)
        spawn_bg(["notify", "--project", proj, "--task-id", tid, "--status", status, "--hold", str(hold_sec), "--quota-sec", str(quota_sec), "--idle", str(idle_sec)])

    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_codex(json_arg: Optional[str], hold_sec: float = 8.0, idle_sec: float = 120.0) -> None:
    try:
        payload = json.loads(json_arg) if json_arg else _read_stdin_json()
    except Exception:
        payload = {}
    proj = resolve_project_name(payload)
    tid = extract_task_id(payload)
    spawn_bg(["notify", "--project", proj, "--task-id", tid, "--status", "done", "--hold", str(hold_sec), "--quota-sec", "8", "--idle", str(idle_sec)])


def main():
    parser = argparse.ArgumentParser(description="Anker A210C AI Status, Quota & Radar Display")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_i = sub.add_parser("init", help="初始化常驻槽位 (quota / radar) 并配置真正硬件熄屏")
    p_i.add_argument("--ai", choices=list(AI_DEFAULTS.keys()), default=None)
    p_i.add_argument("--brand", default=None)
    p_i.add_argument("--idle", type=float, default=120.0)

    p_s = sub.add_parser("sync", help="拉取最新额度并上屏")
    p_s.add_argument("--idle", type=float, default=120.0)

    p_q = sub.add_parser("quota", help="手动更新额度百分比与重置倒计时")
    p_q.add_argument("--5h", dest="five_h", type=int, required=True)
    p_q.add_argument("--week", type=int, required=True)
    p_q.add_argument("--h-reset", default=None)
    p_q.add_argument("--w-reset", default=None)
    p_q.add_argument("--idle", type=float, default=120.0)

    p_wk = sub.add_parser("working", help="更新雷达为工作中并展示 3 秒后切回额度页")
    p_wk.add_argument("--project", default="AI")
    p_wk.add_argument("--task-id", default="")
    p_wk.add_argument("--hold", type=float, default=3.0)

    p_sl = sub.add_parser("sleep-after", help="内部使用：无操作倒计时后真正硬件熄屏")
    p_sl.add_argument("--seq", type=int, required=True)
    p_sl.add_argument("--delay", type=float, default=120.0)

    p_n = sub.add_parser("notify", help="状态卡 -> 额度页 -> 雷达页 -> 2分钟硬件熄屏")
    p_n.add_argument("--project", required=True)
    p_n.add_argument("--task-id", default="")
    p_n.add_argument("--status", choices=["done", "waiting", "pending", "error"], default="done")
    p_n.add_argument("--hold", type=float, default=8.0)
    p_n.add_argument("--quota-sec", type=float, default=8.0)
    p_n.add_argument("--idle", type=float, default=120.0)

    p_air = sub.add_parser("on-air", help="开启/关闭会议防打扰状态牌 (ON AIR)")
    p_air.add_argument("--app", default="飞书会议", help="会议软件名（如 飞书会议 / 腾讯会议）")
    p_air.add_argument("--off", action="store_true", help="退出 ON AIR 防打扰模式")
    p_air.add_argument("--idle", type=float, default=120.0)

    p_wm = sub.add_parser("watch-meeting", help="前台监听飞书/腾讯会议/Zoom 自动切 ON AIR")
    p_wm.add_argument("--interval", type=float, default=5.0)

    sub.add_parser("hook-working", help="Hook: PreInvocation / UserPromptSubmit")

    p_hw = sub.add_parser("hook-waiting", help="Hook: PreToolUse(ask_question) / Notification")
    p_hw.add_argument("--hold", type=float, default=12.0)
    p_hw.add_argument("--idle", type=float, default=120.0)

    p_hs = sub.add_parser("hook-stop", help="Hook: Stop")
    p_hs.add_argument("--hold", type=float, default=8.0)
    p_hs.add_argument("--quota-sec", type=float, default=8.0)
    p_hs.add_argument("--idle", type=float, default=120.0)

    p_hc = sub.add_parser("hook-codex", help="Hook: OpenAI Codex CLI notify")
    p_hc.add_argument("payload", nargs="?", default=None)
    p_hc.add_argument("--hold", type=float, default=8.0)
    p_hc.add_argument("--idle", type=float, default=120.0)

    args = parser.parse_args()
    if args.cmd == "init":
        cmd_init(args.ai, args.brand, args.idle)
    elif args.cmd == "sync":
        cmd_sync(args.idle)
    elif args.cmd == "quota":
        cmd_quota(args.five_h, args.week, args.h_reset, args.w_reset, args.idle)
    elif args.cmd == "working":
        cmd_working(args.project, args.task_id, args.hold)
    elif args.cmd == "sleep-after":
        cmd_sleep_after(args.seq, args.delay)
    elif args.cmd == "notify":
        cmd_notify(args.project, args.status, args.task_id, args.hold, args.quota_sec, args.idle)
    elif args.cmd == "on-air":
        cmd_on_air(args.app, args.off, args.idle)
    elif args.cmd == "watch-meeting":
        cmd_watch_meeting(args.interval)
    elif args.cmd == "hook-working":
        cmd_hook_working()
    elif args.cmd == "hook-waiting":
        cmd_hook_waiting(args.hold, args.idle)
    elif args.cmd == "hook-stop":
        cmd_hook_stop(args.hold, args.quota_sec, args.idle)
    elif args.cmd == "hook-codex":
        cmd_hook_codex(args.payload, args.hold, args.idle)


if __name__ == "__main__":
    main()
