"""Approved-document knowledge base with permission-trimmed retrieval (secure RAG).

Order of operations for every search:
  1. Build the set of sources the caller may read (role, department, classification)
     -> SQL filter. Chunks from other sources are never loaded into memory.
  2. Score only those chunks:
       - keyword relevance (BM25) with HR synonyms ("unused" also matches "carry forward"),
       - meaning similarity (vectors) when smart search is configured (app/embeddings.py).
     Document statistics are computed over the permitted set, so scores leak nothing
     about restricted documents.
  3. Return excerpts + citations. Documents were sanitised at ingestion
     (embedded instructions removed, PII masked).
"""
from __future__ import annotations

import io
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from . import embeddings
from .auth import Principal
from .config import get_settings
from .gateway import sanitise_document
from .models import KnowledgeChunk, KnowledgeSource, utcnow

log = logging.getLogger("askvknow.knowledge")

STOP = set("""a an the is are was were be been of to in on for and or with at by from as it this that these those
i me my we our you your he she they them their what which who whom how when where why do does did can could
should would will shall may might have has had not no yes please tell about any some get""".split())

CLASSIFICATIONS = ["public", "internal", "confidential", "restricted"]
SUPPORTED_EXTENSIONS = (".md", ".markdown", ".txt", ".docx", ".pdf", ".xlsx", ".xlsm", ".csv")
MAX_SHEET_ROWS = 5000  # per sheet; larger tables belong in HR data import or a database, not the knowledge base


def _stem(w: str) -> str:
    for suf in ("ing", "ies", "es", "ed", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in STOP and len(w) >= 2]


# Everyday words employees use -> words HR documents use. Each group is matched as one idea,
# so a question counts as covering a term if any word of its group appears in the text.
_SYNONYM_GROUPS = [
    "leave vacation holiday pto timeoff off absence",
    "carry forward unused lapse rollover remaining balance",
    "encash encashment cash payout",
    "salary pay payslip payroll ctc compensation wage",
    "laptop computer device machine asset",
    "wfh remote home hybrid telework",
    "reimbursement reimburse claim expense refund",
    "insurance medical health mediclaim hospital cover",
    "resign resignation quit exit notice relieving",
    "manager boss supervisor lead reporting",
    "joining onboarding join joiner induction first",
    "password login signin credential sspr reset",
    "vpn globalprotect remote access",
    "wifi wireless internet network",
    "maternity pregnancy pregnant childbirth",
    "paternity father newborn",
    "sick ill illness unwell doctor",
    "travel trip flight hotel booking",
    "harassment posh bullying unsafe complaint",
    "probation confirmation trial",
    "training course learning lms module",
    "holidays festival calendar",
]
SYNONYMS: dict[str, set[str]] = {}
for _g in _SYNONYM_GROUPS:
    _words = {_stem(w) for w in _g.split()}
    for _w in _words:
        SYNONYMS.setdefault(_w, set()).update(_words)


def expand(term: str) -> set[str]:
    return SYNONYMS.get(term, {term}) | {term}


# --------------------------------------------------------------------------- chunking
def _split_long(text: str, size: int) -> list[str]:
    """Split text longer than `size` at sentence (then word) boundaries."""
    parts, cur = [], ""
    for sent in re.split(r"(?<=[.!?])\s+", text):
        while len(sent) > size:  # one very long sentence
            cut = sent.rfind(" ", 0, size) or size
            parts.append((cur + " " + sent[:cut]).strip()) if cur else parts.append(sent[:cut])
            cur, sent = "", sent[cut:].strip()
        if len(cur) + len(sent) + 1 > size and cur:
            parts.append(cur.strip())
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        parts.append(cur.strip())
    return parts


def chunk_markdown(text: str, max_chars: int | None = None, overlap: int | None = None) -> list[tuple[str, str]]:
    """Split by headings into sections, then pack paragraphs into chunks of up to max_chars,
    repeating the end of each chunk (about `overlap` characters) at the start of the next so
    an answer that spans a boundary isn't lost."""
    s = get_settings()
    max_chars = max_chars or s.chunk_size
    overlap = s.chunk_overlap if overlap is None else overlap
    sections: list[tuple[str, list[str]]] = []
    section, buf = "Overview", []
    for line in (text or "").splitlines():
        m = re.match(r"^\s{0,3}#{1,4}\s+(.*)", line)
        if m:
            sections.append((section, buf))
            section, buf = m.group(1).strip()[:200], []
        else:
            buf.append(line)
    sections.append((section, buf))

    chunks: list[tuple[str, str]] = []
    for sec, lines in sections:
        paras = [p.strip() for p in re.split(r"\n\s*\n", "\n".join(lines)) if p.strip()]
        pieces: list[str] = []
        for p in paras:
            pieces += _split_long(p, max_chars) if len(p) > max_chars else [p]
        cur = ""
        for p in pieces:
            if cur and len(cur) + len(p) + 2 > max_chars:
                chunks.append((sec, cur))
                tail = cur[-overlap:] if overlap else ""
                if tail and " " in tail:
                    tail = tail[tail.find(" ") + 1:]
                cur = (tail + "\n\n" + p).strip() if tail else p
            else:
                cur = f"{cur}\n\n{p}".strip()
        if cur:
            chunks.append((sec, cur))
    return chunks


# --------------------------------------------------------------------------- ingestion
def _embed_chunks(chunks: list[KnowledgeChunk]) -> int:
    """Store vectors on chunks; returns how many were embedded (0 if smart search is off or fails)."""
    if not chunks or not embeddings.enabled():
        return 0
    try:
        vecs = embeddings.embed_texts([f"{c.source.title} - {c.section}\n{c.text}" for c in chunks])
    except embeddings.EmbeddingError as exc:
        log.warning("Embedding failed; keyword search still works: %s", exc)
        return 0
    mid = embeddings.model_id()
    for c, v in zip(chunks, vecs):
        c.embedding, c.embedding_model = embeddings.dumps(v), mid
    return len(chunks)


def ingest(db: Session, *, title: str, text: str, classification: str = "internal", allowed_roles: str = "employee",
           allowed_departments: str = "", source_type: str = "upload", uri: str = "", owner: str = "HR",
           source: KnowledgeSource | None = None, embed: bool = True, applies_to_branches: str = "",
           applies_to_employment: str = "", effective_date=None) -> KnowledgeSource:
    if classification not in CLASSIFICATIONS:
        raise ValueError("invalid classification")
    clean, flags = sanitise_document(text)
    if not clean.strip():
        raise ValueError("No readable text found in this file (scanned PDFs need OCR first)")
    if source is None:
        source = KnowledgeSource(title=title, source_type=source_type, uri=uri, classification=classification,
                                 allowed_roles=allowed_roles, allowed_departments=allowed_departments, owner=owner,
                                 applies_to_branches=applies_to_branches, applies_to_employment=applies_to_employment,
                                 effective_date=effective_date)
        db.add(source)
    else:
        source.version += 1
        source.chunks.clear()
    source.flagged = "\n".join(flags)
    source.updated_at = utcnow()
    db.flush()
    for i, (section, body) in enumerate(chunk_markdown(clean)):
        source.chunks.append(KnowledgeChunk(ordinal=i, section=section, text=body))
    db.flush()
    if embed:
        _embed_chunks(list(source.chunks))
    db.commit()
    return source


def reindex(db: Session, limit: int = 200) -> dict:
    """Embed chunks that have no vector (or one from another model). Call repeatedly until remaining = 0."""
    if not embeddings.enabled():
        return {"enabled": False, "embedded": 0, "remaining": 0, "error": "Smart search is not configured"}
    mid = embeddings.model_id()
    stale = or_(KnowledgeChunk.embedding.is_(None), KnowledgeChunk.embedding_model != mid)
    batch = db.scalars(select(KnowledgeChunk).options(selectinload(KnowledgeChunk.source))
                       .where(stale).order_by(KnowledgeChunk.id).limit(limit)).all()
    done = _embed_chunks(batch)
    db.commit()
    remaining = len(db.scalars(select(KnowledgeChunk.id).where(stale)).all())
    out = {"enabled": True, "model": mid, "embedded": done, "remaining": remaining}
    if batch and not done:
        out["error"] = "The embedding provider failed; check the API key and quota (see server logs)"
    return out


def index_status(db: Session) -> dict:
    total = len(db.scalars(select(KnowledgeChunk.id)).all())
    mid = embeddings.model_id()
    done = len(db.scalars(select(KnowledgeChunk.id).where(KnowledgeChunk.embedding_model == mid)).all()) if mid else 0
    return {"smart_search": embeddings.enabled(), "provider": get_settings().embedding_provider, "model": mid,
            "chunks": total, "chunks_with_vectors": done}


# --------------------------------------------------------------------------- permissions
def _csv(v: str) -> set[str]:
    return {x.strip().lower() for x in (v or "").split(",") if x.strip()}


def can_read(source: KnowledgeSource, principal: Principal) -> bool:
    if not source.enabled:
        return False
    roles = {r.lower() for r in principal.roles}
    allowed_roles = _csv(source.allowed_roles)
    if not (allowed_roles & roles):
        return False
    if source.classification in ("confidential", "restricted") and not (allowed_roles - {"employee"}) & roles:
        return False  # confidential/restricted always needs a privileged role, never plain 'employee'
    depts = _csv(source.allowed_departments)
    if depts and "admin" not in roles and "hr" not in roles:
        dept = principal.employee.department.name.lower() if principal.employee else ""
        if dept not in depts:
            return False
    return True


def permitted_sources(db: Session, principal: Principal) -> list[KnowledgeSource]:
    rows = db.scalars(select(KnowledgeSource).where(KnowledgeSource.enabled.is_(True))).all()
    return [s for s in rows if can_read(s, principal)]


# --------------------------------------------------------------------------- search
@dataclass
class Hit:
    score: float          # keyword relevance (BM25 with synonyms)
    chunk: KnowledgeChunk
    source: KnowledgeSource
    coverage: float = 0.0     # IDF-weighted share of the question's ideas found in this chunk
    similarity: float = 0.0   # meaning similarity 0..1 (0 when smart search is off)
    rank: float = 0.0         # combined ranking score

    def relevant(self) -> bool:
        s = get_settings()
        keyword_ok = self.score >= s.rag_min_score and self.coverage >= s.rag_min_coverage
        return keyword_ok or (self.similarity > 0 and self.similarity >= s.rag_min_similarity)


def applies_to(source: KnowledgeSource, principal: Principal, query: str = "") -> bool:
    """Personalised policies: a document marked for certain branches / employment types is used for people in
    them (or when the question names that branch). Not a security control - permissions are can_read()."""
    emp = principal.employee
    if emp is None:
        return True
    branches_csv = {x.upper() for x in _csv(source.applies_to_branches or "")}
    if branches_csv:
        mine = (emp.location.code or "").upper() if emp.location else ""
        if mine not in branches_csv:
            from .models import Location
            named = [loc for loc in db_locations(principal) if loc.code.upper() in branches_csv
                     and any(t and re.search(rf"\b{re.escape(t)}\b", query, re.I)
                             for t in [loc.short_name, loc.city, *(loc.aliases or "").split(",")])]
            if not named:
                return False
    types = _csv(source.applies_to_employment or "")
    if types and (emp.employment_type or "").lower() not in types:
        return False
    return True


def db_locations(principal: Principal):
    from sqlalchemy.orm import object_session
    from .models import Location
    sess = object_session(principal.employee)
    return sess.scalars(select(Location)).all() if sess else []


def search(db: Session, principal: Principal, query: str, k: int = 3) -> list[Hit]:
    allowed = [s for s in permitted_sources(db, principal) if applies_to(s, principal, query)]
    if not allowed:
        return []
    by_id = {s.id: s for s in allowed}
    chunks = db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.source_id.in_(list(by_id)))).all()
    q = list(dict.fromkeys(tokens(query)))
    if not chunks or not q:
        return []
    docs = [tokens(c.section + " " + c.section + " " + by_id[c.source_id].title + " " + c.text) for c in chunks]
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / n
    df = Counter()
    for d in docs:
        df.update(set(d))

    def idf(t: str) -> float:
        return math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))

    # each question term is an "idea": the word itself, plus its synonyms at a lower weight
    ideas = [(t, expand(t)) for t in q]
    weights = {t: idf(t) for t in q}
    q_weight = sum(weights.values()) or 1.0
    k1, b = 1.4, 0.75
    qvec = embeddings.query_vector(query)
    mid = embeddings.model_id()

    hits: list[Hit] = []
    for c, d in zip(chunks, docs):
        tf = Counter(d)
        score, matched = 0.0, 0.0
        norm = k1 * (1 - b + b * len(d) / avgdl)
        for t, group in ideas:
            best = 0.0
            for w in group:
                if w in tf:
                    factor = 1.0 if w == t else 0.6
                    best = max(best, factor * idf(w) * tf[w] * (k1 + 1) / (tf[w] + norm))
            if best:
                score += best
                matched += weights[t]
        sim = 0.0
        if qvec is not None and c.embedding and c.embedding_model == mid:
            sim = max(0.0, embeddings.cosine(qvec, embeddings.loads(c.embedding) or []))
        if score > 0 or sim > 0:
            hits.append(Hit(score, c, by_id[c.source_id], round(matched / q_weight, 3), round(sim, 4)))
    if not hits:
        return []
    top_kw = max(h.score * h.coverage for h in hits) or 1.0
    for h in hits:
        kw = (h.score * h.coverage) / top_kw
        h.rank = 0.4 * kw + 0.6 * h.similarity if qvec is not None else kw
    hits.sort(key=lambda h: h.rank, reverse=True)
    return hits[:k]


def citation(h: Hit, n: int) -> dict:
    s = h.source
    return {"id": n, "title": s.title, "section": h.chunk.section, "uri": s.uri or f"kb://source/{s.id}",
            "classification": s.classification, "version": s.version,
            "updated": s.updated_at.date().isoformat() if s.updated_at else None,
            "effective": s.effective_date.isoformat() if s.effective_date else None,
            "applies_to": s.applies_to_branches or "all branches"}


# --------------------------------------------------------------------------- file reading
def _docx_text(data: bytes) -> str:
    import docx  # python-docx
    d = docx.Document(io.BytesIO(data))
    lines = []
    body = d.element.body
    # walk paragraphs and tables in document order
    for child in body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = docx.text.paragraph.Paragraph(child, d)
            style = (para.style.name or "").lower() if para.style is not None else ""
            txt = para.text.strip()
            if style.startswith("heading") and txt:
                lines.append("## " + txt)
            else:
                lines.append(para.text)
                if not txt:
                    lines.append("")
        elif tag == "tbl":
            table = docx.table.Table(child, d)
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    lines.append(" | ".join(dict.fromkeys(cells)))
            lines.append("")
    return "\n".join(lines)


def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Couldn't open this PDF: {exc}") from exc
    pages = []
    for i, page in enumerate(reader.pages, 1):
        try:
            txt = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - skip unreadable pages
            txt = ""
        txt = re.sub(r"[ \t]+\n", "\n", txt).strip()
        if txt:
            pages.append(f"## Page {i}\n" + _pdf_headings(txt))
    return "\n\n".join(pages)


_HEADING = re.compile(r"^[A-Z][A-Za-z&/()',\- ]{2,60}$")


def _pdf_headings(text: str) -> str:
    """PDFs have no heading markup; short title-like lines (no digits, no full stop) become headings, so answers
    cite 'Leave Policy - Carry forward' instead of 'Page 2'. Lines are joined back into paragraphs."""
    out, para = [], []
    lines = [ln.strip() for ln in text.splitlines()]
    for idx, ln in enumerate(lines):
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        if (ln and _HEADING.match(ln) and len(ln.split()) <= 8 and not ln.endswith((".", ",", ":"))
                and len(nxt) >= 40 and not _HEADING.match(nxt) and sum(ch.isdigit() for ch in nxt) < len(nxt) / 6):
            if para:
                out.append(" ".join(para))
                para = []
            out.append(f"### {ln}")
        elif ln:
            para.append(ln)
            if ln.endswith((".", "!", "?", ":")):
                out.append(" ".join(para))
                para = []
        elif para:
            out.append(" ".join(para))
            para = []
    if para:
        out.append(" ".join(para))
    return "\n\n".join(out)


# Columns whose value names a row ("Question", "FullName", "ProjectName", "Topic"...) - used for the row heading.
_TITLE_COL = re.compile(r"(question|full ?name|employee ?name|^name$|name$|title|topic|subject|issue|course|holiday)", re.I)
_ID_COL = re.compile(r"(\bid$|\bcode$|\bnumber$|^no$|^ref$)", re.I)


def _cell(v) -> str:
    import datetime as _dt
    if v is None:
        return ""
    if isinstance(v, _dt.datetime):
        return v.date().isoformat() if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, (_dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, bool):
        return "Yes" if v else "No"
    return re.sub(r"\s+", " ", str(v)).strip()


def _label(h: str) -> str:
    """'DateOfJoining' -> 'Date Of Joining', 'leave_type' -> 'Leave Type'."""
    h = re.sub(r"[_\-]+", " ", h).strip()
    h = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", h)
    return re.sub(r"\s+", " ", h)


def _table_text(sheet: str, rows) -> str:
    """One table -> one '## heading' per row with 'Field: value' lines, so every row is its own searchable chunk
    and an answer can cite e.g. 'FAQ - Where do I collect my laptop?'."""
    rows = iter(rows)
    header = None
    for r in rows:  # first non-empty row is the header
        vals = [_cell(v) for v in r]
        if any(vals):
            header = [_label(v) or f"Column {i + 1}" for i, v in enumerate(vals)]
            break
    if not header:
        return ""
    title_i = next((i for i, h in enumerate(header) if not _ID_COL.search(h)
                    and (_TITLE_COL.search(h.replace(" ", "")) or _TITLE_COL.search(h))), None)
    id_i = next((i for i, h in enumerate(header) if _ID_COL.search(h)), None)
    out, n = [f"# {sheet}", f"Columns: {', '.join(h for h in header if h)}", ""], 0
    for r in rows:
        vals = [_cell(v) for v in r][: len(header)]
        if not any(vals):
            continue
        n += 1
        if n > MAX_SHEET_ROWS:
            raise ValueError(f"Sheet '{sheet}' has more than {MAX_SHEET_ROWS} rows - split it into smaller files")
        parts = [vals[i] for i in (id_i, title_i) if i is not None and i < len(vals) and vals[i]]
        head = " - ".join(dict.fromkeys(parts)) or f"Row {n}"
        out.append(f"## {sheet}: {head}"[:200])
        out.append("\n".join(f"{h}: {v}" for h, v in zip(header, vals) if v and h))
        out.append("")
    return "\n".join(out) if n else ""


def _xlsx_text(data: bytes, filename: str) -> str:
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Couldn't open this Excel file: {exc}") from exc
    try:
        many = len(wb.worksheets) > 1
        stem = re.sub(r"\.[^.]+$", "", filename.rsplit("/", 1)[-1]).replace("_", " ").strip()
        parts = [_table_text(ws.title if many else stem, ws.iter_rows(values_only=True))
                 for ws in wb.worksheets if getattr(ws, "sheet_state", "visible") == "visible"]
    finally:
        wb.close()
    text = "\n\n".join(p for p in parts if p)
    if not text.strip():
        raise ValueError("This spreadsheet has no data rows (the first filled row is used as the column headings)")
    return text


def _csv_text(data: bytes, filename: str) -> str:
    import csv
    raw = data.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    stem = re.sub(r"\.[^.]+$", "", filename.rsplit("/", 1)[-1]).replace("_", " ").strip()
    text = _table_text(stem, csv.reader(io.StringIO(raw), dialect))
    if not text.strip():
        raise ValueError("This CSV has no data rows (the first row is used as the column headings)")
    return text


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith((".md", ".txt", ".markdown")):
        return data.decode("utf-8", errors="replace")
    if name.endswith(".docx"):
        return _docx_text(data)
    if name.endswith(".pdf"):
        return _pdf_text(data)
    if name.endswith((".xlsx", ".xlsm")):
        return _xlsx_text(data, filename)
    if name.endswith(".csv"):
        return _csv_text(data, filename)
    if name.endswith(".xls"):
        raise ValueError("Old .xls files aren't supported - open it in Excel and Save As .xlsx")
    raise ValueError("Supported formats: .pdf, .docx, .xlsx, .csv, .txt, .md")


def load_with_chunks(db: Session, source_id: int) -> KnowledgeSource | None:
    return db.scalar(select(KnowledgeSource).options(selectinload(KnowledgeSource.chunks))
                     .where(KnowledgeSource.id == source_id))
