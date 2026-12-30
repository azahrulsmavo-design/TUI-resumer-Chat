#!/usr/bin/env python3
"""Interactive, auto-resume (recent closed / by-day), & CLI multi-terminal launcher for agy chats."""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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

APP_DATA_DIR = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli")
DEFAULT_DB_PATH = os.path.join(APP_DATA_DIR, "conversation_summaries.db")
STATE_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "agy-resume"
)
DEFAULT_STATE_PATH = os.path.join(STATE_DIR, "session_state.json")

LAUNCH_MODES = ("wt-tabs", "wt-windows", "wt-panes", "console-windows")
LEGACY_MODE_MAP = {"pwsh-windows": "console-windows"}
DAY_FILTERS = (0, 1, 2, 7)  # 0=all, 1=today, 2=2 days, 7=7 days
NOISE_TITLES = {"", "/", "(untitled)"}

# Safety constants
VALID_CONV_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
LOCAL_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:\\")
MAX_JSON_BYTES = 2 * 1024 * 1024  # 2 MB cap for state/config JSON
DEFAULT_BATCH_MAX = 10

# Allowlist of valid agy CLI flags (value_taking vs boolean)
ALLOWED_AGY_VALUE_FLAGS = {
    "--model",
    "--mode",
    "--effort",
    "--agent",
    "--project",
    "--add-dir",
    "--settings",
    "--log-file",
}
ALLOWED_AGY_BOOL_FLAGS = {
    "--sandbox",
    "--server",
    "--no-server",
    "--remote-control",
    "--remote-agent",
    "--dangerously-skip-permissions",
}
DANGEROUS_AGY_FLAGS = {"--dangerously-skip-permissions"}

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
LOCK_ERROR_CODES = {32, 33}  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION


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
    is_open: bool = False
    closed_at: str = ""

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
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def is_valid_conv_id(conv_id: str) -> bool:
    return bool(VALID_CONV_ID_RE.fullmatch((conv_id or "").strip()))


def is_safe_local_dir(path: str) -> bool:
    if not path or "\x00" in path:
        return False
    # Block UNC / network paths (\\server\share) to prevent hangs or NTLM leakage
    if path.startswith("\\\\") or path.startswith("//"):
        return False
    norm = os.path.normpath(path)
    if os.name == "nt" and not LOCAL_DRIVE_PATH_RE.match(norm):
        return False
    return os.path.isdir(norm)


def get_safe_fallback_cwd() -> str:
    home = os.path.expanduser("~")
    if is_safe_local_dir(home):
        return home
    cwd = os.getcwd()
    return cwd if is_safe_local_dir(cwd) else home


def validate_agy_args(raw_args: str | list[str]) -> tuple[list[str], list[str]]:
    """
    Validate extra agy CLI flags against an explicit allowlist.
    Returns (validated_tokens, warnings). Raises ValueError on invalid/unsafe input.
    """
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return [], []
        if any(ch in text for ch in ("\x00", "\r", "\n", ";", "|", "&", "`")):
            raise ValueError("Flag AGY mengandung karakter kontrol/shell terlarang (;, |, &, `, newline).")
        tokens = shlex.split(text)
    else:
        tokens = list(raw_args)

    validated: list[str] = []
    warnings: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if any(ch in tok for ch in ("\x00", "\r", "\n", ";")):
            raise ValueError(f"Token flag tidak aman: {tok!r}")

        # Handle --flag=value form
        if "=" in tok and tok.startswith("--"):
            flag, val = tok.split("=", 1)
            if flag not in ALLOWED_AGY_VALUE_FLAGS:
                raise ValueError(f"Flag tidak dikenal/tidak diizinkan: {flag}")
            if not val:
                raise ValueError(f"Nilai kosong untuk flag: {flag}")
            validated.append(tok)
            i += 1
            continue

        if tok in ALLOWED_AGY_BOOL_FLAGS:
            if tok in DANGEROUS_AGY_FLAGS:
                warnings.append(tok)
            validated.append(tok)
            i += 1
        elif tok in ALLOWED_AGY_VALUE_FLAGS:
            if i + 1 >= len(tokens):
                raise ValueError(f"Flag {tok} membutuhkan nilai.")
            val = tokens[i + 1]
            if any(ch in val for ch in ("\x00", "\r", "\n", ";")):
                raise ValueError(f"Nilai flag {tok} mengandung karakter terlarang.")
            validated.extend([tok, val])
            i += 2
        else:
            raise ValueError(
                f"Flag tidak dikenal/tidak diizinkan: {tok}. "
                f"Diizinkan: {', '.join(sorted(ALLOWED_AGY_VALUE_FLAGS | ALLOWED_AGY_BOOL_FLAGS))}"
            )
    return validated, warnings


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


def get_presence_dir(db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "presence")


def is_chat_currently_open(conv_id: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    if not is_valid_conv_id(conv_id):
        return False
    return is_lock_file_active(os.path.join(get_presence_dir(db_path), f"{conv_id}.lock"))


def parse_timestamp(raw: str) -> datetime:
    text = (raw or "").strip()
    if not text:
        return datetime(1970, 1, 1)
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
        # Reject remote host in file://host/share
        if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
            continue
        path = urllib.parse.unquote(parsed.path)
        path = re.sub(r"^/([A-Za-z]:)", r"\1", path)
        path = os.path.normpath(path)
        if is_safe_local_dir(path):
            return os.path.realpath(path)
    return ""


def normalize_title(title: str, preview: str) -> str:
    text = (title or "").strip() or (preview or "").strip() or "(untitled)"
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    return re.sub(r"\s+", " ", text).strip() or "(untitled)"


def load_chats_from_db(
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
                    is_open=is_lock_file_active(lock_path),
                )
            )
        return items
    finally:
        conn.close()


def load_chats_from_cli(agy_exe: str, db_path: str) -> list[ChatItem]:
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
                title=normalize_title(title, ""),
                modified_dt=dt,
                modified_str=mod_str,
                workspace="",
                status="RUN" if is_open else "idle",
                step_count=0,
                pinned=False,
                is_open=is_open,
            )
        )
    items.sort(key=lambda x: x.modified_dt, reverse=True)
    return items


def load_chats(
    agy_exe: str,
    db_path: str,
    include_subagents: bool,
    include_ide: bool,
) -> tuple[list[ChatItem], str]:
    if os.path.isfile(db_path):
        try:
            return (
                load_chats_from_db(db_path, include_subagents, include_ide),
                "sqlite",
            )
        except Exception:
            pass
    return load_chats_from_cli(agy_exe, db_path), "cli"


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


def load_session_state(state_path: str) -> dict:
    data = safe_read_json(state_path) or {}
    last_open = data.get("last_open")
    recent_closed = data.get("recent_closed")
    return {
        "updated_at": str(data.get("updated_at", "")),
        "last_open": [e for e in last_open if isinstance(e, dict) and is_valid_conv_id(str(e.get("id", "")))]
        if isinstance(last_open, list)
        else [],
        "recent_closed": [e for e in recent_closed if isinstance(e, dict) and is_valid_conv_id(str(e.get("id", "")))]
        if isinstance(recent_closed, list)
        else [],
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
    """Diff live open chats against last snapshot to detect newly closed chats."""
    state = load_session_state(state_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    by_id = {c.conv_id: c for c in all_chats}

    current_open = [c for c in all_chats if c.is_open and not c.is_noise]
    current_open_ids = {c.conv_id for c in current_open}

    prev_open: list[dict] = state.get("last_open", [])
    existing_closed: list[dict] = state.get("recent_closed", [])

    newly_closed: list[dict] = []
    for entry in prev_open:
        cid = entry.get("id", "")
        if cid and cid not in current_open_ids:
            chat = by_id.get(cid)
            if chat and chat.is_noise:
                continue
            newly_closed.append(
                {
                    "id": cid,
                    "title": chat.title if chat else str(entry.get("title", "(untitled)")),
                    "workspace": chat.workspace if chat else str(entry.get("workspace", "")),
                    "closed_at": now_str,
                }
            )

    merged_closed: list[dict] = []
    seen_ids: set[str] = set()
    for entry in [*newly_closed, *existing_closed]:
        cid = entry.get("id", "")
        if not cid or cid in current_open_ids or cid in seen_ids:
            continue
        if cid not in by_id:
            continue
        merged_closed.append(entry)
        seen_ids.add(cid)
        if len(merged_closed) >= 50:
            break

    closed_map = {e["id"]: e.get("closed_at", "") for e in merged_closed}
    for c in all_chats:
        c.closed_at = closed_map.get(c.conv_id, "")

    new_last_open = [
        {
            "id": c.conv_id,
            "title": c.title,
            "workspace": c.workspace,
            "seen_at": now_str,
        }
        for c in current_open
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


def find_safe_executable(name: str, trusted_paths: list[str]) -> str | None:
    """Resolve executable safely: prefer trusted absolute paths, ignore CWD hijacking, require .exe on Windows."""
    for path in trusted_paths:
        if path and os.path.isfile(path) and (os.name != "nt" or path.lower().endswith(".exe")):
            return os.path.abspath(path)

    cwd_norm = os.path.normcase(os.path.abspath(os.getcwd()))
    path_env = os.environ.get("PATH", "")
    # Search PATH directories explicitly, skipping empty/CWD entries to block CWD planting
    safe_dirs = []
    for entry in path_env.split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if not cleaned:
            continue
        if os.path.normcase(os.path.abspath(cleaned)) == cwd_norm:
            continue
        safe_dirs.append(cleaned)

    found = shutil.which(name, path=os.pathsep.join(safe_dirs)) if safe_dirs else None
    if found and (os.name != "nt" or found.lower().endswith(".exe")):
        return os.path.abspath(found)
    return None


def sanitize_tab_title(text: str, max_len: int = 34) -> str:
    cleaned = re.sub(r'[;"\r\n\t\x00-\x1f]+', " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned) or "agy-chat"
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def normalize_mode(mode: str) -> str:
    return LEGACY_MODE_MAP.get(mode, mode)


def launch_chats(
    chats: list[ChatItem],
    mode: str,
    agy_exe: str,
    wt_exe: str | None,
    extra_args: list[str],
    stagger_ms: int,
    dry_run: bool,
    include_open: bool = False,
    db_path: str = DEFAULT_DB_PATH,
) -> tuple[int, list[ChatItem], list[ChatItem]]:
    """
    Safely launch agy --resume directly (NO PowerShell, NO -EncodedCommand).
    Re-checks live lock state before launch to prevent duplicate active terminals.
    Returns (exit_code, launched_chats, skipped_open_chats).
    """
    mode = normalize_mode(mode)
    if not chats:
        print("Tidak ada chat yang dipilih.")
        return 1, [], []

    # Validate IDs, deduplicate, and re-verify live lock state right before launch
    valid_chats: list[ChatItem] = []
    skipped_open: list[ChatItem] = []
    seen_ids: set[str] = set()
    for chat in chats:
        if chat.conv_id in seen_ids or not is_valid_conv_id(chat.conv_id):
            continue
        seen_ids.add(chat.conv_id)
        if not include_open and is_chat_currently_open(chat.conv_id, db_path):
            skipped_open.append(chat)
            continue
        valid_chats.append(chat)

    if skipped_open:
        print(f"Info: {len(skipped_open)} chat dilewati karena terdeteksi sedang OPEN di terminal lain.")

    if not valid_chats:
        print("Tidak ada chat tersisa untuk diluncurkan (semua sudah OPEN atau tidak valid).")
        return 1, [], skipped_open

    if mode.startswith("wt-") and not wt_exe:
        print("wt.exe tidak ditemukan, otomatis beralih ke mode console-windows.")
        mode = "console-windows"

    fallback_cwd = get_safe_fallback_cwd()
    win_name = f"agy-resume-{os.getpid()}-{int(time.time())}"
    launch_plan: list[tuple[ChatItem, str, list[str], float]] = []

    for idx, chat in enumerate(valid_chats):
        cwd = chat.workspace if is_safe_local_dir(chat.workspace) else fallback_cwd
        title = sanitize_tab_title(chat.title)
        agy_cmd = [agy_exe, "--resume", chat.conv_id, *extra_args]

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
                *agy_cmd,
            ]
            # Wait slightly longer after the first tab so WT registers the named window cleanly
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
                    *agy_cmd,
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
                    *agy_cmd,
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
                *agy_cmd,
            ]
            delay_s = stagger_ms / 1000.0 if idx > 0 else 0.0
        else:  # console-windows (direct agy.exe console, zero PowerShell)
            argv = agy_cmd
            delay_s = stagger_ms / 1000.0 if idx > 0 else 0.0

        launch_plan.append((chat, cwd, argv, delay_s))

    if dry_run:
        print(f"[DRY-RUN] Mode: {mode} | Total chat: {len(valid_chats)} | Skipped OPEN: {len(skipped_open)}")
        for idx, (chat, cwd, argv, delay_s) in enumerate(launch_plan, 1):
            print(f"[{idx}] (delay={delay_s:.2f}s | cwd={cwd}) {subprocess.list2cmdline(argv)}")
        return 0, valid_chats, skipped_open

    for chat, cwd, argv, delay_s in launch_plan:
        if delay_s > 0:
            time.sleep(delay_s)
        kwargs: dict[str, object] = {"cwd": cwd}
        if mode == "console-windows" and os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        subprocess.Popen(argv, **kwargs)  # type: ignore[arg-type]

    print(f"Berhasil menjalankan {len(valid_chats)} terminal (mode: {mode}):")
    for idx, (chat, cwd, _argv, _delay) in enumerate(launch_plan, 1):
        print(f"  {idx}. [{chat.modified_str}] {chat.title[:68]} ({chat.conv_id[:8]}) -> {cwd}")
    return 0, valid_chats, skipped_open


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
) -> list[ChatItem]:
    q = query.strip().lower()
    today = date.today()
    min_date = today - timedelta(days=days - 1) if days > 0 else None
    result = []
    for c in chats:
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
            hay = f"{c.title} {c.workspace} {c.conv_id} {c.modified_str}".lower()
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
) -> tuple[list[ChatItem], str]:
    """
    Priority:
    1) Tracked recent_closed chats from session_state.json (not currently open).
    2) Closed chats matching --days N (if explicitly > 0).
    3) Closed chats from today; if none today, automatically the most recent day with closed chats.
    """
    by_id = {c.conv_id: c for c in all_chats}
    q = query.strip().lower()

    def matches_query(c: ChatItem) -> bool:
        if hide_noise and c.is_noise:
            return False
        if not include_open and c.is_open:
            return False
        if q:
            hay = f"{c.title} {c.workspace} {c.conv_id} {c.modified_str}".lower()
            return q in hay
        return True

    recent_closed_entries = state.get("recent_closed", [])
    closed_chats: list[ChatItem] = []
    for entry in recent_closed_entries:
        c = by_id.get(entry.get("id", ""))
        if c and matches_query(c):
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
        )
        if max_count > 0:
            day_chats = day_chats[:max_count]
        return day_chats, f"fallback {days_fallback} hari terakhir ({len(day_chats)} chat)"

    candidates = [c for c in all_chats if matches_query(c)]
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


def run_watch_loop(reload_fn, state_path: str, interval_sec: float) -> int:
    print(f"[WATCH] Memantau session agy setiap {interval_sec:.1f}s -> {state_path}")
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
                    print(
                        f"[{ts}] CLOSED terdeteksi: {item['title'][:60]} ({item['id'][:8]}) "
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
    initial_query: str,
    hide_noise: bool,
    initial_days: int,
    hide_open: bool,
    state_path: str,
    reload_fn,
) -> tuple[list[ChatItem], str] | None:
    selected_ids: set[str] = set()
    mode_idx = LAUNCH_MODES.index(normalize_mode(initial_mode))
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
            visible = filter_chats(
                all_chats,
                query=query,
                hide_noise=hide_noise,
                days=active_days,
                hide_open=hide_open,
            )
            term_size = shutil.get_terminal_size((120, 30))
            width = max(70, term_size.columns)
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
                f"{ANSI_BOLD}{ANSI_CYAN}AGY Multi-Terminal Chat Resumer{ANSI_RESET}  "
                f"{ANSI_DIM}(source: {source} | total: {len(all_chats)} | shown: {len(visible)}){ANSI_RESET}"
            )
            lines.append(
                f"Mode: {ANSI_GREEN}{ANSI_BOLD}{mode}{ANSI_RESET} | "
                f"Sel: {ANSI_YELLOW}{ANSI_BOLD}{len(selected_ids)}{ANSI_RESET} | "
                f"Day: {ANSI_MAGENTA}{day_label}{ANSI_RESET} | "
                f"Open: {open_label} | Noise: {noise_label} | "
                f"Filter: {ANSI_CYAN}{query or '-'}{ANSI_RESET}"
                + (f" {ANSI_REVERSE} SEARCH {ANSI_RESET}" if searching else "")
            )
            lines.append("-" * min(width - 1, 140))
            header = f"  {'SEL':<3} {'NO':>3}  {'MODIFIED':<16}  {'WS':<12}  {'ST':<4}  {'ID':<8}  TITLE"
            lines.append(f"{ANSI_BOLD}{truncate_text(header, width - 1)}{ANSI_RESET}")

            if not visible:
                lines.append("  (Tidak ada chat yang cocok dengan filter saat ini)")
            else:
                fixed_prefix = 59
                title_width = max(16, width - fixed_prefix - 2)
                for i in range(scroll, min(len(visible), scroll + list_rows)):
                    item = visible[i]
                    mark = "[x]" if item.conv_id in selected_ids else "[ ]"
                    ws = truncate_text(item.workspace_label, 12)
                    title = truncate_text(item.title, title_width)
                    row = (
                        f"  {mark} {i + 1:>3}  {item.modified_str:<16}  "
                        f"{ws:<12}  {item.state_tag:<4}  {item.conv_id[:8]}  {title}"
                    )
                    row = truncate_text(row, width - 1)
                    if i == cursor:
                        lines.append(f"{ANSI_REVERSE}{row.ljust(min(width - 1, len(row) + 1))}{ANSI_RESET}")
                    elif item.conv_id in selected_ids:
                        lines.append(f"{ANSI_GREEN}{row}{ANSI_RESET}")
                    elif item.is_open:
                        lines.append(f"{ANSI_DIM}{row}{ANSI_RESET}")
                    else:
                        lines.append(row)

            while len(lines) < list_rows + 4:
                lines.append("")

            lines.append("-" * min(width - 1, 140))
            if searching:
                lines.append("Search: ketik kata kunci | Backspace hapus | Enter selesai | Esc reset filter")
            else:
                lines.append(
                    "Up/Down gerak | Space pilih | Enter run | m mode | d hari | o hide-open | s save-snap | / cari | a all | c clear | h noise | r reload | q quit"
                )
            footer = flash_msg or (
                f"CWD kursor: {visible[cursor].workspace or '(default home)'}"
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
                cid = visible[cursor].conv_id
                if cid in selected_ids:
                    selected_ids.remove(cid)
                else:
                    selected_ids.add(cid)
            elif ch in ("a", "A") and visible:
                vis_ids = {c.conv_id for c in visible}
                if vis_ids.issubset(selected_ids):
                    selected_ids.difference_update(vis_ids)
                else:
                    selected_ids.update(vis_ids)
            elif ch in ("c", "C"):
                selected_ids.clear()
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
                if selected_ids:
                    ordered = [c for c in all_chats if c.conv_id in selected_ids]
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
    print(f"{'NO':>3}  {'MODIFIED':<16}  {'WS':<14}  {'ST':<4}  {'ID':<36}  TITLE")
    print("-" * 115)
    for idx, c in enumerate(chats, 1):
        print(
            f"{idx:>3}  {c.modified_str:<16}  {truncate_text(c.workspace_label, 14):<14}  "
            f"{c.state_tag:<4}  {c.conv_id}  {truncate_text(c.title, 55)}"
        )


def resolve_ids(all_chats: list[ChatItem], targets: list[str]) -> list[ChatItem]:
    resolved: list[ChatItem] = []
    seen: set[str] = set()
    for target in targets:
        t = target.strip().lower()
        matches = [c for c in all_chats if c.conv_id.lower().startswith(t)]
        if len(matches) == 1:
            if matches[0].conv_id not in seen:
                resolved.append(matches[0])
                seen.add(matches[0].conv_id)
        elif len(matches) > 1:
            raise SystemExit(f"ID prefix '{target}' cocok dengan {len(matches)} chat; gunakan prefix lebih panjang.")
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
        description="Resume recent Antigravity (agy) chats (auto recent-closed / per hari / multi-terminal)."
    )
    p.add_argument(
        "--mode",
        choices=(*LAUNCH_MODES, *LEGACY_MODE_MAP.keys()),
        default="wt-tabs",
        help="Mode terminal: wt-tabs (default), wt-windows, wt-panes, console-windows",
    )
    p.add_argument(
        "--auto",
        action="store_true",
        help="Auto-resume chat recent-closed dari snapshot; jika kosong, otomatis fallback ke chat closed hari ini / hari terakhir",
    )
    p.add_argument("--today", action="store_true", help="Langsung resume semua chat closed hari ini")
    p.add_argument("--yesterday", action="store_true", help="Langsung resume semua chat closed kemarin")
    p.add_argument("--days", type=int, default=0, help="Filter / langsung resume chat N hari terakhir (1=hari ini, 2=hari ini+kemarin)")
    p.add_argument("--date", default="", help="Langsung resume chat pada tanggal tertentu (YYYY-MM-DD)")
    p.add_argument("--save-session", action="store_true", help="Simpan snapshot chat yang sedang OPEN sekarang lalu keluar")
    p.add_argument("--watch", action="store_true", help="Pantau proses agy terus-menerus agar chat yang ditutup tercatat sebagai recent-closed")
    p.add_argument("--watch-interval", type=float, default=3.0, help="Interval polling --watch dalam detik (default 3.0)")
    p.add_argument("--top", type=int, default=0, help="Langsung resume N chat terbaru tanpa TUI")
    p.add_argument(
        "--max",
        type=int,
        default=DEFAULT_BATCH_MAX,
        help=f"Batas maksimal chat per launch otomatis/per-hari untuk mencegah beban berlebih (default {DEFAULT_BATCH_MAX}, 0=tanpa batas)",
    )
    p.add_argument("--ids", nargs="+", help="Langsung resume daftar conversation ID (full atau prefix)")
    p.add_argument("--list", action="store_true", help="Tampilkan daftar recent chat lalu keluar")
    p.add_argument("-s", "--search", default="", help="Filter kata kunci (judul, workspace, ID)")
    p.add_argument("--limit", type=int, default=60, help="Jumlah maksimal chat ditampilkan pada --list / TUI (0 = semua)")
    p.add_argument("--include-open", action="store_true", help="Ikutkan juga chat yang saat ini sudah OPEN di terminal lain")
    p.add_argument("--show-noise", action="store_true", help="Tampilkan juga chat kosong/'/'")
    p.add_argument("--include-subagents", action="store_true", help="Sertakan chat subagent (non-top-level)")
    p.add_argument("--include-ide", action="store_true", help="Sertakan chat dari app_data_dir non-CLI")
    p.add_argument("--agy-args", default="", help="Argumen tambahan untuk agy (divalidasi allowlist)")
    p.add_argument("--stagger-ms", type=int, default=350, help="Jeda antar terminal (ms) saat multi-launch")
    p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="Override path conversation_summaries.db")
    p.add_argument("--state-path", default=DEFAULT_STATE_PATH, help="Override path session_state.json")
    p.add_argument("--dry-run", action="store_true", help="Cetak perintah launch tanpa membuka terminal")
    return p.parse_args()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    enable_windows_ansi()
    args = parse_args()

    try:
        extra_args, flag_warnings = validate_agy_args(args.agy_args)
    except ValueError as exc:
        print(f"Error validasi --agy-args: {exc}", file=sys.stderr)
        return 2

    if flag_warnings:
        print(f"Peringatan: flag berisiko tinggi aktif: {', '.join(flag_warnings)}")

    agy_exe = find_safe_executable(
        "agy",
        [os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")],
    )
    if not agy_exe:
        print("Error: agy.exe tidak ditemukan di %LOCALAPPDATA%\\agy\\bin maupun PATH.", file=sys.stderr)
        return 1

    wt_exe = find_safe_executable(
        "wt",
        [os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "wt.exe")],
    )

    def reload_fn() -> tuple[list[ChatItem], str]:
        return load_chats(
            agy_exe=agy_exe,
            db_path=args.db_path,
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
            print(f"    {i}. {item['title'][:65]} ({item['id'][:8]})")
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
        )
        if args.limit > 0:
            filtered = filtered[: args.limit]
        print_chat_list(filtered)
        return 0

    if args.auto:
        chosen, reason = select_auto_resume_chats(
            all_chats=all_chats,
            state=state,
            query=args.search,
            hide_noise=hide_noise,
            include_open=args.include_open,
            days_fallback=effective_days,
            max_count=args.max,
        )
        print(f"[AUTO] Sumber: {reason}")
        rc, _, _ = launch_chats(
            chosen, mode, agy_exe, wt_exe, extra_args, args.stagger_ms, args.dry_run, args.include_open, args.db_path
        )
        return rc

    if args.today or args.yesterday or args.date or args.days > 0:
        chosen = filter_chats(
            all_chats,
            query=args.search,
            hide_noise=hide_noise,
            days=effective_days,
            exact_date=exact_date,
            hide_open=not args.include_open,
        )
        if args.max > 0:
            chosen = chosen[: args.max]
        rc, _, _ = launch_chats(
            chosen, mode, agy_exe, wt_exe, extra_args, args.stagger_ms, args.dry_run, args.include_open, args.db_path
        )
        return rc

    if args.ids:
        chosen = resolve_ids(all_chats, args.ids)
        rc, _, _ = launch_chats(
            chosen, mode, agy_exe, wt_exe, extra_args, args.stagger_ms, args.dry_run, args.include_open, args.db_path
        )
        return rc

    if args.top > 0:
        filtered = filter_chats(
            all_chats,
            query=args.search,
            hide_noise=hide_noise,
            hide_open=not args.include_open,
        )
        chosen = filtered[: args.top]
        rc, _, _ = launch_chats(
            chosen, mode, agy_exe, wt_exe, extra_args, args.stagger_ms, args.dry_run, args.include_open, args.db_path
        )
        return rc

    if not sys.stdin.isatty():
        filtered = filter_chats(all_chats, args.search, hide_noise)
        print_chat_list(filtered[: (args.limit if args.limit > 0 else 20)])
        print("\nTip: gunakan --auto, --today, --yesterday, --days N, --date YYYY-MM-DD, --top N, atau jalankan di terminal interaktif.")
        return 0

    tui_chats = all_chats[: args.limit] if args.limit > 0 else all_chats

    def tui_reload_fn() -> tuple[list[ChatItem], str]:
        loaded, src = reload_fn()
        return (loaded[: args.limit] if args.limit > 0 else loaded), src

    result = run_tui(
        all_chats=tui_chats,
        source=source,
        initial_mode=mode,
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
    rc, _, _ = launch_chats(
        chosen, chosen_mode, agy_exe, wt_exe, extra_args, args.stagger_ms, args.dry_run, args.include_open, args.db_path
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
