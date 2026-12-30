# AGY Multi-Terminal Chat Resumer

Alat desktop (`.exe`) dan CLI/TUI untuk Windows guna melakukan resume banyak recent chat Antigravity (`agy`) secara paralel di multi-terminal, lengkap dengan mode auto-resume recent closed dan fallback berdasarkan hari.

## Preview

### Demo Alur Penggunaan (Animated)
![Demo AGY Multi-Terminal Resumer](assets/demo.gif)

### Tampilan UI Desktop
![Tampilan UI AGY Multi-Terminal Resumer](assets/preview-ui.png)

## Cara Pakai Cepat (Tanpa Install Python)

1. Unduh file siap pakai: [`dist/AGY-Resume.exe`](dist/AGY-Resume.exe) (Windows 64-bit).
2. Letakkan di Desktop atau folder mana saja, lalu klik 2x untuk menjalankan.
   - Jika Windows SmartScreen muncul saat pertama kali dibuka, klik **More info -> Run anyway**.
3. Pastikan `agy` CLI (`agy.exe`) sudah terpasang di PC Anda.

Program otomatis membaca database dan status lock `agy` milik akun Windows lokal (`%USERPROFILE%\.gemini\antigravity-cli`), serta menyimpan state/konfigurasi di `%LOCALAPPDATA%\agy-resume\`.

## Fitur Utama

- **Multi-Terminal Paralel:**
  - `wt-tabs` (default): 1 jendela Windows Terminal berisi multi-tab (1 tab per chat).
  - `wt-windows`: jendela Windows Terminal terpisah per chat.
  - `wt-panes`: split pane sejajar dalam 1 tab Windows Terminal.
  - `console-windows`: jendela konsol terpisah langsung menjalankan `agy.exe` (otomatis menjadi fallback jika Windows Terminal belum terpasang).
- **Auto-Resume Recent Closed + Fallback Hari:**
  - Mendeteksi status live `OPEN` vs `CLSD/idle` lewat OS file lock pada `presence\<id>.lock`.
  - Tombol **Auto Resume (Closed / Hari)** otomatis membuka ulang chat dari snapshot `recent_closed`; jika snapshot belum ada, otomatis fallback ke chat closed hari ini atau hari terakhir yang memiliki chat closed.
  - Chat yang sedang `OPEN` otomatis dilewati agar tidak membuka sesi duplikat.
- **Filter Lengkap:** Pencarian judul/workspace/ID, filter hari (`Hari Ini`, `Kemarin`, `2 Hari`, `7 Hari`, atau `--date YYYY-MM-DD`), dan penyembunyian chat kosong (`/`).
- **Workspace Otomatis:** Tiap terminal dibuka langsung di direktori workspace asal chat tersebut.

## Fitur Keamanan (Safety Hardening)

- **Eksekusi Langsung Tanpa PowerShell / Base64:** Menjalankan `agy.exe --resume <id>` langsung lewat argumen proses (`wt.exe -w <window_name>` atau `CREATE_NEW_CONSOLE`), tanpa `-EncodedCommand` maupun shell interpolation.
- **Read-Only Database Lock:** Koneksi SQLite menggunakan `mode=ro` + `PRAGMA query_only = ON` sehingga tidak pernah menulis ke database internal `agy`.
- **Validasi Ketat:** Validasi UUID `conversation_id`, allowlist flag untuk kolom `Flag AGY` (menolak karakter shell `;`, `|`, `&`, `` ` `` serta meminta konfirmasi khusus untuk `--dangerously-skip-permissions`), dan pemblokiran path jaringan UNC (`\\server\share`).
- **Pre-Launch Re-Check & Batas Aman:** Pengecekan ulang status lock sesaat sebelum launch untuk mencegah duplikasi sesi, batas aman batch maksimal (konfirmasi > 5 terminal, batas keras 20 di GUI / default `--max 10` di CLI), serta debounce tombol launch.
- **Anti-Hijack Binary:** Pencarian `agy.exe` / `wt.exe` memprioritaskan path terpercaya dan mengecualikan direktori kerja aktif (CWD).

## Mode CLI / TUI (Opsional, Membutuhkan Python 3.10+)

```powershell
# Buka TUI interaktif
.\agy-resume.cmd

# Auto-resume recent closed (fallback otomatis ke hari terakhir)
.\agy-auto-resume.cmd

# Simpan snapshot chat OPEN saat ini sebelum menutup terminal / restart PC
.\agy-resume.cmd --save-session

# Pantau live agar setiap chat yang ditutup otomatis masuk ke recent_closed
.\agy-resume.cmd --watch

# Resume berdasarkan hari / tanggal
.\agy-resume.cmd --today
.\agy-resume.cmd --yesterday
.\agy-resume.cmd --days 2
.\agy-resume.cmd --date 2026-12-29

# Simulasi tanpa membuka terminal
.\agy-resume.cmd --auto --dry-run
```

## Build `.exe` dari Source

```powershell
python -m pip install pyinstaller
.\build_exe.cmd
```

Hasil build akan dibuat di `dist\AGY-Resume.exe` dan otomatis disalin ke Desktop Anda.
