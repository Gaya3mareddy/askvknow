"""Smart search, PDF + bulk upload, full excerpts for Copilot, no confirmation prompt, real HR data import."""
import io
import json
import math
import re
from pathlib import Path

import pytest
from sqlalchemy import select

from app import embeddings, hr_import, knowledge
from app.db import SessionLocal
from app.models import (ConversationTurn, Department, Employee, Escalation, Holiday, LeaveBalance, LeaveType, Location,
                        Setting)

from .conftest import ANANYA, SURESH, VIKRAM, auth

ADMIN = {"roles": ["AskVKnow.Admin"]}
PKG = Path(__file__).resolve().parent.parent / "copilot" / "m365-agent" / "appPackage"


def make_pdf(pages: list[str]) -> bytes:
    """A small, valid PDF with one text line per paragraph (no PDF library needed)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        lines = [ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for ln in text.split("\n")]
        stream = "BT /F1 11 Tf 50 780 Td 14 TL " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
        content_no = len(objs)
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_no} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(len(objs))
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


# ------------------------------------------------------------------ smart search (keywords + synonyms)
def test_everyday_words_find_policy_wording(ask):
    a = ask(ANANYA, "Can I take my unused holidays into next year?")
    assert a["citations"][0]["title"] == "Leave Policy"
    assert "carry forward" in a["answer"].lower()


def test_synonym_expansion_is_symmetric():
    assert "carry" in knowledge.expand(knowledge._stem("unused"))
    assert "laptop" in knowledge.expand("computer")


def test_chunking_keeps_paragraphs_and_overlaps():
    paras = [f"Paragraph {i}. " + ("word " * 60).strip() + "." for i in range(8)]
    chunks = knowledge.chunk_markdown("# Policy\n\n" + "\n\n".join(paras), max_chars=700, overlap=120)
    assert len(chunks) > 2
    assert all(len(body) <= 700 + 130 for _, body in chunks)
    assert all(not re.search(r"\bwor$", body) for _, body in chunks)  # never cut mid-word
    first_tail = chunks[0][1][-60:].split(" ", 1)[1]
    assert first_tail in chunks[1][1]  # overlap carried into the next chunk


# ------------------------------------------------------------------ full excerpts for Copilot
def test_answer_contains_full_sections_and_excerpts(ask):
    a = ask(ANANYA, "What is the per diem for business travel?")
    assert a["intent"] == "policy"
    ex = a["data"]["excerpts"]
    assert ex and ex[0]["id"] == 1 and ex[0]["title"] == a["citations"][0]["title"]
    assert ex[0]["text"] in a["answer"]  # the whole section, not a 700-character cut
    assert a["data"]["search"] in ("keyword", "smart")


def test_policy_search_returns_full_excerpts(client):
    r = client.get("/api/v1/policies/search", params={"q": "carry forward earned leave"}, headers=auth(ANANYA))
    assert r.status_code == 200
    res = r.json()["results"]
    assert res and "similarity" in res[0] and not res[0]["excerpt"].endswith("…")


# ------------------------------------------------------------------ PDF + bulk upload
def test_pdf_upload_is_searchable(client, ask):
    pdf = make_pdf(["Parking Policy\nEmployees park in Basement 2 using the blue RFID sticker.",
                    "Visitors\nVisitor parking slots are near Gate 3 and need reception approval."])
    assert "Basement 2" in knowledge.extract_text("parking.pdf", pdf)
    r = client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                    files={"file": ("Parking_Policy.pdf", pdf, "application/pdf")},
                    data={"classification": "internal", "allowed_roles": "employee"})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Parking Policy"  # title from the file name
    a = ask(ANANYA, "Where do visitors park their car?")
    assert a["citations"][0]["title"] == "Parking Policy"
    assert "Gate 3" in a["answer"]


def test_bulk_upload_reports_each_file_and_replaces_by_title(client):
    files = [("files", ("Gym Guide.md", b"# Gym\n## Timings\nThe gym on floor 9 opens 6 AM to 10 PM.", "text/markdown")),
             ("files", ("Cafeteria.txt", b"Cafeteria menu rotates weekly; Friday is biryani day.", "text/plain")),
             ("files", ("broken.pdf", b"%PDF-1.4 not really a pdf", "application/pdf")),
             ("files", ("notes.xlsx", b"PK...", "application/octet-stream"))]
    r = client.post("/admin/api/knowledge/upload-many", headers=auth(SURESH, **ADMIN), files=files,
                    data={"classification": "internal", "allowed_roles": "employee"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["uploaded"] == 2 and body["failed"] == 2
    assert {x["file"] for x in body["results"] if not x["ok"]} == {"broken.pdf", "notes.xlsx"}
    again = client.post("/admin/api/knowledge/upload-many", headers=auth(SURESH, **ADMIN),
                        files=[("files", ("Gym Guide.md", b"# Gym\n## Timings\nThe gym now opens at 5 AM.", "text/markdown"))])
    assert again.json()["results"][0]["version"] == 2


def test_bulk_upload_limits_and_roles(client):
    many = [("files", (f"f{i}.txt", b"hello world text", "text/plain")) for i in range(21)]
    assert client.post("/admin/api/knowledge/upload-many", headers=auth(SURESH, **ADMIN), files=many).status_code == 413
    one = [("files", ("x.txt", b"hello", "text/plain"))]
    assert client.post("/admin/api/knowledge/upload-many", headers=auth(ANANYA), files=one).status_code == 403


def test_restricted_pdf_never_reaches_employees(client, ask):
    pdf = make_pdf(["Restructuring Plan\nThe Zephyr restructuring moves the analytics team in March."])
    r = client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                    files={"file": ("zephyr.pdf", pdf, "application/pdf")},
                    data={"title": "Zephyr plan", "classification": "restricted", "allowed_roles": "hr,admin"})
    assert r.status_code == 200
    a = ask(ANANYA, "What is the Zephyr restructuring plan?")
    assert "Zephyr plan" not in json.dumps(a["citations"]) and "analytics team in March" not in a["answer"]


# ------------------------------------------------------------------ meaning-based (vector) search
def _fake_vec(text: str) -> list[float]:
    """Deterministic toy embedding: concept buckets, so 'commute shuttle' and 'cab to office' land together."""
    buckets = {0: ("shuttle", "cab", "bus", "commute", "transport", "pickup"), 1: ("leave", "holiday", "vacation"),
               2: ("laptop", "computer", "device"), 3: ("insurance", "medical", "hospital")}
    t = text.lower()
    v = [float(sum(t.count(w) for w in words)) for words in buckets.values()] + [0.05]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


@pytest.fixture
def fake_embeddings(monkeypatch):
    monkeypatch.setattr(embeddings, "enabled", lambda: True)
    monkeypatch.setattr(embeddings, "model_id", lambda: "fake:toy:5")
    monkeypatch.setattr(embeddings, "embed_texts", lambda texts, task="RETRIEVAL_DOCUMENT": [_fake_vec(t) for t in texts])
    monkeypatch.setattr(embeddings, "query_vector", lambda q: _fake_vec(q))
    yield


def test_reindex_then_meaning_search(client, ask, fake_embeddings):
    r = client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                    files={"file": ("transport.md", b"# Transport\n## Shuttle\nA company shuttle bus does pickup from "
                                                      b"Miyapur metro at 8:15 AM on weekdays.", "text/markdown")},
                    data={"title": "Transport Guide"})
    assert r.status_code == 200
    for _ in range(20):
        out = client.post("/admin/api/knowledge/reindex", headers=auth(SURESH, **ADMIN)).json()
        if not out["remaining"]:
            break
    assert out["enabled"] and out["remaining"] == 0
    st = client.get("/admin/api/knowledge/index", headers=auth(SURESH, **ADMIN)).json()
    assert st["smart_search"] and st["chunks_with_vectors"] == st["chunks"]
    # no shared keywords with the document ("cab", "commute" vs "shuttle", "pickup")
    a = ask(ANANYA, "Is there a cab for my commute?")
    assert a["citations"] and a["citations"][0]["title"] == "Transport Guide"
    assert a["data"]["search"] == "smart"


def test_vectors_still_respect_permissions(client, ask, fake_embeddings):
    client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                files={"file": ("exec.md", b"# Exec transport\nExecutives get a private cab and shuttle pickup.", "text/markdown")},
                data={"title": "Executive perks", "classification": "confidential", "allowed_roles": "hr,admin"})
    client.post("/admin/api/knowledge/reindex", headers=auth(SURESH, **ADMIN))
    a = ask(ANANYA, "private cab shuttle pickup commute")
    assert "Executive perks" not in json.dumps(a["citations"])


def test_embedding_failure_falls_back_to_keywords(client, ask, monkeypatch):
    def boom(*a, **k):
        raise embeddings.EmbeddingError("quota exceeded")
    monkeypatch.setattr(embeddings, "enabled", lambda: True)
    monkeypatch.setattr(embeddings, "model_id", lambda: "fake:broken:5")
    monkeypatch.setattr(embeddings, "embed_texts", boom)
    monkeypatch.setattr(embeddings, "query_vector", lambda q: None)
    r = client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                    files={"file": ("lockers.md", b"# Lockers\nLockers are on floor 2; ask Facilities for a key.", "text/markdown")},
                    data={"title": "Locker Guide"})
    assert r.status_code == 200
    out = client.post("/admin/api/knowledge/reindex", headers=auth(SURESH, **ADMIN)).json()
    assert out.get("error")
    assert ask(ANANYA, "Where are the lockers?")["citations"][0]["title"] == "Locker Guide"


# ------------------------------------------------------------------ Copilot package: no confirm prompt
def test_ask_action_does_not_require_confirmation():
    spec = (PKG / "openapi.yaml").read_text(encoding="utf-8")
    block = spec[spec.index("operationId: askVKnow"):spec.index("requestBody")]
    assert "x-openai-isConsequential: false" in block
    assert "excerpts" in spec
    ver = json.loads((PKG / "manifest.json").read_text(encoding="utf-8"))["version"]
    assert tuple(map(int, ver.split("."))) >= (1, 0, 1)
    plugin = json.loads((PKG / "ai-plugin.json").read_text(encoding="utf-8"))
    esc = next(f for f in plugin["functions"] if f["name"] == "escalateToHumans")
    assert esc["capabilities"]["confirmation"]["type"] == "AdaptiveCard"  # raising a ticket still asks


# ------------------------------------------------------------------ real HR data import
EMP_CSV = """Employee ID,Name,Email,Designation,Department,Manager,Location,Date of Joining,Probation End,Work Mode
T9001,Kavya Menon,kavya.menon@realco.example,HR Lead,People Ops,,Chennai Office,01-04-2020,,Hybrid
T9002,Rohit Das,rohit.das@realco.example,Analyst,People Ops,T9001,Chennai Office,2026-10-05,2027-04-04,Office
"""


def _imp(client, kind, name, data, **form):
    return client.post(f"/admin/api/hr-import/{kind}", headers=auth(SURESH, **ADMIN),
                       files={"file": (name, data, "text/csv")}, data={k: str(v).lower() for k, v in form.items()})


def _remove_imported(db) -> None:
    """Put the shared test database back the way the other test files expect it."""
    emps = [e for e in db.scalars(select(Employee)) if e.emp_code.startswith("T9")]
    ids = [e.id for e in emps]
    if ids:
        for model in (LeaveBalance, ConversationTurn, Escalation):
            col = getattr(model, "employee_id", None)
            if col is not None:
                for row in db.scalars(select(model).where(col.in_(ids))):
                    db.delete(row)
        for e in emps:
            e.manager_id = None
        db.flush()
        for e in emps:
            db.delete(e)
        db.flush()
    for h in db.scalars(select(Holiday)):
        if h.day.year == 2031:
            db.delete(h)
    lt = db.get(LeaveType, "XL")
    if lt:
        db.delete(lt)
    db.flush()
    used_depts = {e.department_id for e in db.scalars(select(Employee))}
    used_locs = {e.location_id for e in db.scalars(select(Employee))}
    for d in db.scalars(select(Department).where(Department.name.in_(["People Ops", "Ops", "Finance"]))):
        if d.id not in used_depts:
            db.delete(d)
    for loc in db.scalars(select(Location).where(Location.name == "Chennai Office")):
        if loc.id not in used_locs:
            db.delete(loc)
    db.commit()


@pytest.fixture
def restore_dataset():
    with SessionLocal() as db:
        before = {k: (db.get(Setting, k).value if db.get(Setting, k) else None) for k in ("dataset", "dataset_source")}
    yield
    with SessionLocal() as db:
        _remove_imported(db)
        for k, v in before.items():
            row = db.get(Setting, k)
            if v is None and row:
                db.delete(row)
            elif v is not None:
                if row:
                    row.value = v
                else:
                    db.add(Setting(key=k, value=v))
        db.commit()


def test_templates_download(client):
    for kind in hr_import.KINDS:
        c = client.get(f"/admin/api/hr-import/template/{kind}?format=csv", headers=auth(SURESH, **ADMIN))
        assert c.status_code == 200 and c.content.decode("utf-8-sig").startswith(hr_import.TEMPLATES[kind]["columns"][0])
        x = client.get(f"/admin/api/hr-import/template/{kind}", headers=auth(SURESH, **ADMIN))
        assert x.status_code == 200 and x.content[:2] == b"PK"
    assert client.get("/admin/api/hr-import/template/employees", headers=auth(ANANYA)).status_code == 403


def test_bad_rows_are_reported_and_nothing_saved(client, restore_dataset):
    bad = EMP_CSV + "T9003,No Email,not-an-email,X,People Ops,T9999,Chennai Office,31-02-2026,,\n" \
                    "T9001,Duplicate,dup@realco.example,X,People Ops,,Chennai Office,2026-01-01,,\n"
    r = _imp(client, "employees", "emp.csv", bad.encode(), dry_run=False)
    body = r.json()
    assert r.status_code == 200 and not body["valid"] and not body["saved"]
    msgs = " ".join(e["error"] for e in body["errors"])
    assert "valid email" in msgs and "appears twice" in msgs
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9002")) is None


def test_employee_import_check_then_save(client, ask, restore_dataset):
    dry = _imp(client, "employees", "emp.csv", EMP_CSV.encode(), dry_run=True).json()
    assert dry["valid"] and dry["created"] == 2 and not dry["saved"]
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9001")) is None
    done = _imp(client, "employees", "emp.csv", EMP_CSV.encode(), dry_run=False).json()
    assert done["saved"] and done["created"] == 2
    with SessionLocal() as db:
        rohit = db.scalar(select(Employee).where(Employee.emp_code == "T9002"))
        assert rohit.manager.emp_code == "T9001" and rohit.department.name == "People Ops"
        assert rohit.location.name == "Chennai Office" and rohit.join_date.isoformat() == "2026-10-05"
        assert db.get(Setting, "dataset").value == "" and db.get(Setting, "dataset_source").value == "real"
    a = ask("rohit.das@realco.example", "Who is my manager?")
    assert "Kavya Menon" in a["answer"] and not a.get("dataset")
    # existing synthetic people were not deactivated (option off)
    assert ask(ANANYA, "Who is my manager?")["intent"] != "blocked"


def test_leave_and_holiday_import(client, restore_dataset):
    _imp(client, "employees", "emp.csv", EMP_CSV.encode(), dry_run=False)
    lv = "emp_code,leave_code,year,entitled,used,pending\nT9002,EL,2026,18,3,1\nT9002,XL,2026,2,0,0\nNOPE,EL,2026,1,0,0\n"
    bad = _imp(client, "leave_balances", "lv.csv", lv.encode(), dry_run=True).json()
    assert not bad["valid"] and bad["errors"][0]["row"] == 4, bad["errors"]
    ok = _imp(client, "leave_balances", "lv.csv", "\n".join(lv.splitlines()[:3]).encode(), dry_run=False).json()
    assert ok["saved"] and ok["created"] == 2 and any("XL" in w for w in ok["warnings"])
    with SessionLocal() as db:
        rohit = db.scalar(select(Employee).where(Employee.emp_code == "T9002"))
        el = db.scalar(select(LeaveBalance).where(LeaveBalance.employee_id == rohit.id, LeaveBalance.leave_code == "EL"))
        assert (el.entitled, el.used, el.pending) == (18, 3, 1)
    hol = "date,name,office,optional\n2031-01-26,Republic Day,,no\n2031-01-14,Pongal,Chennai Office,yes\n"
    h = _imp(client, "holidays", "h.csv", hol.encode(), dry_run=False).json()
    assert h["saved"] and h["created"] == 2, h["errors"]
    with SessionLocal() as db:
        assert len([x for x in db.scalars(select(Holiday)) if x.day.year == 2031]) == 2


def test_import_never_deactivates_the_importer(client, restore_dataset):
    me = "emp_code,full_name,email,department,office,join_date\nT9100,Solo,solo@realco.example,Ops,Chennai Office,2024-01-01\n"
    dry = _imp(client, "employees", "e.csv", me.encode(), dry_run=True, deactivate_missing=True).json()
    with SessionLocal() as db:
        active = len([e for e in db.scalars(select(Employee)) if e.is_active])
    assert dry["deactivated"] == active - 1  # everyone except the admin doing the import
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9100")) is None  # dry run saved nothing


def test_excel_import(client, restore_dataset):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["emp_code", "full_name", "email", "department", "office", "join_date"])
    from datetime import datetime
    ws.append(["T9200", "Excel Person", "excel.person@realco.example", "Finance", "Chennai Office", datetime(2025, 6, 2)])
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post("/admin/api/hr-import/employees", headers=auth(SURESH, **ADMIN),
                    files={"file": ("people.xlsx", buf.getvalue(), "application/octet-stream")}, data={"dry_run": "false"})
    assert r.json()["saved"], r.text
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9200")).join_date.isoformat() == "2025-06-02"


def test_seed_leaves_real_data_alone(restore_dataset):
    from app.seed import seed
    with SessionLocal() as db:
        hr_import.mark_real(db)
        db.commit()
        seed(db)
        assert db.get(Setting, "dataset").value == ""


# ------------------------------------------------------------------ routing found while testing sample documents
def test_everyday_questions_reach_documents_not_hr_data(client, ask):
    body = b"# Transport\n## Company shuttle\nThe shuttle leaves Miyapur Metro at 8:15 AM.\n\n" \
           b"# Learning\n## Annual learning budget\nEach employee has a learning budget of INR 40,000.\n\n" \
           b"# Referrals\n## Referral bonus amounts\nA senior engineer referral bonus is INR 50,000."
    client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN),
                files={"file": ("perks.md", body, "text/markdown")}, data={"title": "Perks Guide"})
    for q in ("What time does the shuttle leave Miyapur metro?", "What is my annual learning budget?",
              "How much referral bonus do I get for a senior engineer?"):
        a = ask(ANANYA, q)
        assert a["citations"] and a["citations"][0]["title"] == "Perks Guide", (q, a["intent"])
    assert ask(ANANYA, "How many leaves do I have?")["intent"] == "leave_balance"
    assert ask(ANANYA, "What is my salary?")["intent"] == "sensitive_self"
    assert ask(ANANYA, "What is Vikram's referral bonus and salary?")["blocked"]


def test_pdf_titles_become_sections():
    pdf = make_pdf(["Purpose\nThis policy explains how the referral bonus is earned and paid to employees.\n"
                    "How to refer\nSubmit the candidate CV through the Referrals tab in the careers portal."])
    sections = [s for s, _ in knowledge.chunk_markdown(knowledge.extract_text("r.pdf", pdf))]
    assert "Purpose" in sections and "How to refer" in sections


def test_excel_and_csv_knowledge_rows_become_sections():
    import io
    import openpyxl
    from app import knowledge
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["FAQID", "Question", "Answer"])
    ws.append(["F001", "Where do I collect my laptop?", "At the 2nd floor IT desk."])
    ws.append([None, None, None])
    ws.append(["F002", "How do I reset my password?", "Use Forgot password."])
    buf = io.BytesIO()
    wb.save(buf)
    text = knowledge.extract_text("FAQ.xlsx", buf.getvalue())
    secs = [s for s, _ in knowledge.chunk_markdown(text)]
    assert "FAQ: Where do I collect my laptop?" in secs
    assert "FAQ: How do I reset my password?" in secs
    csv_text = knowledge.extract_text("Holidays.csv", b"HolidayID,HolidayName,Date\nH1,Christmas,2026-12-25\n")
    assert "## Holidays: H1 - Christmas" in csv_text and "Date: 2026-12-25" in csv_text
    import pytest
    with pytest.raises(ValueError):
        knowledge.extract_text("old.xls", b"x")
    with pytest.raises(ValueError):
        knowledge.extract_text("empty.csv", b"A,B\n")


def test_copilot_answers_have_no_citation_numbers_by_default(ask, monkeypatch):
    from tests.conftest import ANANYA
    monkeypatch.setenv("SHOW_SOURCES", "false")
    a = ask(ANANYA, "What is the WFH policy?")
    assert a["citations"] == [] and "[1]" not in a["answer"]
    assert "From **" not in a["answer"] and "Source" not in a["answer"] and a["answer"]
    assert all("title" not in e and "section" not in e for e in a["data"].get("excerpts") or [])
    assert all("id" not in e for e in a["data"].get("excerpts") or [])
    assert a["card"]["title"] == "Sources" and a["card"]["facts"]  # the card still names the document
    lv = ask(ANANYA, "Am I eligible for earned leave?")
    assert "Source" not in lv["answer"] and lv["citations"] == []
