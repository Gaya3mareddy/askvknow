"""Approved-document knowledge base with permission-trimmed retrieval (secure RAG).

Order of operations for every search:
  1. Build the set of sources the caller may read (role, department, classification)
     -> SQL filter. Chunks from other sources are never loaded into memory.
  2. Score only those chunks (BM25). Document statistics are computed over the
     permitted set, so scores leak nothing about restricted documents.
  3. Return excerpts + citations. Documents were sanitised at ingestion
     (embedded instructions removed, PII masked).
"""
from __future__ import annotations

import io
import math
import re
from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from .auth import Principal
from .gateway import sanitise_document
from .models import KnowledgeChunk, KnowledgeSource, utcnow

STOP = set("""a an the is are was were be been of to in on for and or with at by from as it this that these those
i me my we our you your he she they them their what which who whom how when where why do does did can could
should would will shall may might have has had not no yes please tell about any some get""".split())

CLASSIFICATIONS = ["public", "internal", "confidential", "restricted"]


def tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if w in STOP or len(w) < 2:
            continue
        for suf in ("ing", "ies", "es", "ed", "s"):
            if len(w) > len(suf) + 3 and w.endswith(suf):
                w = w[: -len(suf)] + ("y" if suf == "ies" else "")
                break
        out.append(w)
    return out


def chunk_markdown(text: str, max_chars: int = 900) -> list[tuple[str, str]]:
    chunks, section, buf = [], "Overview", []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            for i in range(0, len(body), max_chars):
                chunks.append((section, body[i:i + max_chars]))
        buf.clear()

    for line in text.splitlines():
        m = re.match(r"^\s{0,3}#{1,4}\s+(.*)", line)
        if m:
            flush()
            section = m.group(1).strip()[:200]
        else:
            buf.append(line)
    flush()
    return chunks


def ingest(db: Session, *, title: str, text: str, classification: str = "internal", allowed_roles: str = "employee",
           allowed_departments: str = "", source_type: str = "upload", uri: str = "", owner: str = "HR",
           source: KnowledgeSource | None = None) -> KnowledgeSource:
    if classification not in CLASSIFICATIONS:
        raise ValueError("invalid classification")
    clean, flags = sanitise_document(text)
    if source is None:
        source = KnowledgeSource(title=title, source_type=source_type, uri=uri, classification=classification,
                                 allowed_roles=allowed_roles, allowed_departments=allowed_departments, owner=owner)
        db.add(source)
    else:
        source.version += 1
        source.chunks.clear()
    source.flagged = "\n".join(flags)
    source.updated_at = utcnow()
    db.flush()
    for i, (section, body) in enumerate(chunk_markdown(clean)):
        source.chunks.append(KnowledgeChunk(ordinal=i, section=section, text=body))
    db.commit()
    return source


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


@dataclass
class Hit:
    score: float
    chunk: KnowledgeChunk
    source: KnowledgeSource
    coverage: float = 0.0  # IDF-weighted share of the question's terms found in this chunk


def search(db: Session, principal: Principal, query: str, k: int = 3) -> list[Hit]:
    allowed = permitted_sources(db, principal)
    if not allowed:
        return []
    ids = [s.id for s in allowed]
    by_id = {s.id: s for s in allowed}
    chunks = db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.source_id.in_(ids))).all()
    q = tokens(query)
    if not q or not chunks:
        return []
    docs = [tokens(c.section + " " + c.section + " " + by_id[c.source_id].title + " " + c.text) for c in chunks]
    n = len(docs)
    avgdl = sum(len(d) for d in docs) / n
    df = Counter()
    for d in docs:
        df.update(set(d))
    k1, b = 1.4, 0.75
    idf = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in set(q)}
    q_weight = sum(idf.values()) or 1.0
    hits = []
    for c, d in zip(chunks, docs):
        tf = Counter(d)
        score, matched = 0.0, 0.0
        for t in set(q):
            if t not in tf:
                continue
            matched += idf[t]
            score += idf[t] * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / avgdl))
        if score > 0:
            hits.append(Hit(score, c, by_id[c.source_id], round(matched / q_weight, 3)))
    hits.sort(key=lambda h: h.score * h.coverage, reverse=True)
    return hits[:k]


def citation(h: Hit, n: int) -> dict:
    s = h.source
    return {"id": n, "title": s.title, "section": h.chunk.section, "uri": s.uri or f"kb://source/{s.id}",
            "classification": s.classification, "version": s.version,
            "updated": s.updated_at.date().isoformat() if s.updated_at else None}


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith((".md", ".txt", ".markdown")):
        return data.decode("utf-8", errors="replace")
    if name.endswith(".docx"):
        import docx  # python-docx
        d = docx.Document(io.BytesIO(data))
        lines = []
        for para in d.paragraphs:
            style = (para.style.name or "").lower() if para.style is not None else ""
            if style.startswith("heading") and para.text.strip():
                lines.append("## " + para.text.strip())
            else:
                lines.append(para.text)
        return "\n".join(lines)
    raise ValueError("Supported formats: .md, .txt, .docx")


def load_with_chunks(db: Session, source_id: int) -> KnowledgeSource | None:
    return db.scalar(select(KnowledgeSource).options(selectinload(KnowledgeSource.chunks))
                     .where(KnowledgeSource.id == source_id))
