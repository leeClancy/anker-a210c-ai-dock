#!/usr/bin/env python3
"""
Anker A210C AI Status, Multi-Provider Quota & Radar Controller
支持 Antigravity (Gemini) + OpenAI Codex (GPT) + Claude Code + 任意自定义 AI。

核心机制（无跳屏、同状态合并、活跃门控）：
- 原子事件队列 + 单例聚合执行器 (run-queue)：避免多任务并发抢锁闪屏
- 同状态多任务合并展示（例如「路由器管理、安克拓展坞折腾 已完成」）
- 固定额度轮播顺序：GPT (codex) -> Gemini (antigravity)，自动跳过未启用或超过 30 分钟无活动的 AI
- 开始任务 (working)：静默更新统一 Tasks 雷达页，不打断正在进行的播报、也不 3s 跳屏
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
STATE_LOCK_PATH = "/tmp/anker_a210c_state.lock"
RUNNER_LOCK_PATH = "/tmp/anker_a210c_runner.lock"

PROVIDER_DISPLAY_ORDER = ["codex", "antigravity", "claude", "generic"]
ACTIVE_WINDOW_SEC = 1800

AI_DEFAULTS = {
    "antigravity": {"brand": "Gemini", "theme": "anker", "top_label": "5H", "bottom_label": "WEEK"},
    "codex": {"brand": "GPT", "theme": "codex", "top_label": "5H", "bottom_label": "WEEK"},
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
    "active_window_sec": ACTIVE_WINDOW_SEC,
    "provider_last_active": {},
    "pending_events": [],
    "pending_working": False,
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
            "brand": "GPT",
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
            if not isinstance(merged.get("provider_last_active"), dict):
                merged["provider_last_active"] = {}
            if not isinstance(merged.get("pending_events"), list):
                merged["pending_events"] = []
            merged["pending_working"] = bool(merged.get("pending_working", False))
            if not isinstance(merged.get("active_window_sec"), (int, float)) or merged["active_window_sec"] <= 0:
                merged["active_window_sec"] = ACTIVE_WINDOW_SEC
            if merged.get("quotas", {}).get("codex", {}).get("brand") == "Codex":
                merged["quotas"]["codex"]["brand"] = "GPT"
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
def _file_lock(lock_path: str, timeout: float = 25.0):
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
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
                    raise TimeoutError(f"等待文件锁超时: {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def serial_lock(timeout: float = 25.0):
    with _file_lock(LOCK_PATH, timeout=timeout):
        yield


@contextmanager
def state_lock(timeout: float = 5.0):
    with _file_lock(STATE_LOCK_PATH, timeout=timeout):
        yield


def wake_screen(dev: A210CClient) -> None:
    """从硬件息屏唤醒：重置锁屏时间档位为 3h、开启自定义屏保并发送亮度变化脉冲"""
    dev.set_lock_screen_time(5)
    dev.set_screensaver_switch(True)
    dev.set_brightness(95)
    time.sleep(0.06)
    dev.set_brightness(100)
    time.sleep(0.08)


def order_providers(providers: List[str]) -> List[str]:
    """固定展示顺序：GPT (codex) -> Gemini (antigravity) -> Claude -> 其它"""
    rank = {p: idx for idx, p in enumerate(PROVIDER_DISPLAY_ORDER)}
    seen = set()
    unique: List[str] = []
    for p in providers:
        ps = str(p or "").strip()
        if ps and ps not in seen:
            seen.add(ps)
            unique.append(ps)
    return sorted(unique, key=lambda p: (rank.get(p, len(PROVIDER_DISPLAY_ORDER)), unique.index(p)))


def _latest_mtime(pattern: str) -> float:
    latest = 0.0
    for path in glob.glob(os.path.expanduser(pattern), recursive=True):
        try:
            mt = os.path.getmtime(path)
            if mt > latest:
                latest = mt
        except OSError:
            continue
    return latest


def get_provider_last_active(provider: str, state: Dict[str, Any]) -> float:
    """综合 Hook 记录、最近任务时间与本地会话文件 mtime，返回最近一次活动时间戳"""
    last_ts = float(state.get("provider_last_active", {}).get(provider, 0) or 0)
    for t in state.get("tasks", []):
        if t.get("source") == provider:
            last_ts = max(last_ts, float(t.get("updated_at", 0) or 0))

    if provider == "codex":
        last_ts = max(last_ts, _latest_mtime("~/.codex/sessions/**/*.jsonl"))
    elif provider == "antigravity":
        for p in (
            "~/.gemini/antigravity/conversation_summaries.db",
            "~/.gemini/antigravity/conversation_summaries.db-wal",
        ):
            ep = os.path.expanduser(p)
            if os.path.exists(ep):
                try:
                    last_ts = max(last_ts, os.path.getmtime(ep))
                except OSError:
                    pass
    elif provider == "claude":
        last_ts = max(last_ts, _latest_mtime("~/.claude/projects/**/*.jsonl"))

    return last_ts


def is_provider_active(
    provider: str,
    state: Dict[str, Any],
    now: Optional[float] = None,
    window_sec: Optional[int] = None,
) -> bool:
    enabled = state.get("providers") or [state.get("ai", "antigravity")]
    if provider not in enabled:
        return False
    cur_now = time.time() if now is None else float(now)
    win = int(window_sec if window_sec is not None else state.get("active_window_sec", ACTIVE_WINDOW_SEC))
    last_ts = get_provider_last_active(provider, state)
    return last_ts > 0 and (cur_now - last_ts) <= win


def get_active_providers(
    state: Dict[str, Any],
    now: Optional[float] = None,
    window_sec: Optional[int] = None,
) -> List[str]:
    ordered = order_providers(state.get("providers") or [state.get("ai", "antigravity")])
    return [p for p in ordered if is_provider_active(p, state, now=now, window_sec=window_sec)]


def _read_codex_session_meta(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            first_line = f.readline()
        if not first_line:
            return None
        obj = json.loads(first_line)
        if obj.get("type") == "session_meta" and isinstance(obj.get("payload"), dict):
            return obj["payload"]
    except Exception:
        pass
    return None


def is_codex_subagent(thread_id: str) -> bool:
    if not thread_id:
        return False
    pattern = os.path.expanduser("~/.codex/sessions/**/*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    for path in files[:15]:
        if thread_id in os.path.basename(path):
            meta = _read_codex_session_meta(path)
            if meta and isinstance(meta.get("source"), dict) and "subagent" in meta["source"]:
                return True
            return False
    return False


def _infer_codex_status(path: str, mtime: float, now_ts: float) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", errors="ignore").splitlines()
        for line in reversed(tail):
            if '"event_msg"' not in line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if obj.get("type") != "event_msg":
                continue
            ev_type = (obj.get("payload") or {}).get("type")
            if ev_type == "task_complete":
                return "done"
            if ev_type == "turn_aborted":
                return "pending"
            if ev_type in ("task_started", "agent_message", "user_message", "item_completed", "token_count"):
                return "working" if (now_ts - mtime) <= 180 else "done"
    except Exception:
        pass
    return "working" if (now_ts - mtime) <= 180 else "done"


def discover_recent_codex_tasks(
    now: Optional[float] = None,
    window_sec: int = ACTIVE_WINDOW_SEC,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """纯本地只读扫描近期活跃 Codex 主会话（自动过滤 Guardian 等内部子 Agent）"""
    cur_now = time.time() if now is None else float(now)
    pattern = os.path.expanduser("~/.codex/sessions/**/*.jsonl")
    files = sorted(glob.glob(pattern, recursive=True), key=os.path.getmtime, reverse=True)
    discovered: List[Dict[str, Any]] = []
    seen_ids = set()

    for path in files:
        try:
            mt = os.path.getmtime(path)
        except OSError:
            continue
        if (cur_now - mt) > window_sec:
            break
        if (cur_now - mt) < -60:
            continue

        meta = _read_codex_session_meta(path)
        if not meta:
            continue
        if isinstance(meta.get("source"), dict) and "subagent" in meta["source"]:
            continue

        tid = str(meta.get("id") or "").strip()
        if not tid or tid in seen_ids:
            continue
        seen_ids.add(tid)

        cwd = str(meta.get("cwd") or "").strip()
        fallback = os.path.basename(cwd.rstrip("/")) if cwd else "GPT"
        title = fetch_codex_title(tid) or fallback or "GPT"
        status = _infer_codex_status(path, mt, cur_now)

        discovered.append(
            {
                "id": tid,
                "project": clean_project_name(title),
                "status": status,
                "source": "codex",
                "updated_at": int(mt),
            }
        )
        if len(discovered) >= limit:
            break
    return discovered


def filter_active_tasks(
    state: Dict[str, Any],
    active_providers: Optional[List[str]] = None,
    now: Optional[float] = None,
    window_sec: Optional[int] = None,
) -> List[Dict[str, Any]]:
    cur_now = time.time() if now is None else float(now)
    win = int(window_sec if window_sec is not None else state.get("active_window_sec", ACTIVE_WINDOW_SEC))
    allowed = set(
        active_providers
        if active_providers is not None
        else (state.get("providers") or [state.get("ai", "antigravity")])
    )

    by_id: Dict[str, Dict[str, Any]] = {}
    for t in state.get("tasks", []):
        src = t.get("source") or "antigravity"
        updated_at = float(t.get("updated_at", 0) or 0)
        if src in allowed and updated_at > 0 and (cur_now - updated_at) <= win:
            tid = str(t.get("id") or t.get("project") or "")
            if src == "antigravity" and tid and is_subagent(tid):
                continue
            if tid and tid not in by_id:
                by_id[tid] = t

    if "codex" in allowed:
        for ct in discover_recent_codex_tasks(now=cur_now, window_sec=win, limit=5):
            tid = ct["id"]
            existing = by_id.get(tid)
            if not existing or ct["updated_at"] >= float(existing.get("updated_at", 0) or 0):
                by_id[tid] = ct

    merged = sorted(by_id.values(), key=lambda x: float(x.get("updated_at", 0) or 0), reverse=True)
    return merged[:3]


def update_task_list(
    state: Dict[str, Any],
    task_id: str,
    label: str,
    status: str,
    source: str = "antigravity",
) -> List[Dict[str, Any]]:
    """按 Agent/会话 ID 追踪最近活跃 Agent（同一工作区多并发 Agent 互不覆盖）"""
    now_ts = int(time.time())
    name = clean_project_name(label)
    tid = (task_id or name).strip()
    tasks = [t for t in state.get("tasks", []) if t.get("id", t.get("project")) != tid]
    tasks.insert(0, {"id": tid, "project": name, "status": status, "source": source, "updated_at": now_ts})
    state["tasks"] = tasks[:8]
    state.setdefault("provider_last_active", {})[source] = now_ts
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

    providers = order_providers(state.get("providers") or ["antigravity"])
    state["providers"] = providers
    results = _fetch_all_providers_parallel(providers, state, timeout=12.0)
    _apply_provider_results(state, results)
    save_state(state)

    active_pvs = get_active_providers(state)
    display_pvs = active_pvs or providers

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)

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
            if pv == display_pvs[0]:
                first_crc = crc_val
            if pv == providers[0]:
                state["quota_crc"] = crc_val

        radar_tasks = filter_active_tasks(state, active_pvs or providers)
        radar_crc = upload_and_replace_slot(dev, state, "radar_crc", render_radar_card(radar_tasks, state["brand"]), force=True)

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
            act_mark = "*" if pv in active_pvs else "-"
            summary_parts.append(f"{e.get('brand', pv)}[{act_mark}](5H={e.get('five_hour_pct')}%,WK={e.get('weekly_pct')}%)")
        print(
            f"初始化完成！providers={providers} (active={active_pvs}) -> {' | '.join(summary_parts)}, "
            f"radar=0x{radar_crc or 0:04X}, 槽位占用={carousel['count'] if carousel else '?'}/8"
        )
    schedule_sleep_timer(state["activity_seq"], idle_sec)


def cmd_sync(idle_sec: float) -> None:
    state = load_state()
    providers = order_providers(state.get("providers") or [state.get("ai", "antigravity")])
    results = _fetch_all_providers_parallel(providers, state, timeout=12.0)
    if not results:
        print("未能拉取到任何平台的实时额度")
        return
    _apply_provider_results(state, results)
    save_state(state)

    active_pvs = get_active_providers(state)
    display_pvs = active_pvs or providers

    port = find_a210c_port()
    with serial_lock(), A210CClient(port) as dev:
        dev.send_heartbeat()
        time.sleep(0.08)
        wake_screen(dev)
        first_crc = None
        for pv in providers:
            jpg = render_provider_quota_jpg(pv, state)
            crc_val = upload_and_replace_slot(dev, state["quotas"][pv], "crc", jpg, force=False)
            if pv == display_pvs[0]:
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


def is_runner_alive() -> bool:
    fd = os.open(RUNNER_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def ensure_runner_started() -> None:
    if not is_runner_alive():
        spawn_bg(["run-queue"])


def enqueue_event(
    project: str,
    status: str = "done",
    task_id: str = "",
    source: str = "antigravity",
    hold_sec: float = 8.0,
    quota_sec: float = 6.0,
    idle_sec: float = 120.0,
) -> None:
    if source == "codex":
        clean_name = clean_project_name(fetch_codex_title(task_id) or project)
    else:
        clean_name = resolve_agent_label(task_id, project)
    tid = task_id or clean_name

    with state_lock():
        state = load_state()
        update_task_list(state, tid, clean_name, status, source=source)
        state["turn_working_shown"] = False
        if state.get("on_air_active"):
            save_state(state)
            return

        events = [e for e in state.get("pending_events", []) if e.get("task_id") != tid]
        events.append(
            {
                "task_id": tid,
                "project": clean_name,
                "status": status,
                "source": source,
                "hold_sec": float(hold_sec),
                "quota_sec": float(quota_sec),
                "idle_sec": float(idle_sec),
                "ts": time.time(),
            }
        )
        state["pending_events"] = events
        state["pending_working"] = False
        save_state(state)


def enqueue_working(project: str = "AI", task_id: str = "", source: str = "antigravity") -> bool:
    label = resolve_agent_label(task_id, project)
    tid = task_id or label
    with state_lock():
        state = load_state()
        existing = next((t for t in state.get("tasks", []) if t.get("id", t.get("project")) == tid), None)
        if existing and existing.get("status") == "working":
            state.setdefault("provider_last_active", {})[source] = int(time.time())
            save_state(state)
            return False

        update_task_list(state, tid, label, "working", source=source)
        # 若当前正在播放完成队列或 ON AIR，只静默更新雷达数据，不打断当前屏幕
        if state.get("on_air_active") or state.get("pending_events") or is_runner_alive():
            save_state(state)
            return False

        state["pending_working"] = True
        save_state(state)
        return True


def _sleep_interruptible(sec: float) -> bool:
    """分段休眠；若期间出现新 pending_events 或 on_air_active，提前返回 True"""
    deadline = time.monotonic() + max(0.0, sec)
    while time.monotonic() < deadline:
        time.sleep(min(0.4, max(0.0, deadline - time.monotonic())))
        st = load_state()
        if st.get("pending_events") or st.get("on_air_active"):
            return True
    return False


def cmd_run_queue(coalesce_sec: float = 1.5) -> None:
    fd = os.open(RUNNER_LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o666)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            return

        final_seq: Optional[int] = None
        final_idle: float = 120.0

        while True:
            with state_lock():
                st_check = load_state()
                has_ev = bool(st_check.get("pending_events"))
                has_wk = bool(st_check.get("pending_working"))

            if not has_ev and not has_wk:
                break

            if has_ev and coalesce_sec > 0:
                time.sleep(coalesce_sec)

            with state_lock():
                state = load_state()
                events = list(state.get("pending_events") or [])
                want_working = bool(state.get("pending_working", False))
                state["pending_events"] = []
                state["pending_working"] = False
                save_state(state)

            if state.get("on_air_active") or (not events and not want_working):
                continue

            try:
                port = find_a210c_port()
            except FileNotFoundError:
                return

            if not events and want_working:
                try:
                    with serial_lock(timeout=10.0), A210CClient(port) as dev:
                        dev.send_heartbeat()
                        time.sleep(0.05)
                        wake_screen(dev)
                        with state_lock():
                            state = load_state()
                            active_pvs = get_active_providers(state)
                            radar_tasks = filter_active_tasks(state, active_pvs or state.get("providers"))
                            radar_crc = upload_and_replace_slot(
                                dev,
                                state,
                                "radar_crc",
                                render_radar_card(radar_tasks, state["brand"]),
                                force=False,
                            )
                            if radar_crc:
                                time.sleep(0.1)
                                dev.set_screensaver_by_crc(radar_crc)
                                state["current_screen"] = "radar"
                                state["turn_working_shown"] = True
                                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                                final_seq = state["activity_seq"]
                                final_idle = 120.0
                                save_state(state)
                                log(f"工作开始 -> 静默切至统一 Tasks 雷达 0x{radar_crc:04X}")
                except Exception as e:
                    log(f"working 队列异常: {e}")
                continue

            # 分支 A：按状态优先级分组（同状态多任务合并为一张卡）
            status_order = ["error", "waiting", "pending", "done"]
            grouped: List[tuple] = []
            for st_name in status_order:
                grp = [e for e in events if e.get("status") == st_name]
                if grp:
                    grouped.append((st_name, grp))

            active_pvs = get_active_providers(state)
            if not active_pvs:
                ev_sources = order_providers([e.get("source", "antigravity") for e in events])
                active_pvs = [p for p in ev_sources if p in (state.get("providers") or ev_sources)] or ev_sources

            live_results: Dict[str, Dict[str, Any]] = {}

            def _fetch_worker(pvs=list(active_pvs), st_snapshot=dict(state)):
                res = _fetch_all_providers_parallel(pvs, st_snapshot, timeout=10.0)
                live_results.update(res)

            t_fetch = threading.Thread(target=_fetch_worker, daemon=True)
            t_fetch.start()

            quota_sec = max((float(e.get("quota_sec", 6.0)) for e in events), default=6.0)
            final_idle = max((float(e.get("idle_sec", 120.0)) for e in events), default=120.0)

            try:
                with serial_lock(timeout=35.0), A210CClient(port) as dev:
                    dev.send_heartbeat()
                    time.sleep(0.06)
                    wake_screen(dev)
                    time.sleep(0.15)

                    prev_card_crc: Optional[int] = None
                    radar_crc: Optional[int] = state.get("radar_crc")
                    synced_once = False

                    for st_name, grp in grouped:
                        projects: List[str] = []
                        seen_p = set()
                        for ev in grp:
                            pn = clean_project_name(str(ev.get("project") or "AI"))
                            if pn not in seen_p:
                                seen_p.add(pn)
                                projects.append(pn)

                        hold_sec = max((float(ev.get("hold_sec", 8.0)) for ev in grp), default=8.0)
                        card_jpg = render_status_card(projects, status=st_name)
                        ok_card, card_crc, _ = dev.push_screensaver(card_jpg)
                        if not ok_card:
                            time.sleep(0.45)
                            ok_card, card_crc, _ = dev.push_screensaver(card_jpg)
                        t_card = time.monotonic()

                        if ok_card:
                            time.sleep(0.1)
                            dev.set_screensaver_by_crc(card_crc)
                            with state_lock():
                                state = load_state()
                                state["current_screen"] = "status"
                                state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                                save_state(state)
                            log(f"阶段1: 合并显示 [{st_name}] {projects} 0x{card_crc:04X} ({hold_sec:.1f}s)")
                            time.sleep(0.25)
                            if prev_card_crc and prev_card_crc != card_crc:
                                protected = {state.get("radar_crc")} | {
                                    state.get("quotas", {}).get(p, {}).get("crc")
                                    for p in (state.get("providers") or [])
                                }
                                if prev_card_crc not in protected:
                                    dev.delete_screensaver_by_crc(prev_card_crc)
                            prev_card_crc = card_crc
                            time.sleep(0.2)
                        else:
                            log(f"阶段1: 状态卡上传失败 [{st_name}] {projects}")

                        if not synced_once:
                            synced_once = True
                            t_fetch.join(timeout=max(0.5, hold_sec - 2.0))
                            with state_lock():
                                state = load_state()
                                if live_results:
                                    _apply_provider_results(state, live_results)
                                active_pvs = get_active_providers(state)
                                for pv in active_pvs:
                                    jpg = render_provider_quota_jpg(pv, state)
                                    upload_and_replace_slot(dev, state["quotas"][pv], "crc", jpg, force=False)
                                radar_tasks = filter_active_tasks(state, active_pvs or state.get("providers"))
                                radar_crc = upload_and_replace_slot(
                                    dev,
                                    state,
                                    "radar_crc",
                                    render_radar_card(radar_tasks, state["brand"]),
                                    force=False,
                                )
                                save_state(state)

                        remain = hold_sec - (time.monotonic() - t_card)
                        if remain > 0:
                            time.sleep(remain)

                    # 若状态卡展示期间又有新任务完成，先继续合并下一轮，跳过中间额度轮播
                    if load_state().get("pending_events"):
                        if prev_card_crc:
                            protected = {radar_crc} | {
                                load_state().get("quotas", {}).get(p, {}).get("crc")
                                for p in (load_state().get("providers") or [])
                            }
                            if radar_crc:
                                dev.set_screensaver_by_crc(radar_crc)
                                time.sleep(0.25)
                            if prev_card_crc not in protected:
                                dev.delete_screensaver_by_crc(prev_card_crc)
                        continue

                    # 阶段2：固定顺序展示活跃平台额度页（GPT -> Gemini，超过 30 分钟无活动自动跳过）
                    state = load_state()
                    active_pvs = get_active_providers(state)
                    interrupted = False
                    switched_away = False

                    for idx, pv in enumerate(active_pvs):
                        state = load_state()
                        if state.get("on_air_active") or state.get("pending_events"):
                            interrupted = True
                            break
                        q_crc = state.get("quotas", {}).get(pv, {}).get("crc")
                        if q_crc:
                            dev.set_screensaver_by_crc(q_crc)
                            switched_away = True
                            with state_lock():
                                state = load_state()
                                state["current_screen"] = "quota"
                                save_state(state)
                            log(f"阶段2.{idx + 1}: 展示 {pv} 额度页 0x{q_crc:04X} ({quota_sec:.1f}s)")

                        if idx == 0 and prev_card_crc:
                            time.sleep(0.25)
                            protected = {radar_crc} | {
                                state.get("quotas", {}).get(p, {}).get("crc")
                                for p in (state.get("providers") or [])
                            }
                            if prev_card_crc not in protected:
                                dev.delete_screensaver_by_crc(prev_card_crc)
                            prev_card_crc = None
                            if quota_sec > 0.3:
                                if _sleep_interruptible(quota_sec - 0.25):
                                    interrupted = True
                                    break
                        elif quota_sec > 0:
                            if _sleep_interruptible(quota_sec):
                                interrupted = True
                                break

                    if interrupted:
                        if prev_card_crc and not switched_away and radar_crc:
                            dev.set_screensaver_by_crc(radar_crc)
                            time.sleep(0.25)
                            protected = {radar_crc} | {
                                load_state().get("quotas", {}).get(p, {}).get("crc")
                                for p in (load_state().get("providers") or [])
                            }
                            if prev_card_crc not in protected:
                                dev.delete_screensaver_by_crc(prev_card_crc)
                        continue

                    # 阶段3：切回统一多 AI 状态雷达并刷新 2 分钟熄屏序列号
                    with state_lock():
                        state = load_state()
                        if not state.get("on_air_active") and not state.get("pending_events"):
                            active_pvs = get_active_providers(state)
                            radar_tasks = filter_active_tasks(state, active_pvs or state.get("providers"))
                            radar_crc = upload_and_replace_slot(
                                dev,
                                state,
                                "radar_crc",
                                render_radar_card(radar_tasks, state["brand"]),
                                force=False,
                            )
                            if radar_crc:
                                dev.set_screensaver_by_crc(radar_crc)
                                log(f"阶段3: 展示统一 Tasks 雷达页 0x{radar_crc:04X}")
                            if prev_card_crc:
                                time.sleep(0.25)
                                protected = {radar_crc} | {
                                    state.get("quotas", {}).get(p, {}).get("crc")
                                    for p in (state.get("providers") or [])
                                }
                                if prev_card_crc not in protected:
                                    dev.delete_screensaver_by_crc(prev_card_crc)
                            state["current_screen"] = "radar"
                            state["activity_seq"] = int(state.get("activity_seq", 0)) + 1
                            final_seq = state["activity_seq"]
                            save_state(state)
            except Exception as e:
                log(f"队列播报异常: {e}")

        if final_seq is not None and final_idle > 0:
            schedule_sleep_timer(final_seq, final_idle)
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def cmd_working(project: str = "AI", task_id: str = "", source: str = "antigravity", hold_sec: float = 3.0) -> None:
    if enqueue_working(project=project, task_id=task_id, source=source) and not is_runner_alive():
        cmd_run_queue(coalesce_sec=0.3)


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
    enqueue_event(
        project=project,
        status=status,
        task_id=task_id,
        source=source,
        hold_sec=hold_sec,
        quota_sec=quota_sec,
        idle_sec=idle_sec,
    )
    if not is_runner_alive():
        cmd_run_queue(coalesce_sec=0.8)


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


def _payload_looks_like_subagent(payload: Optional[Dict[str, Any]]) -> bool:
    if not payload or not isinstance(payload, dict):
        return False
    if str(payload.get("agentName") or "").strip():
        return True
    if str(payload.get("parentConversationId") or "").strip():
        return True
    cwd = str(payload.get("cwd") or "")
    if "/.gemini/antigravity/" in cwd:
        return True
    for p in (payload.get("workspacePaths") or []):
        if "/.gemini/antigravity/" in str(p or ""):
            return True
    return False


def is_subagent(conv_id: str, payload: Optional[Dict[str, Any]] = None) -> bool:
    if _payload_looks_like_subagent(payload):
        return True
    if not conv_id:
        return False

    db_path = os.path.expanduser("~/.gemini/antigravity/conversation_summaries.db")
    if os.path.exists(db_path):
        try:
            import sqlite3
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                row = con.execute(
                    "SELECT parent_conversation_id, nesting_depth, agent_name FROM conversation_summaries WHERE conversation_id = ?",
                    (conv_id,),
                ).fetchone()
                if row is not None:
                    parent_id = (row[0] or "").strip()
                    depth = int(row[1] or 0)
                    agent_name = (row[2] or "").strip()
                    return bool(parent_id) or depth > 0 or bool(agent_name)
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
            agent_name = str(meta.get("agentName") or conv.get("agentName") or "").strip()
            if parent_id or agent_name or (root_id and root_id != conv_id):
                return True
        except Exception:
            pass
    return False


def cmd_hook_working() -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid, payload):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
    proj = resolve_project_name(payload)
    if enqueue_working(project=proj, task_id=tid, source="antigravity"):
        ensure_runner_started()
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_waiting(hold_sec: float = 12.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid, payload):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return
    proj = resolve_project_name(payload)
    enqueue_event(
        project=proj,
        status="waiting",
        task_id=tid,
        source="antigravity",
        hold_sec=hold_sec,
        quota_sec=6.0,
        idle_sec=idle_sec,
    )
    ensure_runner_started()
    sys.stdout.write("{}\n")
    sys.stdout.flush()


def cmd_hook_stop(hold_sec: float = 8.0, quota_sec: float = 6.0, idle_sec: float = 120.0) -> None:
    payload = _read_stdin_json()
    tid = extract_task_id(payload)
    if is_subagent(tid, payload):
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
        enqueue_event(
            project=proj,
            status=status,
            task_id=tid,
            source="antigravity",
            hold_sec=hold_sec,
            quota_sec=quota_sec,
            idle_sec=idle_sec,
        )
        ensure_runner_started()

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

    tid = extract_task_id(payload)
    if tid and is_codex_subagent(tid):
        return
    proj = resolve_project_name(payload)
    enqueue_event(
        project=proj,
        status="done",
        task_id=tid,
        source="codex",
        hold_sec=hold_sec,
        quota_sec=quota_sec,
        idle_sec=idle_sec,
    )
    ensure_runner_started()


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

    p_rq = sub.add_parser("run-queue", help="内部使用：单例聚合队列播报执行器")
    p_rq.add_argument("--coalesce", type=float, default=1.5)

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
    elif args.cmd == "run-queue":
        cmd_run_queue(args.coalesce)


if __name__ == "__main__":
    main()
