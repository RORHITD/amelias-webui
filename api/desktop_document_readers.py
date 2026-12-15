"""Read documents for build tools and chat attachments."""
from __future__ import annotations

import re

DESKTOP_ATTACHMENT_MAX_BYTES = 4_000_000
DESKTOP_FILE_MAX_COUNT = 3
DESKTOP_PHOTO_MAX_COUNT = 4
DESKTOP_FILE_MAX_CHARS = 100_000
DESKTOP_TOTAL_MAX_CHARS = DESKTOP_FILE_MAX_COUNT * DESKTOP_FILE_MAX_CHARS
DESKTOP_RELAY_MAX_BYTES = 2_000_000
DESKTOP_PHOTO_MAX_PIXELS = 16_000_000
DESKTOP_ARCHIVE_MAX_ENTRIES = 250
DESKTOP_ARCHIVE_MAX_EXPANDED_BYTES = 24_000_000


def desktop_upload_file_limit():
    from api.config import MAX_UPLOAD_BYTES

    return min(DESKTOP_ATTACHMENT_MAX_BYTES, MAX_UPLOAD_BYTES)


def desktop_attachment_limits():
    from api.helpers import MAX_BODY_BYTES

    return {
        "chat_request_bytes": MAX_BODY_BYTES,
        "per_file_bytes": desktop_upload_file_limit(),
        "file_count": DESKTOP_FILE_MAX_COUNT,
        "photo_count": DESKTOP_PHOTO_MAX_COUNT,
        "per_file_text_chars": DESKTOP_FILE_MAX_CHARS,
        "total_text_chars": DESKTOP_TOTAL_MAX_CHARS,
        "paid_relay_request_bytes": DESKTOP_RELAY_MAX_BYTES,
        "per_photo_pixels": DESKTOP_PHOTO_MAX_PIXELS,
        "archive_entries": DESKTOP_ARCHIVE_MAX_ENTRIES,
        "archive_expanded_bytes": DESKTOP_ARCHIVE_MAX_EXPANDED_BYTES,
    }

# ── Documents that are not text ──────────────────────────────────────────────
#
# t_read_file decoded EVERY file as UTF-8 with errors="replace", so a .xlsx, a
# .docx or a .pdf arrived as thousands of replacement characters. The model did
# the only honest thing it could with that and said "I can't read the attached
# Excel file" — after the turn had been billed. CSV appeared to work only
# because a CSV is already text; nothing was handling formats at all.
#
# Reported 2026-09-07 by somebody who lives in Excel: charged twice for xlsx,
# once for a PDF, and a .docx that worked only when bundled with another file,
# because the model sometimes decided to shell out and extract it and sometimes
# did not. That variance is the tell — the capability existed only as a guess.
#
# Standard library only, deliberately. docx and xlsx are ZIP archives of XML,
# so zipfile and ElementTree are enough, and adding a dependency to the sandbox
# image to read a spreadsheet would be a slower start for every build that
# never opens one.
DOC_SUFFIXES = {".xlsx", ".xlsm", ".docx", ".pdf", ".pptx"}

# Formats that are definitely NOT text and that we have no reader for.
#
# Without this they fell past _extract_document to p.read_text(errors="replace")
# — thousands of replacement characters handed to a model as if they were the
# document. That is the exact failure the extractor block was written to end,
# reached by the file types nobody added to the list: the pre-2007 Office
# binaries (a compound-file format, not a zip) and Apple's iWork bundles.
#
# The composer offers all of them (the file input has no `accept`) and
# needsFor() claims `docs` for them, so the model is swapped — and possibly a
# consent card shown — before this is reached. Saying so plainly is the least
# we owe somebody who has just paid for that swap.
UNREADABLE_SUFFIXES = {
    ".doc", ".xls", ".ppt",                    # pre-2007 Office, OLE compound files
    ".numbers", ".pages", ".key",              # iWork bundles
    ".rtfd", ".odp",                           # and two more that look like text and are not
}


def _xml_text(node) -> str:
    """All text under a node, namespaces ignored."""
    return "".join(node.itertext())


def _read_docx(p) -> str:
    import zipfile, xml.etree.ElementTree as ET
    with zipfile.ZipFile(p) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    out = []
    for el in root.iter():
        if el.tag.split("}")[-1] == "p":
            line = _xml_text(el).strip()
            if line:
                out.append(line)
    return "\n".join(out)


def _read_pptx(p) -> str:
    """Every slide's text, in slide order.

    .pptx was in DOC_SUFFIXES with no branch behind it, so a deck always came
    back as "which cannot be read as text here" — after the model had been
    swapped (and possibly a consent card shown) for one that reads documents.
    It is the same shape as .docx and .xlsx: a zip of XML. Slides are
    ppt/slides/slideN.xml, and N is numeric, so they sort by number rather than
    by string — otherwise slide 10 comes before slide 2.
    """
    import zipfile, xml.etree.ElementTree as ET
    with zipfile.ZipFile(p) as z:
        slides = [n for n in z.namelist()
                  if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
        slides.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
        out = []
        for i, name in enumerate(slides, 1):
            root = ET.fromstring(z.read(name))
            lines = []
            for el in root.iter():
                if el.tag.split("}")[-1] == "p":
                    line = _xml_text(el).strip()
                    if line:
                        lines.append(line)
            if lines:
                out.append(f"--- Slide {i} ---\n" + "\n".join(lines))
        # Speaker notes are often where the argument actually is.
        #
        # Numbered, not attributed: notesSlideN maps to a slide through the
        # relationship files, which this does not read, so calling it "notes for
        # slide N" would be asserting a correspondence that is usually true and
        # not always. A number the model can see is honest; a wrong label is
        # worse than none.
        notes = [n for n in z.namelist()
                 if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", n)]
        notes.sort(key=lambda n: int(re.findall(r"\d+", n)[-1]))
        for i, name in enumerate(notes, 1):
            root = ET.fromstring(z.read(name))
            lines = [_xml_text(el).strip() for el in root.iter()
                     if el.tag.split("}")[-1] == "p" and _xml_text(el).strip()]
            if lines:
                out.append(f"--- Speaker notes ({i}) ---\n" + "\n".join(lines))
    return "\n\n".join(out) if out else "(the deck has no text on any slide)"


def _read_xlsx(p) -> str:
    import csv
    import io
    import posixpath
    import zipfile
    import xml.etree.ElementTree as ET
    with zipfile.ZipFile(p) as z:
        names = set(z.namelist())
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
                shared.append(_xml_text(si))
        relationships = {}
        rels = "xl/_rels/workbook.xml.rels"
        if rels in names:
            for el in ET.fromstring(z.read(rels)):
                if el.get("TargetMode") == "External" or not el.get("Type", "").endswith("/worksheet"):
                    continue
                target = el.get("Target", "")
                path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else "xl/" + target)
                if path in names:
                    relationships[el.get("Id")] = path
        sheets = []
        if "xl/workbook.xml" in names:
            for el in ET.fromstring(z.read("xl/workbook.xml")).iter():
                if el.tag.split("}")[-1] != "sheet":
                    continue
                rel_id = next((value for key, value in el.attrib.items() if key.endswith("}id")), None)
                path = relationships.get(rel_id)
                if not path and rels not in names:
                    # Older minimal exports omit the relationship part.
                    sheet_id = el.get("sheetId", "")
                    if sheet_id.isdecimal():
                        candidate = f"xl/worksheets/sheet{sheet_id}.xml"
                        path = candidate if candidate in names else None
                if path:
                    sheets.append((el.get("name") or path, path))
        out = []
        for title, name in sheets:
            out.append(f"--- sheet: {title} ---")
            for row in ET.fromstring(z.read(name)).iter():
                if row.tag.split("}")[-1] != "row":
                    continue
                cells = []
                for c in row:
                    if c.tag.split("}")[-1] != "c":
                        continue
                    kind = c.get("t")
                    val = ""
                    formula = ""
                    for child in c:
                        tag = child.tag.split("}")[-1]
                        if tag == "v":
                            val = child.text or ""
                        elif tag == "is":
                            val = _xml_text(child)
                        elif tag == "f":
                            formula = child.text or ""
                    if kind == "s":
                        try:
                            val = shared[int(val)]
                        except (ValueError, IndexError):
                            pass
                    if not val and formula:
                        val = "=" + formula
                    ref = c.get("r", "")
                    letters = "".join(ch for ch in ref if "A" <= ch <= "Z")
                    column = 0
                    for ch in letters:
                        column = column * 26 + ord(ch) - ord("A") + 1
                    if 0 < column <= 16384:
                        if column > len(cells):
                            cells.extend([""] * (column - len(cells)))
                        cells[column - 1] = val
                    elif not letters:
                        cells.append(val)
                while cells and cells[-1] == "":
                    cells.pop()
                if cells:
                    line = io.StringIO(newline="")
                    csv.writer(line).writerow(cells)
                    out.append(line.getvalue()[:-2])
    return "\n".join(out)


def _unescape_pdf_literal(content: bytes) -> bytes:
    escapes = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}

    def unescape(match):
        value = match.group(1)
        if value.startswith((b"\n", b"\r")):
            return b""
        if value[:1] in b"01234567":
            return bytes([int(value, 8) & 255])
        return escapes.get(value, value)

    return re.sub(rb"\\([0-7]{1,3}|\r\n|[\s\S])", unescape, content)


def _pdf_text_from_streams(raw: bytes) -> str:
    """Text out of a PDF with nothing but the standard library.

    A PDF keeps its page content in `stream ... endstream` objects, usually
    zlib-compressed (/FlateDecode) — and zlib is stdlib. Inside, text is drawn
    by two operators: `(literal) Tj` and `[(a) -20 (b)] TJ`. Pulling the
    literals out in order reconstructs the words, which is all anybody asking
    "who is this invoice for" needs.

    This is deliberately not a PDF renderer. It gets simple, text-bearing PDFs
    — invoices, letters, statements, the things customers actually attach — and
    returns nothing for a scanned page, which the caller reports honestly
    rather than guessing at.
    """
    import re, zlib
    out: list[str] = []
    remaining = 24_000_000
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", raw, re.S):
        chunk = m.group(1)
        try:
            chunk = zlib.decompressobj().decompress(chunk, remaining + 1)
        except zlib.error:
            pass                      # some streams are stored uncompressed
        remaining -= len(chunk)
        if remaining < 0:
            raise OverflowError()
        if b"Tj" not in chunk and b"TJ" not in chunk:
            continue
        token = rb"\((?:\\[\s\S]|[^\\()])*\)|<[0-9a-fA-F\s]*>"
        for t in re.finditer(rb"(?:" + token + rb")\s*Tj|\[[^\[\]]*\]\s*TJ", chunk):
            words = []
            for word in re.findall(token, t.group(0)):
                content = word[1:-1]
                if word.startswith(b"<"):
                    digits = b"".join(content.split())
                    digits += b"0" if len(digits) % 2 else b""
                    words.append(bytes.fromhex(digits.decode("ascii")))
                else:
                    words.append(_unescape_pdf_literal(content))
            line = b"".join(words)
            try:
                txt = line.decode("utf-16" if line.startswith((b"\xfe\xff", b"\xff\xfe")) else "utf-8").strip()
            except UnicodeDecodeError:
                txt = line.decode("cp1252", errors="replace").strip()
            if txt:
                out.append(txt)
    return "\n".join(out)


def _read_pdf(p, timeout=60) -> str:
    """pdftotext, then any installed library, then the standard library.

    The first two are absent from this sandbox image — a PDF asked for on
    2026-09-07 came back "no PDF text extractor is available", which was honest
    and useless. The third path needs nothing installed, so an invoice is
    readable without making every build that never opens one wait for a pip
    install.
    """
    import shutil, subprocess
    exe = shutil.which("pdftotext")
    if exe:
        r = subprocess.run([exe, "-q", str(p), "-"], capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout
    try:
        from pypdf import PdfReader  # type: ignore
        got = "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
        if got.strip():
            return got
    except Exception:
        pass
    got = _pdf_text_from_streams(p.read_bytes())
    if got.strip():
        return got
    raise RuntimeError(
        "this PDF has no extractable text layer — it is probably a scan, so it "
        "would need reading as an image")


def _extract_document(p) -> str | None:
    """The file's text, or None when this is not a format we handle.

    Never raises: a failed extraction returns a sentence saying so, because the
    caller's alternative is to hand the model binary noise and let it guess."""
    suffix = p.suffix.lower()
    if suffix in UNREADABLE_SUFFIXES:
        kind = ("an old-format Office file" if suffix in (".doc", ".xls", ".ppt")
                else "an Apple iWork file")
        return (f"[{p.name} is {kind}, and this machine has no reader for it. "
                f"Tell them plainly that you cannot open a {suffix.lstrip('.')} "
                f"and ask them to export it as "
                + ("PDF, or as .docx/.xlsx/.pptx" if suffix in (".doc", ".xls", ".ppt", ".odp")
                   else "PDF or Word/Excel/PowerPoint")
                + ". Do not guess at what is in it.]")
    if suffix not in DOC_SUFFIXES:
        return None
    try:
        return _document_text(p)
    except Exception as e:
        return (f"[{p.name} is a {suffix.lstrip('.')} file and could not be read: {e}. "
                "Say so plainly rather than guessing at what it contains.]")
    return (f"[{p.name} is a {suffix.lstrip('.')} file, which cannot be read as text here. "
            "Say so plainly rather than guessing at what it contains.]")




def _document_text(p, pdf_timeout=60) -> str:
    readers = {
        ".docx": _read_docx,
        ".xlsx": _read_xlsx,
        ".xlsm": _read_xlsx,
        ".pptx": _read_pptx,
    }
    return _read_pdf(p, pdf_timeout) if p.suffix.lower() == ".pdf" else readers[p.suffix.lower()](p)


def _chat_document(path, limit: int) -> str:
    """Read a bounded document or a ZIP of text and code without unpacking paths."""
    from pathlib import PurePosixPath
    import zipfile

    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _document_text(path, pdf_timeout=4)

    with zipfile.ZipFile(path) as archive:
        items = archive.infolist()
        if len(items) > DESKTOP_ARCHIVE_MAX_ENTRIES:
            raise OverflowError(f"The archive exceeds {DESKTOP_ARCHIVE_MAX_ENTRIES} entries.")
        if sum(item.file_size for item in items) > DESKTOP_ARCHIVE_MAX_EXPANDED_BYTES:
            raise OverflowError("The archive exceeds 24 MB when expanded.")
        if suffix != ".zip":
            return _document_text(path)

        readable = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml",
                    ".html", ".css", ".js", ".jsx", ".ts", ".tsx", ".py", ".rb", ".go", ".rs",
                    ".java", ".c", ".cpp", ".h", ".cs", ".sql", ".sh", ".toml", ".log"}
        lines = []
        size = 0
        skipped = 0
        for item in items:
            if item.is_dir():
                continue
            name = PurePosixPath(item.filename).name
            if PurePosixPath(name).suffix.lower() not in readable:
                skipped += 1
                continue
            if item.file_size > limit * 4:
                raise OverflowError()
            try:
                text = archive.read(item).decode("utf-8")
            except UnicodeDecodeError:
                skipped += 1
                continue
            if "\0" in text:
                skipped += 1
                continue
            part = f"{name}\n{text}"
            size += len(part) + 2
            if size > limit:
                raise OverflowError()
            lines.append(part)
        if not lines:
            return ""
        if skipped:
            lines.append(f"{skipped} non-text files in the archive were skipped.")
        return "\n\n".join(lines)


if __name__ == "__main__":
    from pathlib import Path
    import sys
    import tempfile

    limit = DESKTOP_FILE_MAX_CHARS
    suffix = sys.argv[1] if len(sys.argv) == 2 else ""
    if suffix not in DOC_SUFFIXES | {".zip"}:
        sys.exit(2)
    if sys.platform != "win32":
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
    raw = sys.stdin.buffer.read(DESKTOP_ATTACHMENT_MAX_BYTES + 1)
    if len(raw) > DESKTOP_ATTACHMENT_MAX_BYTES:
        sys.exit(3)
    try:
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / ("attachment" + suffix)
            path.write_bytes(raw)
            text = _chat_document(path, limit)
        if len(text) > limit:
            sys.exit(3)
        if not text.strip():
            sys.exit(2)
        sys.stdout.buffer.write(text.encode("utf-8"))
    except OverflowError as exc:
        if str(exc):
            print(str(exc), file=sys.stderr)
        sys.exit(3)
    except Exception:
        sys.exit(2)
