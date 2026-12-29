import fnmatch
import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from fastmcp import FastMCP

from config import get_allowed_dirs, is_path_read_only
from security import ensure_not_git_metadata, ensure_not_sensitive, is_sensitive_filename, resolve_safe_path

_MAX_GIT_OUTPUT_BYTES = 2 * 1024 * 1024
_MAX_STATUS_ITEMS = 500
_MAX_RESTORE_PATHS = 100
_MAX_DIFF_PATHS = 200
_GIT_TIMEOUT_SECONDS = 20


class GitCommandError(RuntimeError):
    pass


def _null_device() -> str:
    return "nul" if os.name == "nt" else "/dev/null"


def _minimal_git_environment() -> dict[str, str]:
    environment = {
        name: os.environ[name]
        for name in (
            "PATH",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "WINDIR",
            "HOME",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
        )
        if os.environ.get(name)
    }
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = _null_device()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return environment


def _git_command(
    repo_path: Path,
    arguments: list[str],
    timeout: int = _GIT_TIMEOUT_SECONDS,
) -> str:
    git_binary = shutil.which("git")
    if git_binary is None:
        raise GitCommandError("Git was not found on PATH.")
    command = [
        git_binary,
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.pager=cat",
        "-c",
        f"core.hooksPath={_null_device()}",
        "-c",
        "core.quotepath=false",
        "-C",
        str(repo_path),
        *arguments,
    ]
    try:
        result = subprocess.run(
            command,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_minimal_git_environment(),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError("Git command timed out.") from exc
    except OSError as exc:
        raise GitCommandError(f"Could not run Git: {exc}") from exc
    if len(result.stdout.encode("utf-8")) > _MAX_GIT_OUTPUT_BYTES:
        raise GitCommandError("Git output exceeded the safety limit.")
    if result.returncode != 0:
        message = result.stderr.strip() or "Git command failed."
        raise GitCommandError(message[:2000])
    return result.stdout


def _is_sensitive_relative(path: str) -> bool:
    parts = PurePosixPath(path.replace("\\", "/")).parts
    return any(
        part.casefold() == ".git" or is_sensitive_filename(part)
        for part in parts
    )


def _validate_repo(repo_path: str, require_writable: bool = False) -> tuple[Path, Path]:
    if not isinstance(repo_path, str) or not repo_path.strip() or repo_path.startswith("-"):
        raise ValueError("repo_path must be a non-empty path that does not start with '-'.")
    target = resolve_safe_path(repo_path)
    ensure_not_git_metadata(target)
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"Repository directory not found: {target}")
    root_text = _git_command(target, ["rev-parse", "--show-toplevel"]).strip()
    if not root_text:
        raise GitCommandError("The target is not inside a Git working tree.")
    root = Path(root_text).resolve()
    if not any(root.is_relative_to(base) for base in get_allowed_dirs()):
        raise PermissionError("Git repository root is outside the allowed directories.")
    ensure_not_git_metadata(root)
    if not target.is_relative_to(root):
        raise PermissionError("Repository path is outside the detected Git worktree.")
    if require_writable:
        resolve_safe_path(str(target), require_writable=True)
        resolve_safe_path(str(root), require_writable=True)
        if is_path_read_only(root):
            raise PermissionError("Git repository is inside a read-only directory.")
    return target, root


def _validate_ref(ref: str, repo_path: Path) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-") or "\0" in ref:
        raise ValueError("ref must be a non-empty revision that does not start with '-'.")
    if len(ref) > 256:
        raise ValueError("ref is too long.")
    verified = _git_command(
        repo_path,
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
    ).strip()
    if not verified:
        raise ValueError(f"Git revision could not be resolved: {ref}")
    return verified


def _validate_repo_path(
    value: str,
    repo_root: Path,
    allow_wildcards: bool = True,
) -> str:
    if not isinstance(value, str) or not value.strip() or value.startswith("-"):
        raise ValueError("Git paths must be non-empty and must not start with '-'.")
    if "\0" in value:
        raise ValueError("Git paths cannot contain NUL characters.")
    if not allow_wildcards and any(character in value for character in "*?[]"):
        raise ValueError("Wildcard paths are not allowed.")
    requested = Path(value).expanduser()
    candidate = requested if requested.is_absolute() else repo_root / requested
    resolved = candidate.resolve()
    if not resolved.is_relative_to(repo_root):
        raise PermissionError("Git path is outside the repository.")
    ensure_not_git_metadata(resolved)
    for component in PurePosixPath(resolved.relative_to(repo_root).as_posix()).parts:
        ensure_not_sensitive(Path(component))
    return resolved.relative_to(repo_root).as_posix()


def _parse_status_v2(
    output: str,
) -> tuple[str | None, bool, list[dict[str, Any]]]:
    branch: str | None = None
    detached = False
    items: list[dict[str, Any]] = []
    records = output.split("\0")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if record.startswith("# branch.head "):
            branch = record[len("# branch.head "):]
            detached = branch == "(detached)"
            continue
        if record.startswith("# "):
            continue
        if record.startswith("? "):
            path = record[2:]
            if not _is_sensitive_relative(path):
                items.append({
                    "path": path,
                    "status": "??",
                    "staged": False,
                    "unstaged": False,
                    "untracked": True,
                })
            continue
        if record.startswith(("1 ", "2 ", "u ")):
            fields = record.split(" ", 9 if record.startswith("2 ") else 10)
            if record.startswith("1 ") and len(fields) >= 9:
                status_code, path = fields[1], fields[8]
                original_path = None
            elif record.startswith("2 ") and len(fields) >= 10:
                status_code, path = fields[1], fields[9]
                original_path = records[index] if index < len(records) else None
                index += 1
            elif record.startswith("u ") and len(fields) >= 11:
                status_code, path = fields[1], fields[10]
                original_path = None
            else:
                continue
            if _is_sensitive_relative(path) or (
                original_path and _is_sensitive_relative(original_path)
            ):
                continue
            items.append({
                "path": path,
                "status": status_code,
                "staged": status_code[0] != ".",
                "unstaged": status_code[1] != ".",
                "untracked": False,
                **({"original_path": original_path} if original_path else {}),
            })
    return branch, detached, items


def _get_status(repo_path: Path) -> tuple[str | None, bool, list[dict[str, Any]]]:
    output = _git_command(
        repo_path,
        ["status", "--porcelain=v2", "--branch", "--untracked-files=all", "-z"],
    )
    return _parse_status_v2(output)


def git_status(repo_path: str, max_items: int = 100) -> dict[str, Any]:
    if isinstance(max_items, bool) or not isinstance(max_items, int):
        raise ValueError("max_items must be an integer.")
    if not 1 <= max_items <= _MAX_STATUS_ITEMS:
        raise ValueError(f"max_items must be between 1 and {_MAX_STATUS_ITEMS}.")
    target, _ = _validate_repo(repo_path)
    branch, detached, items = _get_status(target)
    visible_items = items[:max_items]
    all_staged = [item for item in items if item["staged"]]
    all_unstaged = [item for item in items if item["unstaged"]]
    all_untracked = [item for item in items if item["untracked"]]
    return {
        "repo_path": str(target),
        "branch": branch,
        "detached": detached,
        "staged": [item for item in visible_items if item["staged"]],
        "unstaged": [item for item in visible_items if item["unstaged"]],
        "untracked": [item for item in visible_items if item["untracked"]],
        "counts": {
            "staged": len(all_staged),
            "unstaged": len(all_unstaged),
            "untracked": len(all_untracked),
        },
        "truncated": len(items) > max_items,
        "max_items": max_items,
    }


def _changed_paths(
    repo_path: Path,
    staged: bool,
    ref: str | None,
    path: str | None,
) -> list[str]:
    arguments = [
        "diff",
        "--name-only",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
    ]
    if staged:
        arguments.append("--cached")
    if ref is not None:
        verified_ref = _validate_ref(ref, repo_path)
        arguments.extend(["--end-of-options", verified_ref])
    arguments.append("--")
    if path is not None:
        arguments.append(f":(literal){path}")
    output = _git_command(repo_path, arguments)
    return [
        name
        for name in output.split("\0")
        if name and not _is_sensitive_relative(name)
    ]


def git_diff(
    repo_path: str,
    path: str | None = None,
    staged: bool = False,
    ref: str | None = None,
    max_chars: int = 20000,
) -> dict[str, Any]:
    if not isinstance(staged, bool):
        raise ValueError("staged must be a boolean.")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError("max_chars must be an integer.")
    if not 32 <= max_chars <= 200000:
        raise ValueError("max_chars must be between 32 and 200000.")
    target, root = _validate_repo(repo_path)
    safe_path = _validate_repo_path(path, root) if path is not None else None
    selected_paths = _changed_paths(target, staged, ref, safe_path)
    paths_limited = len(selected_paths) > _MAX_DIFF_PATHS
    selected_paths = selected_paths[:_MAX_DIFF_PATHS]
    if not selected_paths:
        diff_text = ""
    else:
        arguments = ["diff", "--no-ext-diff", "--no-textconv"]
        if staged:
            arguments.append("--cached")
        if ref is not None:
            verified_ref = _validate_ref(ref, target)
            arguments.extend(["--end-of-options", verified_ref])
        arguments.append("--")
        arguments.extend(f":(literal){name}" for name in selected_paths)
        diff_text = _git_command(target, arguments)
    truncated = paths_limited or len(diff_text) > max_chars
    if len(diff_text) > max_chars:
        marker = "\n[diff truncated]"
        diff_text = diff_text[:max(0, max_chars - len(marker))] + marker[:max_chars]
    elif paths_limited:
        marker = "\n[additional changed paths omitted]"
        diff_text = diff_text[:max(0, max_chars - len(marker))] + marker[:max_chars]
    return {
        "repo_path": str(root),
        "path": safe_path,
        "staged": staged,
        "ref": ref,
        "diff": diff_text,
        "truncated": truncated,
        "files_included": len(selected_paths),
    }


def _parse_log_records(output: str) -> list[dict[str, str]]:
    fields = output.split("\0")
    records: list[dict[str, str]] = []
    for index in range(0, len(fields) - 3, 4):
        commit_hash, date, author, subject = fields[index:index + 4]
        if not commit_hash:
            continue
        records.append({
            "hash": commit_hash[:12],
            "date": date,
            "author": author,
            "subject": subject,
        })
    return records


def _commit_stat(
    repo_path: Path,
    commit_hash: str,
    path: str | None,
) -> dict[str, Any]:
    arguments = [
        "show",
        "--format=",
        "--numstat",
        "-z",
        "--no-ext-diff",
        "--no-textconv",
        "--end-of-options",
        commit_hash,
        "--",
    ]
    if path is not None:
        arguments.append(f":(literal){path}")
    fields = _git_command(repo_path, arguments).split("\0")
    insertions = 0
    deletions = 0
    safe_files: list[str] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if not record:
            continue
        columns = record.split("\t", 2)
        if len(columns) != 3:
            continue
        added, removed, name = columns
        names = [name]
        if not name and index + 1 < len(fields):
            names = fields[index:index + 2]
            index += 2
        filtered_names = [item for item in names if item and not _is_sensitive_relative(item)]
        if not filtered_names:
            continue
        if added.isdigit():
            insertions += int(added)
        if removed.isdigit():
            deletions += int(removed)
        safe_files.extend(filtered_names)
    return {
        "insertions": insertions,
        "deletions": deletions,
        "files_changed": len(safe_files),
    }


def git_log(
    repo_path: str,
    limit: int = 10,
    path: str | None = None,
    include_stat: bool = False,
) -> dict[str, Any]:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50.")
    if not isinstance(include_stat, bool):
        raise ValueError("include_stat must be a boolean.")
    target, root = _validate_repo(repo_path)
    safe_path = _validate_repo_path(path, root) if path is not None else None
    arguments = [
        "log",
        "-z",
        "-n",
        str(limit),
        "--format=%H%x00%aI%x00%an%x00%s",
        "--no-ext-diff",
        "--no-textconv",
    ]
    if safe_path is not None:
        arguments.extend(["--", f":(literal){safe_path}"])
    records = _parse_log_records(_git_command(target, arguments))
    if include_stat:
        for record in records:
            record.update(
                _commit_stat(target, record["hash"], safe_path)
            )
    return {
        "repo_path": str(root),
        "commits": records,
        "count": len(records),
    }


def _status_paths_for_restore(
    repo_path: Path,
    pathspecs: list[str],
) -> list[dict[str, Any]]:
    output = _git_command(
        repo_path,
        [
            "status",
            "--porcelain=v2",
            "--untracked-files=all",
            "-z",
            "--",
            *(f":(literal){path}" for path in pathspecs),
        ],
    )
    _, _, items = _parse_status_v2(output)
    return [item for item in items if not item["untracked"]]


def git_restore(
    repo_path: str,
    paths: list[str],
    staged: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    if not isinstance(paths, list) or not paths:
        raise ValueError("paths must contain at least one repository path.")
    if len(paths) > _MAX_RESTORE_PATHS:
        raise ValueError(f"A maximum of {_MAX_RESTORE_PATHS} paths may be restored.")
    if not isinstance(staged, bool) or not isinstance(confirm, bool):
        raise ValueError("staged and confirm must be booleans.")
    target, root = _validate_repo(repo_path, require_writable=True)
    safe_paths = list(dict.fromkeys(
        _validate_repo_path(path, root, allow_wildcards=False)
        for path in paths
    ))
    for path in safe_paths:
        resolve_safe_path(str(root / Path(path)), require_writable=True)
    changed = _status_paths_for_restore(target, safe_paths)
    status_key = "staged" if staged else "unstaged"
    selected_items = [item for item in changed if item[status_key]]
    selected_paths = sorted({item["path"] for item in selected_items})
    if not confirm or not selected_paths:
        return {
            "repo_path": str(root),
            "staged": staged,
            "confirmed": confirm,
            "restored": False,
            "paths": selected_paths,
        }
    _git_command(
        target,
        [
            "restore",
            "--staged" if staged else "--worktree",
            "--",
            *(f":(literal){path}" for path in selected_paths),
        ],
    )
    return {
        "repo_path": str(root),
        "staged": staged,
        "confirmed": True,
        "restored": True,
        "paths": selected_paths,
    }


def _commit_path(root: Path, value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.startswith("-"):
        raise ValueError("Git paths must be non-empty and must not start with '-'.")
    requested = Path(value)
    candidate = requested if requested.is_absolute() else root / requested
    if not candidate.is_relative_to(root) or ".." in requested.parts:
        raise PermissionError("Git path is outside the repository.")
    for part in candidate.relative_to(root).parts:
        ensure_not_sensitive(Path(part))
        if part.casefold() == ".git":
            raise PermissionError("Direct access to Git metadata is denied.")
    resolved = resolve_safe_path(str(candidate), require_writable=True)
    ensure_not_git_metadata(resolved)
    if candidate != resolved or candidate.is_symlink():
        raise PermissionError("Git commit paths cannot traverse symbolic links.")
    return candidate.relative_to(root).as_posix()


def _commit_candidates(root: Path, paths: list[str]) -> tuple[list[str], list[str]]:
    selected = [Path(_commit_path(root, path)) for path in paths]
    # Keep names hidden by git_status in the preflight and treat renames as
    # separate deletions/additions so both sides pass the same checks.
    status = _git_command(root, [
        "--no-optional-locks", "status", "--porcelain=v1", "-z",
        "--no-renames", "--untracked-files=all",
    ])
    files = []
    to_stage = []
    for record in status.split("\0"):
        if not record:
            continue
        code, name = record[:2], record[3:]
        if "U" in code or code in {"AA", "DD"}:
            raise GitCommandError("Resolve merge conflicts before committing.")
        included = not selected or any(Path(name).is_relative_to(path) for path in selected)
        if not included and code[0] in {" ", "?"}:
            continue
        if _commit_path(root, name) != name:
            raise PermissionError("Git reported a non-canonical path.")
        if not included:
            raise GitCommandError("Other paths are staged outside the selection.")
        files.append(name)
        if code[1] != " ":
            to_stage.append(f":(literal){name}")
    return files, to_stage


def _require_local_identity(root: Path) -> None:
    for key in ("user.name", "user.email"):
        try:
            value = _git_command(root, ["config", "--local", "--no-includes", "--get", key])
        except GitCommandError as exc:
            raise GitCommandError(
                "Set user.name and user.email in the local repository before committing."
            ) from exc
        if not value.strip():
            raise GitCommandError(f"Set {key} in the local repository before committing.")


def git_commit(
    repo_path: str,
    message: str,
    paths: list[str] | None = None,
    all_changes: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    if not isinstance(message, str) or not message.strip() or "\0" in message:
        raise ValueError("message must be non-empty and cannot contain NUL characters.")
    if not isinstance(all_changes, bool) or not isinstance(confirm, bool):
        raise ValueError("all_changes and confirm must be booleans.")
    if paths is not None and (not isinstance(paths, list) or not paths):
        raise ValueError("paths must contain at least one repository path.")
    if bool(paths) == all_changes:
        raise ValueError("Choose either paths or all_changes=True.")
    target, root = _validate_repo(repo_path, require_writable=True)
    ensure_not_sensitive(root)
    ensure_not_sensitive(target)
    # Linked worktrees can store their index and shared objects outside the
    # checkout. Check both locations against the same writable roots.
    metadata = _git_command(
        root, ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"],
    )
    for directory in metadata.splitlines():
        if is_path_read_only(resolve_safe_path(directory)):
            raise PermissionError("Git repository metadata is inside a read-only directory.")
    files, to_stage = _commit_candidates(root, paths or [])
    branch = _git_command(root, ["branch", "--show-current"]).strip() or "(detached)"
    result = {
        "confirmed": confirm,
        "committed": False,
        "branch": branch,
        "files_to_commit": files,
        "message": message,
    }
    if not confirm or not files:
        return result
    _require_local_identity(root)
    if to_stage:
        _git_command(root, ["add", "-A", "--", *to_stage])
    staged = _git_command(root, [
        "diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv",
        "--name-only", "-z", "--",
    ])
    staged_paths = [name for name in staged.split("\0") if name]
    if not set(staged_paths).issubset(files):
        raise GitCommandError("The index changed during staging. Review staged paths and retry.")
    if not staged_paths:
        return {**result, "files_to_commit": []}
    summary = _git_command(root, ["commit", "--no-gpg-sign", "-m", message, "--"])
    return {
        **result,
        "committed": True,
        "files_to_commit": staged_paths,
        "commit_hash": _git_command(root, ["rev-parse", "--verify", "HEAD"]).strip(),
        "summary": summary.strip()[:2000],
    }


def register_git_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL, WRITE_DESTRUCTIVE_LOCAL

    mcp.tool(
        description="Return a bounded structured Git status for an allowed repository",
        annotations=READ_ONLY_LOCAL,
    )(git_status)
    mcp.tool(
        description="Return a bounded safe diff for an allowed Git repository",
        annotations=READ_ONLY_LOCAL,
    )(git_diff)
    mcp.tool(
        description="Return recent structured commit history for an allowed repository",
        annotations=READ_ONLY_LOCAL,
    )(git_log)
    mcp.tool(
        description="Preview or confirm restoring selected paths in an allowed Git repository",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(git_restore)
    mcp.tool(
        description="Preview or confirm a local Git commit of selected or all changes",
        annotations=WRITE_DESTRUCTIVE_LOCAL,
    )(git_commit)
