import threading

from fastmcp import FastMCP

from config import (
    ALLOWED_HOSTS,
    MCP_HOST,
    MCP_PATH,
    MCP_PORT,
    SERVER_NAME,
    get_allowed_dirs,
    tool_enabled,
)
from tools import register_tools
from tools.system.jobs import get_job_manager

_CLEANUP_INTERVAL_SECONDS = 6 * 3600
_SKILLS_INSTRUCTIONS = (
    "For specialized tasks (math proofs, LaTeX/Typst proofreading, BibTeX/citation checks, "
    "UI/UX design, or prose editing), call list_skills() first to check available local skills, "
    "then call get_skill(name) for any matching skill and follow its instructions."
)


def _server_instructions() -> str | None:
    if tool_enabled("ENABLE_SKILLS_TOOLS"):
        return _SKILLS_INSTRUCTIONS
    return None


mcp = FastMCP(SERVER_NAME, instructions=_server_instructions())
register_tools(mcp)


def _run_cache_cleanups() -> None:
    tasks = []
    if tool_enabled("ENABLE_LOCAL_AI_TOOLS"):
        from tools.media.audio import cleanup_transcribe_cache
        from tools.pdf.reader import cleanup_ocr_cache

        tasks.extend((cleanup_ocr_cache, cleanup_transcribe_cache))
    tasks.append(get_job_manager().cleanup_expired)
    for task in tasks:
        try:
            task()
        except Exception:
            pass


def _start_periodic_cleanup(interval_seconds: float = _CLEANUP_INTERVAL_SECONDS) -> threading.Event:
    stop_event = threading.Event()

    def _loop() -> None:
        while not stop_event.wait(interval_seconds):
            _run_cache_cleanups()

    worker = threading.Thread(
        target=_loop,
        name="mcp-cache-cleanup",
        daemon=True,
    )
    worker.start()
    return stop_event


if __name__ == "__main__":
    get_allowed_dirs()
    _run_cache_cleanups()
    cleanup_stop_event = _start_periodic_cleanup()
    try:
        mcp.run(
            transport="http",
            host=MCP_HOST,
            port=MCP_PORT,
            path=MCP_PATH,
            stateless_http=True,
            host_origin_protection=True,
            allowed_hosts=ALLOWED_HOSTS,
        )
    finally:
        cleanup_stop_event.set()
