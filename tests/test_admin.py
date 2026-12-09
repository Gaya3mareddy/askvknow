"""Admin configuration: role enforcement, live effect of changes, audit integrity."""
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog

from .conftest import ANANYA, FARHAN, SURESH, VIKRAM, auth

ADMIN = {"roles": ["AskVKnow.Admin"]}


def test_non_admin_forbidden(client):
    for path in ("/admin/api/knowledge", "/admin/api/policies", "/admin/api/topics", "/admin/api/audit"):
        assert client.get(path, headers=auth(ANANYA)).status_code == 403, path
        assert client.get(path, headers=auth(VIKRAM)).status_code == 403, path


def test_hr_can_view_audit_but_not_config(client):
    h = auth(FARHAN, roles=["AskVKnow.HR"])
    assert client.get("/admin/api/audit", headers=h).status_code == 200
    assert client.get("/admin/api/knowledge", headers=h).status_code == 403


def test_new_restricted_topic_takes_effect(client, ask):
    assert ask(ANANYA, "When is the offsite at Goa?")["intent"] != "restricted"
    r = client.post("/admin/api/topics", headers=auth(SURESH, **ADMIN), json={
        "name": "Offsite plans", "patterns": "\\boffsite\\b", "action": "block", "message": "Offsite details are shared by email."})
    assert r.status_code == 200
    assert ask(ANANYA, "When is the offsite at Goa?")["intent"] == "restricted"


def test_invalid_regex_rejected(client):
    r = client.post("/admin/api/topics", headers=auth(SURESH, **ADMIN),
                    json={"name": "bad", "patterns": "(unclosed", "message": "x"})
    assert r.status_code == 422


def test_upload_document_with_permissions(client, ask):
    files = {"file": ("canteen.md", b"# Canteen\n## Timings\nThe canteen serves lunch from 12:30 to 14:30 on all working days.", "text/markdown")}
    r = client.post("/admin/api/knowledge/upload", headers=auth(SURESH, **ADMIN), files=files,
                    data={"title": "Canteen Guide", "classification": "internal", "allowed_roles": "employee"})
    assert r.status_code == 200, r.text
    a = ask(ANANYA, "What are the canteen lunch timings?")
    assert a["citations"][0]["title"] == "Canteen Guide"


def test_dangerous_policy_refused(client):
    r = client.post("/admin/api/policies", headers=auth(SURESH, **ADMIN), json={
        "resource": "employee.leave", "role": "employee", "scope": "department"})
    assert r.status_code == 422


def test_disable_manager_leave_policy_blocks_manager(client):
    h = auth(SURESH, **ADMIN)
    pol = [p for p in client.get("/admin/api/policies", headers=h).json()["policies"]
           if p["resource"] == "employee.leave" and p["role"] == "manager"][0]
    client.patch(f"/admin/api/policies/{pol['id']}?enabled=false", headers=h)
    assert client.get("/api/v1/team/NW1004/leave", headers=auth(VIKRAM)).status_code == 403
    client.patch(f"/admin/api/policies/{pol['id']}?enabled=true", headers=h)
    assert client.get("/api/v1/team/NW1004/leave", headers=auth(VIKRAM)).status_code == 200


def test_audit_chain_valid_and_detects_tampering(client, ask):
    ask(ANANYA, "Who is my manager?")  # make sure the log has rows
    h = auth(SURESH, **ADMIN)
    assert client.get("/admin/api/audit/verify", headers=h).json()["valid"] is True
    with SessionLocal() as db:
        row = db.scalar(select(AuditLog).order_by(AuditLog.id).limit(1))
        original = row.reason
        row.reason = "tampered"
        db.commit()
    assert client.get("/admin/api/audit/verify", headers=h).json()["valid"] is False
    with SessionLocal() as db:
        row = db.scalar(select(AuditLog).order_by(AuditLog.id).limit(1))
        row.reason = original
        db.commit()
    assert client.get("/admin/api/audit/verify", headers=h).json()["valid"] is True


def test_escalations_visible_to_hr(client, ask):
    ask(ANANYA, "talk to HR about my relocation")
    rows = client.get("/admin/api/escalations", headers=auth(FARHAN, roles=["AskVKnow.HR"])).json()
    assert any("relocation" in r["question"] for r in rows)
