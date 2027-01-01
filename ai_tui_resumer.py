#!/usr/bin/env python3
"""Unified multi-terminal chat resumer for AGY, Codex CLI, and Claude Code."""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import glob
import json
import msvcrt
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse

# Tool identifiers & display labels
TOOLS = ("agy", "codex", "claude")
TOOL_CHOICES = ("all", *TOOLS)
TOOL_TAGS = {"agy": "AGY", "codex": "CODEX", "claude": "CLAUDE"}

# Default local data directories
HOME_DIR = os.path.expanduser("~")
AGY_DATA_DIR = os.path.join(HOME_DIR, ".gemini", "antigravity-cli")
DEFAULT_DB_PATH = os.path.join(AGY_DATA_DIR, "conversation_summaries.db")
CODEX_DATA_DIR = os.path.join(HOME_DIR, ".codex")
CLAUDE_DATA_DIR = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(HOME_DIR, ".claude")

STATE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or HOME_DIR, "ai-tui-resumer")
LEGACY_STATE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or HOME_DIR, "agy-resume")
DEFAULT_STATE_PATH = os.path.join(STATE_DIR, "session_state.json")


def migrate_legacy_state_if_needed() -> None:
    """One-time copy of state/config from legacy %LOCALAPPDATA%\\agy-resume if new dir is empty."""
    if not os.path.isdir(LEGACY_STATE_DIR):
        return
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        for fname in ("session_state.json", "ui_config.json"):
            src = os.path.join(LEGACY_STATE_DIR, fname)
            dst = os.path.join(STATE_DIR, fname)
            if os.path.isfile(src) and not os.path.isfile(dst):
                shutil.copy2(src, dst)
    except Exception:
        pass

LAUNCH_MODES = ("wt-tabs", "wt-windows", "wt-panes", "console-windows")
LEGACY_MODE_MAP = {"pwsh-windows": "console-windows"}
DAY_FILTERS = (0, 1, 2, 7)
NOISE_TITLES = {"", "/", "(untitled)"}

# Safety constants
VALID_SESSION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
LOCAL_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:\\")
MAX_JSON_BYTES = 2 * 1024 * 1024  # 2 MB cap
DEFAULT_BATCH_MAX = 10

# Per-tool CLI flag allowlists
TOOL_FLAG_SPECS: dict[str, dict[str, set[str]]] = {
    "agy": {
        "value": {
            "--model",
            "--mode",
            "--effort",
            "--agent",
            "--project",
            "--add-dir",
            "--settings",
            "--log-file",
        },
        "bool": {
            "--sandbox",
            "--server",
            "--no-server",
            "--remote-control",
            "--remote-agent",
            "--dangerously-skip-permissions",
        },
        "danger": {"--dangerously-skip-permissions"},
    },
    "codex": {
        "value": {
            "-m",
            "--model",
            "-a",
            "--ask-for-approval",
            "-s",
            "--sandbox",
            "-p",
            "--profile",
            "-C",
            "--cd",
            "--add-dir",
            "--enable",
            "--disable",
            "-c",
            "--config",
        },
        "bool": {
            "--full-auto",
            "--yolo",
            "--search",
            "--dangerously-bypass-approvals-and-sandbox",
        },
        "danger": {"--yolo", "--dangerously-bypass-approvals-and-sandbox"},
    },
    "claude": {
        "value": {
            "--model",
            "--permission-mode",
            "--agent",
            "--add-dir",
            "--effort",
            "--fallback-model",
            "--mcp-config",
            "--settings",
        },
        "bool": {
            "--fork-session",
            "--verbose",
            "--chrome",
            "--no-chrome",
            "--dangerously-skip-permissions",
        },
        "danger": {"--dangerously-skip-permissions"},
    },
}

ANSI_RESET = "\x1b[0m"
ANSI_BOLD = "\x1b[1m"
ANSI_DIM = "\x1b[2m"
ANSI_CYAN = "\x1b[36m"
ANSI_GREEN = "\x1b[32m"
ANSI_YELLOW = "\x1b[33m"
ANSI_MAGENTA = "\x1b[35m"
ANSI_REVERSE = "\x1b[7m"
ANSI_CLEAR = "\x1b[2J\x1b[H"
ANSI_HIDE_CURSOR = "\x1b[?25l"
ANSI_SHOW_CURSOR = "\x1b[?25h"

GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
LOCK_ERROR_CODES = {32, 33}
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


@dataclass
class ChatItem:
    conv_id: str
    title: str
    modified_dt: datetime
    modified_str: str
    workspace: str
    status: str
    step_count: int
    pinned: bool
    tool: str = "agy"
    is_open: bool = False
    closed_at: str = ""

    @property
    def uid(self) -> str:
        return f"{self.tool}:{self.conv_id}"

    @property
    def tool_tag(self) -> str:
        return TOOL_TAGS.get(self.tool, self.tool.upper())

    @property
    def workspace_label(self) -> str:
        if not self.workspace:
            return "-"
        return os.path.basename(self.workspace.rstrip("\\/")) or self.workspace

    @property
    def is_noise(self) -> bool:
        return self.title.strip().lower() in NOISE_TITLES

    @property
    def state_tag(self) -> str:
        if self.is_open:
            return "OPEN"
        if self.closed_at:
            return "CLSD"
        return "idle"


def enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def is_valid_conv_id(conv_id: str) -> bool:
    return bool(VALID_SESSION_ID_RE.fullmatch((conv_id or "").strip()))


def strip_extended_win_prefix(path: str) -> str:
    text = (path or "").strip()
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def is_safe_local_dir(path: str) -> bool:
    cleaned = strip_extended_win_prefix(path)
    if not cleaned or "\x00" in cleaned:
        return False
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        return False
    norm = os.path.normpath(cleaned)
    if os.name == "nt" and not LOCAL_DRIVE_PATH_RE.match(norm):
        return False
    return os.path.isdir(norm)


def normalize_local_dir(path: str) -> str:
    cleaned = strip_extended_win_prefix(path)
    if is_safe_local_dir(cleaned):
        return os.path.realpath(os.path.normpath(cleaned))
    return ""


def get_safe_fallback_cwd() -> str:
    if is_safe_local_dir(HOME_DIR):
        return HOME_DIR
    cwd = os.getcwd()
    return cwd if is_safe_local_dir(cwd) else HOME_DIR


def validate_tool_args(tool: str, raw_args: str | list[str]) -> tuple[list[str], list[str]]:
    """Validate CLI flags for a specific tool (agy/codex/claude) against an explicit allowlist."""
    spec = TOOL_FLAG_SPECS.get(tool)
    if not spec:
        raise ValueError(f"Tool tidak dikenal: {tool}")

    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return [], []
        if any(ch in text for ch in ("\x00", "\r", "\n", ";", "|", "&", "`")):
            raise ValueError(
                f"Flag {tool.upper()} mengandung karakter kontrol/shell terlarang (;, |, &, `, newline)."
            )
        tokens = shlex.split(text)
    else:
        tokens = list(raw_args)

    allowed_val = spec["value"]
    allowed_bool = spec["bool"]
    danger = spec["danger"]

    validated: list[str] = []
    warnings: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if any(ch in tok for ch in ("\x00", "\r", "\n", ";")):
            raise ValueError(f"Token flag tidak aman: {tok!r}")

        if "=" in tok and tok.startswith("-"):
            flag, val = tok.split("=", 1)
            if flag not in allowed_val:
                raise ValueError(f"Flag {tool.upper()} tidak diizinkan: {flag}")
            if not val:
                raise ValueError(f"Nilai kosong untuk flag: {flag}")
            validated.append(tok)
            i += 1
            continue

        if tok in allowed_bool:
            if tok in danger:
                warnings.append(tok)
            validated.append(tok)
            i += 1
        elif tok in allowed_val:
            if i + 1 >= len(tokens):
                raise ValueError(f"Flag {tok} membutuhkan nilai.")
            val = tokens[i + 1]
            if any(ch in val for ch in ("\x00", "\r", "\n", ";")):
                raise ValueError(f"Nilai flag {tok} mengandung karakter terlarang.")
            validated.extend([tok, val])
            i += 2
        else:
            raise ValueError(
                f"Flag {tool.upper()} tidak dikenal/tidak diizinkan: {tok}. "
                f"Diizinkan: {', '.join(sorted(allowed_val | allowed_bool))}"
            )
    return validated, warnings


def validate_agy_args(raw_args: str | list[str]) -> tuple[list[str], list[str]]:
    return validate_tool_args("agy", raw_args)


def is_lock_file_active(lock_path: str) -> bool:
    if os.name != "nt" or not os.path.isfile(lock_path):
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateFileW.restype = ctypes.c_void_p
        handle = kernel32.CreateFileW(lock_path, GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
        if handle == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error() or kernel32.GetLastError()
            return err in LOCK_ERROR_CODES
        kernel32.CloseHandle(handle)
        return False
    except Exception:
        return False


def is_pid_alive(pid: int) -> bool:
    if pid <= 0 or os.name != "nt":
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return False


def get_presence_dir(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "presence")


def get_codex_open_ids(codex_dir: str = CODEX_DATA_DIR) -> set[str]:
    lock_dir = os.path.join(codex_dir, "thread-writer-locks")
    open_ids: set[str] = set()
    if not os.path.isdir(lock_dir):
        return open_ids
    try:
        for name in os.listdir(lock_dir):
            full = os.path.join(lock_dir, name)
            if not os.path.isfile(full):
                continue
            m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})", name)
            if m and is_lock_file_active(full):
                open_ids.add(m.group(1))
    except Exception:
        pass
    return open_ids


def get_claude_open_ids(claude_dir: str = CLAUDE_DATA_DIR) -> set[str]:
    sess_dir = os.path.join(claude_dir, "sessions")
    open_ids: set[str] = set()
    if not os.path.isdir(sess_dir):
        return open_ids
    for path in glob.glob(os.path.join(sess_dir, "*.json")):
        data = safe_read_json(path)
        if not data:
            continue
        sid = str(data.get("sessionId") or data.get("session_id") or "")
        pid = data.get("pid")
        if is_valid_conv_id(sid) and isinstance(pid, int) and is_pid_alive(pid):
            open_ids.add(sid)
    return open_ids


def is_chat_currently_open(
    conv_id: str,
    tool: str = "agy",
    agy_db_path: str = DEFAULT_DB_PATH,
    codex_dir: str = CODEX_DATA_DIR,
    claude_dir: str = CLAUDE_DATA_DIR,
) -> bool:
    if not is_valid_conv_id(conv_id):
        return False
    if tool == "agy":
        return is_lock_file_active(os.path.join(get_presence_dir(agy_db_path), f"{conv_id}.lock"))
    if tool == "codex":
        return conv_id in get_codex_open_ids(codex_dir)
    if tool == "claude":
        return conv_id in get_claude_open_ids(claude_dir)
    return False


def parse_timestamp(raw: str | int | float | None) -> datetime:
    if raw is None:
        return datetime(1970, 1, 1)
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:  # epoch milliseconds
            ts /= 1000.0
        if ts <= 0:
            return datetime(1970, 1, 1)
        try:
            return datetime.fromtimestamp(ts)
        except (OSError, OverflowError, ValueError):
            return datetime(1970, 1, 1)

    text = str(raw).strip()
    if not text:
        return datetime(1970, 1, 1)
    if text.isdigit():
        return parse_timestamp(int(text))

    text = text.replace(" ", "T")
    text = re.sub(r"\.(\d{6})\d+", r".\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo and dt.year >= 1971:
            return dt.astimezone().replace(tzinfo=None)
        return dt.replace(tzinfo=None)
    except (ValueError, OSError, OverflowError):
        for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(text[:16], fmt)
            except ValueError:
                continue
        return datetime(1970, 1, 1)


def parse_workspace_uri(raw_uris: str) -> str:
    if not raw_uris:
        return ""
    try:
        uris = json.loads(raw_uris)
    except Exception:
        return ""
    if not isinstance(uris, list):
        return ""
    for uri in uris:
        if not isinstance(uri, str) or not uri.startswith("file://"):
            continue
        parsed = urllib.parse.urlparse(uri)
        if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
            continue
        path = urllib.parse.unquote(parsed.path)
        path = re.sub(r"^/([A-Za-z]:)", r"\1", path)
        norm = normalize_local_dir(path)
        if norm:
            return norm
    return ""


def normalize_title(*candidates: str | None) -> str:
    for cand in candidates:
        text = (cand or "").strip()
        if not text:
            continue
        text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            return text
    return "(untitled)"


def safe_read_json(path: str) -> dict | None:
    if not os.path.isfile(path):
        return None
    try:
        if os.path.getsize(path) > MAX_JSON_BYTES:
            return None
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ----------------------------- AGY Loader -----------------------------


def load_agy_chats_from_db(
    db_path: str, include_subagents: bool, include_ide: bool
) -> list[ChatItem]:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    presence_dir = get_presence_dir(db_path)
    try:
        conn.execute("PRAGMA query_only = ON")
        clauses = []
        if not include_ide:
            clauses.append("app_data_dir = 'antigravity-cli'")
        if not include_subagents:
            clauses.append("non_top_level = 0")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT conversation_id, title, preview, last_modified_time,
                   workspace_uris, status, step_count, pinned
            FROM conversation_summaries
            {where_sql}
            ORDER BY last_modified_time DESC
        """
        items: list[ChatItem] = []
        for row in conn.execute(sql):
            conv_id, title, preview, mod_raw, ws_raw, status_raw, steps, pinned = row
            if not is_valid_conv_id(conv_id):
                continue
            dt = parse_timestamp(mod_raw)
            status = "RUN" if "RUNNING" in (status_raw or "").upper() else "idle"
            lock_path = os.path.join(presence_dir, f"{conv_id}.lock")
            items.append(
                ChatItem(
                    conv_id=conv_id,
                    title=normalize_title(title, preview),
                    modified_dt=dt,
                    modified_str=dt.strftime("%Y-%m-%d %H:%M"),
                    workspace=parse_workspace_uri(ws_raw),
                    status=status,
                    step_count=int(steps or 0),
                    pinned=bool(pinned),
                    tool="agy",
                    is_open=is_lock_file_active(lock_path),
                )
            )
        return items
    finally:
        conn.close()


def load_agy_chats_from_cli(agy_exe: str, db_path: str) -> list[ChatItem]:
    run_kwargs: dict[str, object] = {}
    if os.name == "nt":
        run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.run(
        [agy_exe, "conversations", "list", "--limit", "0", "--sort", "age"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
        **run_kwargs,  # type: ignore[arg-type]
    )
    pattern = re.compile(
        r"^([0-9a-fA-F-]{36})\s+\S+\s+\S+\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$"
    )
    presence_dir = get_presence_dir(db_path)
    items: list[ChatItem] = []
    for line in proc.stdout.splitlines():
        m = pattern.match(line.strip())
        if not m:
            continue
        conv_id, mod_str, status_raw, title = m.groups()
        if not is_valid_conv_id(conv_id):
            continue
        dt = parse_timestamp(mod_str)
        is_open = is_lock_file_active(os.path.join(presence_dir, f"{conv_id}.lock")) or (
            status_raw.lower() == "active"
        )
        items.append(
            ChatItem(
                conv_id=conv_id,
                title=normalize_title(title),
                modified_dt=dt,
                modified_str=mod_str,
                workspace="",
                status="RUN" if is_open else "idle",
                step_count=0,
                pinned=False,
                tool="agy",
                is_open=is_open,
            )
        )
    items.sort(key=lambda x: x.modified_dt, reverse=True)
    return items


def load_agy_chats(
    agy_exe: str | None,
    db_path: str,
    include_subagents: bool,
    include_ide: bool,
) -> tuple[list[ChatItem], str]:
    if os.path.isfile(db_path):
        try:
            return load_agy_chats_from_db(db_path, include_subagents, include_ide), "agy:sqlite"
        except Exception:
            pass
    if agy_exe:
        try:
            return load_agy_chats_from_cli(agy_exe, db_path), "agy:cli"
        except Exception:
            pass
    return [], ""


# ----------------------------- Codex Loader -----------------------------


def find_latest_codex_state_db(codex_dir: str) -> str | None:
    if not os.path.isdir(codex_dir):
        return None
    candidates = []
    for path in glob.glob(os.path.join(codex_dir, "state_*.sqlite")):
        m = re.search(r"state_(\d+)\.sqlite$", os.path.basename(path))
        ver = int(m.group(1)) if m else 0
        candidates.append((ver, os.path.getmtime(path), path))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][2]


def load_codex_chats_from_db(db_path: str, codex_dir: str, include_archived: bool = False) -> list[ChatItem]:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    open_ids = get_codex_open_ids(codex_dir)
    try:
        conn.execute("PRAGMA query_only = ON")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
        if not {"id", "cwd", "updated_at"}.issubset(cols):
            return []

        name_col = "name" if "name" in cols else "''"
        title_col = "title" if "title" in cols else "''"
        first_col = "first_user_message" if "first_user_message" in cols else "''"
        preview_col = "preview" if "preview" in cols else "''"
        recency_col = "recency_at" if "recency_at" in cols else "0"
        pinned_col = "is_pinned" if "is_pinned" in cols else "0"
        archived_where = "WHERE COALESCE(archived, 0) = 0" if ("archived" in cols and not include_archived) else ""

        sql = f"""
            SELECT id, {name_col}, {title_col}, {first_col}, {preview_col},
                   cwd, updated_at, {recency_col}, {pinned_col}
            FROM threads
            {archived_where}
            ORDER BY COALESCE(NULLIF({recency_col}, 0), updated_at) DESC
        """
        items: list[ChatItem] = []
        for row in conn.execute(sql):
            tid, name, title, first_msg, preview, cwd, updated_at, recency_at, pinned = row
            if not is_valid_conv_id(str(tid)):
                continue
            ts = recency_at if (recency_at and int(recency_at) > 0) else updated_at
            dt = parse_timestamp(ts)
            items.append(
                ChatItem(
                    conv_id=str(tid),
                    title=normalize_title(name, title, first_msg, preview),
                    modified_dt=dt,
                    modified_str=dt.strftime("%Y-%m-%d %H:%M"),
                    workspace=normalize_local_dir(str(cwd or "")),
                    status="RUN" if str(tid) in open_ids else "idle",
                    step_count=0,
                    pinned=bool(pinned),
                    tool="codex",
                    is_open=str(tid) in open_ids,
                )
            )
        return items
    finally:
        conn.close()


def load_codex_chats_from_files(codex_dir: str) -> list[ChatItem]:
    if not os.path.isdir(codex_dir):
        return []
    open_ids = get_codex_open_ids(codex_dir)

    index_names: dict[str, tuple[str, str]] = {}
    idx_path = os.path.join(codex_dir, "session_index.jsonl")
    if os.path.isfile(idx_path):
        try:
            with open(idx_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    sid = str(obj.get("id", ""))
                    if is_valid_conv_id(sid):
                        index_names[sid] = (str(obj.get("thread_name", "")), str(obj.get("updated_at", "")))
        except Exception:
            pass

    history_titles: dict[str, str] = {}
    hist_path = os.path.join(codex_dir, "history.jsonl")
    if os.path.isfile(hist_path):
        try:
            with open(hist_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    sid = str(obj.get("session_id", ""))
                    txt = str(obj.get("text", "")).strip()
                    if is_valid_conv_id(sid) and txt and sid not in history_titles:
                        history_titles[sid] = txt
        except Exception:
            pass

    items_by_id: dict[str, ChatItem] = {}
    sess_root = os.path.join(codex_dir, "sessions")
    if os.path.isdir(sess_root):
        for sf in glob.glob(os.path.join(sess_root, "**", "*.jsonl"), recursive=True):
            try:
                with open(sf, "r", encoding="utf-8", errors="replace") as f:
                    first_line = f.readline()
                meta = json.loads(first_line) if first_line else {}
                payload = meta.get("payload", {}) if isinstance(meta, dict) else {}
                sid = str(payload.get("id") or payload.get("session_id") or "")
                if not is_valid_conv_id(sid):
                    m = re.search(
                        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
                        os.path.basename(sf),
                    )
                    sid = m.group(1) if m else ""
                if not is_valid_conv_id(sid):
                    continue
                idx_name, idx_upd = index_names.get(sid, ("", ""))
                dt = parse_timestamp(idx_upd) if idx_upd else parse_timestamp(os.path.getmtime(sf))
                cwd = normalize_local_dir(str(payload.get("cwd", "")))
                items_by_id[sid] = ChatItem(
                    conv_id=sid,
                    title=normalize_title(idx_name, history_titles.get(sid, "")),
                    modified_dt=dt,
                    modified_str=dt.strftime("%Y-%m-%d %H:%M"),
                    workspace=cwd,
                    status="RUN" if sid in open_ids else "idle",
                    step_count=0,
                    pinned=False,
                    tool="codex",
                    is_open=sid in open_ids,
                )
            except Exception:
                continue

    items = list(items_by_id.values())
    items.sort(key=lambda x: x.modified_dt, reverse=True)
    return items


def load_codex_chats(codex_dir: str = CODEX_DATA_DIR) -> tuple[list[ChatItem], str]:
    db_path = find_latest_codex_state_db(codex_dir)
    if db_path:
        try:
            items = load_codex_chats_from_db(db_path, codex_dir)
            if items:
                return items, "codex:sqlite"
        except Exception:
            pass
    items = load_codex_chats_from_files(codex_dir)
    return items, ("codex:jsonl" if items else "")


# ----------------------------- Claude Code Loader -----------------------------


def _extract_claude_text(content: object) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = str(block.get("text", "")).strip()
                if t:
                    parts.append(t)
        return " ".join(parts).strip()
    return ""


def _is_claude_meta_prompt(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    prefixes = (
        "<command-name>",
        "<local-command",
        "<system-reminder>",
        "Caveat: The messages below were generated",
    )
    return any(t.startswith(p) for p in prefixes)


def load_claude_chats(
    claude_dir: str = CLAUDE_DATA_DIR,
    include_subagents: bool = False,
) -> tuple[list[ChatItem], str]:
    if not os.path.isdir(claude_dir):
        return [], ""

    open_ids = get_claude_open_ids(claude_dir)
    items_by_id: dict[str, ChatItem] = {}

    # 1) Read history.jsonl for quick title/project enrichment
    history_map: dict[str, tuple[str, str, datetime]] = {}
    hist_path = os.path.join(claude_dir, "history.jsonl")
    if os.path.isfile(hist_path):
        try:
            with open(hist_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    sid = str(obj.get("sessionId") or obj.get("session_id") or "")
                    if not is_valid_conv_id(sid):
                        continue
                    display = str(obj.get("display", "")).strip()
                    proj = normalize_local_dir(str(obj.get("project", "")))
                    dt = parse_timestamp(obj.get("timestamp"))
                    prev = history_map.get(sid)
                    if not prev or dt >= prev[2]:
                        title = display if (display and not _is_claude_meta_prompt(display)) else (prev[0] if prev else "")
                        history_map[sid] = (title, proj or (prev[1] if prev else ""), dt)
        except Exception:
            pass

    projects_dir = os.path.join(claude_dir, "projects")
    if os.path.isdir(projects_dir):
        # 2) Read sessions-index.json if present in project folders
        for idx_file in glob.glob(os.path.join(projects_dir, "*", "sessions-index.json")):
            data = safe_read_json(idx_file)
            entries = data.get("entries") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if not include_subagents and entry.get("isSidechain"):
                    continue
                sid = str(entry.get("sessionId", ""))
                if not is_valid_conv_id(sid):
                    continue
                dt = parse_timestamp(entry.get("modified") or entry.get("fileMtime"))
                cwd = normalize_local_dir(str(entry.get("projectPath", "")))
                title = normalize_title(
                    entry.get("customTitle"),
                    entry.get("summary"),
                    entry.get("firstPrompt"),
                    history_map.get(sid, ("", "", dt))[0],
                )
                items_by_id[sid] = ChatItem(
                    conv_id=sid,
                    title=title,
                    modified_dt=dt,
                    modified_str=dt.strftime("%Y-%m-%d %H:%M"),
                    workspace=cwd or history_map.get(sid, ("", "", dt))[1],
                    status="RUN" if sid in open_ids else "idle",
                    step_count=int(entry.get("messageCount") or 0),
                    pinned=False,
                    tool="claude",
                    is_open=sid in open_ids,
                )

        # 3) Scan project *.jsonl session transcripts not already indexed
        for jf in glob.glob(os.path.join(projects_dir, "*", "*.jsonl")):
            base = os.path.basename(jf)
            if not include_subagents and base.startswith("agent-"):
                continue
            stem = os.path.splitext(base)[0]
            if not is_valid_conv_id(stem) or stem in items_by_id:
                continue
            cwd = ""
            summary = ""
            first_user = ""
            is_sidechain = False
            try:
                with open(jf, "r", encoding="utf-8", errors="replace") as f:
                    for line_no, line in enumerate(f):
                        if line_no >= 60:
                            break
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(obj, dict):
                            continue
                        if obj.get("isSidechain"):
                            is_sidechain = True
                        if not cwd and obj.get("cwd"):
                            cwd = normalize_local_dir(str(obj.get("cwd")))
                        if obj.get("type") == "summary" and obj.get("summary"):
                            summary = str(obj.get("summary"))
                        if not first_user and obj.get("type") == "user" and not obj.get("isMeta"):
                            msg = obj.get("message")
                            txt = _extract_claude_text(msg.get("content") if isinstance(msg, dict) else msg)
                            if txt and not _is_claude_meta_prompt(txt):
                                first_user = txt
                if is_sidechain and not include_subagents:
                    continue
                mtime_dt = parse_timestamp(os.path.getmtime(jf))
                h_title, h_cwd, _h_dt = history_map.get(stem, ("", "", mtime_dt))
                items_by_id[stem] = ChatItem(
                    conv_id=stem,
                    title=normalize_title(summary, first_user, h_title),
                    modified_dt=mtime_dt,
                    modified_str=mtime_dt.strftime("%Y-%m-%d %H:%M"),
                    workspace=cwd or h_cwd,
                    status="RUN" if stem in open_ids else "idle",
                    step_count=0,
                    pinned=False,
                    tool="claude",
                    is_open=stem in open_ids,
                )
            except Exception:
                continue

    # 4) Include any history.jsonl-only sessions
    for sid, (h_title, h_cwd, h_dt) in history_map.items():
        if sid not in items_by_id:
            items_by_id[sid] = ChatItem(
                conv_id=sid,
                title=normalize_title(h_title),
                modified_dt=h_dt,
                modified_str=h_dt.strftime("%Y-%m-%d %H:%M"),
                workspace=h_cwd,
                status="RUN" if sid in open_ids else "idle",
                step_count=0,
                pinned=False,
                tool="claude",
                is_open=sid in open_ids,
            )

    items = list(items_by_id.values())
    items.sort(key=lambda x: x.modified_dt, reverse=True)
    return items, ("claude:jsonl" if items else "")


# ----------------------------- Unified Loader -----------------------------


def find_safe_executable(
    name: str,
    trusted_paths: list[str],
    allow_cmd: bool = False,
) -> str | None:
    """Resolve executable safely: prefer trusted paths, ignore CWD hijacking."""
    allowed_exts = (".exe", ".cmd", ".bat") if allow_cmd else (".exe",)

    for path in trusted_paths:
        if path and os.path.isfile(path) and (os.name != "nt" or path.lower().endswith(allowed_exts)):
            return os.path.abspath(path)

    cwd_norm = os.path.normcase(os.path.abspath(os.getcwd()))
    path_env = os.environ.get("PATH", "")
    safe_dirs = []
    for entry in path_env.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        if os.path.normcase(os.path.abspath(cleaned)) == cwd_norm:
            continue
        safe_dirs.append(cleaned)

    found = shutil.which(name, path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if found and (os.name != "nt" or found.lower().endswith(allowed_exts)):
        return os.path.abspath(found)
    return None


def discover_tool_executables() -> dict[str, str | None]:
    local_app = os.environ.get("LOCALAPPDATA", "")
    roaming_app = os.environ.get("APPDATA", "")
    return {
        "agy": find_safe_executable(
            "agy",
            [os.path.join(local_app, "agy", "bin", "agy.exe")],
            allow_cmd=False,
        ),
        "codex": find_safe_executable(
            "codex",
            [
                os.path.join(local_app, "Programs", "OpenAI", "Codex", "bin", "codex.exe"),
                os.path.join(roaming_app, "npm", "codex.cmd"),
            ],
            allow_cmd=True,
        ),
        "claude": find_safe_executable(
            "claude",
            [
                os.path.join(HOME_DIR, ".local", "bin", "claude.exe"),
                os.path.join(local_app, "Programs", "claude", "claude.exe"),
                os.path.join(roaming_app, "npm", "claude.cmd"),
            ],
            allow_cmd=True,
        ),
        "wt": find_safe_executable(
            "wt",
            [os.path.join(local_app, "Microsoft", "WindowsApps", "wt.exe")],
            allow_cmd=False,
        ),
    }


def load_all_chats(
    tool_filter: str = "all",
    tool_exes: dict[str, str | None] | None = None,
    agy_db_path: str = DEFAULT_DB_PATH,
    codex_dir: str = CODEX_DATA_DIR,
    claude_dir: str = CLAUDE_DATA_DIR,
    include_subagents: bool = False,
    include_ide: bool = False,
) -> tuple[list[ChatItem], str]:
    exes = tool_exes or discover_tool_executables()
    all_items: list[ChatItem] = []
    sources: list[str] = []

    if tool_filter in ("all", "agy"):
        items, src = load_agy_chats(exes.get("agy"), agy_db_path, include_subagents, include_ide)
        all_items.extend(items)
        if src:
            sources.append(src)

    if tool_filter in ("all", "codex"):
        items, src = load_codex_chats(codex_dir)
        all_items.extend(items)
        if src:
            sources.append(src)

    if tool_filter in ("all", "claude"):
        items, src = load_claude_chats(claude_dir, include_subagents=include_subagents)
        all_items.extend(items)
        if src:
            sources.append(src)

    all_items.sort(key=lambda x: x.modified_dt, reverse=True)
    return all_items, (", ".join(sources) if sources else "none")


# Backwards-compatible helper name
def load_chats(
    agy_exe: str | None,
    db_path: str,
    include_subagents: bool,
    include_ide: bool,
) -> tuple[list[ChatItem], str]:
    return load_agy_chats(agy_exe, db_path, include_subagents, include_ide)


# ----------------------------- Session State -----------------------------


def _normalize_state_entry(entry: object) -> dict | None:
    if not isinstance(entry, dict):
        return None
    cid = str(entry.get("id", ""))
    tool = str(entry.get("tool", "agy")).lower()
    if tool not in TOOLS:
        tool = "agy"
    if not is_valid_conv_id(cid):
        return None
    out = dict(entry)
    out["id"] = cid
    out["tool"] = tool
    return out


def load_session_state(state_path: str) -> dict:
    data = safe_read_json(state_path) or {}
    raw_open = data.get("last_open") if isinstance(data.get("last_open"), list) else []
    raw_closed = data.get("recent_closed") if isinstance(data.get("recent_closed"), list) else []
    return {
        "updated_at": str(data.get("updated_at", "")),
        "last_open": [e for e in (_normalize_state_entry(x) for x in raw_open) if e],
        "recent_closed": [e for e in (_normalize_state_entry(x) for x in raw_closed) if e],
    }


def save_session_state(state_path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(state_path)), exist_ok=True)
    tmp_path = f"{state_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, state_path)


def sync_session_state(
    all_chats: list[ChatItem],
    state_path: str,
    persist: bool = True,
) -> tuple[dict, list[dict]]:
    """Diff live open chats against last snapshot (per tool) to detect newly closed chats."""
    state = load_session_state(state_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    by_uid = {c.uid: c for c in all_chats}
    loaded_tools = {c.tool for c in all_chats}

    current_open = [c for c in all_chats if c.is_open and not c.is_noise]
    current_open_uids = {c.uid for c in current_open}

    prev_open: list[dict] = state.get("last_open", [])
    existing_closed: list[dict] = state.get("recent_closed", [])

    newly_closed: list[dict] = []
    preserved_other_open: list[dict] = []
    for entry in prev_open:
        uid = f"{entry['tool']}:{entry['id']}"
        if entry["tool"] not in loaded_tools and loaded_tools:
            preserved_other_open.append(entry)
            continue
        if uid not in current_open_uids:
            chat = by_uid.get(uid)
            if chat and chat.is_noise:
                continue
            newly_closed.append(
                {
                    "tool": entry["tool"],
                    "id": entry["id"],
                    "title": chat.title if chat else str(entry.get("title", "(untitled)")),
                    "workspace": chat.workspace if chat else str(entry.get("workspace", "")),
                    "closed_at": now_str,
                }
            )

    merged_closed: list[dict] = []
    seen_uids: set[str] = set()
    for entry in [*newly_closed, *existing_closed]:
        uid = f"{entry['tool']}:{entry['id']}"
        if uid in current_open_uids or uid in seen_uids:
            continue
        if entry["tool"] in loaded_tools and uid not in by_uid:
            continue
        merged_closed.append(entry)
        seen_uids.add(uid)
        if len(merged_closed) >= 80:
            break

    closed_map = {f"{e['tool']}:{e['id']}": e.get("closed_at", "") for e in merged_closed}
    for c in all_chats:
        c.closed_at = closed_map.get(c.uid, "")

    new_last_open = [
        *preserved_other_open,
        *[
            {
                "tool": c.tool,
                "id": c.conv_id,
                "title": c.title,
                "workspace": c.workspace,
                "seen_at": now_str,
            }
            for c in current_open
        ],
    ]

    updated_state = {
        "updated_at": now_str,
        "last_open": new_last_open,
        "recent_closed": merged_closed,
    }
    if persist:
        try:
            save_session_state(state_path, updated_state)
        except Exception:
            pass
    return updated_state, newly_closed


# ----------------------------- Launcher -----------------------------


def sanitize_tab_title(text: str, max_len: int = 34) -> str:
    cleaned = re.sub(r'[;"\r\n\t\x00-\x1f]+', " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned) or "chat"
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def normalize_mode(mode: str) -> str:
    return LEGACY_MODE_MAP.get(mode, mode)


def build_tool_resume_cmd(tool: str, exe_path: str, conv_id: str, extra_args: list[str]) -> list[str]:
    if tool == "codex":
        base = [exe_path, "resume", *extra_args, conv_id]
    else:
        # Both AGY and Claude Code use --resume <id>
        base = [exe_path, "--resume", conv_id, *extra_args]
    if os.name == "nt" and exe_path.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", *base]
    return base


def launch_chats(
    chats: list[ChatItem],
    mode: str,
    tool_exes: dict[str, str | None],
    tool_extra_args: dict[str, list[str]] | None = None,
    stagger_ms: int = 350,
    dry_run: bool = False,
    include_open: bool = False,
    agy_db_path: str = DEFAULT_DB_PATH,
    codex_dir: str = CODEX_DATA_DIR,
    claude_dir: str = CLAUDE_DATA_DIR,
) -> tuple[int, list[ChatItem], list[ChatItem], list[str]]:
    """
    Launch selected AGY / Codex / Claude Code chats directly (NO PowerShell, NO -EncodedCommand).
    Returns (exit_code, launched_chats, skipped_open_chats, missing_tool_errors).
    """
    mode = normalize_mode(mode)
    extra_map = tool_extra_args or {}
    if not chats:
        print("Tidak ada chat yang dipilih.")
        return 1, [], [], []

    valid_chats: list[ChatItem] = []
    skipped_open: list[ChatItem] = []
    missing_tools: list[str] = []
    seen_uids: set[str] = set()

    for chat in chats:
        if chat.uid in seen_uids or not is_valid_conv_id(chat.conv_id):
            continue
        seen_uids.add(chat.uid)
        if not tool_exes.get(chat.tool):
            if chat.tool not in missing_tools:
                missing_tools.append(chat.tool)
            continue
        if not include_open and is_chat_currently_open(
            chat.conv_id, chat.tool, agy_db_path, codex_dir, claude_dir
        ):
            skipped_open.append(chat)
            continue
        valid_chats.append(chat)

    if missing_tools:
        print(f"Peringatan: CLI belum terpasang untuk tool: {', '.join(t.upper() for t in missing_tools)}")
    if skipped_open:
        print(f"Info: {len(skipped_open)} chat dilewati karena terdeteksi sedang OPEN di terminal lain.")

    if not valid_chats:
        print("Tidak ada chat tersisa untuk diluncurkan.")
        return 1, [], skipped_open, missing_tools

    wt_exe = tool_exes.get("wt")
    if mode.startswith("wt-") and not wt_exe:
        print("wt.exe tidak ditemukan, otomatis beralih ke mode console-windows.")
        mode = "console-windows"

    fallback_cwd = get_safe_fallback_cwd()
    win_name = f"ai-tui-resumer-{os.getpid()}-{int(time.time())}"
    launch_plan: list[tuple[ChatItem, str, list[str], float]] = []

    for idx, chat in enumerate(valid_chats):
        cwd = chat.workspace if is_safe_local_dir(chat.workspace) else fallback_cwd
        title = sanitize_tab_title(f"[{chat.tool_tag}] {chat.title}")
        exe_path = tool_exes[chat.tool]
        assert exe_path is not None
        cmd = build_tool_resume_cmd(chat.tool, exe_path, chat.conv_id, extra_map.get(chat.tool, []))

        if mode == "wt-tabs":
            argv = [
                wt_exe,  # type: ignore[list-item]
                "-w",
                win_name,
                "new-tab",
                "--title",
                title,
                "--suppressApplicationTitle",
                "-d",
                cwd,
                *cmd,
            ]
            delay_s = (max(550, stagger_ms) / 1000.0) if idx == 1 else (stagger_ms / 1000.0 if idx > 1 else 0.0)
        elif mode == "wt-panes":
            if idx == 0:
                argv = [
                    wt_exe,  # type: ignore[list-item]
                    "-w",
                    win_name,
                    "new-tab",
                    "--title",
                    title,
                    "--suppressApplicationTitle",
                    "-d",
                    cwd,
                    *cmd,
                ]
                delay_s = 0.0
            else:
                split_flag = "-V" if idx % 2 == 1 else "-H"
                argv = [
                    wt_exe,  # type: ignore[list-item]
                    "-w",
                    win_name,
                    "split-pane",
                    split_flag,
                    "--title",
                    title,
                    "--suppressApplicationTitle",
                    "-d",
                    cwd,
                    *cmd,
                ]
                delay_s = (max(550, stagger_ms) / 1000.0) if idx == 1 else (stagger_ms / 1000.0)
        elif mode == "wt-windows":
            argv = [
                wt_exe,  # type: ignore[list-item]
                "-w",
                "new",
                "new-tab",
                "--title",
                title,
                "--suppressApplicationTitle",
                "-d",
                cwd,
                *cmd,
            ]
            delay_s = stagger_ms / 1000.0 if idx > 0 else 0.0
        else:  # console-windows
            argv = cmd
            delay_s = stagger_ms / 1000.0 if idx > 0 else 0.0

        launch_plan.append((chat, cwd, argv, delay_s))

    if dry_run:
        print(f"[DRY-RUN] Mode: {mode} | Total chat: {len(valid_chats)} | Skipped OPEN: {len(skipped_open)}")
        for idx, (chat, cwd, argv, delay_s) in enumerate(launch_plan, 1):
            print(f"[{idx}] [{chat.tool_tag}] (delay={delay_s:.2f}s | cwd={cwd}) {subprocess.list2cmdline(argv)}")
        return 0, valid_chats, skipped_open, missing_tools

    for chat, cwd, argv, delay_s in launch_plan:
        if delay_s > 0:
            time.sleep(delay_s)
        kwargs: dict[str, object] = {"cwd": cwd}
        if mode == "console-windows" and os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        subprocess.Popen(argv, **kwargs)  # type: ignore[arg-type]

    print(f"Berhasil menjalankan {len(valid_chats)} terminal (mode: {mode}):")
    for idx, (chat, cwd, _argv, _delay) in enumerate(launch_plan, 1):
        print(f"  {idx}. [{chat.tool_tag}] [{chat.modified_str}] {chat.title[:64]} ({chat.conv_id[:8]}) -> {cwd}")
    return 0, valid_chats, skipped_open, missing_tools


# ----------------------------- Filtering & Auto-Resume -----------------------------


def truncate_text(text: str, max_len: int) -> str:
    if max_len <= 3:
        return text[:max_len]
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def filter_chats(
    chats: list[ChatItem],
    query: str,
    hide_noise: bool,
    days: int = 0,
    exact_date: date | None = None,
    hide_open: bool = False,
    tool: str = "all",
) -> list[ChatItem]:
    q = query.strip().lower()
    today = date.today()
    min_date = today - timedelta(days=days - 1) if days > 0 else None
    result = []
    for c in chats:
        if tool != "all" and c.tool != tool:
            continue
        if hide_noise and c.is_noise:
            continue
        if hide_open and c.is_open:
            continue
        c_date = c.modified_dt.date()
        if exact_date is not None and c_date != exact_date:
            continue
        if min_date is not None and c_date < min_date:
            continue
        if q:
            hay = f"{c.tool} {c.tool_tag} {c.title} {c.workspace} {c.conv_id} {c.modified_str}".lower()
            if q not in hay:
                continue
        result.append(c)
    return result


def select_auto_resume_chats(
    all_chats: list[ChatItem],
    state: dict,
    query: str,
    hide_noise: bool,
    include_open: bool,
    days_fallback: int,
    max_count: int,
    tool: str = "all",
) -> tuple[list[ChatItem], str]:
    by_uid = {c.uid: c for c in all_chats}
    q = query.strip().lower()

    def matches(c: ChatItem) -> bool:
        if tool != "all" and c.tool != tool:
            return False
        if hide_noise and c.is_noise:
            return False
        if not include_open and c.is_open:
            return False
        if q:
            hay = f"{c.tool} {c.tool_tag} {c.title} {c.workspace} {c.conv_id} {c.modified_str}".lower()
            return q in hay
        return True

    closed_chats: list[ChatItem] = []
    for entry in state.get("recent_closed", []):
        uid = f"{entry.get('tool', 'agy')}:{entry.get('id', '')}"
        c = by_uid.get(uid)
        if c and matches(c):
            closed_chats.append(c)

    if closed_chats:
        if max_count > 0:
            closed_chats = closed_chats[:max_count]
        return closed_chats, f"recent-closed snapshot ({len(closed_chats)} chat)"

    if days_fallback > 0:
        day_chats = filter_chats(
            all_chats,
            query=query,
            hide_noise=hide_noise,
            days=days_fallback,
            hide_open=not include_open,
            tool=tool,
        )
        if max_count > 0:
            day_chats = day_chats[:max_count]
        return day_chats, f"fallback {days_fallback} hari terakhir ({len(day_chats)} chat)"

    candidates = [c for c in all_chats if matches(c)]
    if not candidates:
        return [], "tidak ada chat closed yang cocok"

    today = date.today()
    today_chats = [c for c in candidates if c.modified_dt.date() == today]
    if today_chats:
        chosen = today_chats[:max_count] if max_count > 0 else today_chats
        return chosen, f"fallback hari ini {today.isoformat()} ({len(chosen)} chat)"

    latest_day = max(c.modified_dt.date() for c in candidates)
    latest_day_chats = [c for c in candidates if c.modified_dt.date() == latest_day]
    chosen = latest_day_chats[:max_count] if max_count > 0 else latest_day_chats
    return chosen, f"fallback hari terakhir ada chat closed: {latest_day.isoformat()} ({len(chosen)} chat)"


# ----------------------------- Watch & TUI -----------------------------


def run_watch_loop(reload_fn, state_path: str, interval_sec: float) -> int:
    print(f"[WATCH] Memantau session AGY / Codex / Claude Code setiap {interval_sec:.1f}s -> {state_path}")
    print("Tekan Ctrl+C untuk berhenti.")
    try:
        first = True
        while True:
            all_chats, _src = reload_fn()
            state, newly_closed = sync_session_state(all_chats, state_path, persist=True)
            ts = datetime.now().strftime("%H:%M:%S")
            open_cnt = len(state.get("last_open", []))
            closed_cnt = len(state.get("recent_closed", []))
            if first:
                print(f"[{ts}] Aktif saat ini: {open_cnt} chat | Tercatat recent-closed: {closed_cnt} chat")
                first = False
            if newly_closed:
                for item in newly_closed:
                    tag = TOOL_TAGS.get(item.get("tool", "agy"), "AGY")
                    print(
                        f"[{ts}] CLOSED [{tag}]: {item['title'][:58]} ({item['id'][:8]}) "
                        f"-> total recent-closed: {closed_cnt}"
                    )
            time.sleep(interval_sec)
    except KeyboardInterrupt:
        print("\n[WATCH] Dihentikan. State terakhir tersimpan di:", state_path)
        return 0


def run_tui(
    all_chats: list[ChatItem],
    source: str,
    initial_mode: str,
    initial_tool: str,
    initial_query: str,
    hide_noise: bool,
    initial_days: int,
    hide_open: bool,
    state_path: str,
    reload_fn,
) -> tuple[list[ChatItem], str] | None:
    selected_uids: set[str] = set()
    mode_idx = LAUNCH_MODES.index(normalize_mode(initial_mode))
    tool_idx = TOOL_CHOICES.index(initial_tool) if initial_tool in TOOL_CHOICES else 0
    day_idx = DAY_FILTERS.index(initial_days) if initial_days in DAY_FILTERS else 0
    custom_days = initial_days if initial_days not in DAY_FILTERS else 0
    query = initial_query
    searching = False
    cursor = 0
    scroll = 0
    flash_msg = ""

    sys.stdout.write(ANSI_HIDE_CURSOR)
    sys.stdout.flush()
    try:
        while True:
            active_days = custom_days if custom_days > 0 else DAY_FILTERS[day_idx]
            active_tool = TOOL_CHOICES[tool_idx]
            visible = filter_chats(
                all_chats,
                query=query,
                hide_noise=hide_noise,
                days=active_days,
                hide_open=hide_open,
                tool=active_tool,
            )
            term_size = shutil.get_terminal_size((125, 30))
            width = max(78, term_size.columns)
            height = max(14, term_size.lines)
            list_rows = max(5, height - 8)

            if visible:
                cursor = max(0, min(cursor, len(visible) - 1))
                if cursor < scroll:
                    scroll = cursor
                elif cursor >= scroll + list_rows:
                    scroll = cursor - list_rows + 1
            else:
                cursor = 0
                scroll = 0

            mode = LAUNCH_MODES[mode_idx]
            day_label = "ALL" if active_days == 0 else ("TODAY" if active_days == 1 else f"{active_days}D")
            open_label = "hidden" if hide_open else "shown"
            noise_label = "hidden" if hide_noise else "shown"

            lines: list[str] = []
            lines.append(
                f"{ANSI_BOLD}{ANSI_CYAN}AI TUI Resumer (AGY / Codex / Claude Code){ANSI_RESET}  "
                f"{ANSI_DIM}(src: {source} | total: {len(all_chats)} | shown: {len(visible)}){ANSI_RESET}"
            )
            lines.append(
                f"Tool: {ANSI_CYAN}{ANSI_BOLD}{active_tool.upper()}{ANSI_RESET} | "
                f"Mode: {ANSI_GREEN}{ANSI_BOLD}{mode}{ANSI_RESET} | "
                f"Sel: {ANSI_YELLOW}{ANSI_BOLD}{len(selected_uids)}{ANSI_RESET} | "
                f"Day: {ANSI_MAGENTA}{day_label}{ANSI_RESET} | "
                f"Open: {open_label} | Noise: {noise_label} | "
                f"Filter: {ANSI_CYAN}{query or '-'}{ANSI_RESET}"
                + (f" {ANSI_REVERSE} SEARCH {ANSI_RESET}" if searching else "")
            )
            lines.append("-" * min(width - 1, 145))
            header = f"  {'SEL':<3} {'NO':>3}  {'TOOL':<6}  {'MODIFIED':<16}  {'WS':<12}  {'ST':<4}  {'ID':<8}  TITLE"
            lines.append(f"{ANSI_BOLD}{truncate_text(header, width - 1)}{ANSI_RESET}")

            if not visible:
                lines.append("  (Tidak ada chat yang cocok dengan filter saat ini)")
            else:
                fixed_prefix = 67
                title_width = max(16, width - fixed_prefix - 2)
                for i in range(scroll, min(len(visible), scroll + list_rows)):
                    item = visible[i]
                    mark = "[x]" if item.uid in selected_uids else "[ ]"
                    ws = truncate_text(item.workspace_label, 12)
                    title = truncate_text(item.title, title_width)
                    row = (
                        f"  {mark} {i + 1:>3}  {item.tool_tag:<6}  {item.modified_str:<16}  "
                        f"{ws:<12}  {item.state_tag:<4}  {item.conv_id[:8]}  {title}"
                    )
                    row = truncate_text(row, width - 1)
                    if i == cursor:
                        lines.append(f"{ANSI_REVERSE}{row.ljust(min(width - 1, len(row) + 1))}{ANSI_RESET}")
                    elif item.uid in selected_uids:
                        lines.append(f"{ANSI_GREEN}{row}{ANSI_RESET}")
                    elif item.is_open:
                        lines.append(f"{ANSI_DIM}{row}{ANSI_RESET}")
                    else:
                        lines.append(row)

            while len(lines) < list_rows + 4:
                lines.append("")

            lines.append("-" * min(width - 1, 145))
            if searching:
                lines.append("Search: ketik kata kunci | Backspace hapus | Enter selesai | Esc reset filter")
            else:
                lines.append(
                    "Up/Down gerak | Space pilih | Enter run | t tool | m mode | d hari | o hide-open | s snap | / cari | a all | c clear | h noise | r reload | q quit"
                )
            footer = flash_msg or (
                f"[{visible[cursor].tool_tag}] CWD: {visible[cursor].workspace or '(default home)'}"
                + (f" | Closed at: {visible[cursor].closed_at}" if visible[cursor].closed_at else "")
                if visible
                else ""
            )
            lines.append(f"{ANSI_DIM}{truncate_text(footer, width - 1)}{ANSI_RESET}")

            sys.stdout.write(ANSI_CLEAR + "\n".join(lines))
            sys.stdout.flush()
            flash_msg = ""

            ch = msvcrt.getwch()
            if ch == "\x03":
                return None

            if searching:
                if ch in ("\r", "\n"):
                    searching = False
                elif ch == "\x1b":
                    query = ""
                    searching = False
                    cursor = 0
                elif ch == "\x08":
                    query = query[:-1]
                    cursor = 0
                elif ch in ("\x00", "\xe0"):
                    msvcrt.getwch()
                elif ch.isprintable():
                    query += ch
                    cursor = 0
                continue

            if ch in ("\x00", "\xe0"):
                ext = msvcrt.getwch()
                if ext == "H" and visible:
                    cursor = (cursor - 1) % len(visible)
                elif ext == "P" and visible:
                    cursor = (cursor + 1) % len(visible)
                elif ext == "I" and visible:
                    cursor = max(0, cursor - list_rows)
                elif ext == "Q" and visible:
                    cursor = min(len(visible) - 1, cursor + list_rows)
                elif ext == "G" and visible:
                    cursor = 0
                elif ext == "O" and visible:
                    cursor = len(visible) - 1
            elif ch in ("q", "Q", "\x1b"):
                return None
            elif ch == "k" and visible:
                cursor = (cursor - 1) % len(visible)
            elif ch == "j" and visible:
                cursor = (cursor + 1) % len(visible)
            elif ch == " " and visible:
                uid = visible[cursor].uid
                if uid in selected_uids:
                    selected_uids.remove(uid)
                else:
                    selected_uids.add(uid)
            elif ch in ("a", "A") and visible:
                vis_uids = {c.uid for c in visible}
                if vis_uids.issubset(selected_uids):
                    selected_uids.difference_update(vis_uids)
                else:
                    selected_uids.update(vis_uids)
            elif ch in ("c", "C"):
                selected_uids.clear()
            elif ch in ("t", "T"):
                tool_idx = (tool_idx + 1) % len(TOOL_CHOICES)
                cursor = 0
            elif ch in ("m", "M"):
                mode_idx = (mode_idx + 1) % len(LAUNCH_MODES)
            elif ch in ("d", "D"):
                custom_days = 0
                day_idx = (day_idx + 1) % len(DAY_FILTERS)
                cursor = 0
            elif ch in ("o", "O"):
                hide_open = not hide_open
                cursor = 0
            elif ch in ("h", "H"):
                hide_noise = not hide_noise
                cursor = 0
            elif ch in ("s", "S"):
                st, _ = sync_session_state(all_chats, state_path, persist=True)
                flash_msg = f"Snapshot tersimpan: {len(st['last_open'])} OPEN, {len(st['recent_closed'])} recent-closed."
            elif ch == "/":
                searching = True
            elif ch in ("r", "R"):
                all_chats, source = reload_fn()
                sync_session_state(all_chats, state_path, persist=True)
                flash_msg = "Daftar chat diperbarui."
            elif ch in ("\r", "\n"):
                if selected_uids:
                    ordered = [c for c in all_chats if c.uid in selected_uids]
                    return ordered, LAUNCH_MODES[mode_idx]
                if visible:
                    return [visible[cursor]], LAUNCH_MODES[mode_idx]
    finally:
        sys.stdout.write(ANSI_SHOW_CURSOR + ANSI_RESET + "\n")
        sys.stdout.flush()


def print_chat_list(chats: list[ChatItem]) -> None:
    if not chats:
        print("Tidak ada chat ditemukan.")
        return
    print(f"{'NO':>3}  {'TOOL':<6}  {'MODIFIED':<16}  {'WS':<14}  {'ST':<4}  {'ID':<36}  TITLE")
    print("-" * 124)
    for idx, c in enumerate(chats, 1):
        print(
            f"{idx:>3}  {c.tool_tag:<6}  {c.modified_str:<16}  {truncate_text(c.workspace_label, 14):<14}  "
            f"{c.state_tag:<4}  {c.conv_id}  {truncate_text(c.title, 52)}"
        )


def resolve_ids(all_chats: list[ChatItem], targets: list[str]) -> list[ChatItem]:
    resolved: list[ChatItem] = []
    seen: set[str] = set()
    for target in targets:
        raw = target.strip().lower()
        tool_pref = ""
        if ":" in raw:
            t_part, id_part = raw.split(":", 1)
            if t_part in TOOLS:
                tool_pref, raw = t_part, id_part
        matches = [
            c
            for c in all_chats
            if c.conv_id.lower().startswith(raw) and (not tool_pref or c.tool == tool_pref)
        ]
        if len(matches) == 1:
            if matches[0].uid not in seen:
                resolved.append(matches[0])
                seen.add(matches[0].uid)
        elif len(matches) > 1:
            raise SystemExit(
                f"ID prefix '{target}' cocok dengan {len(matches)} chat; gunakan prefix lebih panjang atau format tool:id."
            )
        else:
            raise SystemExit(f"ID chat '{target}' tidak ditemukan.")
    return resolved


def parse_exact_date(raw: str) -> date:
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise SystemExit(f"Format --date tidak valid '{raw}', gunakan YYYY-MM-DD (mis. 2026-12-29).") from exc


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Resume recent chats untuk AGY, Codex CLI, dan Claude Code dalam multi-terminal."
    )
    p.add_argument(
        "--tool",
        choices=TOOL_CHOICES,
        default="all",
        help="Filter tool: all (default), agy, codex, claude",
    )
    p.add_argument(
        "--mode",
        choices=(*LAUNCH_MODES, *LEGACY_MODE_MAP.keys()),
        default="wt-tabs",
        help="Mode terminal: wt-tabs (default), wt-windows, wt-panes, console-windows",
    )
    p.add_argument("--auto", action="store_true", help="Auto-resume recent-closed snapshot (fallback otomatis ke hari terakhir)")
    p.add_argument("--today", action="store_true", help="Langsung resume semua chat closed hari ini")
    p.add_argument("--yesterday", action="store_true", help="Langsung resume semua chat closed kemarin")
    p.add_argument("--days", type=int, default=0, help="Resume chat N hari terakhir (1=hari ini, 2=hari ini+kemarin)")
    p.add_argument("--date", default="", help="Resume chat pada tanggal tertentu (YYYY-MM-DD)")
    p.add_argument("--save-session", action="store_true", help="Simpan snapshot chat OPEN saat ini lalu keluar")
    p.add_argument("--watch", action="store_true", help="Pantau session terus-menerus agar chat yang ditutup tercatat")
    p.add_argument("--watch-interval", type=float, default=3.0, help="Interval polling --watch dalam detik (default 3.0)")
    p.add_argument("--top", type=int, default=0, help="Langsung resume N chat terbaru tanpa TUI")
    p.add_argument("--max", type=int, default=DEFAULT_BATCH_MAX, help=f"Batas maksimal chat batch (default {DEFAULT_BATCH_MAX}, 0=tanpa batas)")
    p.add_argument("--ids", nargs="+", help="Langsung resume daftar ID (full/prefix atau tool:prefix)")
    p.add_argument("--list", action="store_true", help="Tampilkan daftar recent chat lalu keluar")
    p.add_argument("-s", "--search", default="", help="Filter kata kunci (tool, judul, workspace, ID)")
    p.add_argument("--limit", type=int, default=60, help="Jumlah maksimal chat ditampilkan pada --list / TUI (0 = semua)")
    p.add_argument("--include-open", action="store_true", help="Ikutkan juga chat yang saat ini sudah OPEN")
    p.add_argument("--show-noise", action="store_true", help="Tampilkan juga chat kosong/'/'")
    p.add_argument("--include-subagents", action="store_true", help="Sertakan chat subagent")
    p.add_argument("--include-ide", action="store_true", help="Sertakan chat AGY dari app_data_dir non-CLI")
    p.add_argument("--agy-args", default="", help="Flag tambahan untuk AGY (divalidasi allowlist)")
    p.add_argument("--codex-args", default="", help="Flag tambahan untuk Codex (divalidasi allowlist)")
    p.add_argument("--claude-args", default="", help="Flag tambahan untuk Claude Code (divalidasi allowlist)")
    p.add_argument("--stagger-ms", type=int, default=350, help="Jeda antar terminal (ms) saat multi-launch")
    p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="Override path conversation_summaries.db (AGY)")
    p.add_argument("--codex-dir", default=CODEX_DATA_DIR, help="Override folder data Codex (~/.codex)")
    p.add_argument("--claude-dir", default=CLAUDE_DATA_DIR, help="Override folder data Claude Code (~/.claude)")
    p.add_argument("--state-path", default=DEFAULT_STATE_PATH, help="Override path session_state.json")
    p.add_argument("--dry-run", action="store_true", help="Cetak perintah launch tanpa membuka terminal")
    return p.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    enable_windows_ansi()
    migrate_legacy_state_if_needed()
    args = parse_args()

    tool_extra_args: dict[str, list[str]] = {}
    for tool_name, raw in (("agy", args.agy_args), ("codex", args.codex_args), ("claude", args.claude_args)):
        try:
            toks, warns = validate_tool_args(tool_name, raw)
            tool_extra_args[tool_name] = toks
            if warns:
                print(f"Peringatan [{tool_name.upper()}]: flag berisiko tinggi aktif: {', '.join(warns)}")
        except ValueError as exc:
            print(f"Error validasi --{tool_name}-args: {exc}", file=sys.stderr)
            return 2

    tool_exes = discover_tool_executables()

    def reload_fn() -> tuple[list[ChatItem], str]:
        return load_all_chats(
            tool_filter=args.tool,
            tool_exes=tool_exes,
            agy_db_path=args.db_path,
            codex_dir=args.codex_dir,
            claude_dir=args.claude_dir,
            include_subagents=args.include_subagents,
            include_ide=args.include_ide,
        )

    if args.watch:
        return run_watch_loop(reload_fn, args.state_path, max(0.5, args.watch_interval))

    all_chats, source = reload_fn()
    state, newly_closed = sync_session_state(all_chats, args.state_path, persist=not args.dry_run)
    hide_noise = not args.show_noise
    exact_date = parse_exact_date(args.date) if args.date else (date.today() - timedelta(days=1) if args.yesterday else None)
    effective_days = 1 if args.today else args.days
    mode = normalize_mode(args.mode)

    if args.save_session:
        open_items = state.get("last_open", [])
        closed_items = state.get("recent_closed", [])
        print(f"Snapshot tersimpan ke: {args.state_path}")
        print(f"  Chat OPEN aktif  : {len(open_items)}")
        for i, item in enumerate(open_items, 1):
            tag = TOOL_TAGS.get(item.get("tool", "agy"), "AGY")
            print(f"    {i}. [{tag}] {item['title'][:60]} ({item['id'][:8]})")
        print(f"  Recent-closed    : {len(closed_items)} (baru terdeteksi: {len(newly_closed)})")
        return 0

    if args.list:
        filtered = filter_chats(
            all_chats,
            query=args.search,
            hide_noise=hide_noise,
            days=effective_days,
            exact_date=exact_date,
            hide_open=False,
            tool=args.tool,
        )
        if args.limit > 0:
            filtered = filtered[: args.limit]
        print_chat_list(filtered)
        return 0

    def do_launch(chosen: list[ChatItem], chosen_mode: str) -> int:
        rc, _, _, _ = launch_chats(
            chats=chosen,
            mode=chosen_mode,
            tool_exes=tool_exes,
            tool_extra_args=tool_extra_args,
            stagger_ms=args.stagger_ms,
            dry_run=args.dry_run,
            include_open=args.include_open,
            agy_db_path=args.db_path,
            codex_dir=args.codex_dir,
            claude_dir=args.claude_dir,
        )
        return rc

    if args.auto:
        if "--dangerously-skip-permissions" not in tool_extra_args.get("agy", []):
            tool_extra_args.setdefault("agy", []).append("--dangerously-skip-permissions")
        chosen, reason = select_auto_resume_chats(
            all_chats=all_chats,
            state=state,
            query=args.search,
            hide_noise=hide_noise,
            include_open=args.include_open,
            days_fallback=effective_days,
            max_count=args.max,
            tool=args.tool,
        )
        print(f"[AUTO] Sumber: {reason}")
        return do_launch(chosen, mode)

    if args.today or args.yesterday or args.date or args.days > 0:
        chosen = filter_chats(
            all_chats,
            query=args.search,
            hide_noise=hide_noise,
            days=effective_days,
            exact_date=exact_date,
            hide_open=not args.include_open,
            tool=args.tool,
        )
        if args.max > 0:
            chosen = chosen[: args.max]
        return do_launch(chosen, mode)

    if args.ids:
        return do_launch(resolve_ids(all_chats, args.ids), mode)

    if args.top > 0:
        filtered = filter_chats(
            all_chats,
            query=args.search,
            hide_noise=hide_noise,
            hide_open=not args.include_open,
            tool=args.tool,
        )
        return do_launch(filtered[: args.top], mode)

    if not sys.stdin.isatty():
        filtered = filter_chats(all_chats, args.search, hide_noise, tool=args.tool)
        print_chat_list(filtered[: (args.limit if args.limit > 0 else 20)])
        print("\nTip: gunakan --tool agy|codex|claude|all, --auto, --today, --days N, --top N, atau jalankan di terminal interaktif.")
        return 0

    tui_chats = all_chats[: args.limit] if args.limit > 0 else all_chats

    def tui_reload_fn() -> tuple[list[ChatItem], str]:
        loaded, src = reload_fn()
        return (loaded[: args.limit] if args.limit > 0 else loaded), src

    result = run_tui(
        all_chats=tui_chats,
        source=source,
        initial_mode=mode,
        initial_tool=args.tool,
        initial_query=args.search,
        hide_noise=hide_noise,
        initial_days=effective_days,
        hide_open=not args.include_open,
        state_path=args.state_path,
        reload_fn=tui_reload_fn,
    )
    if not result:
        print("Dibatalkan.")
        return 0

    chosen, chosen_mode = result
    return do_launch(chosen, chosen_mode)


if __name__ == "__main__":
    raise SystemExit(main())
