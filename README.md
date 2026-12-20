# MCP Local Server

A Windows-focused [FastMCP](https://github.com/jlowin/fastmcp) server for managing local files through clients that support the Model Context Protocol (MCP). The project provides an HTTP MCP server and a local web UI.

MCP tools are restricted to directories listed in `ALLOWED_DIRS`. Roots listed in `READ_ONLY_DIRS` and all their descendants are read-only. Sensitive file patterns are blocked, text reads are limited to 2 MB, and `read_pdf` accepts up to 20 PDF pages per request while limiting OCR to a smaller configurable batch.

## Features

- Fifteen MCP tools for listing, reading, editing, searching, copying, hashing, moving, compiling LaTeX, and managing files and directories.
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
| `tools/ocr_worker.py` | Recyclable subprocess for OCR inference |
| `tools/latex.py` | Restricted LaTeX compilation and log diagnostics |
| `tools/__init__.py` | Registers tool groups |
| `ui.py`, `ui.html` | Local web UI |
| `pyproject.toml`, `uv.lock`, `requirements.txt` | Project metadata, locked dependencies, and pip requirements |
| `.env.example` | Local configuration template |
| `launcher.js` | Forwards process output and signals for PM2 |
| `ecosystem.config.example.js` | PM2 and Cloudflare Tunnel process template |

Create `.env` and `ecosystem.config.js` locally from their examples; both local files are ignored by Git. `launcher.js` has no additional Node.js dependencies, but PM2 must be installed globally for deployment.

## Requirements

- Windows 10/11
- Python 3.11 through 3.13 for this project; YomiToku itself supports Python 3.10 through 3.13
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) for Python environments and dependencies
- [Node.js LTS and npm](https://nodejs.org/en/download) for PM2
- PM2 for managing the server and tunnel processes
- `cloudflared` for the Cloudflare Named Tunnel

## Clone and configure

Run these commands in PowerShell:

```powershell
git clone "https://github.com/<owner>/<repository>.git"
Set-Location "<repository>"
uv venv --seed
Copy-Item .env.example .env
npm install --global pm2
```

The project uses `uv` to create and run its virtual environment. Install the selected PyTorch build and project dependencies as described in [OCR for scanned PDFs](#ocr-for-scanned-pdfs). This keeps dependencies inside `.venv`; do not install them into the global Python environment.

The project sets `package = false`, so `uv` manages the environment while the application runs from source. When installing through `requirements.txt`, use `uv run --no-sync` so `uv` does not replace the selected PyTorch build. The locked `uv sync` workflow is also available when using the default PyTorch package source.

Install Node.js/npm and `cloudflared` before deploying with PM2. Cloudflare's [Windows installation instructions](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) cover `cloudflared`.

Edit `.env` and configure at least:

- `ALLOWED_DIRS`: one or more existing directories the server may manage, separated by `;`.
- `READ_ONLY_DIRS`: optional directories that MCP tools may read but never modify, separated by `;`. All descendants inherit read-only access. Leave empty to keep all allowed directories writable.
- `MCP_PATH`: replace the placeholder with a random, hard-to-guess path.
- `MCP_ALLOWED_HOSTS`: set the local hosts used by your MCP client. Add the public hostname only when using the tunnel.
- `OCR_DEVICE`: use `auto` to select CUDA when available and CPU otherwise, or override with `cpu`, `cuda`, or `cuda:<index>`.
- `OCR_MAX_PAGES_PER_CALL`: maximum OCR pages processed in one call; defaults to `2` and accepts values from `1` to `3`.
- `OCR_MIN_TEXT_CHARS`: in `auto` mode, OCR pages whose extracted text contains fewer non-whitespace characters than this threshold; defaults to `20`.
- `OCR_DEFAULT_DPI`: render resolution for OCR; defaults to `200` and is limited to `72`–`300`.
- `OCR_DEFAULT_LITE`: use YomiToku's lighter text-recognition model by default; defaults to `true`.
- `OCR_DEFAULT_IGNORE_RUBY`: omit detected ruby/furigana text by default; defaults to `false`.
- `OCR_TIMEOUT_SECONDS`: OCR time budget per `read_pdf` call; defaults to `90` seconds. A late out-of-memory failure can add up to `30` seconds for the fallback attempt.
- `OCR_MODE`: use `full` for YomiToku `DocumentAnalyzer` or `ocr_only` for its two-model text detector and recognizer; defaults to `full`.
- `OCR_MAX_BATCH_SIZE`: hard cap for recognizer batches; defaults to `16`, below YomiToku's default of `64`.
- `OCR_WIDTH_BUDGET`: dynamic-width recognizer batch budget; defaults to `4000`, below YomiToku's default of `8000`.
- `OCR_NUM_WORKERS`: recognizer crop-loading workers; defaults to `1`.
- `OCR_DETECTOR_LIMIT_SIZE`: optional YomiToku text detector `data.limit_size` override; leave empty to use its model default.
- `OCR_WORKER_IDLE_SECONDS`: shut down the OCR subprocess after this many idle seconds; defaults to `120`.
- `OCR_WORKER_MAX_PAGES`: recycle the OCR subprocess after this many successful pages; defaults to `5`.
- `OCR_WORKER_MAX_RSS_MB`: recycle the subprocess after a page if its resident memory reaches this limit; defaults to `2048` MB. RSS monitoring uses `psutil`.
- `LATEX_DEFAULT_ENGINE`: default engine for `compile_latex` when `engine="auto"` and no valid TeX magic comment is present; defaults to `lualatex`.
- `LATEX_BIN_DIR`: optional directory containing the LaTeX engine binaries; leave empty to search `PATH`.
- `LATEX_DISTRO`: use `auto`, `miktex`, or `texlive` to select safe engine flags; defaults to `auto` detection from the engine version.
- `LATEX_TIMEOUT_SECONDS`: default compile timeout in seconds; defaults to `90` and is capped at `110`.
- `LATEX_MAX_RUNS`: maximum passes for `runs="auto"`; defaults to `3` and accepts values from `1` to `3`.

Restart the MCP server after changing `.env` or application code so the new settings take effect.

## OCR for scanned PDFs

`read_pdf` runs OCR in a separate Python subprocess using newline-delimited JSON over standard input/output; it does not open a network port. The worker is stopped after the configured idle period, page count, or RSS threshold, so the operating system can reclaim its model memory without restarting the MCP server. Worker timeouts, crashes, and errors also terminate the child process.

The default `OCR_MODE=full` uses YomiToku's `DocumentAnalyzer`. Set `OCR_MODE=ocr_only` to use only YomiToku's `OCR` text detector and recognizer when layout and table analysis are not needed. With `OCR_DEFAULT_LITE=true`, both modes use `parseq-tiny-dynw-v4` with dynamic-width batching and bucketing. The batch-size, width-budget, worker-count, and optional detector-limit settings map to YomiToku's structured model configuration.

If the worker reports an out-of-memory error, `read_pdf` discards it and retries that page in a fresh worker with `OCR` mode, the lite recognizer, a smaller batch and width budget, one crop worker, and a reduced detector limit. After a successful fallback, only one OCR page is processed in that `read_pdf` call; later OCR pages are reported through the existing `truncated` and `next_start_page` fields. If fallback also fails, the warning includes summaries of both profiles. The existing path validation, sensitive-file restrictions, structured response, and `.ocr_cache` behavior are unchanged.

OCR model loading is lazy: importing or starting the server does not load the model, but the first OCR request downloads or loads model files and can take longer. The tool returns text and structured page metadata only; it does not return page images.

## Compile LaTeX documents

`compile_latex` compiles a `.tex` file into a PDF only when the source and output directories are inside `ALLOWED_DIRS`, writable, and free of blacklisted sensitive filenames. It accepts an allowlisted engine, `runs="auto"` or one to three passes, an optional output directory, auxiliary-file cleanup, and a timeout. Automatic engine selection checks the first lines for `% !TeX program = ...`, then uses `LATEX_DEFAULT_ENGINE`. Automatic passes repeat only when the log requests a rerun. Results include the PDF status and size plus bounded error and warning summaries; the full log is never returned.

Install [MiKTeX](https://miktex.org/download) or [TeX Live](https://www.tug.org/texlive/) on the server computer and ensure the selected engine is on `PATH`, or set `LATEX_BIN_DIR`. The server does not require LaTeX at startup: if an engine is missing or its required safety flags are unavailable, the tool reports an `unavailable` result. Concurrent compilations are limited to one. Changing `.env` settings or application code requires restarting the MCP server.

Compilation always disables shell escape (`--disable-write18` for MiKTeX or `-no-shell-escape` for TeX Live), uses non-interactive/error-stop options, and disables the LuaLaTeX socket library when supported. This prevents `\write18` system commands, but it does not sandbox TeX file access. In particular, LuaLaTeX's `io.open` remains available because `--safer` breaks common `luaotfload`/`fontspec` workflows. Compile only trusted documents in allowed directories. Packages such as `minted` that require shell escape are not supported.

YomiToku supports Python 3.10–3.13 and is licensed under **CC BY-NC-SA 4.0**. Its free license is for non-commercial and academic use; commercial use requires a separate license. Review the [YomiToku license and commercial-use guidance](https://github.com/KotaroKinoshita/yomitoku) before enabling OCR for your use case.

Choose the PyTorch build before installing `requirements.txt`. The default PyPI package source may install a CUDA-enabled PyTorch build. For CPU-only inference, install the CPU wheels into the project environment first:

```powershell
.venv\Scripts\python.exe -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

For CUDA inference, use the [official PyTorch installation selector](https://pytorch.org/get-started/locally/) to choose a build compatible with the installed NVIDIA driver, install that build into `.venv` first, and then install the project requirements:

```powershell
$env:PYTORCH_INDEX_URL = Read-Host "PyTorch wheel index URL from the official selector"
.venv\Scripts\python.exe -m pip install torch torchvision --index-url $env:PYTORCH_INDEX_URL
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The requirements include `yomitoku`, `pypdfium2`, `numpy`, and `psutil`; the PDF renderer processes only requested pages, and `psutil` enables OCR-worker RSS recycling. `read_pdf` accepts `use_ocr="auto"|"always"|"never"`, optional `ignore_ruby`, `dpi` (72–300), and `lite` overrides. In `auto` mode OCR runs only when a page's extracted text is below `OCR_MIN_TEXT_CHARS`. Each call processes no more than `OCR_MAX_PAGES_PER_CALL` OCR pages and reports `truncated` and `next_start_page` when more remain. OCR results are cached under the application cache directory, outside configured allowed roots.

## Run locally

To test the server directly:

```powershell
uv run --no-sync python server.py
```

By default, the server listens on `127.0.0.1:8000`. The MCP endpoint is `http://127.0.0.1:8000` followed by the value of `MCP_PATH` in `.env`. Add this URL to your MCP client as an HTTP/Streamable HTTP server.

To start the web UI in a separate terminal:

```powershell
uv run --no-sync python ui.py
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
| `read_pdf` | Extracts text from a page range and optionally OCRs scanned pages |
| `create_directory` | Creates a directory and missing parent directories |
| `move_file` | Moves a file between allowed directories |
| `copy_file` | Copies a file between allowed directories |
| `compile_latex` | Compiles a trusted `.tex` file with shell escape disabled |
| `hash_file` | Calculates a file's SHA-256 hash |
| `trash_file` | Moves a file or directory to the Windows Recycle Bin |

## Cloudflare Named Tunnel and PM2

The tunnel makes the server reachable from outside the computer. MCP tools can read and modify files in `ALLOWED_DIRS`, so **never publish the endpoint without authentication**. `host_origin_protection` and `MCP_ALLOWED_HOSTS` restrict hosts and origins, but they do not authenticate users. Protect the tunnel hostname with Cloudflare Access and restrict which users can connect. Never expose the web UI.

1. Install `cloudflared`, create a Named Tunnel, and configure its hostname to forward requests to `http://127.0.0.1:8000`.
2. Create and test the Cloudflare Access application described below before enabling remote access.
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

The deployment uses PM2 to keep the server and tunnel running. `ecosystem.config.js` contains machine-specific settings and is ignored by Git. Keep the MCP service bound to localhost behind the tunnel, and do not add the management UI port to the tunnel ingress.

PM2 can also restart the MCP process if its total memory exceeds a limit. This is a separate safeguard from the OCR worker's own recycling:

```javascript
{
  name: "mcp-server",
  max_memory_restart: "2G"
}
```

Set `max_memory_restart` on the server app in the PM2 ecosystem configuration and choose a limit suitable for the host. A PM2 restart interrupts active requests; normal OCR memory recovery should be handled by the worker first.

### Choose an ingress authentication method

For Gemini Web at `https://gemini.google.com/customize/connectors`, use a Cloudflare Access **Self-Hosted** application with **Managed OAuth (beta)** and **Dynamic Client Registration (DCR)** enabled. Gemini Web's custom connector runs from Google's cloud and generally cannot send custom HTTP headers such as Service Token headers or join a private network such as Tailscale or WireGuard.

For non-browser MCP clients, such as a CLI, VS Code, or a local agent, Service Tokens or a private network can be alternatives when that client supports custom HTTP headers or private network connectivity:

- A Cloudflare Access Service Token uses the `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers. Store these credentials only in the client's protected secret store; do not put them in the repository or a shared configuration file.
- Tailscale or WireGuard can provide private network access for clients that can join the same private network. Keep the MCP service inaccessible from the public network except through the intended authenticated route.

These controls have different roles:

- `cert.pem` is an administrative credential for the `cloudflared` CLI to manage tunnels in an account. It is not MCP client authentication.
- A tunnel credentials `.json` file or tunnel token runs one specific tunnel. It does not authenticate MCP users.
- HTTPS/TLS encrypts traffic in transit; it does not decide which users may access the MCP endpoint.
- Cloudflare Access restricts who is allowed to reach the MCP endpoint.

### Isolate multiple devices

When running a server on more than one machine, isolate access and revocation per machine: use one tunnel, one subdomain, one `MCP_PATH`, and one Cloudflare Access application per device. Do not copy `cert.pem` to a secondary machine. Use a remotely-managed tunnel on that machine and run it using only that tunnel's token.

### Create a Cloudflare Access application with Managed OAuth

Install the Cloudflare CLI and authenticate:

```shell
npm install --global cf
cf auth login
```

Create a Self-Hosted Access application with a policy limited to the intended owner. The following JSON enables Managed OAuth and DCR for the Google redirect URI patterns used by Gemini:

```json
{
  "name": "<app-name>",
  "domain": "<subdomain>.<domain>",
  "type": "self_hosted",
  "session_duration": "24h",
  "oauth_configuration": {
    "enabled": true,
    "dynamic_client_registration": {
      "enabled": true,
      "allow_any_on_localhost": false,
      "allow_any_on_loopback": false,
      "allowed_uris": [
        "https://oauth-redirect.googleusercontent.com/r/*",
        "https://oauth-redirect-sandbox.googleusercontent.com/r/*",
        "https://oauth-redirect-test.googleusercontent.com/r/*",
        "https://oauth-redirect.googleusercontent.com/a/*",
        "https://oauth-redirect-sandbox.googleusercontent.com/a/*",
        "https://oauth-redirect-test.googleusercontent.com/a/*"
      ]
    }
  },
  "policies": [
    {
      "name": "Allow Owner Only",
      "decision": "allow",
      "precedence": 1,
      "include": [
        {
          "email": {
            "email": "<owner-email>"
          }
        }
      ]
    }
  ]
}
```

Test the payload using the CLI's `--dry-run` option before creating or updating the application. The `applications create` and `applications update` commands take JSON inline with `--body`; they do not accept `--body @file`. If you save a payload as a temporary JSON file, remove it after use and ensure it is not committed. Before using `applications update`, retrieve the current application with `applications get <app-id>`: update replaces the full application object, so retain every setting that should remain configured. The `cf tunnels list` command no longer uses a `--tun-types` flag.

Example CLI command shapes:

```shell
cf applications create --dry-run --body '<inline-json-payload>'
cf applications create --body '<inline-json-payload>'
cf applications get "<app-id>"
cf applications update "<app-id>" --body '<complete-inline-json-payload>'
```

#### Verify the OAuth endpoints

Before adding the connector, verify the resource and authorization-server metadata. A request to `https://<subdomain>.<domain>/<MCP_PATH>` without a token should return HTTP `401 Unauthorized`, not a `302` redirect, and include a `Www-Authenticate` header with `Bearer realm="OAuth"` and a `resource_metadata` URL. When `MCP_PATH` is `/mcp`, this is the `/mcp` endpoint.

```shell
curl -i "https://<subdomain>.<domain>/mcp"
curl -i "https://<subdomain>.<domain>/.well-known/cloudflare-access-protected-resource/<path>"
curl -i "https://<team-name>.cloudflareaccess.com/.well-known/oauth-authorization-server"
```

The protected-resource metadata endpoint should return HTTP `200 OK` with OAuth resource metadata. The authorization-server metadata endpoint should return OAuth server metadata, including authorization, token, and registration endpoints. Use the actual MCP path in place of `<path>` when querying the protected-resource metadata URL.

### Connect Gemini Web

1. Open `https://gemini.google.com/customize/connectors` in a browser and select `+ Custom`.
2. Enter the complete MCP URL: `https://<subdomain>.<domain>/<MCP_PATH>`.
3. Leave Client ID and Client secret blank in Additional settings to use Dynamic Client Registration.
4. Complete Google's account-linking screen, then complete Cloudflare Access One-time PIN verification using `<owner-email>`.

Cloudflare may show a neutral message for an email address not included in the Access policy; no code is sent and access remains denied. If Access is enabled after a connector was first added without authentication, reconnecting the old entry may fail. Delete the old connector and add it again using `+ Custom`.

### CLI and Windows PowerShell notes

In `cf` v1.2.0, `applications create` and `applications update` accept `--body` as inline JSON, not `--body @file`. In Git Bash, a JSON file can be passed as `--body "$(cat app.json)"`. In Windows PowerShell 5.1, passing a JSON string containing spaces through the `cf.cmd` shim may strip quotes or split the argument. As an alternative, invoke the package's Node.js entry point directly with `child_process.spawnSync`, passing arguments as an array, and ensure the JSON file is UTF-8 without a BOM. Always run a dry-run first and inspect the resulting application configuration.

### Optional Hardening

Cloudflare Access is the primary user access control. As an additional layer, configure `cloudflared` to validate the Access JWT in `Cf-Access-Jwt-Assertion` before forwarding to the origin, or implement JWT validation in the application. For `cloudflared`, add an `originRequest.access` block under the specific hostname ingress rule in `config.yml`:

```yaml
ingress:
  - hostname: <subdomain>.<domain>
    service: http://127.0.0.1:8000
    originRequest:
      access:
        required: true
        teamName: <team-name>
        audTag:
          - <app-id>
  - service: http_status:404
```

## Security and local files

- Grant access only to directories the server needs using `ALLOWED_DIRS`. Use `READ_ONLY_DIRS` for roots that should not be modified; all their descendants are read-only. The `trash_file` tool moves items to the Windows Recycle Bin instead of permanently deleting them.
- Sensitive files, including `.env`, private keys, and credential/token-like files, are blocked from file operations. Keep `.env` and other secrets outside allowed directories where practical.
- There is no shell or command-execution tool. Keep the management UI bound to localhost and never expose its port through the tunnel.
- Use a random `MCP_PATH` as an additional hard-to-guess routing layer, not as a replacement for Cloudflare Access authentication.
- `.env` and `ecosystem.config.js` may contain private configuration. Do not commit or share them.
- `.env.example` and `ecosystem.config.example.js` contain placeholders; copy and customize them on your own machine.
- Run the server under a Windows account with only the permissions it needs.
