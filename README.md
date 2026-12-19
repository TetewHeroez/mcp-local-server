# MCP Local Server

MCP server berbasis [FastMCP](https://github.com/jlowin/fastmcp) untuk mengelola file lokal melalui klien yang mendukung Model Context Protocol (MCP). Proyek ini ditujukan terutama untuk Windows dan menyediakan server HTTP MCP serta Web UI lokal.

Server membatasi akses MCP ke folder dalam `ALLOWED_DIRS`, menolak pola file sensitif, dan membatasi pembacaan teks hingga 2 MB. `read_pdf` mengekstrak maksimal 20 halaman per panggilan.

## Fitur

- Tools MCP untuk melihat folder, membaca dan mengubah teks, mencari file, membaca PDF, memindahkan file, dan mengirim item ke Recycle Bin.
- Web UI lokal untuk menjelajah dan mengelola folder yang diizinkan.
- Cloudflare Named Tunnel untuk akses MCP jarak jauh dan PM2 untuk mengelola proses server serta tunnel.

## Susunan proyek

`server.py` tetap menjadi entry point PM2. Konfigurasi, validasi keamanan, dan tools dikelompokkan berdasarkan tanggung jawab tanpa membuat satu file untuk setiap tool:

| File | Kegunaan |
| --- | --- |
| `server.py` | Inisialisasi FastMCP, registrasi tools, dan menjalankan server |
| `config.py` | Konfigurasi environment, hot-reload folder izin, dan batas ukuran |
| `security.py` | Validasi path, blacklist file sensitif, serta helper baca-tulis teks |
| `tools/files.py` | Tools operasi file dan direktori |
| `tools/search.py` | Tools pencarian dan pohon direktori |
| `tools/pdf.py` | Tool ekstraksi PDF |
| `tools/__init__.py` | Registrasi semua kelompok tools |
| `ui.py`, `ui.html` | Web UI lokal |
| `pyproject.toml`, `uv.lock` | Metadata dan dependency Python yang dikunci |
| `.env.example` | Contoh konfigurasi lokal |
| `launcher.js` | Penerus output dan sinyal proses untuk PM2 |
| `ecosystem.config.example.js` | Contoh konfigurasi proses PM2 dan Cloudflare Tunnel |

File `.env` dan `ecosystem.config.js` dibuat lokal dari contoh dan tidak dilacak Git. `launcher.js` tidak memiliki dependency Node tambahan, tetapi PM2 tetap wajib dipasang secara global untuk deployment.

## Persyaratan

- Windows 10/11
- Python 3.11 atau lebih baru
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) untuk mengelola environment dan dependency Python
- [Node.js LTS dan npm](https://nodejs.org/en/download) untuk menjalankan PM2
- PM2 untuk mengelola proses server dan tunnel
- `cloudflared` untuk menjalankan Cloudflare Named Tunnel

## Clone dan jalankan secara lokal

Di PowerShell:

```powershell
git clone https://github.com/TetewHeroez/mcp-local-server.git
Set-Location mcp-local-server
uv sync
Copy-Item .env.example .env
npm install --global pm2
```

`uv sync` membuat virtual environment `.venv` dan memasang dependency yang tercatat di `pyproject.toml` serta `uv.lock` (FastMCP, pypdf, python-dotenv, dan send2trash). Untuk proyek ini, gunakan `uv sync`; tidak perlu membuat `requirements.txt` atau menjalankan `pip install`.

Proyek ditandai `package = false`, jadi `uv` mengelola environment dan dependency saja; jalankan aplikasi dari source dengan `uv run python server.py`.

Pastikan Node.js/npm dan `cloudflared` sudah terpasang sebelum menjalankan deployment PM2. Instalasi `cloudflared` untuk Windows tersedia di [dokumentasi Cloudflare](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/).

Edit `.env` dan sesuaikan setidaknya:

- `ALLOWED_DIRS`: satu atau beberapa folder yang boleh dikelola, dipisahkan dengan `;`. Gunakan folder milik sendiri dan pastikan folder tersebut tersedia.
- `MCP_PATH`: ganti placeholder dengan path acak yang sulit ditebak.
- `MCP_ALLOWED_HOSTS`: sesuaikan host lokal yang digunakan klien MCP. Tambahkan hostname publik hanya jika memakai tunnel.

Untuk menguji server secara langsung di komputer lokal:

```powershell
uv run python server.py
```

Secara default server mendengarkan pada `127.0.0.1:8000`. Endpoint MCP adalah `http://127.0.0.1:8000` diikuti nilai `MCP_PATH` dari `.env`. Masukkan URL tersebut sebagai server MCP bertipe HTTP/Streamable HTTP di klien MCP pilihan Anda.

`server.py` adalah entry point yang sama dengan yang digunakan PM2. Untuk pengelolaan proses sehari-hari, gunakan PM2 seperti dijelaskan di bawah.

Untuk menjalankan Web UI, buka terminal lain:

```powershell
uv run python ui.py
```

UI tersedia di `http://127.0.0.1:8001` secara default. UI hanya untuk akses lokal; jangan membuka port UI ke internet.

## Tools MCP

| Tool | Kegunaan |
| --- | --- |
| `list_allowed_dirs` | Menampilkan folder utama yang diizinkan |
| `list_directory` | Menampilkan isi direktori tanpa file sensitif |
| `read_file` | Membaca teks, rentang baris, dan nomor baris |
| `write_file` | Membuat atau menimpa file teks |
| `edit_file` | Mengganti teks tertentu dalam file |
| `search_files` | Mencari nama atau isi file |
| `get_tree` | Menampilkan pohon direktori dengan batas kedalaman dan jumlah entri |
| `get_file_info` | Menampilkan tipe, ukuran, waktu perubahan, dan jumlah baris |
| `read_pdf` | Mengekstrak teks dari rentang halaman PDF |
| `create_directory` | Membuat direktori beserta parent-nya |
| `move_file` | Memindahkan file di antara folder yang diizinkan |
| `trash_file` | Memindahkan file atau direktori ke Recycle Bin Windows |

## Cloudflare Named Tunnel dan PM2

Tunnel membuat server dapat dijangkau dari luar komputer. Karena tools MCP dapat membaca dan mengubah file dalam `ALLOWED_DIRS`, **jangan publikasikan endpoint tanpa autentikasi**. `host_origin_protection` dan `MCP_ALLOWED_HOSTS` membatasi host/origin, tetapi bukan sistem login atau autentikasi pengguna. Lindungi hostname tunnel dengan Cloudflare Access dan batasi pengguna yang boleh terhubung. Jangan pernah mengekspos Web UI.

1. Pasang `cloudflared`, buat Named Tunnel, dan konfigurasi hostname tunnel untuk meneruskan permintaan ke `http://127.0.0.1:8000`.
2. Buat kebijakan Cloudflare Access untuk hostname tersebut sebelum mengaktifkan akses jarak jauh.
3. Isi `MCP_ALLOWED_HOSTS` di `.env` dengan hostname publik dan host lokal yang memang diperlukan.
4. Pastikan Node.js/npm dan PM2 sudah terpasang sesuai bagian persyaratan.
5. Salin dan sesuaikan konfigurasi contoh dengan path proyek, path Python dalam `.venv`, serta nama tunnel:

   ```powershell
   Copy-Item ecosystem.config.example.js ecosystem.config.js
   ```

6. Jalankan proses server dan tunnel:

   ```powershell
   pm2 start ecosystem.config.js
   pm2 status
   pm2 save
   ```

Deployment yang digunakan proyek ini mengandalkan PM2 untuk menjaga server dan tunnel tetap berjalan. `ecosystem.config.js` berisi konfigurasi mesin lokal dan diabaikan Git.

## Keamanan dan file lokal

- Berikan akses hanya ke folder yang memang ingin dikelola; tool `trash_file` memindahkan item ke Recycle Bin.
- `.env` dan `ecosystem.config.js` dapat berisi konfigurasi pribadi. Jangan commit atau membagikannya.
- File `.env.example` dan `ecosystem.config.example.js` hanya berisi placeholder; salin lalu sesuaikan di komputer sendiri.
- Jalankan server dengan akun Windows yang hak aksesnya sesuai kebutuhan.
