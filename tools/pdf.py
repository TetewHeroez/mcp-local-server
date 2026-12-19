from fastmcp import FastMCP
from pypdf import PdfReader

from security import ensure_not_sensitive, resolve_safe_path


def read_pdf(
    file_path: str,
    start_page: int = 1,
    end_page: int | None = None,
) -> dict[str, str | int]:
    target = resolve_safe_path(file_path)
    ensure_not_sensitive(target)
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"File tidak ditemukan: {target}")
    reader = PdfReader(str(target))
    total_pages = len(reader.pages)
    final_page = end_page if end_page is not None else total_pages
    if start_page < 1 or final_page < start_page or final_page > total_pages:
        raise ValueError(f"Rentang halaman harus berada di antara 1 dan {total_pages}.")
    if final_page - start_page + 1 > 20:
        raise ValueError("Maksimal 20 halaman PDF dapat dibaca per pemanggilan.")
    content = "\n\n".join(
        reader.pages[page_number - 1].extract_text() or ""
        for page_number in range(start_page, final_page + 1)
    )
    return {
        "path": str(target),
        "total_pages": total_pages,
        "start_page": start_page,
        "end_page": final_page,
        "content": content,
    }


def register_pdf_tools(mcp: FastMCP) -> None:
    mcp.tool(description="Mengekstrak teks PDF dari rentang halaman yang diminta")(read_pdf)
