#!/usr/bin/env python3
"""Simple, hardened desktop GUI for AI TUI Resumer (AGY / Codex / Claude Code)."""

from __future__ import annotations

from datetime import date, timedelta
import json
import os
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk

import ai_tui_resumer as core

CONFIG_PATH = os.path.join(core.STATE_DIR, "ui_config.json")
WARN_CONFIRM_THRESHOLD = 5
HARD_BATCH_LIMIT = 20

TOOL_OPTIONS = [
    ("Semua Tool", "all"),
    ("AGY", "agy"),
    ("Codex", "codex"),
    ("Claude Code", "claude"),
]

DAY_OPTIONS = [
    ("Semua Hari", "all"),
    ("Hari Ini", "today"),
    ("Kemarin", "yesterday"),
    ("2 Hari Terakhir", "2d"),
    ("7 Hari Terakhir", "7d"),
]


def load_ui_config() -> dict:
    defaults = {
        "tool_filter": "Semua Tool",
        "mode": "wt-tabs",
        "day_filter": "Semua Hari",
        "hide_open": True,
        "hide_noise": True,
        "agy_args": "--dangerously-skip-permissions",
        "codex_args": "",
        "claude_args": "",
    }
    data = core.safe_read_json(CONFIG_PATH)
    if not data:
        return defaults
    valid_tools = {lbl for lbl, _ in TOOL_OPTIONS}
    valid_days = {lbl for lbl, _ in DAY_OPTIONS}
    if data.get("tool_filter") in valid_tools:
        defaults["tool_filter"] = data["tool_filter"]
    mode = core.normalize_mode(str(data.get("mode", defaults["mode"])))
    if mode in core.LAUNCH_MODES:
        defaults["mode"] = mode
    if data.get("day_filter") in valid_days:
        defaults["day_filter"] = data["day_filter"]
    if isinstance(data.get("hide_open"), bool):
        defaults["hide_open"] = data["hide_open"]
    if isinstance(data.get("hide_noise"), bool):
        defaults["hide_noise"] = data["hide_noise"]
    for key in ("agy_args", "codex_args", "claude_args"):
        if isinstance(data.get(key), str):
            defaults[key] = data[key]
    return defaults


def save_ui_config(cfg: dict) -> None:
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp_path = f"{CONFIG_PATH}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, CONFIG_PATH)
    except Exception:
        pass


class AiTuiResumerApp:
    def __init__(self, root: tk.Tk) -> None:
        core.migrate_legacy_state_if_needed()
        self.root = root
        self.root.title("AI TUI Resumer (AGY / Codex / Claude Code)")
        self.root.geometry("1040x610")
        self.root.minsize(920, 480)
        self.root.configure(bg="#F8FAFC")
        self._set_window_icon()

        self.tool_exes = core.discover_tool_executables()
        self.cfg = load_ui_config()
        self.all_chats: list[core.ChatItem] = []
        self.visible_chats: list[core.ChatItem] = []
        self.selected_uids: set[str] = set()
        self.state: dict = {"last_open": [], "recent_closed": []}
        self.source: str = "-"
        self.launching: bool = False
        self._syncing_flag_box: bool = False

        self.tool_args_store: dict[str, str] = {
            "agy": str(self.cfg["agy_args"]),
            "codex": str(self.cfg["codex_args"]),
            "claude": str(self.cfg["claude_args"]),
        }

        self.tool_var = tk.StringVar(value=self.cfg["tool_filter"])
        self.search_var = tk.StringVar()
        self.day_var = tk.StringVar(value=self.cfg["day_filter"])
        self.mode_var = tk.StringVar(value=self.cfg["mode"])
        self.hide_open_var = tk.BooleanVar(value=bool(self.cfg["hide_open"]))
        self.hide_noise_var = tk.BooleanVar(value=bool(self.cfg["hide_noise"]))
        self.flag_target_var = tk.StringVar(value="AGY")
        self.flag_entry_var = tk.StringVar(value=self.tool_args_store["agy"])
        self.status_var = tk.StringVar(value="Memuat daftar chat AGY / Codex / Claude Code...")

        self._setup_style()
        self._build_ui()
        self._center_window()

        self.tool_var.trace_add("write", lambda *_: self._on_tool_change())
        self.search_var.trace_add("write", lambda *_: self._render_table())
        self.day_var.trace_add("write", lambda *_: self._on_filter_change())
        self.mode_var.trace_add("write", lambda *_: self._persist_config())
        self.hide_open_var.trace_add("write", lambda *_: self._on_filter_change())
        self.hide_noise_var.trace_add("write", lambda *_: self._on_filter_change())
        self.flag_target_var.trace_add("write", lambda *_: self._on_flag_target_change())
        self.flag_entry_var.trace_add("write", lambda *_: self._on_flag_text_change())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._sync_flag_target_with_filter()
        self.reload_data()
        self.root.after(5000, self._periodic_sync)

    def _set_window_icon(self) -> None:
        base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ico_path = os.path.join(base_dir, "ai_tui_resumer.ico")
        if os.path.isfile(ico_path):
            try:
                self.root.iconbitmap(ico_path)
            except Exception:
                pass

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#F8FAFC")
        style.configure("TLabel", background="#F8FAFC", foreground="#0F172A", font=("Segoe UI", 9))
        style.configure("Title.TLabel", background="#F8FAFC", foreground="#0F172A", font=("Segoe UI", 12, "bold"))
        style.configure("Muted.TLabel", background="#F8FAFC", foreground="#64748B", font=("Segoe UI", 9))
        style.configure("TCheckbutton", background="#F8FAFC", foreground="#0F172A", font=("Segoe UI", 9))
        style.configure("TButton", font=("Segoe UI", 9), padding=(10, 5))
        style.configure(
            "Primary.TButton",
            background="#2563EB",
            foreground="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
        )
        style.map("Primary.TButton", background=[("active", "#1D4ED8"), ("disabled", "#93C5FD")])
        style.configure(
            "Auto.TButton",
            background="#059669",
            foreground="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 6),
        )
        style.map("Auto.TButton", background=[("active", "#047857"), ("disabled", "#6EE7B7")])
        style.configure(
            "Treeview",
            background="#FFFFFF",
            foreground="#0F172A",
            fieldbackground="#FFFFFF",
            rowheight=26,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading",
            background="#E2E8F0",
            foreground="#0F172A",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
        )
        style.map("Treeview", background=[("selected", "#E0E7FF")], foreground=[("selected", "#0F172A")])

    def _center_window(self) -> None:
        self.root.update_idletasks()
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        x = (self.root.winfo_screenwidth() - w) // 2
        y = (self.root.winfo_screenheight() - h) // 2
        self.root.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        top_row = ttk.Frame(container)
        top_row.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(top_row, text="AI TUI Resumer", style="Title.TLabel").pack(side=tk.LEFT)
        self.summary_label = ttk.Label(top_row, text="", style="Muted.TLabel")
        self.summary_label.pack(side=tk.RIGHT)

        # Row 1: Tool + Search + Day + Mode + Checkboxes + Refresh
        filter_row = ttk.Frame(container)
        filter_row.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(filter_row, text="Tool:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            filter_row,
            textvariable=self.tool_var,
            values=[label for label, _ in TOOL_OPTIONS],
            state="readonly",
            width=11,
        ).pack(side=tk.LEFT, padx=(0, 6))

        ttk.Label(filter_row, text="Cari:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(filter_row, textvariable=self.search_var, width=15).pack(side=tk.LEFT, padx=(0, 6))

        ttk.Label(filter_row, text="Hari:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            filter_row,
            textvariable=self.day_var,
            values=[label for label, _ in DAY_OPTIONS],
            state="readonly",
            width=13,
        ).pack(side=tk.LEFT, padx=(0, 6))

        ttk.Label(filter_row, text="Mode:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            filter_row,
            textvariable=self.mode_var,
            values=list(core.LAUNCH_MODES),
            state="readonly",
            width=13,
        ).pack(side=tk.LEFT, padx=(0, 6))

        ttk.Checkbutton(filter_row, text="Skip OPEN", variable=self.hide_open_var).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Checkbutton(filter_row, text="Skip '/'", variable=self.hide_noise_var).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(filter_row, text="Refresh", command=self.reload_data).pack(side=tk.RIGHT)

        # Row 2: Per-tool optional CLI flags + Select helpers
        opt_row = ttk.Frame(container)
        opt_row.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(opt_row, text="Flag CLI:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Combobox(
            opt_row,
            textvariable=self.flag_target_var,
            values=["AGY", "Codex", "Claude Code"],
            state="readonly",
            width=11,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(opt_row, textvariable=self.flag_entry_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        ttk.Button(opt_row, text="Pilih Semua", command=self.select_all_visible).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(opt_row, text="Reset", command=self.clear_selection).pack(side=tk.LEFT)

        # Chat table
        table_frame = ttk.Frame(container)
        table_frame.pack(fill=tk.BOTH, expand=True)

        columns = ("sel", "tool", "status", "modified", "workspace", "title")
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("sel", text="Sel")
        self.tree.heading("tool", text="Tool")
        self.tree.heading("status", text="Status")
        self.tree.heading("modified", text="Waktu")
        self.tree.heading("workspace", text="Workspace")
        self.tree.heading("title", text="Judul Chat (klik baris untuk centang / lepas)")

        self.tree.column("sel", width=44, minwidth=44, stretch=False, anchor=tk.CENTER)
        self.tree.column("tool", width=66, minwidth=60, stretch=False, anchor=tk.CENTER)
        self.tree.column("status", width=58, minwidth=54, stretch=False, anchor=tk.CENTER)
        self.tree.column("modified", width=126, minwidth=116, stretch=False, anchor=tk.W)
        self.tree.column("workspace", width=108, minwidth=86, stretch=False, anchor=tk.W)
        self.tree.column("title", width=510, minwidth=220, stretch=True, anchor=tk.W)

        self.tree.tag_configure("selected", background="#DBEAFE", foreground="#0F172A")
        self.tree.tag_configure("closed", background="#FEF3C7", foreground="#0F172A")
        self.tree.tag_configure("open", foreground="#94A3B8")
        self.tree.tag_configure("normal", background="#FFFFFF", foreground="#0F172A")

        yscroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Button-1>", self._on_tree_click)
        self.tree.bind("<space>", self._on_tree_space)

        # Bottom action buttons
        action_row = ttk.Frame(container)
        action_row.pack(fill=tk.X, pady=(10, 4))

        self.auto_btn = ttk.Button(
            action_row,
            text="Auto Resume (Closed / Hari)",
            style="Auto.TButton",
            command=self.run_auto_resume,
        )
        self.auto_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.resume_btn = ttk.Button(
            action_row,
            text="Resume Terpilih (0)",
            style="Primary.TButton",
            command=self.run_selected_resume,
        )
        self.resume_btn.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(action_row, text="Simpan Snapshot OPEN", command=self.save_snapshot).pack(side=tk.LEFT)

        status_row = ttk.Frame(container)
        status_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(status_row, textvariable=self.status_var, style="Muted.TLabel").pack(side=tk.LEFT)

    def _flag_target_key(self) -> str:
        lbl = self.flag_target_var.get()
        if lbl == "Codex":
            return "codex"
        if lbl == "Claude Code":
            return "claude"
        return "agy"

    def _sync_flag_target_with_filter(self) -> None:
        tf = self.tool_var.get()
        if tf in ("AGY", "Codex", "Claude Code"):
            self.flag_target_var.set(tf)

    def _on_tool_change(self) -> None:
        self._sync_flag_target_with_filter()
        self._persist_config()
        self._render_table()

    def _on_flag_target_change(self) -> None:
        self._syncing_flag_box = True
        try:
            self.flag_entry_var.set(self.tool_args_store.get(self._flag_target_key(), ""))
        finally:
            self._syncing_flag_box = False

    def _on_flag_text_change(self) -> None:
        if self._syncing_flag_box:
            return
        self.tool_args_store[self._flag_target_key()] = self.flag_entry_var.get()
        self._persist_config()

    def _persist_config(self) -> None:
        save_ui_config(
            {
                "tool_filter": self.tool_var.get(),
                "mode": self.mode_var.get(),
                "day_filter": self.day_var.get(),
                "hide_open": self.hide_open_var.get(),
                "hide_noise": self.hide_noise_var.get(),
                "agy_args": self.tool_args_store["agy"],
                "codex_args": self.tool_args_store["codex"],
                "claude_args": self.tool_args_store["claude"],
            }
        )

    def _on_filter_change(self) -> None:
        self._persist_config()
        self._render_table()

    def _resolve_tool_filter(self) -> str:
        lbl = self.tool_var.get()
        return next((code for name, code in TOOL_OPTIONS if name == lbl), "all")

    def _resolve_day_filter(self) -> tuple[int, date | None]:
        label = self.day_var.get()
        code = next((c for lbl, c in DAY_OPTIONS if lbl == label), "all")
        if code == "today":
            return 1, None
        if code == "yesterday":
            return 0, date.today() - timedelta(days=1)
        if code == "2d":
            return 2, None
        if code == "7d":
            return 7, None
        return 0, None

    def reload_data(self, quiet: bool = False) -> None:
        try:
            self.tool_exes = core.discover_tool_executables()
            self.all_chats, self.source = core.load_all_chats(
                tool_filter="all",
                tool_exes=self.tool_exes,
                agy_db_path=core.DEFAULT_DB_PATH,
                codex_dir=core.CODEX_DATA_DIR,
                claude_dir=core.CLAUDE_DATA_DIR,
                include_subagents=False,
                include_ide=False,
            )
            self.state, newly_closed = core.sync_session_state(
                self.all_chats, core.DEFAULT_STATE_PATH, persist=True
            )
            self._render_table()

            cnt = {t: 0 for t in core.TOOLS}
            for c in self.all_chats:
                if not c.is_noise:
                    cnt[c.tool] = cnt.get(c.tool, 0) + 1
            installed = [t.upper() for t in core.TOOLS if self.tool_exes.get(t)]
            open_cnt = len(self.state.get("last_open", []))
            closed_cnt = len(self.state.get("recent_closed", []))
            self.summary_label.configure(
                text=(
                    f"AGY: {cnt['agy']} | Codex: {cnt['codex']} | Claude: {cnt['claude']} "
                    f"| OPEN: {open_cnt} | CLSD: {closed_cnt}"
                )
            )
            if newly_closed:
                self.status_var.set(f"{len(newly_closed)} chat baru ditutup dan tercatat ke recent-closed.")
            elif not quiet:
                cli_info = ", ".join(installed) if installed else "tidak ada CLI terdeteksi"
                self.status_var.set(f"CLI aktif: {cli_info} | Ditampilkan: {len(self.visible_chats)} chat.")
        except Exception as exc:
            if not quiet:
                self.status_var.set(f"Gagal memuat data: {exc}")

    def _periodic_sync(self) -> None:
        try:
            if not self.launching:
                self.reload_data(quiet=True)
        finally:
            self.root.after(5000, self._periodic_sync)

    def _render_table(self) -> None:
        days, exact_date = self._resolve_day_filter()
        tool_code = self._resolve_tool_filter()
        self.visible_chats = core.filter_chats(
            self.all_chats,
            query=self.search_var.get(),
            hide_noise=self.hide_noise_var.get(),
            days=days,
            exact_date=exact_date,
            hide_open=self.hide_open_var.get(),
            tool=tool_code,
        )

        yview = self.tree.yview()
        self.tree.delete(*self.tree.get_children())

        for chat in self.visible_chats:
            is_sel = chat.uid in self.selected_uids
            mark = "[x]" if is_sel else "[ ]"
            if is_sel:
                tag = "selected"
            elif chat.is_open:
                tag = "open"
            elif chat.closed_at:
                tag = "closed"
            else:
                tag = "normal"

            self.tree.insert(
                "",
                tk.END,
                iid=chat.uid,
                values=(mark, chat.tool_tag, chat.state_tag, chat.modified_str, chat.workspace_label, chat.title),
                tags=(tag,),
            )

        if yview:
            self.tree.yview_moveto(yview[0])
        self._update_buttons()

    def _update_buttons(self) -> None:
        count = len(self.selected_uids)
        self.resume_btn.configure(text=f"Resume Terpilih ({count})")
        state = tk.DISABLED if self.launching else tk.NORMAL
        self.auto_btn.configure(state=state)
        self.resume_btn.configure(state=state)

    def _toggle_uid(self, uid: str) -> None:
        if uid in self.selected_uids:
            self.selected_uids.remove(uid)
        else:
            self.selected_uids.add(uid)
        self._render_table()

    def _on_tree_click(self, event: tk.Event) -> str | None:
        region = self.tree.identify("region", event.x, event.y)
        if region not in ("cell", "tree"):
            return None
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self._toggle_uid(row_id)
            self.tree.selection_set(row_id)
            return "break"
        return None

    def _on_tree_space(self, _event: tk.Event) -> str:
        sel = self.tree.selection()
        if sel:
            self._toggle_uid(sel[0])
        return "break"

    def select_all_visible(self) -> None:
        if len(self.visible_chats) > HARD_BATCH_LIMIT:
            ok = messagebox.askyesno(
                "Batas Aman",
                f"Daftar tampil berisi {len(self.visible_chats)} chat. "
                f"Untuk keamanan RAM/CPU, hanya {HARD_BATCH_LIMIT} chat teratas yang akan dicentang. Lanjutkan?",
            )
            if not ok:
                return
            for c in self.visible_chats[:HARD_BATCH_LIMIT]:
                self.selected_uids.add(c.uid)
        else:
            for c in self.visible_chats:
                self.selected_uids.add(c.uid)
        self._render_table()

    def clear_selection(self) -> None:
        self.selected_uids.clear()
        self._render_table()

    def _validate_flags_for_chats(
        self, chats: list[core.ChatItem], auto_mode: bool = False
    ) -> tuple[dict[str, list[str]], bool]:
        needed_tools = sorted({c.tool for c in chats})
        parsed: dict[str, list[str]] = {}
        danger_list: list[str] = []

        for tool in needed_tools:
            raw = self.tool_args_store.get(tool, "").strip()
            try:
                toks, warns = core.validate_tool_args(tool, raw)
            except ValueError as exc:
                messagebox.showerror(f"Flag {tool.upper()} Ditolak", str(exc))
                return {}, False
            if auto_mode and tool == "agy" and "--dangerously-skip-permissions" not in toks:
                toks.append("--dangerously-skip-permissions")
            parsed[tool] = toks
            for w in warns:
                if auto_mode and tool == "agy" and w == "--dangerously-skip-permissions":
                    continue
                danger_list.append(f"[{tool.upper()}] {w}")

        if danger_list:
            ok = messagebox.askyesno(
                "Konfirmasi Flag Berisiko",
                "Flag berikut akan menonaktifkan konfirmasi izin/sandbox:\n"
                + "\n".join(f"- {d}" for d in danger_list)
                + "\n\nLanjutkan?",
            )
            if not ok:
                return {}, False
        return parsed, True

    def _launch(self, chats: list[core.ChatItem], label: str, auto_mode: bool = False) -> None:
        if self.launching:
            return
        if not chats:
            messagebox.showinfo("Tidak Ada Chat", "Tidak ada chat yang cocok untuk di-resume.")
            return

        if len(chats) > HARD_BATCH_LIMIT:
            messagebox.showwarning(
                "Melebihi Batas Aman",
                f"Maksimal {HARD_BATCH_LIMIT} terminal dapat diluncurkan sekaligus (dipilih: {len(chats)}). "
                "Kurangi pilihan atau gunakan filter Tool/Hari/Cari.",
            )
            return

        if len(chats) > WARN_CONFIRM_THRESHOLD:
            ok = messagebox.askyesno(
                "Konfirmasi Multi-Terminal",
                f"Akan membuka {len(chats)} terminal sekaligus ({label}). Lanjutkan?",
            )
            if not ok:
                return

        tool_extra_args, ok_args = self._validate_flags_for_chats(chats, auto_mode=auto_mode)
        if not ok_args:
            return

        mode = self.mode_var.get()
        include_open = not self.hide_open_var.get()

        self.launching = True
        self._update_buttons()
        self.status_var.set(f"Meluncurkan {len(chats)} terminal ({mode})...")

        def worker() -> None:
            try:
                rc, launched, skipped, missing = core.launch_chats(
                    chats=chats,
                    mode=mode,
                    tool_exes=self.tool_exes,
                    tool_extra_args=tool_extra_args,
                    stagger_ms=350,
                    dry_run=False,
                    include_open=include_open,
                    agy_db_path=core.DEFAULT_DB_PATH,
                    codex_dir=core.CODEX_DATA_DIR,
                    claude_dir=core.CLAUDE_DATA_DIR,
                )
                err_msg = ""
            except Exception as exc:
                rc, launched, skipped, missing, err_msg = 1, [], [], [], str(exc)

            def on_done() -> None:
                self.launching = False
                self._update_buttons()
                if err_msg:
                    self.status_var.set(f"Gagal meluncurkan terminal: {err_msg}")
                    messagebox.showerror("Gagal Launch", err_msg)
                elif rc == 0:
                    notes = []
                    if skipped:
                        notes.append(f"{len(skipped)} skip OPEN")
                    if missing:
                        notes.append(f"CLI belum terpasang: {', '.join(m.upper() for m in missing)}")
                    extra_txt = f" ({'; '.join(notes)})" if notes else ""
                    self.status_var.set(
                        f"Berhasil membuka {len(launched)} terminal ({mode}) - {label}{extra_txt}."
                    )
                    self.selected_uids.clear()
                    self.root.after(1200, lambda: self.reload_data(quiet=True))
                else:
                    if missing:
                        msg = f"CLI belum terpasang untuk: {', '.join(m.upper() for m in missing)}."
                        self.status_var.set(msg)
                        messagebox.showwarning("CLI Tidak Ditemukan", msg)
                    else:
                        self.status_var.set("Tidak ada terminal dibuka (semua chat terpilih sudah OPEN).")
                    self.reload_data(quiet=True)

            self.root.after(0, on_done)

        threading.Thread(target=worker, daemon=True).start()

    def run_selected_resume(self) -> None:
        if not self.selected_uids:
            messagebox.showinfo("Pilih Chat", "Klik satu atau beberapa baris chat terlebih dahulu untuk dicentang.")
            return
        ordered = [c for c in self.all_chats if c.uid in self.selected_uids]
        self._launch(ordered, "pilihan manual")

    def run_auto_resume(self) -> None:
        self.reload_data(quiet=True)
        days, exact_date = self._resolve_day_filter()
        tool_code = self._resolve_tool_filter()
        if exact_date is not None:
            chosen = core.filter_chats(
                self.all_chats,
                query=self.search_var.get(),
                hide_noise=self.hide_noise_var.get(),
                exact_date=exact_date,
                hide_open=self.hide_open_var.get(),
                tool=tool_code,
            )
            reason = f"tanggal {exact_date.isoformat()} ({len(chosen)} chat)"
        else:
            chosen, reason = core.select_auto_resume_chats(
                all_chats=self.all_chats,
                state=self.state,
                query=self.search_var.get(),
                hide_noise=self.hide_noise_var.get(),
                include_open=not self.hide_open_var.get(),
                days_fallback=days,
                max_count=HARD_BATCH_LIMIT,
                tool=tool_code,
            )
        if not chosen:
            messagebox.showinfo("Auto Resume", f"Tidak ada chat untuk di-resume ({reason}).")
            return
        self._launch(chosen, reason, auto_mode=True)

    def save_snapshot(self) -> None:
        self.reload_data(quiet=True)
        open_cnt = len(self.state.get("last_open", []))
        closed_cnt = len(self.state.get("recent_closed", []))
        self.status_var.set(
            f"Snapshot tersimpan: {open_cnt} chat OPEN aktif, {closed_cnt} recent-closed."
        )

    def _on_close(self) -> None:
        self._persist_config()
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    AiTuiResumerApp(root)
    if root.winfo_exists():
        root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
