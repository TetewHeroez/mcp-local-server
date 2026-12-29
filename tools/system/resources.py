import ctypes
import os
import shutil
from pathlib import Path
from typing import Any

import psutil
from fastmcp import FastMCP

from config import get_allowed_dirs
from tools.pdf.reader import _OCR_WORKER
from tools.shared.local_ai import ocr_error


def _megabytes(value: int) -> float:
    return round(value / (1024 * 1024), 1)


def _windows_commit_memory() -> dict[str, int | float]:
    class PerformanceInformation(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("CommitTotal", ctypes.c_size_t),
            ("CommitLimit", ctypes.c_size_t),
            ("CommitPeak", ctypes.c_size_t),
            ("PhysicalTotal", ctypes.c_size_t),
            ("PhysicalAvailable", ctypes.c_size_t),
            ("SystemCache", ctypes.c_size_t),
            ("KernelTotal", ctypes.c_size_t),
            ("KernelPaged", ctypes.c_size_t),
            ("KernelNonpaged", ctypes.c_size_t),
            ("PageSize", ctypes.c_size_t),
            ("HandleCount", ctypes.c_ulong),
            ("ProcessCount", ctypes.c_ulong),
            ("ThreadCount", ctypes.c_ulong),
        ]

    information = PerformanceInformation()
    information.cb = ctypes.sizeof(information)
    if not ctypes.windll.psapi.GetPerformanceInfo(
        ctypes.byref(information),
        information.cb,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    commit_total = information.CommitTotal * information.PageSize
    commit_limit = information.CommitLimit * information.PageSize
    commit_available = max(commit_limit - commit_total, 0)
    return {
        "commit_total_mb": _megabytes(commit_total),
        "commit_limit_mb": _megabytes(commit_limit),
        "commit_available_mb": _megabytes(commit_available),
        "commit_percent": round(
            commit_total / commit_limit * 100 if commit_limit else 0,
            1,
        ),
    }


def system_resources() -> dict[str, Any]:
    physical = psutil.virtual_memory()
    swap = psutil.swap_memory()
    physical_memory = {
        "total_mb": _megabytes(physical.total),
        "available_mb": _megabytes(physical.available),
        "used_percent": round(physical.percent, 1),
    }
    swap_memory = {
        "total_mb": _megabytes(swap.total),
        "used_mb": _megabytes(swap.used),
        "free_mb": _megabytes(swap.free),
        "used_percent": round(swap.percent, 1),
    }
    result: dict[str, Any] = {
        "ram": physical_memory,
        "swap": swap_memory,
        "disks": [],
    }
    if os.name == "nt":
        result["windows_commit"] = _windows_commit_memory()
    drives: dict[str, Path] = {}
    for allowed_dir in get_allowed_dirs():
        drive = os.path.splitdrive(str(allowed_dir))[0] or allowed_dir.anchor
        drives.setdefault(drive, allowed_dir)
    for drive, directory in drives.items():
        try:
            usage = shutil.disk_usage(directory)
        except OSError:
            result["disks"].append({
                "drive": drive,
                "available": False,
            })
        else:
            result["disks"].append({
                "drive": drive,
                "available": True,
                "total_mb": _megabytes(usage.total),
                "free_mb": _megabytes(usage.free),
                "used_percent": round(
                    (usage.total - usage.free) / usage.total * 100
                    if usage.total
                    else 0,
                    1,
                ),
            })
    problem = ocr_error()
    result["ocr_worker"] = problem["status"] if problem else _OCR_WORKER.status()
    return result


def register_system_tools(mcp: FastMCP) -> None:
    from tools.shared.annotations import READ_ONLY_LOCAL

    mcp.tool(
        description=(
            "Report system memory, swap, allowed-root drive capacity, and basic OCR worker status"
        ),
        annotations=READ_ONLY_LOCAL,
    )(system_resources)
