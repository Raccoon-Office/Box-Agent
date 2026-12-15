---
name: docx
description: "Comprehensive document creation, editing, and analysis with support for tracked changes, comments, formatting preservation, and text extraction. When Claude needs to work with professional documents (.docx files) for: (1) Creating new documents, (2) Modifying or editing content, (3) Working with tracked changes, (4) Adding comments, or any other document tasks"
keywords: [word, docx, doc, document, 文档, 文章, 写作, 起草, 撰写, 公文, 报告, word文档, 长文]
license: Proprietary. LICENSE.txt has complete terms
---

# DOCX creation, editing, and analysis

## Overview

A user may ask you to create, edit, or analyze the contents of a .docx file. A .docx file is essentially a ZIP archive containing XML files and other resources that you can read or edit. You have different tools and workflows available for different tasks.

## Workflow Decision Tree

### Reading/Analyzing Content
Use "Text extraction" or "Raw XML access" sections below

### Creating New Document
Choose the simple or advanced route under "Creating a new Word document".

### Editing Existing Document
- **Your own document + simple changes**
  Use "Basic OOXML editing" workflow

- **Someone else's document**
  Use **"Redlining workflow"** (recommended default)

- **Legal, academic, business, or government docs**
  Use **"Redlining workflow"** (required)

## Reading and analyzing content

### Text extraction
If you just need to read the text contents of a document, you should convert the document to markdown using pandoc. Pandoc provides excellent support for preserving document structure and can show tracked changes:

```bash
# Convert document to markdown with tracked changes
pandoc --track-changes=all path-to-file.docx -o output.md
# Options: --track-changes=accept/reject/all
```

### Raw XML access
You need raw XML access for: comments, complex formatting, document structure, embedded media, and metadata. For any of these features, you'll need to unpack a document and read its raw XML contents.

#### Unpacking a file
`python ooxml/scripts/unpack.py <office_file> <output_directory>`

#### Key file structures
* `word/document.xml` - Main document contents
* `word/comments.xml` - Comments referenced in document.xml
* `word/media/` - Embedded images and media files
* Tracked changes use `<w:ins>` (insertions) and `<w:del>` (deletions) tags

## Creating a new Word document

### Default formatting (simple and advanced documents)

Unless the user supplies a different template or explicit formatting, apply these defaults to every new document. Preserve existing formatting when editing someone else's document.

- Chinese: 宋体 (`eastAsia`); English, Latin characters, and digits: Times New Roman (`ascii` and `hAnsi`). Set both font mappings explicitly, including in headings; a single Latin font name does not set the Chinese font.
- Body and headings: black (`000000`), no decorative title border or underline. Use size and bold weight for hierarchy.
- All paragraphs: 1.5 line spacing. Paragraph spacing is in points:

  | Style | Font size | Before / after | Appearance |
  | --- | --- | --- | --- |
  | Body | 12 pt | 0 / 6 pt | Regular, left aligned |
  | Document title | 22 pt | 0 / 18 pt | Bold, centered |
  | Heading 1 | 16 pt | 18 / 8 pt | Bold, left aligned |
  | Heading 2 | 14 pt | 12 / 6 pt | Bold, left aligned |
  | Heading 3–9 | 12 pt | 8 / 4 pt | Bold, left aligned |

The shared specification is `scripts/default_styles.json`. The simple creator applies it automatically. For advanced documents, use `scripts/default_styles.cjs` and include `styles: defaultWordStyles()` in every `new Document(...)`. Pass this helper's expanded absolute path as the first argument to the scratch `.cjs` generation script; the guide loads it with `require(process.argv[2])`. Keep title and heading styles separate from body text, and keep headings with the next paragraph.

### Simple text documents (default for brief requests)

For a brief introduction, explanation, note, or summary saved to Word, create a concise document with a title and a few paragraphs. Unless the user requests depth or a longer format, aim for 1–2 pages; a short Chinese introduction usually needs about 600–1,000 Chinese characters. Follow explicit length and content requirements instead of this default. Preserve supplied text in full when the user asks to save it to Word.

Use the bundled creator below. It uses the managed Python environment's `python-docx` dependency, applies the shared formatting defaults to an A4 document, checks the package and text, and refuses to overwrite an existing output. This route does not require reading `docx-js.md` or writing a generation script. If the user requests other typography, use the advanced route and apply the requested overrides.

1. Prepare the requested text directly. For a familiar historical topic, use established facts and qualify genuine uncertainty. Check dependencies or fonts only after an actual failure or when a requested format needs them.
2. Use `write_file` to save one small UTF-8 JSON file under `$BOX_AGENT_SCRATCH_DIR` (expanded to its absolute path), with this shape:

   ```json
   {"title": "Document title", "paragraphs": ["First paragraph.", "Second paragraph."]}
   ```

   A complete small file needs only `path` and `content`; the default `final=true` commits it in one call. If writing disposable inputs outside scratch, declare `temporary=true` when creating them.
3. Run `scripts/create_simple_docx.py` with a new output path in the user's workspace. Use the managed Python command from the runtime context in place of `python`, quote the expanded script path, and adapt environment variable syntax to the active shell:

   ```bash
   python scripts/create_simple_docx.py "$BOX_AGENT_SCRATCH_DIR/word-content.json" "/absolute/workspace/introduction.docx"
   ```

4. Check the successful receipt (`validation: package_and_text`), then deliver the Word file through the available artifact publication tool. The receipt verifies the package and text, not visual rendering. For this plain title-and-paragraph format, no PDF, page images, or visual repair loop is needed unless the user requests them or there is evidence of a layout problem.

Keep the scope proportional to the request. Covers, contents pages, tables, appendices, custom typography, and multi-file scripts belong to tasks that need them. A simple introduction should not grow into a multi-chapter report.

### Advanced documents

For requested tables, images, complex layout, or detailed formatting, use **docx-js** and the workflow below. Use the user's requested scope; the tutorial's examples are API references, not a checklist of features to add.

1. **MANDATORY - READ ENTIRE FILE**: Read [`docx-js.md`](docx-js.md) (~500 lines) completely from start to finish. **NEVER set any range limits when reading this file.** Read the full file content for detailed syntax, critical formatting rules, and best practices before proceeding with document creation.
2. Save CommonJS generation scripts as `.cjs` under `$BOX_AGENT_SCRATCH_DIR` using Document, Paragraph, TextRun components and the shared default style helper above. Use the managed Node command and module paths from the runtime context, with the helper's absolute path as the script's first argument. The `.cjs` suffix works even when the script path belongs to a package with `"type": "module"`; do not save `require()` examples as `.js` or rename protected workspace files to recover. Use ESM syntax only when deliberately writing an ESM script.
3. Export as .docx using Packer.toBuffer()

### Temporary files and recovery

- Put disposable generation inputs, scripts, PDFs, and unshared previews under `$BOX_AGENT_SCRATCH_DIR`; the session manages their cleanup. Keep the requested Word output and retained review evidence in the workspace.
- An unfinished `write_file` transaction has not changed its target. After a chunk conflict, replay each requested original chunk exactly with `final=false` in a later response. Resume at `next_chunk_index` only once no replay is pending. To replace the draft, recover when the original is unknown, or abandon that path, call `write_file` with the same path, `content=''`, and `cancel=true`. Deleting the target does not restart or cancel the transaction.
- Rerender previews to a fresh scratch subdirectory or a new prefix. Avoid wildcard deletion as a prerequisite for rendering. Declare temporary outputs when creating them, rather than trying to claim them with `temporary_files` during deletion.

## Editing an existing Word document

When editing an existing Word document, use the **Document library** (a Python library for OOXML manipulation). The library automatically handles infrastructure setup and provides methods for document manipulation. For complex scenarios, you can access the underlying DOM directly through the library.

### Workflow
1. **MANDATORY - READ ENTIRE FILE**: Read [`ooxml.md`](ooxml.md) (~600 lines) completely from start to finish. **NEVER set any range limits when reading this file.** Read the full file content for the Document library API and XML patterns for directly editing document files.
2. Unpack the document: `python ooxml/scripts/unpack.py <office_file> <output_directory>`
3. Create and run a Python script using the Document library (see "Document Library" section in ooxml.md)
4. Pack the final document: `python ooxml/scripts/pack.py <input_directory> <office_file>`

The Document library provides both high-level methods for common operations and direct DOM access for complex scenarios.

## Redlining workflow for document review

This workflow allows you to plan comprehensive tracked changes using markdown before implementing them in OOXML. **CRITICAL**: For complete tracked changes, you must implement ALL changes systematically.

**Batching Strategy**: Group related changes into batches of 3-10 changes. This makes debugging manageable while maintaining efficiency. Test each batch before moving to the next.

**Principle: Minimal, Precise Edits**
When implementing tracked changes, only mark text that actually changes. Repeating unchanged text makes edits harder to review and appears unprofessional. Break replacements into: [unchanged text] + [deletion] + [insertion] + [unchanged text]. Preserve the original run's RSID for unchanged text by extracting the `<w:r>` element from the original and reusing it.

Example - Changing "30 days" to "60 days" in a sentence:
```python
# BAD - Replaces entire sentence
'<w:del><w:r><w:delText>The term is 30 days.</w:delText></w:r></w:del><w:ins><w:r><w:t>The term is 60 days.</w:t></w:r></w:ins>'

# GOOD - Only marks what changed, preserves original <w:r> for unchanged text
'<w:r w:rsidR="00AB12CD"><w:t>The term is </w:t></w:r><w:del><w:r><w:delText>30</w:delText></w:r></w:del><w:ins><w:r><w:t>60</w:t></w:r></w:ins><w:r w:rsidR="00AB12CD"><w:t> days.</w:t></w:r>'
```

### Tracked changes workflow

1. **Get markdown representation**: Convert document to markdown with tracked changes preserved:
   ```bash
   pandoc --track-changes=all path-to-file.docx -o current.md
   ```

2. **Identify and group changes**: Review the document and identify ALL changes needed, organizing them into logical batches:

   **Location methods** (for finding changes in XML):
   - Section/heading numbers (e.g., "Section 3.2", "Article IV")
   - Paragraph identifiers if numbered
   - Grep patterns with unique surrounding text
   - Document structure (e.g., "first paragraph", "signature block")
   - **DO NOT use markdown line numbers** - they don't map to XML structure

   **Batch organization** (group 3-10 related changes per batch):
   - By section: "Batch 1: Section 2 amendments", "Batch 2: Section 5 updates"
   - By type: "Batch 1: Date corrections", "Batch 2: Party name changes"
   - By complexity: Start with simple text replacements, then tackle complex structural changes
   - Sequential: "Batch 1: Pages 1-3", "Batch 2: Pages 4-6"

3. **Read documentation and unpack**:
   - **MANDATORY - READ ENTIRE FILE**: Read [`ooxml.md`](ooxml.md) (~600 lines) completely from start to finish. **NEVER set any range limits when reading this file.** Pay special attention to the "Document Library" and "Tracked Change Patterns" sections.
   - **Unpack the document**: `python ooxml/scripts/unpack.py <file.docx> <dir>`
   - **Note the suggested RSID**: The unpack script will suggest an RSID to use for your tracked changes. Copy this RSID for use in step 4b.

4. **Implement changes in batches**: Group changes logically (by section, by type, or by proximity) and implement them together in a single script. This approach:
   - Makes debugging easier (smaller batch = easier to isolate errors)
   - Allows incremental progress
   - Maintains efficiency (batch size of 3-10 changes works well)

   **Suggested batch groupings:**
   - By document section (e.g., "Section 3 changes", "Definitions", "Termination clause")
   - By change type (e.g., "Date changes", "Party name updates", "Legal term replacements")
   - By proximity (e.g., "Changes on pages 1-3", "Changes in first half of document")

   For each batch of related changes:

   **a. Map text to XML**: Grep for text in `word/document.xml` to verify how text is split across `<w:r>` elements.

   **b. Create and run script**: Use `get_node` to find nodes, implement changes, then `doc.save()`. See **"Document Library"** section in ooxml.md for patterns.

   **Note**: Always grep `word/document.xml` immediately before writing a script to get current line numbers and verify text content. Line numbers change after each script run.

5. **Pack the document**: After all batches are complete, convert the unpacked directory back to .docx:
   ```bash
   python ooxml/scripts/pack.py unpacked reviewed-document.docx
   ```

6. **Final verification**: Do a comprehensive check of the complete document:
   - Convert final document to markdown:
     ```bash
     pandoc --track-changes=all reviewed-document.docx -o verification.md
     ```
   - Verify ALL changes were applied correctly:
     ```bash
     grep "original phrase" verification.md  # Should NOT find it
     grep "replacement phrase" verification.md  # Should find it
     ```
   - Check that no unintended changes were introduced


## Converting Documents to Images

Use this only when the user asks about visual layout or a layout problem needs diagnosis. To verify text content after writing a document, read it back with python-docx or pandoc instead; rendering to images is slow and not needed for text checks. Render at most once per check, and stop when it passes.

To visually analyze Word documents, convert them to images using a two-step process:

1. **Convert DOCX to PDF**:
   ```bash
   soffice --headless --convert-to pdf document.docx
   ```

2. **Convert PDF pages to JPEG images**:
   ```bash
   pdftoppm -jpeg -r 150 document.pdf page
   ```
   This creates files like `page-1.jpg`, `page-2.jpg`, etc.

Options:
- `-r 150`: Sets resolution to 150 DPI (adjust for quality/size balance)
- `-jpeg`: Output JPEG format (use `-png` for PNG if preferred)
- `-f N`: First page to convert (e.g., `-f 2` starts from page 2)
- `-l N`: Last page to convert (e.g., `-l 5` stops at page 5)
- `page`: Prefix for output files

Example for specific range:
```bash
pdftoppm -jpeg -r 150 -f 2 -l 5 document.pdf page  # Converts only pages 2-5
```

## Code Style Guidelines
**IMPORTANT**: When generating code for DOCX operations:
- Write concise code
- Avoid verbose variable names and redundant operations
- Avoid unnecessary print statements

## Dependencies

Use the runtime context's known interpreters and module paths first. Do not preflight every dependency for a simple document. When a requested conversion, page-count check, or an actual failure requires discovery, run `python scripts/probe_environment.py` with the managed Python command. It reports each module and command independently; a missing optional utility is not proof that all document creation is unavailable. Read the individual results and choose only capabilities needed by the task. For example, use available `pypdf` for PDF page counts without requiring `pdfinfo`; rendering still requires an available converter and image tool. If a required capability has no valid alternative, report that specific unverified requirement rather than claiming success. Do not join independent optional probes with `&&`.

Required dependencies (install if not available):

- **python-docx**: Included in the application-managed Python for the simple creation route; use runtime environment recovery if unavailable.
- **pandoc**: `sudo apt-get install pandoc` (for text extraction)
- **docx**: `npm install -g docx` (for creating new documents)
- **LibreOffice**: `sudo apt-get install libreoffice` (for PDF conversion)
- **Poppler**: `sudo apt-get install poppler-utils` (for pdftoppm to convert PDF to images)
- **defusedxml**: `pip install defusedxml` (for secure XML parsing)
