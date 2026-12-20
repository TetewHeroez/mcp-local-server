from fastmcp import FastMCP

from config import (
    ALLOWED_HOSTS,
    MCP_HOST,
    MCP_PATH,
    MCP_PORT,
    SERVER_NAME,
    get_allowed_dirs,
)
from tools import register_tools
from tools.pdf import cleanup_ocr_cache

mcp = FastMCP(SERVER_NAME)
register_tools(mcp)


if __name__ == "__main__":
    get_allowed_dirs()
    cleanup_ocr_cache()
    mcp.run(
        transport="http",
        host=MCP_HOST,
        port=MCP_PORT,
        path=MCP_PATH,
        stateless_http=True,
        host_origin_protection=True,
        allowed_hosts=ALLOWED_HOSTS,
    )
