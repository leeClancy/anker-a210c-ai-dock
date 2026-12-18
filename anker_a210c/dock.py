#!/usr/bin/env python3
"""
Anker A210C AI Status, Multi-Provider Quota & Radar Controller
支持 Antigravity (Gemini) + OpenAI Codex (ChatGPT) + Claude Code + 任意自定义 AI。

方案 A（双平台两页轮切）：
- 开始任务 (PreInvocation): 更新多 AI 雷达 -> 展示雷达 (3s) -> 切回主额度页
- 结束任务 (Stop / Codex notify):
    1) 展示卡通状态卡 (hold_sec, 默认 8s)，后台并行拉取各启用平台最新额度
    2) 依次轮切各启用平台额度页 (先展示触发本次任务的 AI 额度页，再展示其余平台额度页，每页 quota_sec, 默认 6s)
    3) 展示统一多 AI 状态雷达，并启动无操作 2 分钟真正硬件熄屏倒计时 (0x0211 00 + 0x021F 00)
"""

import argparse
import fcntl
import glob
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
    "antigravity": {"brand": "Gemini", "theme": "anker", "top_label": "5H", "bottom_label": "WEEK"},
    "codex": {"brand": "Codex", "theme": "codex", "top_label": "5H", "bottom_label": "WEEK"},
    "claude": {"brand": "Claude", "theme": "anker", "top_label": "5H", "bottom_label": "WEEK"},
    "generic": {"brand": "AI", "theme": "anker", "top_label": "5H", "bottom_label": "WEEK"},
}

DEFAULT_STATE: Dict[str, Any] = {
    "ai": "antigravity",
    "brand": "Gemini",
    "top_label": "5H",
    "bottom_label": "WEEK",
    "quota_cmd": "",
    "providers": ["antigravity"],
    "quotas": {
        "antigravity": {
            "brand": "Gemini",
            "theme": "anker",
            "top_label": "5H",
            "bottom_label": "WEEK",
            "five_hour_pct": 100,
            "weekly_pct": 100,
            "five_hour_reset": "--",
            "weekly_reset": "--",
            "crc": None,
        },
        "codex": {
            "brand": "Codex",
            "theme": "codex",
            "top_label": "5H",
            "bottom_label": "WEEK",
            "five_hour_pct": 100,
            "weekly_pct": 100,
            "five_hour_reset": "--",
            "weekly_reset": "--",
            "crc": None,
        },
    },
    "quota": {
        "weekly_pct": 100,
        "five_hour_pct": 100,
        "weekly_reset": "--",
        "five_hour_reset": "--",
    },
    "tasks": [],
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
            if isinstance(data.get("quotas"), dict):
                for pk, pv in data["quotas"].items():
                    if isinstance(pv, dict):
                        base_q = merged["quotas"].get(pk, dict(DEFAULT_STATE["quotas"]["antigravity"]))
                        base_q.update(pv)
                        merged["quotas"][pk] = base_q
            if not isinstance(merged.get("providers"), list) or not merged["providers"]:
                merged["providers"] = [merged.get("ai") or "antigravity"]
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


def update_task_list(
    state: Dict[str, Any],
    task_id: str,
    label: str,
    status: str,
    source: str = "antigravity",
) -> List[Dict[str, Any]]:
    """按 Agent/会话 ID 追踪最近 3 个活跃 Agent（同一工作区多并发 Agent 互不覆盖）"""
    name = clean_project_name(label)
    tid = (task_id or name).strip()
    tasks = [t for t in state.get("tasks", []) if t.get("id", t.get("project")) != tid]
    tasks.insert(0, {"id": tid, "project": name, "status": status, "source": source, "updated_at": int(time.time())})
    state["tasks"] = tasks[:3]
    return state["tasks"]


def format_seconds_delta(secs: int) -> str:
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


def format_reset_delta(iso_str: str) -> str:
    if not iso_str or iso_str.startswith("1970-01-01"):
        return "Full"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        secs = int((dt - datetime.now(timezone.utc)).total_seconds())
        return format_seconds_delta(secs)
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


def fetch_codex_quota() -> Optional[Dict[str, Any]]:
    """纯本地只读读取 Codex CLI/App 会话日志中的 token_count.rate_limits（零凭证、零网络）"""
    pattern = os.path.expanduser("~/.codex/sessions/**/*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    if not files:
        return None

    now_ts = time.time()
    for path in files[:10]:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fp:
                lines = fp.readlines()
            for line in reversed(lines):
                if "rate_limits" not in line:
                    continue
                obj = json.loads(line)
                payload = obj.get("payload", obj)
                rl = payload.get("rate_limits")
                if not isinstance(rl, dict):
                    continue
                primary = rl.get("primary") or {}
                secondary = rl.get("secondary") or {}
                if "used_percent" not in primary or "used_percent" not in secondary:
                    continue

                def _calc_window(win: Dict[str, Any]) -> tuple:
                    used = float(win.get("used_percent", 0.0))
                    resets_at = int(win.get("resets_at") or 0)
                    if resets_at > 0 and now_ts >= resets_at:
                        return 100, "Full"
                    pct = max(0, min(100, int(round(100.0 - used))))
                    reset_str = format_seconds_delta(int(resets_at - now_ts)) if resets_at > 0 else "--"
                    return pct, reset_str

                fh_pct, fh_reset = _calc_window(primary)
                wk_pct, wk_reset = _calc_window(secondary)
                return {
                    "five_hour_pct": fh_pct,
                    "five_hour_reset": fh_reset,
                    "weekly_pct": wk_pct,
                    "weekly_reset": wk_reset,
                }
        except Exception:
            continue
    return None


def fetch_provider_quota(provider: str, state: Dict[str, Any], timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    if provider == "antigravity":
        return fetch_antigravity_quota(timeout=timeout)
    if provider == "codex":
        return fetch_codex_quota()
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


def fetch_codex_title(thread_id: str) -> Optional[str]:
    """只读读取 ~/.codex/session_index.jsonl 中的会话标题"""
    if not thread_id:
        return None
    idx_path = os.path.expanduser("~/.codex/session_index.jsonl")
    if not os.path.exists(idx_path):
        return None
    try:
        with open(idx_path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        for line in reversed(lines):
            if thread_id not in line:
                continue
            obj = json.loads(line)
            if obj.get("id") == thread_id and obj.get("thread_name"):
                return str(obj["thread_name"]).strip()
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


def render_provider_quota_jpg(provider: str, state: Dict[str, Any]) -> bytes:
    q_map = state.setdefault("quotas", {})
    preset = AI_DEFAULTS.get(provider, AI_DEFAULTS["generic"])
    entry = q_map.setdefault(
        provider,
        {
            "brand": preset["brand"],
            "theme": preset["theme"],
            "top_label": preset["top_label"],
            "bottom_label": preset["bottom_label"],
            "five_hour_pct": state["quota"].get("five_hour_pct", 100),
            "weekly_pct": state["quota"].get("weekly_pct", 100),
            "five_hour_reset": state["quota"].get("five_hour_reset", "--"),
            "weekly_reset": state["quota"].get("weekly_reset", "--"),
            "crc": None,
        },
    )
    return render_quota_card(
        brand=str(entry.get("brand", preset["brand"])),
        five_hour_pct=int(entry.get("five_hour_pct", 100)),
        weekly_pct=int(entry.get("weekly_pct", 100)),
        five_hour_reset=str(entry.get("five_hour_reset", "--")),
        weekly_reset=str(entry.get("weekly_reset", "--")),
        top_label=str(entry.get("top_label", "5H")),
        bottom_label=str(entry.get("bottom_label", "WEEK")),
        accent_theme=str(entry.get("theme", preset["theme"])),
    )


def upload_and_replace_slot(dev: A210CClient, container: Dict[str, Any], key: str, jpg: bytes, force: bool = False) -> Optional[int]:
    new_crc = crc16_ccitt_false(jpg)
    old_crc = container.get(key)
    if not force and old_crc == new_crc:
        return old_crc
    ok, uploaded_crc, dt = dev.push_screensaver(jpg)
    if not ok:
        time.sleep(0.5)
        ok, uploaded_crc, dt = dev.push_screensaver(jpg)
    if ok:
        log(f"更新槽位 {key} ok, crc=0x{uploaded_crc:04X}, {dt:.2f}s")
        container[key] = uploaded_crc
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


def _fetch_all_providers_parallel(providers: List[str], state: Dict[str, Any], timeout: float = 10.0) -> Dict[str, Dict[str, Any]]:
    results: Dict[str, Dict[str, Any]] = {}
    lock = threading.Lock()
    threads = []

    def _worker(pv: str):
        data = fetch_provider_quota(pv, state, timeout=timeout)
        if data:
            with lock:
                results[pv] = data

    for pv in providers:
        t = threading.Thread(target=_worker, args=(pv,), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=timeout)
    return results


def _apply_provider_results(state: Dict[str, Any], results: Dict[str, Dict[str, Any]]) -> None:
    q_map = state.setdefault("quotas", {})
    for pv, data in results.items():
        preset = AI_DEFAULTS.get(pv, AI_DEFAULTS["generic"])
        entry = q_map.setdefault(
            pv,
            {
                "brand": preset["brand"],
                "theme": preset["theme"],
                "top_label": preset["top_label"],
                "bottom_label": preset["bottom_label"],
                "crc": None,
            },
        )
        entry.update(data)
    primary = (state.get("providers") or [state.get("ai", "antigravity")])[0]
    if primary in q_map:
        state["quota"] = {
            "five_hour_pct": q_map[primary].get("five_hour_pct", 100),
            "weekly_pct": q_map[primary].get("weekly_pct", 100),
            "five_hour_reset": q_map[primary].get("five_hour_reset", "--"),
            "weekly_reset": q_map[primary].get("weekly_reset", "--"),
        }


def cmd_init(ai: Optional[str], brand: Optional[str], providers_arg: Optional[str], idle_sec: float) -> None:
    state = load_state()
    if providers_arg:
        providers = [p.strip() for p in providers_arg.split(",") if p.strip()]
        if providers:
            state["providers"] = providers
    elif ai:
        state["ai"] = ai
        if ai not in state.get("providers", []):
            state["providers"] = [ai]

    if ai:
        state["ai"] = ai
        preset = AI_DEFAULTS.get(ai, AI_DEFAULTS["generic"])
        state["brand"] = brand or preset["brand"]
        state["top_label"] = preset["top_label"]
        state["bottom_label"] = preset["bottom_label"]
        if ai in state["quotas"] and brand:
            state["quotas"][ai]["brand"] = brand
    elif brand:
        state["brand"] = brand

    providers = state.get("providers") or ["antigravity"]
    results = _fetch_all_providers_parallel(providers, state, timeout=12.0)
    _apply_provider_results(state, results)
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        dev.set_lock_screen_time(0)

        # 清理旧版本遗留槽位
        for legacy_key in ("working_crc", "black_crc", "quota_crc"):
            old_c = state.pop(legacy_key, None)
            if old_c and old_c not in [state["quotas"].get(p, {}).get("crc") for p in providers]:
                dev.delete_screensaver_by_crc(old_c)
                time.sleep(0.2)

        first_crc = None
        for pv in providers:
            jpg = render_provider_quota_jpg(pv, state)
            crc_val = upload_and_replace_slot(dev, state["quotas"][pv], "crc", jpg, force=True)
            if first_crc is None:
                first_crc = crc_val
            if pv == providers[0]:
                state["quota_crc"] = crc_val

        radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=True)

        if first_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(first_crc)

        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["on_air_active"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)

        carousel = dev.get_carousel_state()
        summary_parts = []
        for pv in providers:
            e = state["quotas"].get(pv, {})
            summary_parts.append(f"{e.get('brand', pv)}(5H={e.get('five_hour_pct')}%,WK={e.get('weekly_pct')}%)")
        print(
            f"初始化完成！providers={providers} -> {' | '.join(summary_parts)}, "
            f"radar=0x{radar_crc or 0:04X}, 槽位占用={carousel['count'] if carousel else '?'}/8"
        )
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_sync(idle_sec: float) -> None:
    state = load_state()
    providers = state.get("providers") or [state.get("ai", "antigravity")]
    results = _fetch_all_providers_parallel(providers, state, timeout=12.0)
    if not results:
        print("未能拉取到任何平台的实时额度")
        return
    _apply_provider_results(state, results)
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        first_crc = None
        for pv in providers:
            jpg = render_provider_quota_jpg(pv, state)
            crc_val = upload_and_replace_slot(dev, state["quotas"][pv], "crc", jpg, force=False)
            if first_crc is None:
                first_crc = crc_val
        if first_crc:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(first_crc)
        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_quota(five_h: int, week: int, h_reset: Optional[str], w_reset: Optional[str], provider: Optional[str], idle_sec: float) -> None:
    state = load_state()
    pv = provider or (state.get("providers") or [state.get("ai", "antigravity")])[0]
    preset = AI_DEFAULTS.get(pv, AI_DEFAULTS["generic"])
    entry = state.setdefault("quotas", {}).setdefault(
        pv,
        {"brand": preset["brand"], "theme": preset["theme"], "top_label": "5H", "bottom_label": "WEEK", "crc": None},
    )
    entry["five_hour_pct"] = max(0, min(100, five_h))
    entry["weekly_pct"] = max(0, min(100, week))
    if h_reset is not None:
        entry["five_hour_reset"] = h_reset
    if w_reset is not None:
        entry["weekly_reset"] = w_reset
    save_state(state)

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        crc_val = upload_and_replace_slot(dev, entry, "crc", render_provider_quota_jpg(pv, state), force=True)
        if crc_val:
            time.sleep(0.1)
            dev.set_screensaver_by_crc(crc_val)
        state["current_screen"] = "quota"
        state["turn_working_shown"] = False
        state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
        save_state(state)
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def resolve_agent_label(conv_id: str, fallback_project: str) -> str:
    if conv_id:
        title = fetch_antigravity_title(conv_id)
        if title:
            return clean_project_name(title)
    return clean_project_name(fallback_project)


def cmd_working(project: str = "AI", task_id: str = "", source: str = "antigravity", hold_sec: float = 3.0) -> None:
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
            active_working_ids = {t.get("id") for t in state.get("tasks", []) if t.get("status") == "working"}
            if state.get("on_air_active") or tid in active_working_ids:
                return
            dev.send_heartbeat()
            time.sleep(0.05)
            wake_screen(dev)

            update_task_list(state, tid, label, "working", source=source)
            radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=False)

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
            first_pv = (state.get("providers") or ["antigravity"])[0]
            q_crc = state.get("quotas", {}).get(first_pv, {}).get("crc") or state.get("quota_crc")
            if q_crc:
                dev.set_screensaver_by_crc(q_crc)
                state["current_screen"] = "quota"
                save_state(state)
                log(f"雷达 3s 结束 -> 切回额度页 0x{q_crc:04X}")
    except Exception as e:
        log(f"working 切回额度异常: {e}")


def cmd_sleep_after(expected_seq: int, delay_sec: float = 120.0) -> None:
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
            dev.set_lock_screen_time(0)
            dev.set_screensaver_switch(False)
            state["current_screen"] = "sleep"
            save_state(state)
            log(f"无操作满 {delay_sec:.0f}s，已下发 0x021F 00 进入真正硬件熄屏")
    except Exception as e:
        log(f"硬件熄屏异常: {e}")


def cmd_notify(
    project: str,
    status: str = "done",
    task_id: str = "",
    source: str = "antigravity",
    hold_sec: float = 8.0,
    quota_sec: float = 6.0,
    idle_sec: float = 120.0,
) -> None:
    """
    方案 A 完整流转：
    1) 状态卡 (hold_sec) —— 期间后台并行拉取各平台最新额度并更新槽位
    2) 按顺序轮切各平台额度页 (优先展示触发本次任务的平台，每页 quota_sec)
    3) 展示统一多 AI 状态雷达，并启动 2 分钟真正硬件熄屏倒计时
    """
    if source == "codex":
        clean_name = clean_project_name(fetch_codex_title(task_id) or project)
    else:
        clean_name = resolve_agent_label(task_id, project)
    tid = task_id or clean_name

    try:
        port = find_a210c_port()
    except FileNotFoundError:
        return

    init_state = load_state()
    if init_state.get("on_air_active"):
        update_task_list(init_state, tid, clean_name, status, source=source)
        init_state["turn_working_shown"] = False
        save_state(init_state)
        return

    providers = init_state.get("providers") or [source]
    live_results: Dict[str, Dict[str, Any]] = {}

    def _fetch_worker():
        res = _fetch_all_providers_parallel(providers, init_state, timeout=10.0)
        live_results.update(res)

    t_fetch = threading.Thread(target=_fetch_worker, daemon=True)
    t_fetch.start()

    final_seq = None
    try:
        with serial_lock(timeout=40.0), A210CClient(port) as dev:
            dev.send_heartbeat()
            time.sleep(0.06)
            wake_screen(dev)

            state = load_state()
            update_task_list(state, tid, clean_name, status, source=source)
            state["turn_working_shown"] = False

            # 1) 展示卡通状态卡
            card_jpg = render_status_card(clean_name, status=status)
            ok_card, card_crc, _ = dev.push_screensaver(card_jpg)
            t_card = time.monotonic()
            if ok_card:
                time.sleep(0.1)
                dev.set_screensaver_by_crc(card_crc)
                state["current_screen"] = "status"
                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                save_state(state)
                log(f"阶段1: 显示 [{source}/{status}] {clean_name!r} (id={tid[:8]}) 0x{card_crc:04X} ({hold_sec}s)")
                time.sleep(0.45)

            # 状态卡展示期间：更新雷达槽位 + 等待各平台额度并更新对应槽位
            radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(state["tasks"], state["brand"]), force=False)
            t_fetch.join(timeout=max(0.5, hold_sec - 2.0))
            if live_results:
                _apply_provider_results(state, live_results)
            for pv in providers:
                jpg = render_provider_quota_jpg(pv, state)
                upload_and_replace_slot(dev, state["quotas"][pv], "crc", jpg, force=False)
            save_state(state)

            remain_card = hold_sec - (time.monotonic() - t_card)
            if remain_card > 0:
                time.sleep(remain_card)

            # 清理临时状态卡前先把画面切到第一页额度
            ordered_pvs = ([source] if source in providers else []) + [p for p in providers if p != source]

            for idx, pv in enumerate(ordered_pvs):
                state = load_state()
                if state.get("on_air_active") or state.get("current_screen") == "working":
                    break
                q_crc = state.get("quotas", {}).get(pv, {}).get("crc")
                if q_crc:
                    dev.set_screensaver_by_crc(q_crc)
                    state["current_screen"] = "quota"
                    save_state(state)
                    log(f"阶段2.{idx+1}: 展示 {pv} 额度页 0x{q_crc:04X} ({quota_sec}s)")
                if idx == 0 and ok_card:
                    time.sleep(0.25)
                    protected = {radar_crc} | {state.get("quotas", {}).get(p, {}).get("crc") for p in providers}
                    if card_crc not in protected:
                        dev.delete_screensaver_by_crc(card_crc)
                    if quota_sec > 0.3:
                        time.sleep(quota_sec - 0.25)
                elif quota_sec > 0:
                    time.sleep(quota_sec)

            # 3) 切回统一多 AI 状态雷达并启动 2 分钟硬件熄屏倒计时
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
    try:
        out = subprocess.check_output(["ps", "-eo", "comm,args"], text=True, stderr=subprocess.DEVNULL)
        low = out.lower()
        if "wemeet" in low or "tencentmeeting" in low:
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
        spawn_bg(["working", "--project", proj, "--task-id", tid, "--source", "antigravity", "--hold", "3"])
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
    spawn_bg(["notify", "--project", proj, "--task-id", tid, "--source", "antigravity", "--status", "waiting", "--hold", str(hold_sec), "--quota-sec", "6", "--idle", str(idle_sec)])
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_stop(hold_sec: float = 8.0, quota_sec: float = 6.0, idle_sec: float = 120.0) -> None:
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
        spawn_bg(["notify", "--project", proj, "--task-id", tid, "--source", "antigravity", "--status", status, "--hold", str(hold_sec), "--quota-sec", str(quota_sec), "--idle", str(idle_sec)])

    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_codex(json_args: Optional[List[str]] = None, hold_sec: float = 8.0, quota_sec: float = 6.0, idle_sec: float = 120.0) -> None:
    """兼容 Codex CLI 与 Codex Desktop：从参数列表找第一个 JSON 串（忽略如 turn-ended 等非 JSON 参数）"""
    payload: Dict[str, Any] = {}
    for arg in (json_args or []):
        s = str(arg or "").strip()
        if s.startswith("{"):
            try:
                payload = json.loads(s)
                break
            except Exception:
                continue
    if not payload:
        payload = _read_stdin_json()

    proj = resolve_project_name(payload)
    tid = extract_task_id(payload)
    spawn_bg(["notify", "--project", proj, "--task-id", tid, "--source", "codex", "--status", "done", "--hold", str(hold_sec), "--quota-sec", str(quota_sec), "--idle", str(idle_sec)])


def main():
    parser = argparse.ArgumentParser(description="Anker A210C AI Status, Multi-Provider Quota & Radar Display")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_i = sub.add_parser("init", help="初始化常驻槽位 (支持 --providers antigravity,codex)")
    p_i.add_argument("--ai", choices=list(AI_DEFAULTS.keys()), default=None)
    p_i.add_argument("--brand", default=None)
    p_i.add_argument("--providers", default=None, help="逗号分隔启用的额度平台，如 antigravity,codex")
    p_i.add_argument("--idle", type=float, default=120.0)

    p_s = sub.add_parser("sync", help="拉取所有启用平台最新额度并上屏")
    p_s.add_argument("--idle", type=float, default=120.0)

    p_q = sub.add_parser("quota", help="手动更新指定平台额度百分比与重置倒计时")
    p_q.add_argument("--5h", dest="five_h", type=int, required=True)
    p_q.add_argument("--week", type=int, required=True)
    p_q.add_argument("--h-reset", default=None)
    p_q.add_argument("--w-reset", default=None)
    p_q.add_argument("--provider", default=None)
    p_q.add_argument("--idle", type=float, default=120.0)

    p_wk = sub.add_parser("working", help="更新雷达为工作中并展示 3 秒后切回额度页")
    p_wk.add_argument("--project", default="AI")
    p_wk.add_argument("--task-id", default="")
    p_wk.add_argument("--source", default="antigravity")
    p_wk.add_argument("--hold", type=float, default=3.0)

    p_sl = sub.add_parser("sleep-after", help="内部使用：无操作倒计时后真正硬件熄屏")
    p_sl.add_argument("--seq", type=int, required=True)
    p_sl.add_argument("--delay", type=float, default=120.0)

    p_n = sub.add_parser("notify", help="状态卡 -> 方案A双额度轮切 -> 雷达页 -> 2分钟硬件熄屏")
    p_n.add_argument("--project", required=True)
    p_n.add_argument("--task-id", default="")
    p_n.add_argument("--source", default="antigravity")
    p_n.add_argument("--status", choices=["done", "waiting", "pending", "error"], default="done")
    p_n.add_argument("--hold", type=float, default=8.0)
    p_n.add_argument("--quota-sec", type=float, default=6.0)
    p_n.add_argument("--idle", type=float, default=120.0)

    p_air = sub.add_parser("on-air", help="开启/关闭会议防打扰状态牌 (ON AIR)")
    p_air.add_argument("--app", default="飞书会议")
    p_air.add_argument("--off", action="store_true")
    p_air.add_argument("--idle", type=float, default=120.0)

    p_wm = sub.add_parser("watch-meeting", help="前台监听飞书/腾讯会议/Zoom 自动切 ON AIR")
    p_wm.add_argument("--interval", type=float, default=5.0)

    sub.add_parser("hook-working", help="Hook: PreInvocation / UserPromptSubmit")

    p_hw = sub.add_parser("hook-waiting", help="Hook: PreToolUse(ask_question) / Notification")
    p_hw.add_argument("--hold", type=float, default=12.0)
    p_hw.add_argument("--idle", type=float, default=120.0)

    p_hs = sub.add_parser("hook-stop", help="Hook: Stop")
    p_hs.add_argument("--hold", type=float, default=8.0)
    p_hs.add_argument("--quota-sec", type=float, default=6.0)
    p_hs.add_argument("--idle", type=float, default=120.0)

    p_hc = sub.add_parser("hook-codex", help="Hook: OpenAI Codex CLI / App notify")
    p_hc.add_argument("payload", nargs="*")
    p_hc.add_argument("--hold", type=float, default=8.0)
    p_hc.add_argument("--quota-sec", type=float, default=6.0)
    p_hc.add_argument("--idle", type=float, default=120.0)

    args = parser.parse_args()
    if args.cmd == "init":
        cmd_init(args.ai, args.brand, args.providers, args.idle)
    elif args.cmd == "sync":
        cmd_sync(args.idle)
    elif args.cmd == "quota":
        cmd_quota(args.five_h, args.week, args.h_reset, args.w_reset, args.provider, args.idle)
    elif args.cmd == "working":
        cmd_working(args.project, args.task_id, args.source, args.hold)
    elif args.cmd == "sleep-after":
        cmd_sleep_after(args.seq, args.delay)
    elif args.cmd == "notify":
        cmd_notify(args.project, args.status, args.task_id, args.source, args.hold, args.quota_sec, args.idle)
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
        cmd_hook_codex(args.payload, args.hold, args.quota_sec, args.idle)


if __name__ == "__main__":
    main()
