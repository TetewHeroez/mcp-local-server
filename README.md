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
git clone "https://github.com/<owner>/<repository>.git"
Set-Location "<repository>"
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
