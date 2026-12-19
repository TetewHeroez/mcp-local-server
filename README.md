# MCP Local Server

A Windows-focused [FastMCP](https://github.com/jlowin/fastmcp) server for managing local files through clients that support the Model Context Protocol (MCP). The project provides an HTTP MCP server and a local web UI.

MCP tools are restricted to directories listed in `ALLOWED_DIRS`. Roots listed in `READ_ONLY_DIRS` and all their descendants are read-only. Sensitive file patterns are blocked, text reads are limited to 2 MB, and `read_pdf` extracts up to 20 pages per request.

## Features

- Fourteen MCP tools for listing, reading, editing, searching, copying, hashing, moving, and managing files and directories.
- A local web UI for browsing and managing allowed directories.
- Cloudflare Named Tunnel and PM2 deployment for remote MCP access and process management.

## Project structure

`server.py` remains the PM2 entry point. Configuration, security, and tools are grouped by responsibility without creating a separate file for every tool:

| File | Purpose |
| --- | --- |
| `server.py` | Initializes FastMCP, registers tools, and starts the server |
| `config.py` | Loads environment settings, hot-reloads allowed and read-only directories, and defines limits |
| `security.py` | Validates paths, blocks sensitive files, and provides shared text I/O helpers |
| `tools/files.py` | File and directory operation tools |
| `tools/search.py` | Search and directory-tree tools |
| `tools/pdf.py` | PDF text extraction tool |
| `tools/__init__.py` | Registers tool groups |
| `ui.py`, `ui.html` | Local web UI |
| `pyproject.toml`, `uv.lock` | Project metadata and locked Python dependencies |
| `.env.example` | Local configuration template |
| `launcher.js` | Forwards process output and signals for PM2 |
| `ecosystem.config.example.js` | PM2 and Cloudflare Tunnel process template |

Create `.env` and `ecosystem.config.js` locally from their examples; both local files are ignored by Git. `launcher.js` has no additional Node.js dependencies, but PM2 must be installed globally for deployment.

## Requirements

- Windows 10/11
- Python 3.11 or later
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for Python environments and dependencies
- [Node.js LTS and npm](https://nodejs.org/en/download) for PM2
- PM2 for managing the server and tunnel processes
- `cloudflared` for the Cloudflare Named Tunnel

## Clone and configure

Run these commands in PowerShell:

```powershell
git clone https://github.com/TetewHeroez/mcp-local-server.git
Set-Location mcp-local-server
uv sync
Copy-Item .env.example .env
npm install --global pm2
```

`uv sync` creates `.venv` and installs the dependencies listed in `pyproject.toml` and `uv.lock` (FastMCP, pypdf, python-dotenv, and send2trash). Use `uv sync`; you do not need a `requirements.txt` or `pip install`.

The project sets `package = false`, so `uv` manages only the environment and dependencies. Run the application from the source with `uv run python server.py`.

Install Node.js/npm and `cloudflared` before deploying with PM2. Cloudflare's [Windows installation instructions](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) cover `cloudflared`.

Edit `.env` and configure at least:

- `ALLOWED_DIRS`: one or more existing directories the server may manage, separated by `;`.
- `READ_ONLY_DIRS`: optional directories that MCP tools may read but never modify, separated by `;`. All descendants inherit read-only access. Leave empty to keep all allowed directories writable.
- `MCP_PATH`: replace the placeholder with a random, hard-to-guess path.
- `MCP_ALLOWED_HOSTS`: set the local hosts used by your MCP client. Add the public hostname only when using the tunnel.

## Run locally

To test the server directly:

```powershell
uv run python server.py
```

By default, the server listens on `127.0.0.1:8000`. The MCP endpoint is `http://127.0.0.1:8000` followed by the value of `MCP_PATH` in `.env`. Add this URL to your MCP client as an HTTP/Streamable HTTP server.

To start the web UI in a separate terminal:

```powershell
uv run python ui.py
```

The UI is available at `http://127.0.0.1:8001` by default. Keep it local; do not expose its port to the internet.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `list_allowed_dirs` | Lists allowed root directories and their access modes |
| `list_directory` | Lists non-sensitive files and subdirectories |
| `read_file` | Reads text, optionally selecting a line range and adding line numbers |
| `write_file` | Creates or overwrites a UTF-8 text file |
| `edit_file` | Replaces text in a file |
| `search_files` | Searches file names or contents |
| `get_tree` | Displays a directory tree with depth and entry limits |
| `get_file_info` | Returns a file's type, size, modification time, and line count |
| `read_pdf` | Extracts text from a page range |
| `create_directory` | Creates a directory and missing parent directories |
| `move_file` | Moves a file between allowed directories |
| `copy_file` | Copies a file between allowed directories |
| `hash_file` | Calculates a file's SHA-256 hash |
| `trash_file` | Moves a file or directory to the Windows Recycle Bin |

## Cloudflare Named Tunnel and PM2

The tunnel makes the server reachable from outside the computer. MCP tools can read and modify files in `ALLOWED_DIRS`, so **never publish the endpoint without authentication**. `host_origin_protection` and `MCP_ALLOWED_HOSTS` restrict hosts and origins, but they do not authenticate users. Protect the tunnel hostname with Cloudflare Access and restrict which users can connect. Never expose the web UI.

1. Install `cloudflared`, create a Named Tunnel, and configure its hostname to forward requests to `http://127.0.0.1:8000`.
2. Create a Cloudflare Access policy for the hostname before enabling remote access.
3. Add the public hostname and any required local hosts to `MCP_ALLOWED_HOSTS` in `.env`.
4. Ensure Node.js/npm and PM2 are installed.
5. Copy the example configuration and update the project path, Python executable path in `.venv`, and tunnel name:

   ```powershell
   Copy-Item ecosystem.config.example.js ecosystem.config.js
   ```

6. Start the server and tunnel with PM2:

   ```powershell
   pm2 start ecosystem.config.js
   pm2 status
   pm2 save
   ```

The deployment uses PM2 to keep the server and tunnel running. `ecosystem.config.js` contains machine-specific settings and is ignored by Git.

## Security and local files

- Grant access only to directories the server needs. The `trash_file` tool moves items to the Recycle Bin.
- `.env` and `ecosystem.config.js` may contain private configuration. Do not commit or share them.
- `.env.example` and `ecosystem.config.example.js` contain placeholders; copy and customize them on your own machine.
- Run the server under a Windows account with only the permissions it needs.
