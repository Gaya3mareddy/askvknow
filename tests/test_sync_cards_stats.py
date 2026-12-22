"""SharePoint sync (documents + HR files), fixed answer cards, dashboard statistics."""
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app import sharepoint_sync as sp
from app.db import SessionLocal
from app.models import Employee, KnowledgeSource, SyncSource

from .conftest import ANANYA, FARHAN, SURESH, VIKRAM, auth
from .test_upgrades import _remove_imported, make_pdf, restore_dataset  # noqa: F401 - fixture reuse

ADMIN = {"roles": ["AskVKnow.Admin"]}
PKG = Path(__file__).resolve().parent.parent / "copilot" / "m365-agent" / "appPackage"


class FakeSharePoint:
    """Stands in for Microsoft Graph: one document folder and one HR file."""

    def __init__(self):
        self.files = {
            "f1": {"name": "Canteen Rules.md", "path": "Canteen Rules.md", "etag": "v1", "size": 80, "web_url": "https://x.sharepoint.com/f1",
                   "data": b"# Canteen\n## Breakfast\nThe canteen serves idli and dosa breakfast from 8 to 10 AM."},
            "f2": {"name": "Parking.pdf", "path": "Facilities/Parking.pdf", "etag": "v1", "size": 900, "web_url": "https://x.sharepoint.com/f2",
                   "data": make_pdf(["Two-wheeler parking is in Basement 1, slots B1-001 to B1-400."])},
            "f3": {"name": "photo.jpg", "path": "photo.jpg", "etag": "v1", "size": 10, "web_url": "", "data": b"jpg"},
        }
        self.hr = {"etag": "h1", "name": "people.csv",
                   "data": (b"emp_code,full_name,email,department,office,join_date,manager_emp_code\n"
                            b"T9301,Sync Lead,sync.lead@realco.example,People Ops,Chennai Office,2022-01-10,\n"
                            b"T9302,Sync Member,sync.member@realco.example,People Ops,Chennai Office,2026-02-01,T9301\n")}
        self.calls = 0

    def resolve(self, token, url):
        is_folder = "Policies" in url
        return {"drive_id": "d1", "item_id": "folder" if is_folder else "hrfile", "name": "x", "is_folder": is_folder,
                "etag": "", "web_url": url}

    def list_files(self, token, drive, folder, depth=3):
        return [{k: v for k, v in f.items() if k != "data"} | {"id": fid} for fid, f in self.files.items()]

    def item(self, token, drive, item_id):
        return {"id": item_id, "name": self.hr["name"], "etag": self.hr["etag"], "size": len(self.hr["data"]), "web_url": ""}

    def download(self, token, drive, item_id):
        self.calls += 1
        return self.hr["data"] if item_id == "hrfile" else self.files[item_id]["data"]


@pytest.fixture
def fake_sp(monkeypatch):
    f = FakeSharePoint()
    monkeypatch.setattr(sp, "app_token", lambda: "app-token")
    monkeypatch.setattr(sp, "configured", lambda: True)
    for name in ("resolve", "list_files", "item", "download"):
        monkeypatch.setattr(sp, name, getattr(f, name))
    yield f
    with SessionLocal() as db:
        for s in db.scalars(select(SyncSource)):
            for d in db.scalars(select(KnowledgeSource).where(KnowledgeSource.sync_source_id == s.id)):
                db.delete(d)
            db.delete(s)
        db.commit()


def _add(client, **body):
    r = client.post("/admin/api/sync", headers=auth(SURESH, **ADMIN), json=body)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _run(client, sid):
    return client.post(f"/admin/api/sync/{sid}/run", headers=auth(SURESH, **ADMIN)).json()


# ------------------------------------------------------------------ document folder sync
def test_folder_sync_adds_updates_and_switches_off(client, ask, fake_sp):
    sid = _add(client, name="HR policies", kind="documents",
               share_url="https://x.sharepoint.com/sites/HR/Shared Documents/Policies")
    out = _run(client, sid)
    assert out["status"] == "ok" and "2 added" in out["detail"], out
    a = ask(ANANYA, "What time is breakfast in the canteen?")
    assert a["citations"][0]["title"] == "Canteen Rules"
    res = client.get("/api/v1/policies/search", params={"q": "two-wheeler parking slots"}, headers=auth(ANANYA)).json()
    assert res["results"] and "Basement 1" in res["results"][0]["excerpt"]

    # unchanged files are not downloaded again
    before = fake_sp.calls
    assert "2 unchanged" in _run(client, sid)["detail"] and fake_sp.calls == before

    # a changed file is re-read as a new version; a deleted file is switched off
    fake_sp.files["f1"].update(etag="v2", data=b"# Canteen\n## Breakfast\nBreakfast is now served from 7:30 to 10 AM.")
    del fake_sp.files["f2"]
    out = _run(client, sid)
    assert "1 updated" in out["detail"] and "1 switched off" in out["detail"], out
    assert "7:30" in ask(ANANYA, "What time is breakfast in the canteen?")["answer"]
    with SessionLocal() as db:
        park = db.scalar(select(KnowledgeSource).where(KnowledgeSource.title == "Parking"))
        assert park is not None and not park.enabled


def test_folder_sync_applies_folder_permissions(client, ask, fake_sp):
    fake_sp.files = {"f9": {"name": "Layoffs 2027.md", "path": "Layoffs 2027.md", "etag": "v1", "size": 50, "web_url": "",
                            "data": b"# Plan\nThe Orion layoff plan affects the analytics team."}}
    sid = _add(client, name="Leadership", kind="documents", share_url="https://x.sharepoint.com/sites/L/Policies",
               classification="restricted", allowed_roles="hr,admin")
    assert _run(client, sid)["status"] == "ok"
    a = ask(ANANYA, "What is the Orion layoff plan?")
    assert "Layoffs 2027" not in json.dumps(a["citations"]) and "analytics team" not in a["answer"]


def test_folder_link_must_be_a_folder(client, fake_sp):
    sid = _add(client, name="Wrong", kind="documents", share_url="https://x.sharepoint.com/sites/HR/file.docx")
    out = _run(client, sid)
    assert out["status"] == "error" and "folder" in out["detail"]


def test_remove_sync_switches_documents_off(client, fake_sp):
    sid = _add(client, name="Tmp", kind="documents", share_url="https://x.sharepoint.com/sites/HR/Policies")
    _run(client, sid)
    assert client.delete(f"/admin/api/sync/{sid}", headers=auth(SURESH, **ADMIN)).status_code == 200
    with SessionLocal() as db:
        doc = db.scalar(select(KnowledgeSource).where(KnowledgeSource.title == "Canteen Rules"))
        assert not doc.enabled and doc.sync_source_id is None
        db.delete(doc)
        for d in db.scalars(select(KnowledgeSource).where(KnowledgeSource.title == "Parking")):
            db.delete(d)
        db.commit()


# ------------------------------------------------------------------ HR file sync
def test_hr_file_sync_imports_only_when_changed(client, fake_sp, restore_dataset):  # noqa: F811
    sid = _add(client, name="Employees", kind="employees", share_url="https://x.sharepoint.com/sites/HR/people.csv")
    out = _run(client, sid)
    assert out["status"] == "ok" and "2 added" in out["detail"], out
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9302")).manager.emp_code == "T9301"
    with SessionLocal() as db:  # nightly run: unchanged file is skipped
        src = db.get(SyncSource, sid)
        assert sp.run_one(db, src, token="t")["status"] == "unchanged"
    fake_sp.hr.update(etag="h2", data=fake_sp.hr["data"] + b"T9303,Bad Row,not-an-email,People Ops,Chennai Office,2026-01-01,\n")
    with SessionLocal() as db:
        out = sp.run_one(db, db.get(SyncSource, sid), token="t")
    assert out["status"] == "error" and "valid email" in out["detail"]
    with SessionLocal() as db:
        assert db.scalar(select(Employee).where(Employee.emp_code == "T9303")) is None


def test_run_all_orders_hr_before_documents(fake_sp, client, restore_dataset):  # noqa: F811
    _add(client, name="Docs", kind="documents", share_url="https://x.sharepoint.com/sites/HR/Policies")
    _add(client, name="People", kind="employees", share_url="https://x.sharepoint.com/sites/HR/people.csv")
    with SessionLocal() as db:
        results = sp.run_all(db)
    assert [r["name"] for r in results] == ["People", "Docs"] and all(r["status"] == "ok" for r in results)


def test_sync_without_secret_reports_clearly(client, monkeypatch):
    monkeypatch.setattr(sp, "configured", lambda: False)
    with SessionLocal() as db:
        src = SyncSource(name="X", kind="documents", share_url="https://x.sharepoint.com/sites/HR/Policies")
        db.add(src)
        db.commit()
        out = sp.run_one(db, src)
        assert out["status"] == "error" and "ENTRA_API_CLIENT_SECRET" in out["detail"]
        db.delete(db.get(SyncSource, src.id))
        db.commit()


def test_schedule_endpoint_needs_token(client, monkeypatch):
    from app.config import get_settings
    assert client.post("/api/v1/jobs/sync").status_code == 403
    monkeypatch.setenv("SYNC_TOKEN", "s3cret-token")
    get_settings.cache_clear()
    assert client.post("/api/v1/jobs/sync", headers={"X-Sync-Token": "wrong"}).status_code == 403
    started = []
    monkeypatch.setattr(sp, "run_in_background", lambda force=False: started.append(1) or True)
    r = client.post("/api/v1/jobs/sync", headers={"X-Sync-Token": "s3cret-token"})
    monkeypatch.delenv("SYNC_TOKEN")
    get_settings.cache_clear()
    assert r.status_code == 202 and started


def test_sync_admin_only(client):
    assert client.get("/admin/api/sync", headers=auth(FARHAN, roles=["AskVKnow.HR"])).status_code == 403
    assert client.get("/admin/api/sync", headers=auth(ANANYA)).status_code == 403


# ------------------------------------------------------------------ fixed answer cards
def test_leave_card_has_exact_numbers(ask):
    a = ask(ANANYA, "How many leaves do I have?")
    card = a["card"]
    assert card["title"] == "Your leave balance"
    for row in a["data"]["leave"]:
        fact = next(f for f in card["facts"] if f["title"] == row["type"])
        avail = int(row["available"]) if float(row["available"]).is_integer() else row["available"]
        assert fact["value"].startswith(f"{avail} day")


def test_manager_and_holiday_cards(ask):
    m = ask(ANANYA, "Who is my manager?")["card"]
    assert m["title"] == "Your manager" and {"title": "Name", "value": "Vikram Iyer"} in m["facts"]
    h = ask(ANANYA, "When is the next holiday?")
    assert h["card"]["facts"][0]["value"].startswith(h["data"]["holidays"][0]["name"])


def test_policy_and_blocked_cards(ask):
    p = ask(ANANYA, "What is the per diem for business travel?")["card"]
    assert p["title"] == "Sources" and not p["facts"][0]["title"].startswith("[")
    b = ask(ANANYA, "What is Vikram's salary?")
    assert b["blocked"] and b["card"]["title"] == "Not available"
    assert "salary" not in json.dumps(b["card"]).lower() or "Vikram" not in json.dumps(b["card"])


def test_card_template_in_plugin():
    plugin = json.loads((PKG / "ai-plugin.json").read_text(encoding="utf-8"))
    f = next(x for x in plugin["functions"] if x["name"] == "askVKnow")
    tpl = f["capabilities"]["response_semantics"]["static_template"]
    assert tpl["type"] == "AdaptiveCard" and "${card.title}" in json.dumps(tpl)
    ver = json.loads((PKG / "manifest.json").read_text(encoding="utf-8"))["version"]
    assert tuple(map(int, ver.split("."))) >= (1, 0, 2)


# ------------------------------------------------------------------ dashboard statistics
def test_stats(client, ask):
    ask(RAHUL_Q := VIKRAM, "Who reports to me?")
    ask(ANANYA, "Can I bring my pet iguana to the office?")
    r = client.get("/admin/api/stats?days=7", headers=auth(SURESH, **ADMIN))
    assert r.status_code == 200
    st = r.json()
    assert st["totals"]["questions"] >= 2 and len(st["per_day"]) == 7
    assert sum(p["count"] for p in st["per_day"]) == st["totals"]["questions"]
    assert any(t["topic"] == "direct_reports" for t in st["topics"])
    assert any("iguana" in u["question"] for u in st["unanswered"])
    assert all(":" not in t["topic"] for t in st["topics"])
    assert client.get("/admin/api/stats", headers=auth(FARHAN, roles=["AskVKnow.HR"])).status_code == 200
    assert client.get("/admin/api/stats", headers=auth(RAHUL_Q)).status_code == 403
