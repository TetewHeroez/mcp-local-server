# MCP Local Server

MCP Local Server lets an AI client work with files on a Windows computer through the Model Context Protocol (MCP). A client can search a project, read scanned papers, check a bibliography, or prepare a Word edit for review. The server runs on the computer that holds the files. You choose which directories it can access and which ones are read-only.

**[Installation and first run → TUTORIAL.md](TUTORIAL.md)** · [Tool catalog](#mcp-tools) · [Workflow examples](#workflow-examples) · [Security and data flow](#security-and-data-flow) · [Project structure](#project-structure)

## What you can do

| Goal | Start here | What to check |
| --- | --- | --- |
| Find and revise project files | [File operations](#file-operations) | Search results, write permissions, batch preview and Git diff |
| Read a scan or process figures | [PDF, images and ZIP files](#pdf-images-and-zip-files) · [OCR](#ocr-for-scanned-pdfs) | Page coverage, OCR warnings and the next page cursor |
| Format a thesis | [Word documents](#word-documents) | Heading indices, protected citations, section numbering and the edit preview |
| Fill a slide template | [PowerPoint presentations](#powerpoint-presentations) | Layout placeholders, shape IDs, overflow warnings and the edit preview |
| Build a bibliography | [Research citations](#research-citations) · [Mendeley](#mendeley-library) | Missing references, duplicates and incomplete records |
| Check and build a paper | [LaTeX](#compile-latex-documents) · [Typst](#compile-typst-documents) | Citation locations, compiler diagnostics and sandboxed `--root` compilation |
| Review repository changes | [Git and system tools](#git-and-system-tools) | Selected paths, staged changes and the proposed local commit |
| Run a long task | [Jobs and transcription](#async-jobs-and-local-audio-transcription) | Progress, cancellation and paginated results |

## How it works

A FastMCP server exposes tools over Streamable HTTP. The client discovers the tools enabled for that server and sends structured arguments. File operations resolve paths on the **server computer**. A file on another computer has to be accessible to the server before a tool can open it.

| Tool group | Count | Availability |
| --- | ---: | --- |
| Base | 35 | Every profile. Includes files, Git, PDF text extraction and rendering, images, ZIP, web access, DOI/arXiv lookup, Node, pytest, resources, and jobs. |
| Local AI | 2 | `ENABLE_LOCAL_AI_TOOLS=true` enables OCR in `read_pdf` and adds `clear_ocr_cache` and `transcribe_audio`. |
| Word | 3 | `ENABLE_WORD_TOOLS` enables local DOCX reading, editing and creation. |
| PowerPoint | 4 | `ENABLE_PPTX_TOOLS=true` enables local PPTX inspection, reading, template editing and slide rendering. |
| LaTeX | 4 | `ENABLE_LATEX_TOOLS` enables citation audits, linting, compilation and bibliography processing. |
| Typst | 2 | `ENABLE_TYPST_TOOLS=true` enables sandboxed `.typ` compilation and font discovery using the local `typst` CLI. |
| Agent Skills | 3 | `ENABLE_SKILLS_TOOLS=true` exposes progressive-disclosure local skills (`~/.agents/skills`) and multi-device usage analytics (`~/.agents/usage/*.jsonl`). |
| Mendeley | 6 | Requires Word, `ENABLE_MENDELEY_TOOLS=true` and both client credentials. Local Word editing works without a cloud account. |

Base exposes 35 tools. The largest profile exposes 59. Local AI (`ENABLE_LOCAL_AI_TOOLS=false`), PowerPoint (`ENABLE_PPTX_TOOLS=false`), LaTeX (`ENABLE_LATEX_TOOLS=false`), Typst (`ENABLE_TYPST_TOOLS=false`) and Agent Skills (`ENABLE_SKILLS_TOOLS=false`) default to off. Base starts without PyTorch, YomiToku, faster-whisper or local models. Word defaults to on when its flag is missing. The template explicitly selects Base.

## Setup in two steps

1. Copy `.env.example` to `.env` for secrets and host/port settings, and configure workspace roots plus optional modules in `local.toml` (copied from `local.toml.example`, managed via the local Web UI `ui.py`, or kept in `.env` as a legacy fallback). See [workspace configuration](TUTORIAL.md#create-a-local-workspace).
2. Run `.\setup.ps1` from PowerShell with uv installed. Restart MCP after changing profiles.

The script maps Word, PowerPoint and local AI to the `word`, `pptx` and `ai` extras in `pyproject.toml`. Exact synchronization removes unused packages from the project environment. Use `.\setup.ps1 -DryRun` to preview the selection or `.\setup.ps1 -PruneCache` to prune unused uv cache entries after a successful sync. [Profile details and CLI alternatives](TUTORIAL.md#installation-profiles).

## Workflow examples

These are prompts for an MCP client. Use paths returned by `list_allowed_dirs`. The JSON examples below show **tool arguments**, with short sample filenames for readability. Substitute absolute paths under an allowed root.

- **Manuscript review:** “Read the outline of my draft. Find the Methods chapter and preview a heading change. Show any protected paragraphs and wait for my approval before saving a copy.”
- **Literature review:** “Inspect the PDF first. Read pages 3–6, using OCR only on scans. Look up the DOI and preview the BibTeX entry. Show me any duplicate before appending it.”
- **LaTeX review:** “Audit the citations in the main file and its chapters. List missing keys with source lines. Run the linter and wait for me to review the issues before compiling.”
- **Code review:** “Show the working tree and the diff for my selected files. Prepare a local commit preview and stop before committing.”

### When a tool changes data

| Operation | What happens on the first call |
| --- | --- |
| `edit_docx`, `edit_pptx`, batch replacement, ZIP extraction, download, Git restore/commit, bibliography append and Mendeley writes | Preview by default. Inspect the affected items, then repeat with `confirm=true` to apply to the current state. |
| `run_node_cmd`, `run_pytest` | Shows the proposed command. Confirmation permits execution, including any effects of the selected script or test suite. |
| `create_docx`, `write_file`, `edit_file`, moves and trash | Can change files immediately. Check the destination and any overwrite options first. |
| `read_docx`, `inspect_pptx`, `read_pptx`, `check_bib_refs`, `mendeley_audit_docx`, `list_typst_fonts` | Read-only analysis of the source documents or installed fonts. |

Preview and confirmation are separate calls. If a file or library changes between calls, the confirmed operation sees the newer state.

## Security and data flow

- **Files.** `local.toml` (`[workspace].allowed_dirs` and `read_only_dirs`, with `.env` fallback) defines the roots and protects read-only subtrees. Sensitive filenames (`.env`, `.env.*` except `.env.example`, keys, and token files) and direct changes to Git metadata are blocked. Text reads are limited to 2 MiB. The local UI manages `local.toml` (directories and module toggles) without exposing `.env` secrets, so keep it on loopback.
- **Commands.** The server exposes specific Git, Node and LaTeX operations. Project scripts and TeX sources can execute code or access resources with the server account's privileges. Use trusted projects and a Windows account with limited permissions.
- **Network.** File processing, DOCX/PPTX editing, OCR and transcription run locally. Initial model downloads require network access. Web tools contact requested public sites. Citation lookups send identifiers to Crossref or arXiv. Mendeley tools access the authorized cloud library. Tool results, including extracted text, go to the calling MCP client.
- **Remote access.** A random endpoint path and host checks help with routing. Anyone with endpoint access can invoke the available tools. Authenticate remote clients, keep the management UI private, and protect the job, cache and token files. See [remote access](TUTORIAL.md#remote-access-with-cloudflare).

## File operations

`list_allowed_dirs` reports the current roots and their access modes. For a new project, narrow the search with `get_tree` and `search_files` before requesting a line range from `read_file`. Use `get_file_info` for size and modification time or `hash_file` to compare copies by SHA-256.

`write_file` creates or replaces UTF-8 text. For a small change, `edit_file` targets a specific string. `trash_file` sends the selected item to the Windows Recycle Bin. Directory creation, moves and copies require a writable destination. Direct changes inside Git metadata are blocked.

### Batch edits and local commits

`search_replace_batch(dir_path, pattern, replacement, file_glob="*.txt")` previews matching lines and counts in writable UTF-8 files. Repeat with `confirm=true` to apply the current matches. The tool skips Git metadata, sensitive paths, links, binary files and files over 2 MiB. It scans up to 50 eligible files by default (maximum 200). Check `truncated` before confirming. Literal matching is case-sensitive by default. Use `case_sensitive=false` to ignore case or `is_regex=true` for regular expressions with capture references. The regex engine has a one-second matching timeout per file. Writes are atomic per file.

`git_commit(repo_path, message, paths=["notes.txt"])` previews repository-relative paths. Choose either `paths` or `all_changes=true`. Review `files_to_commit` and repeat with `confirm=true` for a local commit. Sensitive candidates and unrelated staged changes block staging. The result includes the branch, commit hash and summary. No remote push is performed.

## Word documents

The Word tools use `python-docx` locally and accept only `.docx` files. Convert older `.doc` files first. Before reading or editing, the server checks the ZIP package for corruption and limits it to 25 MiB on disk, 2,000 entries and 100 MiB uncompressed. All document and image paths follow the existing directory, sensitive-file and Git metadata rules.

1. Call `read_docx(file_path)` to locate content. For long documents, start with `outline_only=true`, then [read the relevant paragraph range](#reading-long-word-documents). Paragraph indices include empty paragraphs. Table, row and column indices also start at zero.
2. Call `edit_docx` with 1–100 operations. Review `changes_count` and the first 50 before/after samples. The default preview runs in memory. Repeat the request with `confirm=true` to apply it to the current source. Supply `output_path` to edit a writable copy of a read-only source. Omitting it edits the original in place. Replacing a different existing file requires `overwrite=true`.
3. Use `create_docx` to save a new document immediately. Set `overwrite=true` to replace an existing file. Both writing tools save to a temporary file in the destination folder and publish it atomically.

### Reading long Word documents

By default, `read_docx(file_path)` reads body paragraphs and full top-level table data, with headers and footers disabled.

1. **Map the document.** Call `read_docx` with `{"file_path":"thesis.docx","outline_only":true}`. This selects paragraphs whose style contains `Heading`, `Title` or `Subtitle` (case-insensitive) or whose paragraph properties contain `w:outlineLvl`. Each keeps its original `index`, `style`, `align` and `text`. Tables show `table_index`, `rows`, `cols` and `header_preview`, a shortened list of first-row cell texts.
2. **Read a chapter.** If a heading starts at index 80 and the next chapter starts at 160, request `{"file_path":"thesis.docx","start_paragraph":80,"end_paragraph":159,"include_tables":false}`. Both endpoints are inclusive. `start_paragraph` defaults to 0 and `end_paragraph` defaults to the last paragraph. The server clamps an end past the document and rejects an invalid start in a nonempty document.
3. **Continue.** Check `returned_paragraph_range` for the first and last returned indices, or `null` for an empty result. When `has_more_paragraphs` is true, pass `next_start_paragraph` as the next `start_paragraph`. Keep the same end for a bounded chapter and stop when the cursor passes it. The cursor refers to the original body, so it may point to ordinary text after a heading. A range without headings advances past that range.
4. **Inspect selected tables.** Use `{"file_path":"thesis.docx","table_indices":[2,0],"start_paragraph":80,"end_paragraph":80}` to read tables 2 and 0 in that order alongside one paragraph. Table selection is independent of the paragraph range. Omit `table_indices` for all tables, pass `[]` for none, or set `include_tables=false` to skip tables entirely. Every requested index is checked before reading table content. Use `outline_only=false` (default) for the full `data` matrix.

`paragraph_count` and `table_count` always describe the whole body. The character budget is shared by paragraph text, selected table cells and optional header/footer text (`include_headers_footers=true`). It defaults to 25,000 characters, with a maximum of 60,000. A separate 2,000-item limit bounds structural overhead. `truncated` signals that a budget cut the requested content short. An explicit end alone does not set it.

When the next paragraph cannot fit, the server defers it intact to the next call. If the first matching paragraph alone exceeds `max_chars`, the server returns its prefix and sets `truncated_paragraph_index`. Read that index again with a larger budget, up to 60,000, to retrieve more of it. The cursor advances by paragraph. Table or header truncation alone never creates another paragraph page.

### Editing text

Example edit preview:

```json
{
  "file_path": "notes.docx",
  "operations": [
    {"op": "replace_text", "old_text": "Draft", "new_text": "Reviewed"},
    {"op": "insert_paragraph", "index": "end", "text": "Next steps", "style": "Heading 2"}
  ],
  "confirm": false
}
```

Paragraph operations use the original indices throughout a call. `insert_paragraph` inserts before an index or at `"end"`. Use `update_paragraph` and `delete_paragraph` for existing paragraphs. `update_table_cell` takes `table_index`, `row`, `col` and `text`. `add_table_row` takes `table_index` and one string per column in `cells`.

`replace_text` matches literal text within a paragraph, including across styled runs. The replacement inherits the first matching run's formatting. Matching defaults to case-sensitive, all occurrences and tables included. Set `case_sensitive=false`, `replace_all=false`, `include_tables=false` or `include_headers_footers=true` to adjust scope.

`read_docx` reports `section_count` and each paragraph's `protected_elements`. The list is empty for ordinary text. It can contain `sdt` for a content control such as a citation, `field` for a Word field and `equation` for Office Math. Body paragraphs inside block content controls have their own indices. `update_paragraph` rejects protected paragraphs. `replace_text` skips them and returns their original body indices in `skipped_protected_paragraphs` in preview and on save. Set `allow_overwrite_protected=true` on an individual text operation to override this protection. A full paragraph update can remove embedded structures. Use `format_paragraphs` for formatting alone.

### Sections and page numbers

This preview creates a cover, preliminary pages and a main chapter. The source needs at least six body paragraphs.

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {"op": "insert_section_break", "index": 1},
    {"op": "insert_section_break", "index": 5, "break_type": "next_page"},
    {"op": "set_page_numbers", "section_index": 0, "number_format": "none"},
    {"op": "set_page_numbers", "section_index": 1, "number_format": "lower_roman", "start_at": 1},
    {
      "op": "set_page_numbers", "section_index": 2, "number_format": "decimal", "start_at": 1,
      "different_first_page": true, "first_page_position": "bottom_center",
      "position": "top_right", "font_name": "Times New Roman", "font_size_pt": 12
    }
  ]
}
```

- `insert_section_break` copies the active page size and margins before the original paragraph or at `"end"`. Choose `next_page` (default), `continuous`, `odd_page` or `even_page`.
- `set_page_numbers` uses the current zero-based `section_index` (default 0) or `"all"`. Choose `decimal` (default), `lower_roman` or `upper_roman`. Omit `start_at` to continue numbering or supply a positive integer to restart. Set `number_format` or `position` to `"none"` to remove page numbers.
- Combine `top_` or `bottom_` with `left`, `center` or `right` for the PAGE field. The default is `bottom_center`. With `different_first_page=true`, set `first_page_position` to a separate position or `"none"` to hide the first number. The default `unlink_from_previous=true` gives the section independent headers and footers. Optional `font_size_pt` accepts 6–24.

### Inline images

Use these operations with `edit_docx` to shrink existing pictures and add a captioned figure before the same original paragraph.

```json
[
  {"op": "format_images", "indices": "all", "max_width_cm": 14, "align": "center"},
  {"op": "insert_image", "index": 5, "image_path": "diagram.png", "width_cm": 12},
  {"op": "insert_caption", "index": 5, "label": "Gambar", "text": "Arsitektur Sistem"}
]
```

`insert_image` accepts an original paragraph index or `"end"` and a readable PNG, JPEG, BMP, GIF or TIFF in an allowed directory. It defaults to natural size, centered alignment and `keep_with_next=true`. Both image operations accept `align` (left, center or right), `keep_with_next` and proportional `width_cm` (1–18). For `format_images`, choose either a fixed width or a shrink-only `max_width_cm` in the same range. Supply original paragraph `indices` or use `"all"` (default) to include inline pictures already inserted in the batch and pictures in body tables.

### Automatic contents, captions and lists

`edit_docx` inserts native Word fields. Start with `read_docx(outline_only=true)` to locate the chapter headings and use a regular paragraph read to identify caption anchors. Each `index` refers to an original zero-based body paragraph. Use `"end"` to append. Blocks sharing an anchor appear in request order.

For example, this preview places the lists before paragraph 0, a figure caption before paragraph 5 and a table caption before paragraph 10. Replace those indices with the anchors in your document.

```json
{
  "file_path": "thesis.docx",
  "output_path": "thesis-with-lists.docx",
  "confirm": false,
  "operations": [
    {"op": "insert_toc", "index": 0, "min_level": 1, "max_level": 3, "page_break_after": true},
    {"op": "insert_lof_lot", "index": 0, "label": "Gambar", "title": "DAFTAR GAMBAR", "page_break_after": true},
    {"op": "insert_lof_lot", "index": 0, "label": "Tabel", "title": "DAFTAR TABEL", "page_break_after": true},
    {
      "op": "insert_caption", "index": 5, "label": "Gambar", "text": "Arsitektur Sistem",
      "font_name": "Times New Roman", "font_size_pt": 11, "align": "center"
    },
    {
      "op": "insert_caption", "index": 10, "label": "Tabel", "text": "Hasil Pengujian",
      "include_chapter_number": true, "chapter_heading_level": 1, "chapter_separator": ".",
      "keep_with_next": true
    }
  ]
}
```

- **`insert_toc`** selects `Heading 1` through `Heading 3` by default. Both levels must be 1–9 and `max_level` must be at least `min_level`. Set `use_outline_levels=false` to omit the outline-level switch. The default title is **DAFTAR ISI**.
- **`insert_caption`** adds a numbered `SEQ` field between `label` and the caption `text`. Each label has its own sequence. Labels accept up to 40 letters, digits, spaces or hyphens and must contain a letter or digit. The default `separator` is `". "`. Set `include_chapter_number=true` to prefix the chapter number with `STYLEREF` and restart the sequence at each numbered heading of `chapter_heading_level` (1–9, default 1). Use a numbered heading style at that level in Word. The default `chapter_separator` is `"."` and accepts one to three dots, hyphens or colons.
- **Caption appearance.** Captions use the `Caption` paragraph style when available, otherwise `Normal`. Override `style`, `align` (left, center or right, default center), `font_name`, `font_size_pt` (6–72), `bold`, `italic` or `color_hex` (six RGB digits with optional `#`). Set `keep_with_next=true` to keep a caption with the following table. To create both before the same paragraph, place `insert_caption` before `insert_table` in the batch.
- **`insert_lof_lot`** creates a list of figures or tables using a `TOC` field filtered by the caption's `label`. Use the same label for both operations. The list has no title by default. Plain text that looks like a caption does not create a list entry.

Both list operations support `title` (null or empty to omit), `title_align` (left, center, right or null to inherit), `title_style`, `page_break_after` (default false), and `placeholder_text`. The default title is centered and bold in `Normal`, keeping it out of the main contents. A custom title style must be an existing paragraph style. Set `hyperlinks=false` or `hide_in_web=false` to disable links or display page numbers in Web layout.

**Review and update.** Check `detected_headings_count` or `detected_captions_count` in each list's `changes` entry. The counts reflect the final batch, including captions inserted later. A zero count includes a warning. Repeat with `confirm=true` to save. The file requests field updates on open. In Microsoft Word, approve the update so Word calculates numbering and page references from the layout. If placeholders remain, select the document with **Ctrl+A**, press **F9** and choose **Update entire table** when prompted. Repeating a confirmed insertion adds another field block.

### Academic tables

Use `read_docx` to identify body tables and paragraph anchors. Paragraph indices stay tied to the original document. **Table and row indices follow the current document order after each operation.** Deleting row 1 moves the following row to index 1. Inserting a table before the first table makes the new table index 0. The server checks the projected layout of the entire batch before applying any edits in memory.

This preview inserts a table before paragraph 2 and then formats it. It assumes the document has no tables before that paragraph. Review `changes` and repeat with `confirm=true` to save.

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {
      "op": "insert_table", "index": 2,
      "headers": ["Variable", "Mean", "SD"],
      "rows": [["Study hours", "4.2", "0.8"], ["Test score", "82", "6"]],
      "border_style": "three_line", "table_align": "center"
    },
    {
      "op": "format_table", "table_index": 0,
      "font_name": "Times New Roman", "font_size_pt": 11, "color_hex": "000000",
      "line_spacing": 1, "space_before_pt": 0, "space_after_pt": 0,
      "column_widths_cm": [7, 3, 3], "cell_padding_pt": 3,
      "header_row_count": 1, "header_bold": true, "header_shading_hex": "#E6E6E6",
      "repeat_header": true, "prevent_row_split": true,
      "header_align": "center", "body_align": "left", "vertical_align": "center"
    }
  ],
  "confirm": false
}
```

- `insert_table` accepts an original paragraph `index` or `"end"`, optional `headers` and at least one data row in `rows`. Every row and the headers must have the same 1–63 columns. The defaults are `border_style="grid"` and `table_align="center"`. Without headers the first row is data.
- `delete_table_row` takes a zero-based `table_index` and `row`. For example, `{"op":"delete_table_row","table_index":0,"row":1}` removes the second row. The last remaining row is protected.
- `format_table` takes a zero-based `table_index` or `"all"` for every top-level body table. The preview lists each target with its dimensions and requested properties. Omitted or null formatting options preserve existing values. For `"all"`, header counts and width lists must fit every target.

| Formatting options | Values and effects |
| --- | --- |
| `table_align`, `border_style` | Align the table `left`, `center` or `right`. Use `grid` for all borders, `none` to clear them, or `three_line` for the top edge, a rule below the last header row and the bottom edge. |
| `column_widths_cm` | One width per grid column, 0.5–25 cm. Disables autofit. A merged cell spans the sum of its column widths. |
| `header_row_count`, `repeat_header`, `prevent_row_split` | The first 0–5 rows form the header (default 1). Use 0 for a table without headers. Set the flags to `true` to repeat header rows across pages or keep each row together, and `false` to clear them. |
| `header_shading_hex`, `header_bold` | Set a six-digit RGB header fill and enable or disable bold on header runs. |
| `font_name`, `font_size_pt`, `color_hex` | Apply an explicit font, 6–72 pt and RGB text color to existing cell runs. Both hex fields accept an optional leading `#`. |
| `line_spacing`, `space_before_pt`, `space_after_pt` | Line multiplier 0.5–4 and paragraph spacing 0–72 pt on each side. |
| `header_align`, `body_align`, `vertical_align` | Paragraphs accept `left`, `center`, `right` or `justify`. Cells accept `top`, `center` or `bottom`. |
| `cell_padding_pt` | Set all four cell margins to 0–24 pt. |

### Academic formatting

`read_docx` returns paragraph style names in `available_styles`. Each paragraph's `align` reflects direct formatting first, then its style and base styles. It is `null` when no supported alignment is defined. The first section's `page_setup` includes `page_width_cm`, `page_height_cm`, `orientation` and all four `margin_*_cm` values. `paper_size` is `A4`, `Letter` or `null` for other dimensions.

This preview sets up an A4 thesis with 4 cm top and left margins and 3 cm bottom and right margins. It updates two paragraph styles and justifies body text:

```json
{
  "file_path": "thesis.docx",
  "operations": [
    {
      "op": "set_page_setup", "paper_size": "A4", "orientation": "portrait",
      "margin_top_cm": 4, "margin_left_cm": 4, "margin_bottom_cm": 3, "margin_right_cm": 3
    },
    {
      "op": "update_style", "style_name": "Normal", "font_name": "Times New Roman",
      "font_size_pt": 12, "line_spacing": 1.5, "first_line_indent_cm": 1.25, "space_after_pt": 0
    },
    {
      "op": "update_style", "style_name": "Heading 1", "font_name": "Times New Roman",
      "font_size_pt": 14, "bold": true, "align": "center", "color_hex": "#000000"
    },
    {"op": "format_paragraphs", "indices": "all", "style_filter": "Normal", "align": "justify"}
  ],
  "confirm": false
}
```

- `update_style` changes the named paragraph style wherever it is inherited. Direct formatting on individual runs still takes precedence. Use the exact `style_name` reported in `available_styles`.
- `format_paragraphs` accepts original zero-based body paragraph indices such as `[0, 3]` or `"all"`. It uses the same paragraphs as `read_docx`, including empty paragraphs. It checks the current `style_filter` before applying an optional new `style`. Font settings apply to every run while preserving text, hyperlinks and inline images.
- `set_page_setup` accepts a zero-based `section_index` or `"all"` (default). Set `paper_size` to `"A4"` or `"Letter"` and `orientation` to `"portrait"` or `"landscape"`. Changing orientation preserves the paper size and orders the dimensions accordingly. Set each margin independently from 0.5 to 10 cm. Supply `paper_size` if the section lacks explicit dimensions and you want to rotate it.

Both paragraph and style formatting accept these optional properties. Omitted or null values preserve the existing setting.

| Properties | Accepted values |
| --- | --- |
| `font_name`, `font_size_pt` | A font name and 6–72 pt. Explicit names replace theme references for all four Word font slots. |
| `bold`, `italic`, `underline` | `true` or `false` |
| `color_hex` | Six RGB hex digits, with an optional leading `#` |
| `align` | `left`, `center`, `right`, `justify` |
| `line_spacing` | 0.5–4 times the single-line height |
| `space_before_pt`, `space_after_pt` | 0–144 pt |
| `page_break_before`, `keep_with_next` | Use `true` or `false` on `format_paragraphs` and `update_style` to start a paragraph on a new page or keep it with the next paragraph. Omit either flag to preserve its current setting. |
| `first_line_indent_cm`, `left_indent_cm` | −5 to 10 cm for the first line, 0–10 cm for the left indent. A negative first-line value creates a hanging indent. |

Each formatting preview groups the selected properties and target count in one `changes` entry. Paragraph previews sample up to 20 matching indices. `changes_count` counts targeted paragraphs, style definitions and sections across operations. Review the preview and repeat with `confirm=true` to save.

### Creating a document

`create_docx` uses Times New Roman for new documents, including titles and headings. Font sizes follow the paragraph styles. Existing documents keep their fonts unless you request a font change through `edit_docx`.

Example creation:

```json
{
  "file_path": "notes.docx",
  "title": "Meeting notes",
  "blocks": [
    {"type": "heading", "level": 1, "text": "Decisions"},
    {"type": "paragraph", "text": "Draft", "bold": true, "align": "center"},
    {"type": "bullet_list", "items": ["Review the proposal", "Assign owners"]},
    {"type": "table", "headers": ["Task", "Status"], "rows": [["Review", "Open"]]}
  ]
}
```

Headings support levels 1–4. Paragraphs support bold, italic and left, center, right or justified alignment. Other block types include `numbered_list` with `items`, `page_break`, and `image` with a local `path` and optional `width_inches` from 0.5 to 7.5. Supported images are PNG, JPEG, BMP, GIF and TIFF.

## PowerPoint presentations

The PowerPoint inspection, reading and editing tools use `python-pptx` locally and accept only `.pptx` files (no LibreOffice or PowerPoint COM required). `render_pptx_slides` adds visual slide rendering via headless LibreOffice (`soffice`, configurable via `LIBREOFFICE_BIN` and `PPTX_RENDER_TIMEOUT_SECONDS` in `settings.toml` or `.env`) and PDFium. Before reading, editing or rendering, the server checks the ZIP package for corruption and limits it to 50 MiB on disk, 3,000 entries and 150 MiB uncompressed.

1. Call `inspect_pptx(file_path, summary_only=true)` on a template to inspect its theme palette/fonts and browse all slides compactly (text slot counts, tables, pictures, charts, and template boilerplate flags), then inspect specific slides with `slides="1,3-5"` to get transformed shape boxes (including grouped shapes), resolved font/fill colors, chart summaries, character/line capacities, and layout audit issues.
2. Call `read_pptx(file_path, slides="1,3-5", include_runs=false)` to read text paragraphs with indent levels (plus optional inline run styles/baselines/hyperlinks), table matrices, native chart categories/series, and speaker notes.
3. Call `edit_pptx(source_path, output_path, operations, confirm=false)` to preview non-destructive edits against a writable copy. Use `select_slides` or `duplicate_slide` to pick and duplicate matching template slides while dropping unused template/resource slides, edit content with formatting and smart auto-fit font scaling, review `operations_summary`, `overflow_warnings` and `layout_issues` (`text_overflow`, `text_overlap`, `out_of_bounds`, `template_leftover`), then repeat with `confirm=true` to write atomically (`overwrite=true` is required to replace an existing file).
4. Call `render_pptx_slides(file_path, slides="1,3-5", output_dir=..., dpi=150, keep_pdf=false)` to convert the deck with an isolated headless LibreOffice profile and render selected slides as `<stem>_slide_<N>.png` via PDFium (clamped to 72–300 DPI, up to 20 slides per call; omitting `slides` renders `1..min(total_slides, max_slides)` with `truncated`/`next_slide` metadata).

Supported `edit_pptx` operations: `select_slides` (cherry-pick, duplicate and reorder slides in one step), `duplicate_slide` (deep-clones shapes, backgrounds, images/rels and notes), `add_slide`, `delete_slide`, `delete_slides`, `reorder_slides`, `set_text` (preserves template run styles, supports inline rich `runs` with bold/italic/underline/color/superscript/subscript/hyperlink plus paragraph/frame layout overrides and active smart auto-fit font scaling down to `min_font_pt`), `add_textbox`, `update_shape` (move/resize in slide space including grouped shapes, fill/line color, rotation), `delete_shape`, `replace_text` (handles placeholders split across runs + auto-fit), `set_table` (with optional cell/table font and alignment controls), `insert_image` (`contain` or `cover` crop via Pillow), `replace_image` (in-place replacement on pictures or masked AutoShapes preserving mask/Z-order with `cover`/`contain`/`stretch` crop), `set_chart_data` (in-place native chart data/title/legend/series-color updates preserving template chart design), `add_chart` (`column_clustered`, `column_stacked`, `bar_clustered`, `bar_stacked`, `line`, `line_markers`, `pie`, `doughnut`, `area`), and `set_notes`.

## PDF, images and ZIP files

- `render_pdf_page(file_path, pages="1,3-5", output_dir=...)` uses PDFium to write or replace `<stem>_page_<N>.png` in a writable directory. The default is the source folder. It returns paths, pixel dimensions and byte counts. DPI defaults to 150 and is clamped to 72–300. The default page limit is 10 and the maximum is 20.
- `inspect_image` reports dimensions, format, mode, alpha and EXIF presence. `optimize_image` crops with `crop_box=[left, top, right, bottom]`, scales down proportionally with `max_width` or `max_height`, and saves the first frame as PNG, JPEG or WebP with EXIF removed. Quality ranges from 1 to 95 for JPEG and WebP. The default destination uses the suffix `_optimized`. Set `overwrite=true` to replace existing output.
- `archive_zip(source_paths, output_zip_path)` accepts up to 2,000 files and 250 MiB of input. Directory scans skip links, Git metadata and sensitive files. `extract_zip(zip_path, dest_dir)` previews entries and conflicts. Repeat with `confirm=true` to extract. Extraction checks paths, special files, compression ratios, a 1,000-entry limit and a 200 MiB total. Both ZIP tools require `overwrite=true` to replace files.

`inspect_pdf` uses the project's PDF text extractor only; it reports pages likely to be scans without loading YomiToku or starting the OCR worker.

## OCR for scanned PDFs

`read_pdf`, `inspect_pdf` and `render_pdf_page` are available in every profile. When local AI is off or YomiToku is missing, `read_pdf` handles each `use_ocr` mode as follows:

- `never` extracts digital text as usual.
- `auto` extracts digital text across the requested range. For pages with little text, `ocr_skipped_pages` lists the page numbers and `warnings` explains how to proceed. Use `render_pdf_page` to view those pages.
- `always` returns an error with activation instructions.

`system_resources` reports `ocr_worker` as `disabled` when local AI is off or `unavailable` when enabled with missing OCR packages.

With OCR available, `read_pdf` runs it in a separate Python subprocess using newline-delimited JSON over standard input/output; it does not open a network port. The worker is stopped after the configured idle period, page count, or RSS threshold, so the operating system can reclaim its model memory without restarting the MCP server. Worker timeouts, crashes, and errors also terminate the child process.

The default `OCR_MODE=full` uses YomiToku's `DocumentAnalyzer`. Set `OCR_MODE=ocr_only` to use only YomiToku's `OCR` text detector and recognizer when layout and table analysis are not needed. With `OCR_DEFAULT_LITE=true`, both modes use `parseq-tiny-dynw-v4` with dynamic-width batching and bucketing. The batch-size, width-budget, worker-count, and optional detector-limit settings map to YomiToku's structured model configuration.

If the worker reports an out-of-memory error, `read_pdf` discards it and retries that page in a fresh worker with `OCR` mode, the lite recognizer, a smaller batch and width budget, one crop worker, and a reduced detector limit. After a successful fallback, only one OCR page is processed in that `read_pdf` call; later OCR pages are reported through the existing `truncated` and `next_start_page` fields. If fallback also fails, the warning includes summaries of both profiles.

OCR model loading is lazy: importing or starting the server does not load the model, but the first OCR request downloads or loads model files and can take longer. The tool returns text and structured page metadata only; it does not return page images.

With local AI enabled, the internal `.ocr_cache/` directory is pruned automatically at server startup and on a throttled schedule after new cache writes (removing stale `*.tmp` files, entries past `OCR_CACHE_TTL_DAYS`, and oldest entries down to ~80% of `OCR_CACHE_MAX_MB` when over quota). Cache hits refresh file modification time for LRU-style retention on Windows. Preview entries older than seven days with `clear_ocr_cache(max_age_days=7, dry_run=true)`. Use the same age with `dry_run=false` to delete them. Omitting both arguments clears the entire cache immediately.

`read_pdf` accepts `use_ocr="auto"|"always"|"never"`, optional `ignore_ruby`, `dpi` (72–300), and `lite` overrides. In `auto` mode OCR runs only when a page's extracted text is below `OCR_MIN_TEXT_CHARS`. Each call processes no more than `OCR_MAX_PAGES_PER_CALL` OCR pages and reports `truncated` and `next_start_page` when more remain. OCR results are cached under the application cache directory, outside configured allowed roots.

### OCR licensing

YomiToku supports Python 3.10–3.13 and is licensed under **CC BY-NC-SA 4.0**. Its free license is for non-commercial and academic use; commercial use requires a separate license. Review the [YomiToku license and commercial-use guidance](https://github.com/KotaroKinoshita/yomitoku) before enabling OCR for your use case.

## Public web access

`fetch_url` and `download_file` use HTTP(S) GET with a 60-second maximum timeout. Each request and up to five redirects must resolve entirely to public unicast addresses. The client connects to a validated IP and uses the hostname for TLS verification. Requests use a fixed set of headers without local cookies or credentials.

`fetch_url(url)` reads up to 5 MiB, extracts visible HTML text by default and returns up to 20,000 characters (maximum 50,000). Use `extract_text=false` for raw HTML. Binary responses return metadata. Treat remote content as untrusted data.

`download_file(url, dest_path)` checks DNS and the writable destination during preview. Repeat with `confirm=true` to stream to a temporary file and publish the completed download atomically. The result includes the final URL, byte count and SHA-256 digest. The default limit is 20 MiB (maximum 50 MiB). Existing files require `overwrite=true`.

## Git and system tools

`git_status`, `git_diff`, `git_log`, and `git_restore` accept only a Git root or subdirectory inside `ALLOWED_DIRS`. Git runs with a reduced environment, system/global configuration disabled, hooks redirected to the platform null device, fsmonitor disabled, and pager fixed to `cat`. Diff output disables external diff drivers and textconv. Sensitive paths are omitted or rejected. `git_restore` is a dry run unless `confirm=true`, and write operations are denied for read-only roots.

Filesystem write/edit/delete tools reject direct targets inside `.git`; deleting a directory that contains Git metadata is also denied. `system_resources` reports system-wide RAM, swap, Windows committed memory when available, and free space for drives containing allowed roots. It does not expose process lists or server environment values.

`run_node_cmd` runs a restricted selection of `npm`, `pnpm` and `npx` commands inside an allowed project. It validates the working directory, subcommand, arguments and environment, then returns a preview. Project scripts still execute with the server account's privileges. Review the package and the working directory before confirmation.

## Mendeley library

The six Mendeley tools share the Word profile. A local Word project can use all three DOCX tools with both Mendeley credentials blank. Once a library is authorized, clients of this server can see cloud references and request changes. See [Mendeley authorization](TUTORIAL.md#mendeley-authorization) for the browser login and token storage.

### Manage references

- `mendeley_list_folders()` returns IDs, parent IDs and paths such as `Thesis / Chapter 2`. Preview `mendeley_create_folder(name="Chapter 2", parent_id=...)` and check the parent. The same name under the same parent reuses the existing folder.
- `mendeley_search_library(query="rainfall", year=2024, limit=25)` filters titles, abstracts and sources. Combine it with `folder_id`, `doi` or `author`. Set `include_annotations=true` to retrieve notes and highlights for up to ten returned papers. Collection reads use 500 items per page and stop with an error if more than ten pages are needed. A rate-limit error reports the retry delay when supplied.
- `mendeley_add_document` accepts a DOI or a manual title. It queries the catalog for DOI metadata and sends the DOI to Crossref if key metadata is missing. Manual values take precedence. Supply `authors` as a list of display names or `"Family, Given"` strings. Before creating a record it checks the whole library for an existing DOI or normalized title and year. For a duplicate, check `existing_document_id`. With a new target folder, confirmation links the existing paper there.
- `mendeley_update_document` takes a document ID and the fields to edit. Review `before` and `after` to see only changed fields.

For each create, add or update, first call with `confirm=false` (default). Review the preview and repeat the same arguments with `confirm=true` to write. The tools work with metadata and folder membership only. PDF files stay local.

### Read-only manuscript audit

Call `mendeley_audit_docx(file_path="draft.docx")` with an allowed DOCX path. Optionally supply `folder_id` to restrict the library snapshot. The audit validates the ZIP package, reads Word text locally and compares `[CITE: ...]` markers against DOIs, normalized titles, unique title fragments or the first author's surname and year. Paragraph indices are zero-based in document order, including table cells. Ambiguous matches are flagged for manual review. The result reports matched and unmatched markers, modern and legacy citation counts, mixed formats, missing metadata and duplicate DOIs.

The manuscript stays on disk and is never sent to Mendeley. Insert and refresh Word citations through **Mendeley Cite** in Word.

## Research citations

`fetch_citation` is available in Base, including Word-only installations. Supply a DOI or arXiv ID. The tool also accepts the `doi:` and `arXiv:` prefixes, DOI resolver links and arXiv abstract links. It sends the identifier to Crossref or the arXiv Atom API through the public-address checks used by `fetch_url`. The default timeout is 20 seconds (range 1–59). A lookup returns `metadata`, `cite_key` and a ready-to-paste `bibtex` entry. Omit `append_to_bib` for lookup alone.

To preview a bibliography addition, use a writable path inside `ALLOWED_DIRS`:

```json
{
  "identifier": "arXiv:2401.12345",
  "bib_key": "Study2024",
  "append_to_bib": "paper/references.bib",
  "confirm": false
}
```

Review `target_bib_path`, `bibtex` and `duplicate_found`. Repeat with `confirm=true` to recheck the file and append atomically. A duplicate key or DOI blocks the write, regardless of case. Preview leaves the file untouched, including when it does not exist yet. Omit `bib_key` to generate an alphanumeric key from the first family name, year and title. Custom keys start with an ASCII letter or digit and allow letters, digits and `_.:+-` up to 128 characters.

### Audit citations before compiling

With LaTeX enabled, run `check_bib_refs` on the main source. This read-only audit works in read-only roots and needs no TeX installation.

```json
{
  "tex_path": "paper/main.tex",
  "follow_inputs": true,
  "max_depth": 5
}
```

The audit follows literal `\input`, `\include` and `\subfile` references once per file. The root is depth 0. Set `follow_inputs=false` for the root alone. It discovers `\bibliography` and `\addbibresource` declarations, adding the extension when omitted. Pass `bib_paths` such as `["references.bib", "extra.bib"]` to override discovery. Relative paths in this list start at the main source folder. Inaccessible or missing inferred references appear in `skipped_files`. Explicit paths must be accessible. Each audit accepts up to 200 files, 10 MiB combined, with the usual per-file limit and a maximum depth of 20.

Use `missing_in_bib` and `duplicate_bib_keys` to find source files and line numbers. `incomplete_entries` checks for an author or editor, a title and a year or date. Keys are compared case-insensitively. With `\nocite{*}`, `has_nocite_star` is true and a warning explains why `unused_in_tex` still lists entries without explicit citations. The audit reads source text directly, so paths and keys generated by expanding TeX macros require manual review.

## Compile LaTeX documents

By default, `compile_latex` writes `<job>.synctex.gz` alongside the PDF so you can Ctrl+click in a compatible PDF viewer to jump to the source. Set `synctex=False` to disable generation. Cleanup with `clean_aux=True` preserves both `.synctex.gz` and `.synctex` files. Results include `synctex_path` and `synctex_exists` for the compressed file.

`compile_latex` compiles a `.tex` file into a PDF only when the source and output directories are inside `ALLOWED_DIRS`, writable, and free of blacklisted sensitive filenames. It accepts an allowlisted engine, `runs="auto"` or one to three passes, an optional output directory, auxiliary-file cleanup, and a timeout. Automatic engine selection checks the first lines for `% !TeX program = ...`, then uses `LATEX_DEFAULT_ENGINE`. Automatic passes repeat only when the log requests a rerun. Results include the PDF status and size plus bounded error and warning summaries; the full log is never returned.

`compile_latex` allows one active compilation at a time. Missing executables or required safety flags produce an `unavailable` result. See [TeX prerequisites](TUTORIAL.md#latex-executables).

Compilation always disables shell escape (`--disable-write18` for MiKTeX or `-no-shell-escape` for TeX Live), uses non-interactive/error-stop options, and disables the LuaLaTeX socket library when supported. This prevents `\write18` system commands, but it does not sandbox TeX file access. In particular, LuaLaTeX's `io.open` remains available because `--safer` breaks common `luaotfload`/`fontspec` workflows. Compile only trusted documents in allowed directories. Packages such as `minted` that require shell escape are not supported.

## Check LaTeX and run bibliography tools

`check_latex` runs `chktex` as a read-only check on a `.tex` file inside `ALLOWED_DIRS` (including roots listed in `READ_ONLY_DIRS`). It uses fixed safe flags (`-q`, `-v0`, `-I0` when supported, structured `-f` formatting, and optional `-n` warning numbers from `CHKTEX_IGNORE_WARNINGS`), refuses symbolic links, never accepts arbitrary CLI flags, and returns bounded structured `issues`, `issues_count`, `chktex_version`, and a Windows note when the installed `chktex` build may mishandle long lines. If `chktex` is not available in `LATEX_BIN_DIR` or `PATH`, it returns `status="unavailable"` with installation guidance.

`run_bib` runs `biber` or `bibtex` for a `.tex`, `.aux`, or `.bcf` file inside writable `ALLOWED_DIRS`. With `tool="auto"`, it selects `biber` when `<job>.bcf` exists and falls back to `bibtex` when `<job>.aux` exists; if neither auxiliary file exists yet, it returns an error indicating that `compile_latex` should be run first. Before executing, it checks `--help` on the installed binary and applies only allowlisted flags (`--onlylog` and optional `--validate-datamodel` for `biber`; `-disable-installer` / `--disable-installer` for `bibtex` when supported) without enabling external execution features. Timeouts are capped at `110` seconds and terminate the process tree on Windows. Output is summarized from the `.blg` file into bounded `errors` (max 30), `warnings` (max 30), `missing_citations`, counts, and `log_path` rather than returning the full `.blg` contents.

## Compile Typst documents

With `ENABLE_TYPST_TOOLS=true`, `compile_typst` compiles `.typ` files into `pdf` (default), `png`, or `svg` using the local `typst` CLI (found via `TYPST_BIN` or `PATH`, no extra Python dependencies required).

- **Sandboxing:** Always runs `subprocess` without a shell and passes `--root` pointing to the deepest allowed root directory enclosing `file_path`, preventing `#read` or `#image` from accessing files outside the sandbox.
- **Paths & permissions:** `file_path` must be a `.typ` file inside `ALLOWED_DIRS` (read-only sources are allowed if `output_path` points to a writable directory). `output_path` defaults to the same directory with the matching format extension and must stay inside a writable allowed root. For multi-page `png`/`svg` exports, page templates such as `{p}` or `{0p}` are supported.
- **Options & diagnostics:** Supports optional `pages` (e.g. `"1,3-5"`), `ppi` (default `144` for `png`), `timeout_seconds` (up to `110`s synchronously or `300`s with `async_mode=true`), and `--diagnostic-format short` structured `errors`/`warnings` with bounded `stderr`.
- **Font discovery:** `list_typst_fonts(query=..., max_results=100)` runs `typst fonts` with optional case-insensitive substring filtering and a capped result list.

## Async jobs and local audio transcription

`compile_latex`, `compile_typst`, `run_node_cmd` and `run_pytest` default to `async_mode=false`. With `async_mode=true`, they validate inputs and return `job_id`, `job_type` and `status` when queued. Node and pytest commands always preview until `confirm=true`. LaTeX and Typst accept an explicit `timeout_seconds` of up to 300 seconds in background mode and 110 seconds synchronously. Use `job_status(job_id)` to poll, `job_result(job_id)` to read the structured command output in `result`, and `job_cancel(job_id)` to cancel.

Heavy operations can run asynchronously through the internal job manager stored under `.jobs/`, outside `ALLOWED_DIRS` and `READ_ONLY_DIRS` (ignored by Git). Concurrency is capped by `JOB_MAX_CONCURRENT` (default `1`), finished jobs are pruned after `JOB_TTL_HOURS` (default `24`), and `job_cancel` terminates the tracked worker process tree on Windows. Poll progress with `job_status(job_id)` and retrieve large outputs in chunks with `job_result(job_id, offset=0, limit=15000)`.

The job tools stay available in Base for Node, pytest, LaTeX and Typst jobs. `transcribe_audio` requires `ENABLE_LOCAL_AI_TOOLS=true`. OCR and transcription check their packages independently. If either is missing, the affected feature returns a prompt to run `.\setup.ps1` and the other remains usable.

`transcribe_audio` transcribes allowed audio files (`.mp3`, `.wav`, `.m4a`, `.flac`, `.ogg`) inside `ALLOWED_DIRS` using `faster-whisper` in an isolated subprocess communicating over stdin/stdout (no extra network ports). Results are cached under `.transcribe_cache/` (outside configured roots and ignored by Git) keyed by the file's SHA-256 hash plus `model`, `language`, `vad_filter`, and `compute_type`. On a cache miss, it queues an async job and returns `job_id` immediately to avoid long HTTP/tunnel timeouts. The worker loads the model lazily, streams segment progress into job status, reports clear profile details on out-of-memory errors, and terminates after the job completes, fails, is cancelled, or stays idle past `WHISPER_WORKER_IDLE_SECONDS`, returning CTranslate2 memory to the OS.

- **License**: `faster-whisper` is licensed under the **MIT License**.
- **Audio decoding**: `faster-whisper` decodes audio via PyAV, so a separate FFmpeg installation on Windows is not required.

| Profile | Typical target | Notes |
| --- | --- | --- |
| `small` (`int8` CPU) | CPU hosts with limited RAM | Default; lower memory footprint and faster startup on CPU |
| `large-v3-turbo` (`int8_float16` / `float16` CUDA) | CUDA GPU hosts | Higher accuracy and speed on GPU; substantially heavier on CPU/RAM |

## MCP tools

The first four tables list the 35 base tools. Local AI, Word, PowerPoint, Mendeley, LaTeX and Typst appear in their own groups. See [How it works](#how-it-works) for availability.

### Files and search

| Tool | Purpose |
| --- | --- |
| `list_allowed_dirs` | Lists allowed root directories and their access modes |
| `list_directory` | Lists non-sensitive files and subdirectories |
| `search_files` | Searches file names or contents |
| `get_tree` | Displays a directory tree with depth and entry limits |
| `get_file_info` | Returns a file's type, size, modification time, and line count |
| `read_file` | Reads text, optionally selecting a line range and adding line numbers |
| `write_file` | Creates or overwrites a UTF-8 text file |
| `edit_file` | Replaces text in a file |
| `search_replace_batch` | Previews or applies bounded replacements across UTF-8 files |
| `create_directory` | Creates a directory and missing parent directories |
| `move_file` | Moves a file between allowed directories |
| `copy_file` | Copies a file between allowed directories |
| `hash_file` | Calculates a file's SHA-256 hash |
| `trash_file` | Moves a file or directory to the Windows Recycle Bin |

### PDF, images and archives

| Tool | Purpose |
| --- | --- |
| `inspect_pdf` | Summarizes extracted text coverage per PDF page without OCR |
| `read_pdf` | Extracts text from a page range and optionally OCRs scanned pages |
| `render_pdf_page` | Renders selected pages as PNG files |
| `inspect_image` | Reports image dimensions and metadata presence |
| `optimize_image` | Crops, resizes and converts an image |
| `archive_zip` | Creates a ZIP from allowed sources |
| `extract_zip` | Previews entries and conflicts before extraction |

### Web and citations

| Tool | Purpose |
| --- | --- |
| `fetch_url` | Retrieves text or metadata from a public HTTP(S) URL |
| `download_file` | Previews or confirms an atomic download and returns SHA-256 |
| `fetch_citation` | Looks up DOI or arXiv metadata and previews or appends a BibTeX entry |

### Git, Node and jobs

| Tool | Purpose |
| --- | --- |
| `git_status` | Returns bounded staged, unstaged, and untracked changes |
| `git_diff` | Returns a bounded diff with external diff and textconv disabled |
| `git_log` | Returns recent commit metadata and optional change totals |
| `git_restore` | Previews or confirms restoring selected repository paths |
| `git_commit` | Previews or confirms a local commit of selected changes |
| `run_node_cmd` | Previews or runs restricted Node commands synchronously or in a job |
| `run_pytest` | Previews or runs `pytest` inside an allowed read-write directory with sanitized env, disabled cacheprovider, and optional `async_mode` |
| `system_resources` | Reports memory, swap, allowed-drive space, and OCR worker status |
| `job_status` | Returns async job status, timestamps, progress, and error summary |
| `job_result` | Returns structured command output or paginated transcription text |
| `job_cancel` | Cancels a queued or running async job and stops its worker tree |

### Local AI

| Tool | Purpose |
| --- | --- |
| `clear_ocr_cache` | Previews or deletes expired or all entries inside `.ocr_cache/` |
| `transcribe_audio` | Queues local audio transcription with `faster-whisper` and caching |

### Word

| Tool | Purpose |
| --- | --- |
| `read_docx` | Maps headings, pages through indexed paragraphs and reads selected Word tables |
| `edit_docx` | Previews or confirms Word edits, including automatic contents, captions and lists of figures or tables |
| `create_docx` | Creates a Word document from ordered text, list, table and image blocks |

### PowerPoint

| Tool | Purpose |
| --- | --- |
| `inspect_pptx` | Inspects slide dimensions, layouts, placeholders, shape boxes and character capacity estimates |
| `read_pptx` | Reads paragraphs (with indent levels), tables and speaker notes across all or selected slides |
| `edit_pptx` | Previews or applies non-destructive edits to a `.pptx` copy while preserving template styles and image aspect ratios |
| `render_pptx_slides` | Renders selected `.pptx` slides as PNG images via headless LibreOffice and PDFium (with optional `keep_pdf=true`) |

### Mendeley

| Tool | Purpose |
| --- | --- |
| `mendeley_list_folders` | Lists library folders by full path |
| `mendeley_create_folder` | Previews or creates a folder under a parent |
| `mendeley_search_library` | Filters references and optionally includes notes and highlights |
| `mendeley_add_document` | Previews, deduplicates and adds a reference or links it to a folder |
| `mendeley_update_document` | Previews and applies a metadata diff |
| `mendeley_audit_docx` | Compares Word citation markers with library records locally |

### LaTeX

| Tool | Purpose |
| --- | --- |
| `compile_latex` | Compiles a trusted `.tex` file with shell escape disabled |
| `check_latex` | Lints a `.tex` file with `chktex` using fixed safe flags |
| `run_bib` | Runs `biber` or `bibtex` and returns bounded `.blg` diagnostics |
| `check_bib_refs` | Audits citations, duplicate keys and incomplete BibTeX entries across TeX files |

### Typst

| Tool | Purpose |
| --- | --- |
| `compile_typst` | Compiles a `.typ` file to PDF, PNG, or SVG sandboxed to `--root` with structured diagnostics and optional `async_mode` |
| `list_typst_fonts` | Lists fonts discovered by `typst fonts` with optional substring filtering and result cap |

### Agent Skills

| Tool | Purpose |
| --- | --- |
| `list_skills` | Lists local skills from `.agents/skills/*/SKILL.md` with parsed YAML frontmatter descriptions and optional substring filtering |
| `get_skill` | Reads a skill's `SKILL.md` or relative reference file within the skill folder and logs usage atomically to `.agents/usage/<device>.jsonl` |
| `skill_usage_report` | Aggregates multi-device usage logs across `.agents/usage/*.jsonl` and lists installed skills with zero usage |

## Project structure

`server.py` starts the MCP service. The registry in `tools/__init__.py` selects tool groups at startup. The local web UI is a separate process.

| File | Purpose |
| --- | --- |
| `server.py` | Initializes FastMCP, registers tools, and starts the server |
| `config.py` | Loads `.env`, `local.toml`, and `settings.toml`, hot-reloads allowed and read-only directories, and defines limits |
| `security.py` | Validates paths, blocks sensitive files (with `.env.example` exempted), and provides shared text I/O helpers |
| `tools/__init__.py` | Registers the base tools and loads enabled Word, PowerPoint, LaTeX, Typst, local AI and Mendeley groups |
| `tools/mendeley/` | Library operations in `__init__.py`, OAuth client in `client.py`, and read-only manuscript comparison in `audit.py` |
| `scripts/mendeley_auth.py` | Local browser authorization for Mendeley |
| `tools/word/` | Word document reads, editing and creation in `docx.py` |
| `tools/pptx/` | PowerPoint template inspection, reading and non-destructive editing in `slides.py`; headless LibreOffice + PDFium slide rendering in `render.py` |
| `tools/latex/` | Compilation and bibliography commands in `compiler.py`, citation audits in `references.py` |
| `tools/typst/` | Sandboxed Typst compilation and font listing in `compiler.py` |
| `tools/skills/` | Progressive-disclosure local `.agents/skills` reader and multi-device usage analytics in `manager.py` |
| `tools/citations.py` | Crossref and arXiv metadata lookup and BibTeX previews |
| `tools/git/` | Local Git operations in `repository.py` |
| `tools/pdf/` | PDF extraction and rendering in `reader.py`, OCR subprocess in `ocr_worker.py` |
| `tools/filesystem/` | File operations, search, batch replacement and ZIP archives |
| `tools/media/` | Image processing, audio transcription and the Whisper worker |
| `tools/web/` | Public HTTP(S) text retrieval and downloads |
| `tools/system/` | System resources, background jobs, Node commands and `pytest_runner.py` |
| `tools/shared/` | Path checks and atomic output in `safe_io.py`, bibliography parsing in `bibtex.py` |
| `ui.py`, `ui.html` | Local web control panel for toggling modules, managing `RW`/`RO` roots in `local.toml`, and editing text files |
| `pyproject.toml`, `uv.lock`, `requirements*.txt` | Project metadata, locked dependencies, and pip installation profiles |
| `.env.example`, `local.toml.example` | Templates for local secrets/ports (`.env`) and non-secret workspace/module toggles (`local.toml`) |
| `launcher.js` | Forwards process output and signals for PM2 |
| `ecosystem.config.example.js` | PM2 and Cloudflare Tunnel process template |
| `setup.ps1`, `scripts/sync_env.py`, `scripts/tool_flags.py` | Synchronize uv extras using the same flags and defaults as the server. |
| `install.py` | Legacy pip installer. It only adds dependencies. |
| `tests/` | Tool behavior, security boundaries, registration and integration tests |
