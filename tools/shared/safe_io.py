import ntpath
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from security import ensure_not_git_metadata, ensure_not_sensitive, resolve_safe_path


def windows_reserved(name: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(name)
    return PureWindowsPath(name).is_reserved()


def is_link(path: Path) -> bool:
    return path.is_symlink() or getattr(os.path, "isjunction", lambda _: False)(path)


def checked_path(value: str | Path, *, writable: bool = False) -> Path:
    if not str(value).strip():
        raise ValueError("Path must not be empty.")
    requested = Path(value).expanduser().absolute()
    for part in requested.parts:
        if part == requested.anchor:
            continue
        if part.casefold() == ".git":
            raise PermissionError("Git metadata is denied.")
        if os.name == "nt" and (":" in part or part.endswith((" ", ".")) or windows_reserved(part)):
            raise PermissionError("Invalid Windows path component.")
        ensure_not_sensitive(Path(part))
    if is_link(requested):
        raise PermissionError("Symbolic link targets are denied.")
    target = resolve_safe_path(str(requested), require_writable=writable)
    ensure_not_git_metadata(target)
    for component in (target, *target.parents):
        ensure_not_sensitive(component)
    return target


def check_output(target: Path, overwrite: bool) -> None:
    if not isinstance(overwrite, bool):
        raise ValueError("overwrite must be a boolean.")
    if target.exists():
        if not target.is_file():
            raise IsADirectoryError(str(target))
        if not overwrite:
            raise FileExistsError(str(target))


@contextmanager
def atomic_output(target: Path, overwrite: bool) -> Iterator[Path]:
    check_output(target, overwrite)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=target.suffix, delete=False) as file:
        temporary = Path(file.name)
    try:
        yield temporary
        if checked_path(target, writable=True) != target or is_link(temporary):
            raise PermissionError("Output path changed during the operation.")
        if overwrite:
            temporary.replace(target)
        elif os.name == "nt":
            temporary.rename(target)
        else:
            # link fails atomically if another writer created the destination.
            os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
