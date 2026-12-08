#!/usr/bin/env python3
"""
Anker A210C AI Status & Quota Controller
支持 Antigravity / Claude Code / OpenAI Codex CLI / 任意自定义 AI。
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
from typing import Any, Dict, Optional

from .protocol import A210CClient, crc16_ccitt_false, find_a210c_port
from .ui import (
    clean_project_name,
    render_black_screen,
    render_quota_card,
    render_status_card,
    render_working_card,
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
    "quota_cmd": "",  # 可选自定义外部命令，需输出 {"five_hour_pct":80,"weekly_pct":50,"five_hour_reset":"3h 10m","weekly_reset":"4d 5h"}
    "quota": {
        "weekly_pct": 100,
        "five_hour_pct": 100,
        "weekly_reset": "--",
        "five_hour_reset": "--",
    },
    "working_crc": None,
    "quota_crc": None,
    "black_crc": None,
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
    """根据当前配置的 AI 或自定义 quota_cmd 获取实时额度"""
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
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf or not conv_id:
        return None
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
            conv.get("metadata", {}).get("title")
            or conv.get("title")
            or conv.get("state", {}).get("summary")
        )
        return str(title).strip() if title else None
    except Exception:
        return None


def resolve_project_name(payload: Dict[str, Any]) -> str:
    """统一提取 Antigravity / Claude Code / Codex CLI 的项目名称"""
    generic = {os.path.basename(os.path.expanduser("~")), "Desktop", "Documents", "Downloads", ""}

    # 1. Antigravity: workspacePaths
    ws_paths = payload.get("workspacePaths") or []
    if ws_paths and isinstance(ws_paths, list):
        folder = os.path.basename(str(ws_paths[0]).rstrip("/"))
        if folder and folder not in generic:
            return clean_project_name(folder)

    # 2. Claude Code / Codex: cwd
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        folder = os.path.basename(cwd.rstrip("/"))
        if folder and folder not in generic:
            return clean_project_name(folder)

    # 3. 回退尝试 Antigravity 对话标题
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


def ensure_base_slots(dev: A210CClient, state: Dict[str, Any], force_quota: bool = False) -> Dict[str, Any]:
    settings = dev.read_screen_settings()
    if settings and not settings["screensaverOn"]:
        dev.set_screensaver_switch(True)

    work_jpg = render_working_card(brand=str(state.get("brand", "Gemini")))
    work_crc = crc16_ccitt_false(work_jpg)
    if state.get("working_crc") != work_crc:
        old = state.get("working_crc")
        ok, crc_val, dt = dev.push_screensaver(work_jpg)
        if ok:
            log(f"上传常驻 working ok, crc=0x{crc_val:04X}, {dt:.2f}s")
            if old and old != crc_val:
                dev.delete_screensaver_by_crc(old)
            state["working_crc"] = crc_val
            time.sleep(0.15)

    black_jpg = render_black_screen()
    black_crc = crc16_ccitt_false(black_jpg)
    if state.get("black_crc") != black_crc:
        old = state.get("black_crc")
        ok, crc_val, dt = dev.push_screensaver(black_jpg)
        if ok:
            log(f"上传常驻 black ok, crc=0x{crc_val:04X}, {dt:.2f}s")
            if old and old != crc_val:
                dev.delete_screensaver_by_crc(old)
            state["black_crc"] = crc_val
            time.sleep(0.15)

    quota_jpg = render_current_quota(state)
    quota_crc = crc16_ccitt_false(quota_jpg)
    if force_quota or state.get("quota_crc") != quota_crc:
        old = state.get("quota_crc")
        ok, crc_val, dt = dev.push_screensaver(quota_jpg)
        if ok:
            log(f"上传常驻 quota ok, crc=0x{crc_val:04X}, {dt:.2f}s")
            if old and old != crc_val:
                dev.delete_screensaver_by_crc(old)
            state["quota_crc"] = crc_val

    save_state(state)
    return state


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

        cur = dev.query_current_screensaver()
        old_cur = cur["crc16"] if cur and cur["crc16"] != 0 else None

        state = ensure_base_slots(dev, state, force_quota=True)
        dev.set_brightness(100)
        if state["quota_crc"]:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(state["quota_crc"])

        keep = {state["working_crc"], state["quota_crc"], state["black_crc"]}
        if old_cur and old_cur not in keep:
            dev.delete_screensaver_by_crc(old_cur)

        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)

        carousel = dev.get_carousel_state()
        q = state["quota"]
        print(
            f"初始化完成！AI={state['ai']} ({state['brand']}), "
            f"5H={q['five_hour_pct']}% ({q['five_hour_reset']}), "
            f"WEEK={q['weekly_pct']}% ({q['weekly_reset']}), "
            f"槽位占用={carousel['count'] if carousel else '?'}/8"
        )
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_sync(idle_sec: float) -> None:
    state = load_state()
    live = fetch_live_quota(state)
    if not live:
        print("当前 AI 未配置自动额度拉取或拉取失败，可使用 `quota` 命令手动更新")
        return
    state["quota"].update(live)
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        state = ensure_base_slots(dev, state, force_quota=False)
        dev.set_brightness(100)
        if state["quota_crc"]:
            dev.set_screensaver_by_crc(state["quota_crc"])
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
        state = ensure_base_slots(dev, state, force_quota=True)
        dev.set_brightness(100)
        if state["quota_crc"]:
            dev.set_screensaver_by_crc(state["quota_crc"])
        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_working(hold_sec: float = 3.0) -> None:
    try:
        port = find_a210c_port()
    except FileNotFoundError:
        return

    my_seq = None
    try:
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            if state.get("turn_working_shown"):
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            if not state.get("working_crc") or not state.get("quota_crc"):
                state = ensure_base_slots(dev, state, force_quota=False)
            dev.set_brightness(100)
            if state.get("working_crc"):
                dev.set_screensaver_by_crc(state["working_crc"])
                state["current_screen"] = "working"
                state["turn_working_shown"] = True
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                my_seq = state["activity_seq"]
                save_state(state)
    except Exception as e:
        log(f"working 异常: {e}")
        return

    if my_seq is None:
        return

    time.sleep(max(0.5, hold_sec))
    state = load_state()
    if int(state.get("activity_seq", 0)) != my_seq:
        return
    try:
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            if int(state.get("activity_seq", 0)) != my_seq:
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            if state.get("quota_crc"):
                dev.set_screensaver_by_crc(state["quota_crc"])
                state["current_screen"] = "quota"
                save_state(state)
    except Exception as e:
        log(f"working 切回额度异常: {e}")


def cmd_sleep_after(expected_seq: int, delay_sec: float = 120.0) -> None:
    time.sleep(max(1.0, delay_sec))
    state = load_state()
    if int(state.get("activity_seq", 0)) != expected_seq or state.get("current_screen") in ("working", "sleep"):
        return
    try:
        port = find_a210c_port()
        with serial_lock(timeout=5.0), A210CClient(port) as dev:
            state = load_state()
            if int(state.get("activity_seq", 0)) != expected_seq or state.get("current_screen") == "working":
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            if state.get("black_crc"):
                dev.set_screensaver_by_crc(state["black_crc"])
                time.sleep(0.15)
            dev.set_brightness(10)
            state["current_screen"] = "sleep"
            save_state(state)
            log(f"无操作满 {delay_sec:.0f}s，已自动息屏")
    except Exception as e:
        log(f"息屏异常: {e}")


def cmd_notify(project: str, status: str = "done", hold_sec: float = 10.0, idle_sec: float = 120.0) -> None:
    clean_name = clean_project_name(project)
    try:
        port = find_a210c_port()
    except FileNotFoundError:
        return

    init_state = load_state()
    live_box: Dict[str, Any] = {"data": None}

    def _fetch_worker():
        live_box["data"] = fetch_live_quota(init_state, timeout=10.0)

    t_fetch = threading.Thread(target=_fetch_worker, daemon=True)
    t_fetch.start()

    final_seq = None
    try:
        with serial_lock(timeout=30.0), A210CClient(port) as dev:
            dev.send_heartbeat()
            time.sleep(0.06)

            state = load_state()
            if not state.get("quota_crc") or not state.get("black_crc") or not state.get("working_crc"):
                state = ensure_base_slots(dev, state, force_quota=False)

            quota_crc = state["quota_crc"]
            keep_fixed = {state.get("working_crc"), state.get("black_crc")}

            dev.set_brightness(100)
            card_jpg = render_status_card(clean_name, status=status)
            ok, card_crc, _ = dev.push_screensaver(card_jpg)

            t_hold = time.monotonic()
            if ok:
                time.sleep(0.1)
                dev.set_screensaver_by_crc(card_crc)
                state["current_screen"] = "status"
                state["turn_working_shown"] = False
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                save_state(state)
                time.sleep(0.45)

            t_fetch.join(timeout=max(0.5, hold_sec - 1.5))
            old_quota_to_delete = None
            if live_box["data"]:
                state = load_state()
                state["quota"].update(live_box["data"])
                new_quota_jpg = render_current_quota(state)
                new_quota_crc = crc16_ccitt_false(new_quota_jpg)
                if new_quota_crc != quota_crc:
                    ok_q, uploaded_crc, _ = dev.push_screensaver(new_quota_jpg)
                    if ok_q:
                        old_quota_to_delete = quota_crc
                        quota_crc = uploaded_crc
                        state["quota_crc"] = uploaded_crc
                save_state(state)

            remain_hold = hold_sec - (time.monotonic() - t_hold)
            if remain_hold > 0:
                time.sleep(remain_hold)

            state = load_state()
            if state.get("current_screen") != "working":
                if quota_crc:
                    dev.set_screensaver_by_crc(quota_crc)
                state["current_screen"] = "quota"
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                final_seq = state["activity_seq"]
                save_state(state)

            time.sleep(0.25)
            if ok and card_crc != quota_crc and card_crc not in keep_fixed:
                dev.delete_screensaver_by_crc(card_crc)
            if old_quota_to_delete and old_quota_to_delete != quota_crc and old_quota_to_delete not in keep_fixed:
                dev.delete_screensaver_by_crc(old_quota_to_delete)
    except Exception as e:
        log(f"通知异常: {e}")

    if final_seq is not None and idle_sec > 0:
        schedule_sleep_timer(final_seq, idle_sec)


def _read_stdin_json() -> Dict[str, Any]:
    try:
        raw = sys.stdin.read()
        return json.loads(raw) if raw.strip() else {}
    except Exception:
        return {}


def cmd_hook_working() -> None:
    _read_stdin_json()
    state = load_state()
    if not state.get("turn_working_shown"):
        spawn_bg(["working"])
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_waiting(hold_sec: float = 15.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    proj = resolve_project_name(payload)
    spawn_bg(["notify", "--project", proj, "--status", "waiting", "--hold", str(hold_sec), "--idle", str(idle_sec)])
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_stop(hold_sec: float = 10.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    reason = str(payload.get("terminationReason") or "")
    fully_idle = payload.get("fullyIdle", True)

    status: Optional[str] = "done"
    if reason == "USER_CANCELED":
        status = None
    elif reason in ("ERROR", "MAX_INVOCATIONS", "MAX_FORCED_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"):
        status = "error"
    elif not fully_idle:
        # 后台仍有挂起任务等待用户介入（如点击登录链接、粘贴验证码、审批等）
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
        spawn_bg(["notify", "--project", proj, "--status", status, "--hold", str(hold_sec), "--idle", str(idle_sec)])

    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_codex(json_arg: Optional[str], hold_sec: float = 10.0, idle_sec: float = 120.0) -> None:
    """OpenAI Codex CLI `notify` 回调入口（Codex 将事件 JSON 作为最后一个命令行参数传入）"""
    try:
        payload = json.loads(json_arg) if json_arg else _read_stdin_json()
    except Exception:
        payload = {}
    proj = resolve_project_name(payload)
    spawn_bg(["notify", "--project", proj, "--status", "done", "--hold", str(hold_sec), "--idle", str(idle_sec)])


def main():
    parser = argparse.ArgumentParser(description="Anker A210C AI Status & Quota Display")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_i = sub.add_parser("init", help="初始化常驻槽位 (working/quota/black)")
    p_i.add_argument("--ai", choices=list(AI_DEFAULTS.keys()), default=None)
    p_i.add_argument("--brand", default=None, help="自定义顶部显示名称 (如 Gemini / Claude / Codex)")
    p_i.add_argument("--idle", type=float, default=120.0)

    p_s = sub.add_parser("sync", help="从当前 AI 拉取最新额度并上屏")
    p_s.add_argument("--idle", type=float, default=120.0)

    p_q = sub.add_parser("quota", help="手动更新额度百分比与重置倒计时")
    p_q.add_argument("--5h", dest="five_h", type=int, required=True)
    p_q.add_argument("--week", type=int, required=True)
    p_q.add_argument("--h-reset", default=None)
    p_q.add_argument("--w-reset", default=None)
    p_q.add_argument("--idle", type=float, default=120.0)

    p_wk = sub.add_parser("working", help="显示正在工作中 3 秒后切回额度页")
    p_wk.add_argument("--hold", type=float, default=3.0)

    p_sl = sub.add_parser("sleep-after", help="内部使用：无操作倒计时息屏")
    p_sl.add_argument("--seq", type=int, required=True)
    p_sl.add_argument("--delay", type=float, default=120.0)

    p_n = sub.add_parser("notify", help="显示完成/等你决定/待推进/出错提醒并自动切回额度页")
    p_n.add_argument("--project", required=True)
    p_n.add_argument("--status", choices=["done", "waiting", "pending", "error"], default="done")
    p_n.add_argument("--hold", type=float, default=10.0)
    p_n.add_argument("--idle", type=float, default=120.0)

    sub.add_parser("hook-working", help="Hook: PreInvocation / UserPromptSubmit")

    p_hw = sub.add_parser("hook-waiting", help="Hook: PreToolUse(ask_question) / Notification")
    p_hw.add_argument("--hold", type=float, default=15.0)
    p_hw.add_argument("--idle", type=float, default=120.0)

    p_hs = sub.add_parser("hook-stop", help="Hook: Stop")
    p_hs.add_argument("--hold", type=float, default=10.0)
    p_hs.add_argument("--idle", type=float, default=120.0)

    p_hc = sub.add_parser("hook-codex", help="Hook: OpenAI Codex CLI notify")
    p_hc.add_argument("payload", nargs="?", default=None)
    p_hc.add_argument("--hold", type=float, default=10.0)
    p_hc.add_argument("--idle", type=float, default=120.0)

    args = parser.parse_args()
    if args.cmd == "init":
        cmd_init(args.ai, args.brand, args.idle)
    elif args.cmd == "sync":
        cmd_sync(args.idle)
    elif args.cmd == "quota":
        cmd_quota(args.five_h, args.week, args.h_reset, args.w_reset, args.idle)
    elif args.cmd == "working":
        cmd_working(args.hold)
    elif args.cmd == "sleep-after":
        cmd_sleep_after(args.seq, args.delay)
    elif args.cmd == "notify":
        cmd_notify(args.project, args.status, args.hold, args.idle)
    elif args.cmd == "hook-working":
        cmd_hook_working()
    elif args.cmd == "hook-waiting":
        cmd_hook_waiting(args.hold, args.idle)
    elif args.cmd == "hook-stop":
        cmd_hook_stop(args.hold, args.idle)
    elif args.cmd == "hook-codex":
        cmd_hook_codex(args.payload, args.hold, args.idle)


if __name__ == "__main__":
    main()
