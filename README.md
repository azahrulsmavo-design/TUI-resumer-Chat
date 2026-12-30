# AI TUI Resumer (AGY / Codex / Claude Code)

Alat desktop (`.exe`) dan CLI/TUI untuk Windows guna melakukan resume banyak recent chat **Antigravity (`agy`)**, **OpenAI Codex CLI (`codex`)**, dan **Anthropic Claude Code (`claude`)** secara paralel di multi-terminal, lengkap dengan mode auto-resume recent closed dan fallback berdasarkan hari.

## Preview

### Demo Alur Penggunaan (Animated)
![Demo AI TUI Resumer](assets/demo.gif)

### Tampilan UI Desktop
![Tampilan UI AI TUI Resumer](assets/preview-ui.png)

## Cara Pakai Cepat (Tanpa Install Python)

1. Unduh file siap pakai: [`dist/AI-TUI-Resumer.exe`](dist/AI-TUI-Resumer.exe) (Windows 64-bit).
2. Letakkan di Desktop atau folder mana saja, lalu klik 2x untuk menjalankan.
   - Jika Windows SmartScreen muncul saat pertama kali dibuka, klik **More info -> Run anyway**.
3. Pastikan minimal salah satu CLI (`agy`, `codex`, atau `claude`) sudah terpasang di PC Anda.

Program otomatis membaca riwayat chat lokal akun Windows Anda (`~/.gemini/antigravity-cli`, `~/.codex`, `~/.claude`) serta menyimpan snapshot & preferensi UI di `%LOCALAPPDATA%\ai-tui-resumer\`.

## Dukungan Tool & Format Sesi

| Tool | Lokasi Data Lokal | Perintah Resume | Deteksi Sesi Aktif (`OPEN`) |
| --- | --- | --- | --- |
| **AGY** | `%USERPROFILE%\.gemini\antigravity-cli\conversation_summaries.db` (fallback `agy conversations list`) | `agy.exe --resume <id>` | OS file lock `presence\<id>.lock` |
| **Codex CLI** | `%USERPROFILE%\.codex\state_*.sqlite` (fallback `sessions\**\*.jsonl` + `session_index.jsonl`) | `codex.exe resume <id>` | OS file lock `thread-writer-locks\` |
| **Claude Code** | `%USERPROFILE%\.claude\projects\*\sessions-index.json`, `*.jsonl`, `history.jsonl` | `claude --resume <id>` | PID aktif pada `sessions\*.json` |

Anda juga dapat mencampur chat dari **AGY + Codex + Claude Code sekaligus** dalam satu jendela Windows Terminal multi-tab atau split-pane.

## Fitur Utama

- **4 Mode Multi-Terminal Paralel:**
  - `wt-tabs` (default): 1 jendela Windows Terminal berisi multi-tab (tiap tab berlabel `[AGY]` / `[CODEX]` / `[CLAUDE]` + judul chat).
  - `wt-windows`: jendela Windows Terminal terpisah per chat.
  - `wt-panes`: split pane sejajar dalam 1 tab Windows Terminal.
  - `console-windows`: jendela konsol terpisah langsung menjalankan CLI (otomatis menjadi fallback jika Windows Terminal belum terpasang).
- **Auto-Resume Recent Closed + Fallback Hari:**
  - Tombol **Auto Resume (Closed / Hari)** otomatis membuka ulang chat dari snapshot `recent_closed`; jika kosong, otomatis fallback ke chat closed hari ini atau hari terakhir yang memiliki chat closed.
  - Chat yang sedang `OPEN` otomatis dilewati agar tidak membuka sesi duplikat.
- **Filter Lengkap:** Filter `Tool` (`Semua Tool`, `AGY`, `Codex`, `Claude Code`), pencarian kata kunci, filter `Hari` (`Hari Ini`, `Kemarin`, `2 Hari`, `7 Hari`, `--date YYYY-MM-DD`), dan penyembunyian chat kosong (`/`).
- **Flag CLI Per-Tool:** Menyimpan flag opsional terpisah untuk AGY, Codex, dan Claude Code.
- **Workspace Otomatis:** Tiap terminal dibuka langsung di direktori workspace asal chat tersebut.

## Fitur Keamanan (Safety Hardening)

- **Eksekusi Langsung Tanpa PowerShell / Base64:** Menjalankan `agy.exe` / `codex.exe` / `claude` langsung lewat argumen proses (`wt.exe -w <window_name>` atau `CREATE_NEW_CONSOLE`), tanpa `-EncodedCommand` maupun shell interpolation.
- **Read-Only Database Lock:** Koneksi SQLite (AGY & Codex) memakai `mode=ro` + `PRAGMA query_only = ON` sehingga tidak pernah mengubah database internal CLI.
- **Validasi Ketat Per-Tool:** Validasi UUID session ID, allowlist flag terpisah untuk AGY / Codex / Claude Code (menolak `;`, `|`, `&`, `` ` ``, newline, serta konfirmasi khusus untuk flag berisiko seperti `--dangerously-skip-permissions`, `--yolo`, `--dangerously-bypass-approvals-and-sandbox`), dan pemblokiran path jaringan UNC (`\\server\share`).
- **Pre-Launch Re-Check & Batas Aman:** Pengecekan ulang status lock/PID sesaat sebelum launch, batas aman batch (konfirmasi > 5 terminal, batas keras 20 di GUI / default `--max 10` di CLI), serta debounce tombol launch.
- **Anti-Hijack Binary:** Pencarian executable memprioritaskan path terpercaya dan mengecualikan direktori kerja aktif (CWD).

## Mode CLI / TUI (Opsional, Membutuhkan Python 3.10+)

```powershell
# Buka TUI interaktif (tombol t = ganti filter tool)
.\ai-tui-resumer.cmd

# Lihat chat terbaru dari semua tool atau tool tertentu
.\ai-tui-resumer.cmd --list --limit 15
.\ai-tui-resumer.cmd --tool codex --list
.\ai-tui-resumer.cmd --tool claude --list

# Auto-resume recent closed (fallback otomatis ke hari terakhir)
.\ai-tui-auto-resume.cmd
.\ai-tui-auto-resume.cmd --tool codex

# Resume berdasarkan hari / tanggal dengan flag per-tool
.\ai-tui-resumer.cmd --today --agy-args "--model gemini-4-neon-high" --codex-args "--full-auto" --claude-args "--model sonnet"
.\ai-tui-resumer.cmd --days 2 --mode wt-panes

# Simpan snapshot OPEN atau pantau terus-menerus
.\ai-tui-resumer.cmd --save-session
.\ai-tui-resumer.cmd --watch
```

## Build `.exe` dari Source

```powershell
python -m pip install pyinstaller
.\build_exe.cmd
```

Hasil build akan dibuat di `dist\AI-TUI-Resumer.exe` dan otomatis disalin ke Desktop Anda.
