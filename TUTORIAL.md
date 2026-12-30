# MCP Local Server — installation and configuration

[Project overview](README.md) · [Tool catalog](README.md#mcp-tools) · [Local check](#verify-the-connection) · [Troubleshooting](#troubleshooting)

Use **PowerShell on Windows 10 or 11**. Start with the local server. A browser is needed for account consent or for a connector that only offers a graphical interface. The optional management UI, Node.js, PM2 and Cloudflare can all wait until you have a working local connection.

For the shortest route, finish the five local sections through **Verify the connection**. The example uses loopback only. After you see the access modes, you can connect your client and skip the deployment sections.

| I want to… | Go to |
| --- | --- |
| Run the server locally | [Prerequisites](#prerequisites) → [Workspace](#create-a-local-workspace) → [Profiles](#installation-profiles) → [Start](#start-the-server) → [Check](#verify-the-connection) |
| Enable an optional feature | [Word and Mendeley](#mendeley-authorization) · [LaTeX](#latex-executables) · [OCR and GPU](#ocr-and-gpu) · [Audio](#audio-transcription) · [Git and Node](#git-and-node) |
| Connect from another network | [Cloudflare](#remote-access-with-cloudflare) → [Remote verification](#verify-remote-access) → [Gemini Web](#gemini-web) |
| Manage a running instance | [PM2](#process-management-with-pm2) · [Configuration reference](#configuration-reference) · [Updates and tests](#updates-and-tests) |

## Prerequisites

Use Git and a Python 3.11–3.13 environment. The examples use Python 3.12. With Windows Package Manager:

```powershell
winget install --id Git.Git --exact
winget install --id astral-sh.uv --exact
```

Skip packages you already have. Open a new PowerShell session so it picks up changes to `PATH`.

```powershell
git --version
uv --version
uv python install 3.12
```

If you already have a checkout, go to its root. Otherwise, supply the clone URL of your repository:

```powershell
$repoUrl = Read-Host 'Repository clone URL'
git clone $repoUrl mcp-workspace
Set-Location .\mcp-workspace
```

Run the remaining commands from the project root. The setup script creates `.venv`. Use a dedicated environment because uv removes packages outside the selected profile.

## Create a local workspace

The first-run example creates a writable `sandbox\work` folder and a read-only `sandbox\sources` folder for originals. Keep the repository root, token storage and other private directories outside the allowed roots. For an existing configuration, skip the initialization block and continue to [installation profiles](#installation-profiles).

```powershell
& {
    $ErrorActionPreference = 'Stop'
    if (Test-Path .env) { throw 'Existing .env found. Keep it and continue to Installation profiles.' }
    if (Test-Path local.toml) { throw 'Existing local.toml found. Keep it and continue to Installation profiles.' }
    $workspaceDir = New-Item -ItemType Directory -Force -Path .\sandbox\work
    $sourceDir = New-Item -ItemType Directory -Force -Path .\sandbox\sources

    $envSettings = @{
        MCP_HOST          = '127.0.0.1'
        MCP_PORT          = '8000'
        MCP_PATH          = '/' + [guid]::NewGuid().ToString('N')
        MCP_ALLOWED_HOSTS = '127.0.0.1:8000,localhost:8000'
    }
    $envLines = foreach ($line in Get-Content .env.example -Encoding UTF8) {
        $key = ($line -split '=', 2)[0]
        if ($envSettings.ContainsKey($key)) { "$key=$($envSettings[$key])" } else { $line }
    }
    $envFile = Join-Path $PWD.Path '.env'
    $stream = [IO.File]::Open($envFile, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes(($envLines -join [Environment]::NewLine) + [Environment]::NewLine)
        $stream.Write($bytes, 0, $bytes.Length)
    } finally {
        $stream.Dispose()
    }

    $workToml = $workspaceDir.FullName.Replace('\', '\\')
    $sourceToml = $sourceDir.FullName.Replace('\', '\\')
    $localToml = @(
        '[workspace]'
        'allowed_dirs = ['
        "    `"$workToml`","
        "    `"$sourceToml`","
        ']'
        'read_only_dirs = ['
        "    `"$sourceToml`","
        ']'
        ''
        '[tools]'
        'word = false'
        'pptx = false'
        'local_ai = false'
        'latex = false'
        'typst = false'
        'mendeley = true'
    )
    $localFile = Join-Path $PWD.Path 'local.toml'
    $localStream = [IO.File]::Open($localFile, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
    try {
        $localBytes = [Text.Encoding]::UTF8.GetBytes(($localToml -join [Environment]::NewLine) + [Environment]::NewLine)
        $localStream.Write($localBytes, 0, $localBytes.Length)
    } finally {
        $localStream.Dispose()
    }
}
```

The random path is generated locally and saved in `.env`. Keep it private. Workspace roots are written to `local.toml` as arrays of absolute directory paths (escape backslashes as `\\` in TOML strings, or manage folders through the [local web UI](#optional-local-ui)). A read-only directory must also be within an allowed root to be visible. A parent marked read-only protects its entire subtree.

## Installation profiles

**1. Configure `.env` and `local.toml`.** The [workspace example](#create-a-local-workspace) creates `.env` (secrets, host/port bindings, and optional binary paths) and `local.toml` (non-secret workspace directories and module toggles). If you skipped that step, copy both templates before editing `local.toml` (or manage folders and module switches via the [local web UI](#optional-local-ui)). Existing `ENABLE_*`, `ALLOWED_DIRS`, and `READ_ONLY_DIRS` entries in `.env` remain supported as a legacy fallback:

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
if (!(Test-Path local.toml)) { Copy-Item local.toml.example local.toml }
notepad local.toml
```

| `local.toml` (`[tools]`) / legacy `.env` flag | Missing or blank | Effect |
| --- | --- | --- |
| `word` / `ENABLE_WORD_TOOLS` | `true` | Adds `--extra word` for DOCX. `local.toml.example` explicitly sets `false` for a lightweight Base install. |
| `pptx` / `ENABLE_PPTX_TOOLS` | `false` | Adds `--extra pptx` for local PPTX inspection, reading, template editing, and slide rendering (`render_pptx_slides` also requires LibreOffice/`soffice`). |
| `local_ai` / `ENABLE_LOCAL_AI_TOOLS` | `false` | Adds `--extra ai` for OCR and audio. |
| `latex` / `ENABLE_LATEX_TOOLS` | `false` | Registers LaTeX tools using Base packages. See [external executables](#latex-executables). |
| `typst` / `ENABLE_TYPST_TOOLS` | `false` | Registers Typst tools using Base packages and the local `typst` CLI. See [Typst CLI](#typst-cli). |
| `skills` / `ENABLE_SKILLS_TOOLS` | `false` | Registers Agent Skills tools (`list_skills`, `get_skill`, `skill_usage_report`) using Base packages and `~/.agents`. |
| `mendeley` / `ENABLE_MENDELEY_TOOLS` | `true` | Requires Word and both client credentials. See [authorization](#mendeley-authorization). |

Precedence for tool toggles is: **process environment variables > `local.toml` > `.env` > built-in defaults**. In `.env`, use `1/0`, `true/false`, `yes/no` or `on/off`. In `local.toml`, use native TOML booleans (`true` / `false`).

**2. Synchronize packages.** Stop the server before changing packages. Run:

```powershell
.\setup.ps1
```

For LaTeX alone, set Word and local AI to `false` and LaTeX to `true`. Rerun setup after each profile change, then restart MCP and refresh client tools. The script runs `uv sync` with the selected extras from `pyproject.toml` and `uv.lock`. It removes packages no longer needed by the selected profile, including manually added packages. Keep using the project's interpreter to start the server.

| Command | Purpose |
| --- | --- |
| `.\setup.ps1 -DryRun` | Show the tool flags and selected commands. |
| `.\setup.ps1 -PruneCache` | Sync and run `uv cache prune` to remove unused cache entries after disabling heavy features. Downloaded model files have separate storage. |
| `.\setup.ps1 -Dev` | Include pytest. Repeat `-Dev` on later syncs to keep it. |
| `uv run --no-project python scripts/sync_env.py` | Run without PowerShell. With Python 3.11+ on PATH, use `python scripts/sync_env.py`. Flags are `--dry-run`, `--dev` and `--prune-cache`. |

Plain `uv sync` selects Base only. The legacy `python install.py` and `requirements*.txt` profiles support pip installations and do not remove obsolete packages.

## Start the server

**Terminal A**, in the project root:

```powershell
.\.venv\Scripts\python.exe server.py
```

Leave the terminal running. By default the MCP server listens on `127.0.0.1:8000`. Stop it with **Ctrl+C**. Use the same command after changing startup settings.

## Verify the connection

**Terminal B**, in the same project root, runs a read-only MCP request. It loads the configured path, opens a Streamable HTTP session and prints only the number of tools and the access modes. The directory names and credentials stay out of the output.

```powershell
@'
import asyncio
from fastmcp import Client
from config import MCP_PORT, MCP_PATH

async def check():
    async with Client(f"http://127.0.0.1:{MCP_PORT}{MCP_PATH}") as client:
        tools = await client.list_tools()
        roots = await client.call_tool("list_allowed_dirs", {})
        print("Tools:", len(tools))
        print("Access modes:", [row["mode"] for row in roots.data])

asyncio.run(check())
'@ | .\.venv\Scripts\python.exe -
```

Expect 35 tools in Base and access modes `read-write` and `read-only` for the example workspace. Word adds 3, PowerPoint adds 4, LaTeX adds 4, Typst adds 2, local AI adds 2, and configured Mendeley adds 6. A change to the count after restarting is a quick check that the intended profile loaded.

### Connect an MCP client

To get the complete local URL for a trusted client, run in Terminal B:

```powershell
.\.venv\Scripts\python.exe -c "from config import MCP_PORT, MCP_PATH; print(f'http://127.0.0.1:{MCP_PORT}{MCP_PATH}')"
```

For example, if you already use Codex CLI, register the local server directly from PowerShell:

```powershell
$localUrl = .\.venv\Scripts\python.exe -c "from config import MCP_PORT, MCP_PATH; print(f'http://127.0.0.1:{MCP_PORT}{MCP_PATH}')"
codex mcp add local-files --url $localUrl
codex mcp list
```

This saves the endpoint in your client configuration. If you rotate the path, remove the old entry with `codex mcp remove local-files` and add it again. Keep the URL and the output of `codex mcp list` private.

For a client with a settings screen, select **Streamable HTTP** (sometimes labeled **HTTP**) and paste the local URL. A cloud-hosted client needs a reachable, authenticated URL. See [remote access](#remote-access-with-cloudflare).

Ask the client to call `list_allowed_dirs` and list the writable folder. Both operations are read-only. If the tool list is stale, restart the client connection.

### Optional local UI

The CLI configuration above is sufficient. To browse files and manage allowed roots in a browser, use a separate terminal:

```powershell
.\.venv\Scripts\python.exe ui.py
```

Open `http://127.0.0.1:8001` locally. Keep the UI on loopback. Its controls write non-secret workspace settings (`allowed_dirs`, `read_only_dirs` with per-folder `RW`/`RO` toggles) and optional module switches directly to `local.toml` without touching or exposing `.env` secrets. Directory changes hot-reload immediately; module toggle changes apply after restarting the MCP server (and running `.\setup.ps1` if a newly enabled Python extra is not yet installed). Do not publish the UI port through a tunnel.

## Optional components

Follow only the sections you need. Stop the local server before changing its environment and restart it afterward. Commands below use the same project root and virtual environment as the local check.

### Mendeley authorization

Word can read and edit DOCX locally with empty Mendeley credentials. To use your cloud library, enable `word = true` and `mendeley = true` in `local.toml` (or via `ui.py`), then run `.\setup.ps1`.

**Browser — app registration.** Open [Mendeley My Apps](https://dev.mendeley.com/myapps.html). Register a personal application with the Authorization Code flow. Copy the exact `MENDELEY_REDIRECT_URI` from `.env.example` into the app's redirect field, including the port and path. The callback must stay local. Keep the client ID and secret private.

**PowerShell — save the credentials.** This writes the two values to the ignored `.env` using hidden prompts. They stay out of command history. The login script reads the callback and token path from your configuration.

```powershell
$saveCredentials = @'
from getpass import getpass
from dotenv import set_key
from pathlib import Path

if not Path('.env').is_file():
    raise SystemExit('Create .env first.')
client_id = getpass('Client ID: ').strip()
secret = getpass('Client secret: ').strip()
if not client_id or not secret:
    raise SystemExit('Both credentials are required.')
set_key('.env', 'MENDELEY_CLIENT_ID', client_id)
set_key('.env', 'MENDELEY_CLIENT_SECRET', secret)
'@
.\.venv\Scripts\python.exe -c $saveCredentials
```

Prefer an interactive terminal for hidden input. If you use a shell without a console for `getpass`, use a private local editor for the two blank lines instead. Keep `MENDELEY_TOKEN_PATH` outside shared folders. The default `.mendeley_tokens.json` lives in the project root, is ignored by Git and is filtered by the server's file tools. Add a custom filename to local Git excludes if it falls inside a repository.

```powershell
.\.venv\Scripts\python.exe scripts/mendeley_auth.py
```

**Browser — sign in and approve library access.** The CLI opens the authorization page, checks the callback state and closes the loopback listener after login or a three-minute timeout. Use the same credentials and token path for the script and server. After the success message, restart MCP, reconnect and try `mendeley_list_folders`. Both credentials must be present for registration. A missing or revoked token requires another login. The client refreshes expiring tokens automatically.

The grant lets users of this MCP server access the authorized library. Restrict who can reach the endpoint. See [library operations and previews](README.md#mendeley-library).

### LaTeX executables

The Python dependency installer registers no system executables. With the LaTeX flag active, `check_bib_refs` works immediately. For compilation, linting and bibliography processing, install one TeX distribution on the server. For example:

```powershell
winget install --id MiKTeX.MiKTeX --exact
```

Reopen PowerShell after installation and verify the binaries:

```powershell
Get-Command pdflatex, xelatex, lualatex, chktex, biber, bibtex -ErrorAction SilentlyContinue
```

An existing [TeX Live](https://www.tug.org/texlive/) installation works too. If a command is missing, use the distribution's package manager to add the corresponding binaries and language packages. In MiKTeX, initial package synchronization or approval may open the MiKTeX Console. If several distributions share `PATH`, specify their binary directory and distribution in [the LaTeX settings](#latex-settings).

For a first check, put a trusted `main.tex` in the writable workspace and call `check_bib_refs`, then `check_latex` and `compile_latex`. If the paper needs a bibliography, run `run_bib` after the first compilation and compile again. See [LaTeX behavior and safety](README.md#compile-latex-documents).

### Typst CLI

With `typst = true` in `local.toml` (or legacy `ENABLE_TYPST_TOOLS=true`), the server uses the local `typst` executable without additional Python packages. Install Typst on Windows via winget:

```powershell
winget install --id Typst.Typst --exact
```

Reopen PowerShell and verify with `typst --version`. If `typst` is not on `PATH`, set `TYPST_BIN` in `.env` to the full executable path or its containing folder. See [Typst compilation and sandboxing](README.md#compile-typst-documents).

### OCR and GPU

Digital text and PNG rendering work with `local_ai = false`. To enable local OCR and transcription, set `local_ai = true` in `local.toml` (or toggle it in `ui.py`), run `.\setup.ps1`, and restart the server. Use `.\setup.ps1 -PruneCache` after disabling to clean unused uv cache entries. The AI extra includes YomiToku, which pulls in PyTorch. Models load on first use. Check GPU availability after setup:

```powershell
.\.venv\Scripts\python.exe -c "import torch; print(torch.__version__, 'CUDA available:', torch.cuda.is_available())"
```

Test one scanned page using `read_pdf`. The first request can take longer while weights download. [OCR behavior and licensing](README.md#ocr-for-scanned-pdfs) describes resource limits and fallback.

### Audio transcription

The same AI extra includes faster-whisper and PyAV. If either OCR or audio packages are missing, rerun `.\setup.ps1` and restart MCP. Each feature checks its dependencies separately.

The worker loads only on demand. For GPU transcription, check the [faster-whisper GPU requirements](https://github.com/SYSTRAN/faster-whisper#gpu). CPU operation needs no CUDA libraries. Specify the audio language or set `WHISPER_DEFAULT_LANGUAGE=auto` for detection. Use `transcribe_audio` with a short allowed recording first, then poll `job_status` and retrieve `job_result`.

### Git and Node

The Git tools use the local Git executable. For commits, set the author **in the target repository**. This server disables global Git configuration for its Git operations.

```powershell
$repo = Read-Host 'Path of the allowed Git repository'
git -C $repo config --local user.name (Read-Host 'Commit name')
git -C $repo config --local user.email (Read-Host 'Commit email')
git -C $repo status --short
```

For the restricted Node tools or PM2, install Node.js LTS. Reopen PowerShell and verify the commands:

```powershell
winget install --id OpenJS.NodeJS.LTS --exact
node --version
npm.cmd --version
```

Use `npm.cmd` on Windows if PowerShell blocks `npm.ps1`. Install `pnpm` separately if your project uses it. Review project scripts before allowing execution.

## Remote access with Cloudflare

**Stop here for local-only use.** A tunnel makes your computer reachable from the internet. A tunnel credential starts the connector. Access authenticates the people or services using it. A hidden MCP path, a hostname check and HTTPS cannot enforce a user policy on their own.

Use a hostname under a zone you control, a Cloudflare account with permission to manage tunnels and Access, and a working local server. The commands below cover one **locally managed named tunnel**. Run the steps in order. Start the connector only after the Access policy exists. Never route the management UI.

### Choose who can connect

| Client | Authentication |
| --- | --- |
| Local MCP client on the same PC | Use loopback. No tunnel required. |
| Client on your private network | A private route such as Tailscale or WireGuard can avoid a public hostname. Enforce access on that network. |
| Remote OAuth-capable MCP client | Use an owner-only self-hosted Access app with Managed OAuth and a restricted redirect URI list. |
| Trusted automated client that supports custom headers | A Cloudflare Access Service Auth policy and Service Token can be used instead. Keep `CF-Access-Client-Id` and `CF-Access-Client-Secret` in the client's secret store. |

The rest of this section assumes the OAuth option on a new dedicated hostname. Use a separate tunnel, hostname, endpoint path and Access application per machine for independent revocation. A locally managed tunnel's `cert.pem` grants administrative privileges. For a secondary device, prefer a remotely managed tunnel provisioned with its own tunnel token. Keep account certificates on the administrative computer.

### Create a named tunnel

Install [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) and the [Cloudflare CLI](https://developers.cloudflare.com/cf/get-started/). The `cf` CLI uses Node.js. See [Git and Node](#git-and-node).

```powershell
winget install --id Cloudflare.cloudflared --exact
npm.cmd install --global cf
```

Reopen PowerShell if needed. From the project root:

```powershell
cloudflared --version
cf --version
cloudflared tunnel login
cf auth login
cf auth whoami
```

**Browser — Cloudflare authorization.** Approve the zone for tunnel administration and sign the CLI into the same account. An existing Zero Trust team and a working login method are needed for the policy. If these are missing, use the Zero Trust dashboard to initialize the team and enable an identity provider or One-time PIN. Return to the terminal for the tunnel and policy commands.

```powershell
$tunnelName = Read-Host 'Unique tunnel name'
$publicName = (Read-Host 'Dedicated public hostname without scheme or path').Trim().ToLowerInvariant()
if ($publicName -notmatch '^[a-z0-9][a-z0-9.-]+\.[a-z]{2,}$') { throw 'Enter a bare DNS hostname' }
cloudflared tunnel create $tunnelName
cloudflared tunnel list
```

Note the tunnel UUID and the credentials JSON path printed by the create command. Do not share the file. Leave the tunnel stopped for now.

### Protect the hostname with Access

Use a self-hosted application covering the **whole hostname** so the OAuth discovery routes are covered too. The policy below admits one email. Obtain the exact redirect URI from the MCP client or its provider. When the client generates a different path per connection, use its documented, narrow redirect pattern. Keep arbitrary loopback and localhost registration disabled for a cloud client.

Check the commands offered by your CLI version:

```powershell
cf zero-trust access applications create --help
cf zero-trust access applications list
```

If your version uses `cf applications` as the shorter command, use that prefix throughout, including in the Node argument array below. For that variant use `[entry, 'applications', 'create']`. The [Access CLI reference](https://developers.cloudflare.com/cloudflare-one/access-controls/cli-commands/) documents the command family. Check the available apps first to avoid creating a duplicate.

```powershell
$ownerEmail = Read-Host 'Email permitted by the Access policy'
$callback = Read-Host 'HTTPS redirect URI or provider-approved pattern for the MCP client'
if ($callback -notmatch '^https://[^/*\s]+/') { throw 'Supply a specific HTTPS callback host and path' }
$accessApp = @{
    name = "MCP $tunnelName"
    domain = $publicName
    type = 'self_hosted'
    session_duration = '24h'
    oauth_configuration = @{
        enabled = $true
        dynamic_client_registration = @{
            enabled = $true
            allow_any_on_localhost = $false
            allow_any_on_loopback = $false
            allowed_uris = @($callback)
        }
    }
    policies = @(@{
        name = 'Allow owner only'
        decision = 'allow'
        precedence = 1
        include = @(@{ email = @{ email = $ownerEmail } })
    })
}
$body = $accessApp | ConvertTo-Json -Depth 12 -Compress
```

The following PowerShell helper passes inline JSON to the global npm CLI as one argument. This avoids Windows PowerShell 5.1 splitting JSON at spaces or stripping quotes in the `cf.cmd` wrapper. It takes the script path from the installed package. Use `--body` with the JSON itself. A filename prefixed with `@` is not an inline body.

```powershell
$cfPackage = Join-Path (npm.cmd root --global) 'cf'
$cfBin = (Get-Content (Join-Path $cfPackage 'package.json') -Raw | ConvertFrom-Json).bin
if ($cfBin -isnot [string]) { $cfBin = $cfBin.cf }
$cfEntry = Join-Path $cfPackage $cfBin
function New-PrivateAccessApp {
    param([switch]$Preview)
    $env:MCP_ACCESS_BODY = $body
    try {
        @'
const { spawnSync } = require("node:child_process");
const [entry, mode] = process.argv.slice(2);
const args = [entry, "zero-trust", "access", "applications", "create"];
if (mode === "preview") args.push("--dry-run");
args.push("--body", process.env.MCP_ACCESS_BODY);
const result = spawnSync(process.execPath, args, {stdio: "inherit", shell: false});
process.exit(result.status ?? 1);
'@ | node - $cfEntry $(if ($Preview) { 'preview' } else { 'create' })
        if ($LASTEXITCODE -ne 0) { throw 'Cloudflare CLI rejected the application. Keep the tunnel stopped.' }
    } finally {
        Remove-Item Env:MCP_ACCESS_BODY -ErrorAction SilentlyContinue
    }
}
New-PrivateAccessApp -Preview
```

Check the account, hostname, exact owner and redirect list. Only after a successful dry run:

```powershell
New-PrivateAccessApp
$appId = Read-Host 'Access application ID from the response'
cf zero-trust access applications get $appId
```

Confirm that Managed OAuth, dynamic registration, and the single-owner Allow policy are present. Review the [Managed OAuth settings](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/). For an existing app, get the full configuration and merge changes before `applications update`. An update replaces the whole resource. Preserve all other fields and preview with `--dry-run`.

**Dashboard fallback.** If the CLI lacks the application fields, use **Zero Trust → Access → Applications**. Create or edit a self-hosted app for the hostname, add an Allow rule for the owner's exact email, and enable Managed OAuth and dynamic registration under Advanced settings. Restrict redirect URIs to your client. Copy the application **AUD** value for tunnel-side validation. Check the owner policy before continuing.

### Configure ingress and DNS

Add only the new hostname to the existing local Host list. The following example assumes the local defaults from the initial setup and a dedicated new hostname. Preserve additional hosts if you already use them.

```powershell
$allowedHosts = "127.0.0.1:8000,localhost:8000,$publicName"
.\.venv\Scripts\python.exe -c "from dotenv import set_key; import sys; set_key('.env', 'MCP_ALLOWED_HOSTS', sys.argv[1])" $allowedHosts
```

Restart `server.py` in Terminal A and recheck the local connection. In the remote setup terminal, use the actual tunnel UUID, Zero Trust team **name** and Access **application audience (AUD) tag**. The AUD tag differs from the application ID used by the API. The example validates the Access assertion at the connector before forwarding to the origin.

```powershell
$tunnelId = [guid]::Parse((Read-Host 'Tunnel UUID')).ToString()
$teamName = Read-Host 'Zero Trust team name only'
$audience = Read-Host 'Access application AUD tag'
if ($teamName -notmatch '^[a-zA-Z0-9-]+$' -or $audience -notmatch '^[a-zA-Z0-9_-]+$') { throw 'Check team name and AUD tag' }
$credentialFile = Join-Path $HOME ".cloudflared\$tunnelId.json"
if (-not (Test-Path -LiteralPath $credentialFile)) { throw 'Check the tunnel credentials location' }
$configFile = Join-Path $PWD 'config.yml'
if (Test-Path $configFile) { throw 'Merge the ingress rule into your existing config.yml instead of replacing it.' }
@"
tunnel: $tunnelId
credentials-file: '$($credentialFile.Replace("'","''"))'
ingress:
  - hostname: $publicName
    service: http://127.0.0.1:8000
    originRequest:
      access:
        required: true
        teamName: $teamName
        audTag:
          - $audience
  - service: http_status:404
"@ | Set-Content -Path $configFile -Encoding UTF8
cloudflared tunnel --config $configFile ingress validate
cloudflared tunnel --config $configFile ingress rule "https://$publicName/"
```

Check that the selected rule forwards only to the MCP port and ends in a catch-all `404`. Leave port `8001` private. After verifying the Access policy, publish the DNS route and start the connector in the foreground:

```powershell
cloudflared tunnel route dns $tunnelId $publicName
cloudflared tunnel --config $configFile run $tunnelId
```

The second command occupies the terminal. Stop it with **Ctrl+C**. Keep `config.yml`, the tunnel JSON and administrative certificate private. See the [tunnel CLI guide](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/create-local-tunnel/) and [ingress rules](https://developers.cloudflare.com/tunnel/advanced/local-management/configuration-file/).

### Verify remote access

In a new terminal in the project root:

```powershell
$publicName = Read-Host 'Protected hostname'
$mcpPath = .\.venv\Scripts\python.exe -c "from config import MCP_PATH; print(MCP_PATH)"
$remoteUrl = "https://$publicName$mcpPath"
curl.exe -sS -D - -o NUL $remoteUrl
```

With Managed OAuth, an unauthenticated call should return **401** with a Bearer challenge containing a `resource_metadata` URL. A login redirect typically means browser-only protection. If the anonymous request reaches the origin, stop the tunnel and review the Access application and policy before connecting a client.

Read the two metadata URLs from the challenge and the returned `authorization_servers` array. Check the actual issuer for your account.

```powershell
$resourceMetadata = Read-Host 'HTTPS resource_metadata URL from the challenge'
$resource = Invoke-RestMethod -Uri $resourceMetadata
$resource.resource
$issuer = $resource.authorization_servers[0].TrimEnd('/')
$oauth = Invoke-RestMethod -Uri "$issuer/.well-known/oauth-authorization-server"
$oauth | Select-Object issuer, authorization_endpoint, token_endpoint, registration_endpoint
```

Both metadata requests should succeed. For DCR the response must include a registration endpoint. Test an authorized client with `list_allowed_dirs` before trying any writes. Recheck the anonymous response whenever you change the tunnel or policy.

### Gemini Web

**Browser — connector settings and OAuth approval.** For an account with custom connectors available, open [Gemini connectors](https://gemini.google.com/customize/connectors). Add a custom connector, use the complete URL from `$remoteUrl` (including the random path), and use dynamic registration if offered. With DCR, leave the client ID and secret blank. Complete the account-linking prompts and the Cloudflare Access login using the authorized email.

If registration fails, check the exact redirect URI requested by the client against the Access allowlist. Admit only the callback patterns documented by that provider for your account. A denied address may see the same generic sign-in response without receiving a code. If you created the connector before protecting the hostname, remove that entry and reconnect after verifying Access.

## Process management with PM2

PM2 is optional. Test in the foreground first and stop the foreground copies with **Ctrl+C**. Use [Node LTS](#git-and-node). Run the following commands from the project root as the same Windows user.

```powershell
npm.cmd install --global pm2
pm2.cmd --version
```

Generate the ignored `ecosystem.config.js` from the supplied template. This sets both working directories and the Python executable using the current checkout. Leave the tunnel name blank for **local only**. For remote access, supply the name of the tunnel you already protected and tested. Both processes use `launcher.js`.

```powershell
if (Test-Path .\ecosystem.config.js) { throw 'Review the existing PM2 file before making changes.' }
$env:MCP_TUNNEL_NAME = Read-Host 'Verified tunnel name (Enter for local only)'
@'
const fs = require('node:fs');
const path = require('node:path');
const config = require('./ecosystem.config.example.js');
const root = process.cwd();
const server = config.apps.find(app => app.name === 'mcp-server');
const tunnel = config.apps.find(app => app.name === 'mcp-tunnel');
server.cwd = root;
server.args = [path.join(root, '.venv', 'Scripts', 'python.exe'), 'server.py'];
config.apps = [server];
if (process.env.MCP_TUNNEL_NAME) {
  tunnel.cwd = root;
  tunnel.args = ['cloudflared.exe', 'tunnel', '--config', path.join(root, 'config.yml'),
                 'run', process.env.MCP_TUNNEL_NAME];
  config.apps.push(tunnel);
}
fs.writeFileSync('ecosystem.config.js', 'module.exports = ' + JSON.stringify(config, null, 2) + ';\n', {flag: 'wx'});
'@ | node -
Remove-Item Env:MCP_TUNNEL_NAME -ErrorAction SilentlyContinue
pm2.cmd start ecosystem.config.js
pm2.cmd status
pm2.cmd logs mcp-server --lines 30 --nostream
```

Repeat the [local check](#verify-the-connection) and [remote check](#verify-remote-access) as applicable. Save the list of healthy processes:

```powershell
pm2.cmd save
```

- Restart after server changes with `pm2.cmd restart mcp-server`. For ingress changes use `pm2.cmd restart mcp-tunnel`.
- Take the tunnel offline with `pm2.cmd stop mcp-tunnel`, or stop MCP with `pm2.cmd stop mcp-server`. Save your preferred process list again after changes.
- `max_memory_restart` in the template's server entry can cap memory use. A restart interrupts active requests. The OCR worker also has its own recycling thresholds.
- PM2 logs can contain private endpoint paths. Keep logs and the local ecosystem file private.

Run `pm2.cmd resurrect` to restore saved processes after a reboot. For automatic restoration at Windows sign-in, create this per-user task once:

```powershell
$pm2Cmd = (Get-Command pm2.cmd).Source
$account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument ('/d /s /c ""{0}" resurrect"' -f $pm2Cmd) -WorkingDirectory $PWD.Path
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $account
Register-ScheduledTask -TaskName 'MCP PM2 Restore' -Action $action -Trigger $trigger -User $account -RunLevel Limited
```

This restores **all** processes saved by that user. Check `pm2.cmd status` after the next sign-in. Remove the task with `Unregister-ScheduledTask -TaskName 'MCP PM2 Restore'`.

## Configuration reference

Configuration is split across three files:

- **`.env` (gitignored, template: [.env.example](.env.example)):** Secrets, host/port bindings, and machine-specific executable overrides (`TYPST_BIN`, `LIBREOFFICE_BIN`).
- **`local.toml` (gitignored, template: [local.toml.example](local.toml.example)):** Non-secret workspace roots (`[workspace]`) and optional module toggles (`[tools]`). Manage directly or via `ui.py`. Both `.env.example` and `local.toml.example` intentionally omit comments to stay minimal; every key is documented below.
- **[settings.toml](settings.toml) (tracked):** Public runtime defaults shared across machines. Keep credentials, personal paths, and callback secrets out of this file.

Precedence rules:

- **Workspace & tool toggles:** Process environment variables > `local.toml` > legacy `.env` fallback > Python defaults. The server hot-reloads allowed and read-only roots from `local.toml` (falling back to `.env`). Restart the server after changing tool toggles.
- **OCR, LaTeX, Typst, PowerPoint, jobs, and Whisper:** Process environment variables > `.env` > `settings.toml` > Python defaults. Restart after changing these settings.

Use `Get-Content settings.toml` to inspect public defaults.

### `.env` variables (secrets, ports, and binary paths)

- `SERVER_NAME`: service name shown to MCP clients (defaults to `mcp-local-server`).
- `MCP_HOST` / `MCP_PORT`: MCP server bind address and port (defaults to `127.0.0.1` and `8000`). Changing the port also affects `MCP_ALLOWED_HOSTS`, the client URL, and the tunnel origin.
- `MCP_PATH`: secret endpoint path; replace the template placeholder with a random, hard-to-guess string.
- `MCP_ALLOWED_HOSTS`: comma-separated `Host` header allowlist (e.g. `127.0.0.1:8000,localhost:8000`). Add a public hostname only when exposing the server through a tunnel.
- `UI_HOST` / `UI_PORT`: local management web UI (`ui.py`) bind address and port (defaults to `127.0.0.1` and `8001`). Keep on loopback only.
- `MENDELEY_CLIENT_ID` / `MENDELEY_CLIENT_SECRET`: OAuth credentials for your Mendeley app; leave empty if unused. After filling both, run `.\.venv\Scripts\python.exe scripts/mendeley_auth.py` once (see [Mendeley authorization](#mendeley-authorization)).
- `MENDELEY_REDIRECT_URI`: local OAuth callback URL (`http://127.0.0.1:8585/callback`); must match the redirect URI registered in Mendeley My Apps.
- `MENDELEY_TOKEN_PATH`: path to the OAuth token file (defaults to `.mendeley_tokens.json`, gitignored and blocked by file tools).
- `TYPST_BIN`: optional explicit path to the `typst` executable or the directory containing it if not found on `PATH`; leave empty to auto-detect via `PATH`.
- `LIBREOFFICE_BIN`: optional explicit path to the `soffice` executable or the directory containing it for `render_pptx_slides`; leave empty to auto-detect via `PATH` and standard LibreOffice install paths.
- `SKILLS_AGENTS_DIR`: optional path to the `.agents` directory containing `skills/` and `usage/`; defaults to `~/.agents`.
- `SKILLS_DEVICE_NAME`: optional device identifier used for `usage/<device>.jsonl`; defaults to the local hostname.

### `local.toml` settings (workspace roots and module toggles)

- `[workspace].allowed_dirs` *(legacy `.env`: `ALLOWED_DIRS`, `;`-separated)*: one or more existing absolute directory paths the server may access.
- `[workspace].read_only_dirs` *(legacy `.env`: `READ_ONLY_DIRS`, `;`-separated)*: optional subset of allowed directories that MCP tools may read but never modify. All descendants inherit read-only access; leave empty to keep all allowed directories writable.
- `[tools]` *(legacy `.env`: `ENABLE_WORD_TOOLS`, `ENABLE_PPTX_TOOLS`, `ENABLE_LATEX_TOOLS`, `ENABLE_TYPST_TOOLS`, `ENABLE_SKILLS_TOOLS`, `ENABLE_LOCAL_AI_TOOLS`, `ENABLE_MENDELEY_TOOLS`)*: boolean switches (`word`, `pptx`, `local_ai`, `latex`, `typst`, `skills`, `mendeley`) controlling optional tool registration and `.\setup.ps1` extras; see [installation profiles](#installation-profiles).

### OCR settings

For the CPU profile, use `OCR_DEVICE=cpu`. For limited RAM, start with `OCR_MAX_PAGES_PER_CALL=1` and the lighter recognition model. Restart and repeat the same one-page request before changing other limits.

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
- `OCR_CACHE_TTL_DAYS`: maximum age in days for `.ocr_cache/` entries based on last access/modification time; defaults to `7` (`0` disables age-based pruning).
- `OCR_CACHE_MAX_MB`: maximum total size in MB for `.ocr_cache/`; defaults to `100` (`0` disables size-based pruning). When exceeded, the oldest entries are evicted down to about 80% of the quota.

### LaTeX settings

- `LATEX_DEFAULT_ENGINE`: default engine for `compile_latex` when `engine="auto"` and no valid TeX magic comment is present; defaults to `lualatex`.
- `LATEX_BIN_DIR`: optional directory containing the LaTeX engine binaries; leave empty to search `PATH`.
- `LATEX_DISTRO`: use `auto`, `miktex`, or `texlive` to select safe engine flags; defaults to `auto` detection from the engine version.
- `LATEX_TIMEOUT_SECONDS`: default compile timeout in seconds; defaults to `90` and is capped at `110`.
- `LATEX_MAX_RUNS`: maximum passes for `runs="auto"`; defaults to `3` and accepts values from `1` to `3`.
- `CHKTEX_IGNORE_WARNINGS`: optional comma- or space-separated `chktex` warning numbers (`1`–`99`) suppressed by `check_latex`; leave empty to use `chktex` defaults.

### Typst settings

- `TYPST_BIN`: optional explicit path to the `typst` executable (or directory containing it); leave empty to search `PATH`.
- `TYPST_TIMEOUT_SECONDS`: default Typst compilation timeout in seconds; defaults to `60` (capped at `110` synchronously and `300` with `async_mode=true`).

### PowerPoint settings

- `LIBREOFFICE_BIN`: optional explicit path to the `soffice` executable (or directory containing it) used by `render_pptx_slides`; leave empty to search `PATH` and standard LibreOffice install locations.
- `PPTX_RENDER_TIMEOUT_SECONDS`: default LibreOffice PDF-conversion timeout in seconds for `render_pptx_slides`; defaults to `90` (capped at `180`).

### Jobs and Whisper settings

- `JOB_MAX_CONCURRENT`: maximum number of heavy async jobs running concurrently; defaults to `1`.
- `JOB_TTL_HOURS`: retention period in hours for finished job metadata and outputs under `.jobs/`; defaults to `24`.
- `WHISPER_DEVICE`: device selection for `faster-whisper` (`auto`, `cpu`, or `cuda`); defaults to `auto`.
- `WHISPER_COMPUTE_TYPE`: CTranslate2 quantization mode (`auto` selects `int8` on CPU and `int8_float16` on CUDA); defaults to `auto`.
- `WHISPER_MODEL`: default Whisper model (`base`, `small`, `medium`, `large-v3-turbo`, or `large-v3`); defaults to `small`.
- `WHISPER_DEFAULT_LANGUAGE`: default spoken language code or `auto` for detection; defaults to `ja`.
- `WHISPER_WORKER_IDLE_SECONDS`: idle timeout in seconds for the Whisper worker subprocess; defaults to `60`.
- `TRANSCRIBE_CACHE_TTL_DAYS` and `TRANSCRIBE_CACHE_MAX_MB` set the transcript cache limits (7 days and 50 MiB by default). This cache is separate from the OCR cache and job retention.

## Updates and tests

Check for local changes and stop the running process first. Preserve your work and local configuration before pulling changes. From the project root:

```powershell
git status --short
git pull --ff-only
.\setup.ps1
uv pip check --python .\.venv\Scripts\python.exe
```

Compare the template with your current configuration without printing values:

```powershell
$localKeys = Get-Content .env | Where-Object { $_ -match '^[A-Z_0-9]+=' } | ForEach-Object { ($_ -split '=', 2)[0] }
Get-Content .env.example | Where-Object { $_ -match '^[A-Z_0-9]+=' } | ForEach-Object {
    $key = ($_ -split '=', 2)[0]
    if ($key -notin $localKeys) { $key }
}
```

Add any relevant new settings, restart and [verify](#verify-the-connection). Base tests run without AI or Word. Enable Word for DOCX tests and install [TeX tools](#latex-executables) for integration tests. Run:

```powershell
.\setup.ps1 -Dev
.\.venv\Scripts\python.exe -m pytest -q -rs
```

## Troubleshooting

| Symptom | CLI check and fix |
| --- | --- |
| `uv` or `git` is unknown | Open a new terminal. Run `Get-Command git, uv`. Verify your user `PATH`. |
| Missing package or unexpected tool count | Check `.\.venv\Scripts\python.exe --version`, the [profile](#installation-profiles) and `Get-ChildItem Env:ENABLE_*_TOOLS`. Rerun the installer and restart MCP. |
| Empty roots or denied access | Check absolute paths in `local.toml` (escaped `\\`, or semicolons in legacy `.env`) and read-only parents. Call `list_allowed_dirs`. Choose a writable destination for output. |
| Port already in use | Run `Get-NetTCPConnection -LocalPort 8000 -State Listen`. Check for a foreground server or a PM2 instance before starting another. |
| Local connection refused, 404 or host rejection | Verify the running process, loopback address, port, exact `MCP_PATH` and Host allowlist. Run the [MCP check](#verify-the-connection) instead of browsing to the endpoint. |
| OCR runs out of memory | Try a single page, reduce batch size or width budget, try the lighter OCR model and review `system_resources`. |
| TeX reports `unavailable` | Run `Get-Command lualatex, chktex, biber`. Check `LATEX_BIN_DIR` and restart the server process. |
| Mendeley tools missing | Verify Word is active and both credentials are present. Restart and refresh discovery. For a login error, repeat [local authorization](#mendeley-authorization). |
| Tunnel returns 502 or 503 | Check `cloudflared tunnel list`, the ingress file, the local MCP listener and `pm2.cmd logs mcp-tunnel --lines 25 --nostream`. |
| OAuth registration fails or Access returns 403 | Verify the owner rule, sign-in method, callback allowlist, team name and application AUD. Repeat [remote verification](#verify-remote-access) before reconnecting. |

[Project features](README.md#what-you-can-do) · [All MCP tools](README.md#mcp-tools)
