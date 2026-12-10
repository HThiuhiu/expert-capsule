"""Document ingest: the user's own writing (PDF, DOCX, Markdown/text) -> sections with page and heading.

A capsule learns from how someone corrects AI; their own documents (papers, reports, specs, notes) show the same
standards from the other side: how they structure, argue, cite and phrase things when nobody is correcting them.

- PDF (needs `pypdf`): one section per page, long pages split at paragraph breaks. Pages with no text layer are
  counted as `scanned` and skipped: there is no OCR here.
- DOCX (stdlib only): paragraphs from word/document.xml; Heading/Title styles start a new section; the page
  number follows Word's saved page breaks (w:lastRenderedPageBreak, explicit page breaks), so it is approximate.
- .md / .txt: `#` headings start sections. A file that looks like a pasted chat is skipped (that is `ingest`'s job).

Every section is scrubbed (keys, passwords, emails, phone numbers) before anything else sees it.
"""
from __future__ import annotations

import hashlib
import re
import zipfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree as ET

from .paste import looks_like_paste
from .scrub import scrub
from .timeutil import epoch_to_iso

SUFFIXES = (".pdf", ".docx", ".md", ".txt")
MAX_CHARS = 1800      # one section fits one LLM item with room to spare
MIN_CHARS = 80        # shorter sections (page numbers, captions) carry no standard
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


@dataclass
class Section:
    section_id: str
    doc_id: str
    page: int | None
    heading: str
    text: str


@dataclass
class Document:
    doc_id: str
    title: str
    kind: str
    created_at: str | None
    sections: list[Section] = field(default_factory=list)
    n_pages: int = 0
    scanned_pages: int = 0


@dataclass
class DocsResult:
    documents: list[Document] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)   # (file, reason)
    scrub_counts: Counter = field(default_factory=Counter)


def _doc_id(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()[:12]


def split_long(text: str, max_chars: int = MAX_CHARS) -> list[str]:
    """Split at blank lines (then single newlines) into pieces of at most max_chars; never mid-paragraph unless a
    single paragraph is longer than max_chars."""
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, cur = [], ""
    for p in paras:
        pieces = [p] if len(p) <= max_chars else [p[i:i + max_chars] for i in range(0, len(p), max_chars)]
        for piece in pieces:
            if cur and len(cur) + 2 + len(piece) > max_chars:
                out.append(cur)
                cur = piece
            else:
                cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        out.append(cur)
    return out


def _sections(doc_id: str, blocks: Iterable[tuple[int | None, str, str]], counter: Counter) -> list[Section]:
    """blocks: (page, heading, text) -> scrubbed sections with stable ids."""
    out = []
    for page, heading, text in blocks:
        for k, piece in enumerate(split_long(text.strip())):
            piece = scrub(piece, counter)
            if len(piece.strip()) < MIN_CHARS:
                continue
            sid = f"{doc_id}:{page or 0}:{len(out)}:{k}"
            out.append(Section(sid, doc_id, page, scrub(heading, counter)[:160], piece))
    return out


def read_pdf(path: Path, counter: Counter) -> Document:
    try:
        from pypdf import PdfReader
    except ImportError as e:  # optional dependency
        raise RuntimeError("PDF cần gói pypdf: pip install 'expert-capsule[docs]'") from e
    r = PdfReader(str(path))
    did = _doc_id(path)
    doc = Document(did, (r.metadata.title if r.metadata and r.metadata.title else path.stem), "pdf",
                   epoch_to_iso(path.stat().st_mtime), n_pages=len(r.pages))
    blocks = []
    for i, p in enumerate(r.pages, 1):
        t = (p.extract_text() or "").strip()
        if len(t) < 20:
            doc.scanned_pages += 1
            continue
        # heading guess: first line that is not a bare page number or running header digit
        first = next((l.strip() for l in t.splitlines() if l.strip() and not re.fullmatch(r"[\d\s.\-–]+", l.strip())), "")
        blocks.append((i, first if len(first) <= 120 else "", t))
    doc.sections = _sections(did, blocks, counter)
    return doc


def docx_blocks(xml: bytes) -> tuple[list[tuple[int, str, str]], int]:
    """(page, heading, text) per heading section from word/document.xml, and the page count."""
    root = ET.fromstring(xml)
    page, heading, buf, out = 1, "", [], []

    def flush():
        if any(x.strip() for x in buf):
            out.append((start_page, heading, "\n\n".join(x for x in buf if x.strip())))

    start_page = 1
    for p in root.iter(f"{_W}p"):
        style = p.find(f"{_W}pPr/{_W}pStyle")
        sval = (style.get(f"{_W}val") if style is not None else "") or ""
        breaks = sum(1 for _ in p.iter(f"{_W}lastRenderedPageBreak")) + sum(
            1 for b in p.iter(f"{_W}br") if b.get(f"{_W}type") == "page")
        page += breaks
        text = "".join(t.text or "" for t in p.iter(f"{_W}t"))
        if re.match(r"(?i)^(heading|title|u?\s*đề)", sval) and text.strip():
            flush()
            heading, buf, start_page = text.strip(), [], page
        else:
            if not buf:
                start_page = page
            buf.append(text)
    flush()
    return out, page


def read_docx(path: Path, counter: Counter) -> Document:
    with zipfile.ZipFile(path) as z:
        blocks, pages = docx_blocks(z.read("word/document.xml"))
    did = _doc_id(path)
    doc = Document(did, path.stem, "docx", epoch_to_iso(path.stat().st_mtime), n_pages=pages)
    doc.sections = _sections(did, blocks, counter)
    return doc


def md_blocks(text: str) -> list[tuple[None, str, str]]:
    out, heading, buf = [], "", []
    for line in text.splitlines():
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        if m:
            if "".join(buf).strip():
                out.append((None, heading, "\n".join(buf)))
            heading, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        out.append((None, heading, "\n".join(buf)))
    return out


def read_text(path: Path, counter: Counter) -> Document | None:
    text = path.read_text(encoding="utf-8", errors="replace")
    if looks_like_paste(text):
        return None
    did = _doc_id(path)
    doc = Document(did, path.stem, path.suffix.lower().lstrip("."), epoch_to_iso(path.stat().st_mtime))
    doc.sections = _sections(did, md_blocks(text), counter)
    return doc


def files(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in SUFFIXES)
    return [path] if path.suffix.lower() in SUFFIXES else []


def ingest_docs(path: Path) -> DocsResult:
    res = DocsResult()
    seen = set()
    for f in files(path):
        try:
            suf = f.suffix.lower()
            doc = read_pdf(f, res.scrub_counts) if suf == ".pdf" else (
                read_docx(f, res.scrub_counts) if suf == ".docx" else read_text(f, res.scrub_counts))
        except Exception as e:  # one broken file must not stop the rest
            res.skipped.append((f.name, f"{type(e).__name__}: {e}"[:200]))
            continue
        if doc is None:
            res.skipped.append((f.name, "trông như chat dán: dùng `capsule ingest`"))
        elif doc.doc_id in seen:
            res.skipped.append((f.name, "trùng nội dung với file khác"))
        elif not doc.sections:
            res.skipped.append((f.name, f"không có chữ đọc được ({doc.scanned_pages} trang scan, cần OCR)"
                                if doc.scanned_pages else "không có đoạn đủ dài"))
        else:
            seen.add(doc.doc_id)
            res.documents.append(doc)
    return res


def to_rows(docs: list[Document]) -> list[dict]:
    return [asdict(d) for d in docs]


def from_rows(rows: list[dict]) -> list[Document]:
    out = []
    for r in rows:
        secs = [Section(**s) for s in r.pop("sections", [])]
        out.append(Document(**r, sections=secs))
    return out
