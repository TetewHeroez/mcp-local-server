# AGENTS.md — `mcp-local-server`

Compact architecture and workflow guide for coding agents working in this repo.

## 1. Repository Map
- `server.py` / `config.py` / `security.py` — FastMCP entrypoint, `.env` (secrets/ports) + `local.toml` (non-secret workspace & tool toggles) + `settings.toml` (tracked defaults), and path/sensitivity guards (`SENSITIVE_FILE_EXCEPTIONS` exempts `.env.example` only).
- `scripts/tool_flags.py` — Single source of truth for `ENABLE_*` defaults, boolean flag parsing, and atomic `local.toml` reading/writing.
- `scripts/sync_env.py` & `setup.ps1` — Reads flags (`env > local.toml > .env > defaults`) and runs `uv sync` with matching `--extra` groups (plus optional `uv cache prune` after `uv run` exits in `setup.ps1`).
- `ui.py` & `ui.html` — Local loopback Web UI for toggling optional tool modules, managing `RW`/`RO` workspace directories in `local.toml`, and editing allowed text files.
- `install.py` — Legacy `pip` installer sharing the same `local.toml`/`.env` flags.
- `tools/__init__.py` — Conditional lazy registration of optional tool modules.
- `tools/shared/safe_io.py` — `checked_path`, `check_output`, `atomic_output`, Windows reserved-name and symlink checks.
- `tools/` packages: `filesystem/`, `git/`, `latex/`, `media/`, `mendeley/`, `pdf/`, `pptx/`, `shared/`, `skills/`, `system/`, `typst/`, `web/`, `word/`, plus `citations.py` (Base `fetch_citation`).
- `tests/` — `unittest` / `pytest` suites (one file per domain).

## 2. Security Invariants (Never Weaken)
- Every filesystem path must go through `tools.shared.safe_io.checked_path(path, writable=...)` or `security.resolve_safe_path(...)`.
- Never bypass `ALLOWED_DIRS`, `READ_ONLY_DIRS`, `ensure_not_sensitive`, or `ensure_not_git_metadata`.
- Never write personal paths, domains, tokens, or real `.env` values into code, tests, or docs.
- For OOXML/ZIP archives (`.docx`, `.pptx`, `.zip`), validate compressed size, entry count, uncompressed total size, duplicate names, encryption, compression method, and `testzip()` before parsing.
- All file-writing tools must use `atomic_output(target, overwrite)` (temp file + atomic replace/rename).

## 3. Adding or Modifying an Optional Module
Keep `scripts/tool_flags.py` (backed by `local.toml` with `.env` fallback) as the single source of truth across all 6 wiring points:
1. `scripts/tool_flags.py`: add `ENABLE_<NAME>_TOOLS` to `DEFAULTS` and `FLAG_TO_TOML_KEY`.
2. `ui.py`: add module metadata and readiness check in `_MODULE_METADATA` / `_module_readiness`.
3. `pyproject.toml` (+ `requirements-<name>.txt` if needed): add `[project.optional-dependencies]` group; keep core `dependencies` minimal.
4. `scripts/sync_env.py` & `install.py`: map the flag to `--extra <name>` / requirements file.
5. `tools/__init__.py`: lazy-import inside the flag check; catch `ModuleNotFoundError` for the optional backend, log a warning pointing to `.\setup.ps1`, and keep server startup working without that extra installed.
6. Tests: update `tests/test_sync_env.py`, `tests/test_tool_registration.py`, and `tests/test_local_config_and_ui.py`.

## 4. Tool Design Conventions
- Read-only inspection/read tools take `writable=False` (safe inside `READ_ONLY_DIRS`).
- Editing/destructive tools follow a 2-step preview pattern (`confirm: bool = False` previews without writing; `confirm: bool = True` writes atomically).
- Validate structured operation payloads strictly with Pydantic (`ConfigDict(extra="forbid")`).
- Keep `job_status`, `job_result`, `job_cancel`, `read_pdf`, `inspect_pdf`, and `render_pdf_page` registered in Base regardless of `ENABLE_LOCAL_AI_TOOLS`.

## 5. Testing Workflow (Fast & Token-Efficient)
- During iteration, run only the targeted test file:
  `uv run pytest tests/test_<area>.py -q --tb=short`
- Run the full suite once at the end:
  `uv run pytest -q`
- For tests requiring an optional dependency (`docx`, `pptx`, etc.), guard at module top with `if find_spec("<pkg>") is None: raise unittest.SkipTest(...)` so Base-only environments stay green.
