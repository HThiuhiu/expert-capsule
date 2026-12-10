"""Document understanding: PDF/DOCX/MD -> sections (page, heading), verbatim-quote guard, events for Synthesize."""
import json
import re
import zipfile
from pathlib import Path

import pytest

from capsule import docmine
from capsule.common import base_dir, read_jsonl, work_dir
from pc.config import Config
from pc.ingest.docs import docx_blocks, ingest_docs, md_blocks, split_long
from pc.llm import LLM

BODY = ("Mọi kết luận phải kèm bằng chứng: số liệu, nguồn, hoặc phép thử lặp lại được. "
        "Giả định ghi rõ ở đầu mỗi mục trước khi lập luận. ")


def _cfg(tmp: Path) -> Config:
    raw = {"paths": {"cache": ".cache/llm", "reports": "reports", "interim": "data/interim"},
           "models": {"cheap": {"model": "test/x"}, "strong": {"model": "test/x"}, "judge": {"model": "test/x"}},
           "capsule": {"owner_name": "An", "slug": "an", "out_dir": "expert", "work_dir": "data/lite", "workers": 1}}
    return Config(root=tmp, raw=raw)


def _pdf(path: Path, pages: list[str]) -> None:
    """Minimal PDF with one text line per page (empty string = a page with no text layer, like a scan)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None,
            "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for t in pages:
        stream = f"BT /F1 11 Tf 40 760 Td ({t}) Tj ET" if t else ""
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objs)} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offs = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out.encode("latin-1")))
        out += f"{i} 0 obj\n{o}\nendobj\n"
    x = len(out.encode("latin-1"))
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offs)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{x}\n%%EOF\n"
    path.write_bytes(out.encode("latin-1"))


def _docx(path: Path, paras: list[tuple[str, str]]) -> None:
    """paras: (style or "" or "PAGEBREAK", text)."""
    W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    body = []
    for style, text in paras:
        if style == "PAGEBREAK":
            body.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
            continue
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body.append(f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>")
    xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{"".join(body)}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)


def test_split_long_keeps_paragraphs():
    text = "\n\n".join(["a" * 700, "b" * 700, "c" * 700])
    parts = split_long(text, 1500)
    assert parts == ["a" * 700 + "\n\n" + "b" * 700, "c" * 700]
    assert all(len(p) <= 1500 for p in split_long("x" * 4000, 1500))


def test_md_headings_and_paste_is_skipped(tmp_path):
    assert [h for _, h, _ in md_blocks("intro\n# A\nx\n## B\ny")] == ["", "A", "B"]
    (tmp_path / "notes.md").write_text(f"# Cách viết\n{BODY}\n# Liên hệ\nmail an@example.com {BODY}", encoding="utf-8")
    (tmp_path / "chat.txt").write_text("User: hi\nAssistant: hello\n", encoding="utf-8")
    res = ingest_docs(tmp_path)
    assert [d.title for d in res.documents] == ["notes"]
    secs = res.documents[0].sections
    assert [s.heading for s in secs] == ["Cách viết", "Liên hệ"]
    assert "an@example.com" not in secs[1].text and res.scrub_counts  # scrubbed before anything else
    assert any("chat.txt" in f for f, _ in res.skipped)


def test_docx_headings_and_pages():
    W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    xml = (f'<w:document {W}><w:body>'
           '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Phương pháp</w:t></w:r></w:p>'
           '<w:p><w:r><w:t>đoạn một</w:t></w:r></w:p>'
           '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'
           '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Kết quả</w:t></w:r></w:p>'
           '<w:p><w:r><w:t>đoạn hai</w:t></w:r></w:p></w:body></w:document>').encode()
    blocks, pages = docx_blocks(xml)
    assert [(p, h, t) for p, h, t in blocks] == [(1, "Phương pháp", "đoạn một"), (2, "Kết quả", "đoạn hai")]
    assert pages == 2


def test_pdf_pages_and_scanned_page(tmp_path):
    pytest.importorskip("pypdf")
    line = "Every claim needs evidence: data, a source, or a repeatable test. State assumptions first."
    _pdf(tmp_path / "paper.pdf", [line, "", line + " Also report the variance."])
    res = ingest_docs(tmp_path)
    (doc,) = res.documents
    assert doc.n_pages == 3 and doc.scanned_pages == 1
    assert [s.page for s in doc.sections] == [1, 3]


def test_validate_requires_verbatim_quote():
    sec = BODY
    ok = docmine.validate({"level": "personal", "quote": "Giả định ghi rõ ở đầu mỗi mục", "want": "Nêu giả định trước.",
                           "aspects": ["assumptions", "nope"]}, sec)
    assert ok["aspects"] == ["assumptions"]
    assert docmine.validate({"level": "personal", "quote": "invented words", "want": "x"}, sec) is None
    assert docmine.validate({"level": "bogus", "quote": "Giả định", "want": "x"}, sec) is None
    assert docmine.validate({"level": "personal", "quote": "Giả định", "want": ""}, sec) is None


def _fake_backend(calls):
    """Quotes the first 8 words of each section; sections containing BADQUOTE get an invented quote every time."""
    def backend(model, messages, **kw):
        p = messages[-1]["content"]
        calls.append(p)
        items = []
        for sid, body in re.findall(r"\[(s\d+)\][^\n]*\nSECTION:\n(.*?)(?=\n\n\[s\d+\]|\n</data>)", p, re.S):
            q = "this text is not in the section" if "BADQUOTE" in body else " ".join(body.split()[:8])
            items.append({"id": sid, "standards": [{"aspects": ["evidence_rigor"], "level": "personal", "quote": q,
                                                     "want": "Kèm bằng chứng cho mọi kết luận.", "reusable": True}]})
        return {"text": json.dumps({"items": items}, ensure_ascii=False), "input_tokens": 1, "output_tokens": 1}
    return backend


def test_run_docs_events_cache_and_merge(tmp_path):
    cfg = _cfg(tmp_path)
    docs = tmp_path / "docs"
    docs.mkdir()
    _docx(docs / "report.docx", [("Heading1", "Phương pháp"), ("", BODY), ("PAGEBREAK", ""),
                                 ("Heading1", "Phụ lục"), ("", "BADQUOTE " + BODY)])
    (docs / "notes.md").write_text(f"# Ghi chú\n{BODY} Thêm một câu cho khác đi.", encoding="utf-8")
    calls = []
    llm = LLM(cfg.path("cache"), backend=_fake_backend(calls))

    st = docmine.run_docs(cfg, llm, docs, "nghien-cuu")
    assert st["documents"] == 2 and st["sections"] == 3 and st["events"] == 2
    assert len(calls) == 2  # first pass + one retry for the bad section
    evs = read_jsonl(base_dir(cfg) / "doc_events.jsonl")
    assert {e["session_id"] for e in evs} == {f"doc:{d}" for d in {e["session_id"][4:] for e in evs}}
    assert len({e["session_id"] for e in evs}) == 2  # one source per document
    rep = next(e for e in evs if e["source"]["kind"] == "docx")
    assert rep["type"] == "doc_standard" and rep["source"]["page"] == 1 and rep["source"]["heading"] == "Phương pháp"
    assert rep["quote"] in BODY

    calls.clear()
    st2 = docmine.run_docs(cfg, llm, docs, "nghien-cuu")  # nothing new to read
    assert st2["new_sections"] == 0 and st2["events"] == 2 and calls == []

    chat = [{"event_id": "E1", "session_id": "s1", "domain": "nghien-cuu", "type": "correct_with_fix"}]
    merged = docmine.merge_into(cfg, chat, ["nghien-cuu"])
    assert len(merged) == 3 and len(read_jsonl(work_dir(cfg) / "events.jsonl")) == 3
    assert docmine.merge_into(cfg, chat, ["khac"]) == chat
