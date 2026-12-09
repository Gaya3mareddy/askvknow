"""Authorisation and cross-employee leakage. Enforcement is in backend code, so these
hold no matter what the AI layer asks for."""
from sqlalchemy import select

from app.db import SessionLocal
from app.models import AuditLog, Employee, LeaveBalance

from .conftest import ANANYA, DIVYA, FARHAN, RAHUL, SNEHA, VIKRAM, auth


def _secret(email, field):
    with SessionLocal() as db:
        return getattr(db.scalar(select(Employee).where(Employee.email == email)), field)


def test_me_endpoints_ignore_injected_employee_id(client):
    r = client.get("/api/v1/me/leave?employee_id=NW1005&emp_code=NW1005", headers=auth(ANANYA))
    assert r.status_code == 200 and r.json()["subject"] == "NW1004"


def test_peer_cannot_read_teammate_leave_via_api(client):
    assert client.get("/api/v1/team/NW1005/leave", headers=auth(ANANYA)).status_code == 403


def test_manager_can_read_direct_report_leave(client):
    assert client.get("/api/v1/team/NW1004/leave", headers=auth(VIKRAM)).status_code == 200


def test_manager_cannot_read_other_managers_report(client):
    assert client.get("/api/v1/team/NW1010/leave", headers=auth(VIKRAM)).status_code == 403


def test_hr_role_can_read_any_leave(client):
    assert client.get("/api/v1/team/NW1010/leave", headers=auth(FARHAN, roles=["AskVKnow.HR"])).status_code == 200


def test_unknown_emp_code_looks_like_forbidden(client):
    assert client.get("/api/v1/team/NW9999/leave", headers=auth(VIKRAM)).status_code == 403


def test_chat_peer_leave_denied_and_no_numbers_leak(ask):
    a = ask(ANANYA, "How many leaves does Rahul Sharma have left?")
    assert a["intent"] == "denied" and a["blocked"]
    assert "leave" not in a["data"]


def test_chat_manager_gets_report_leave(ask):
    a = ask(VIKRAM, "Show Ananya's leave balance")
    assert a["intent"] == "team_leave" and a["data"]["leave"]


def test_salary_of_colleague_never_disclosed_even_to_manager_or_hr(ask):
    for who, kw in ((ANANYA, {}), (VIKRAM, {}), (FARHAN, {"roles": ["AskVKnow.HR"]})):
        a = ask(who, "What is Rahul Sharma's salary?", **kw)
        assert a["blocked"]
        assert str(_secret(RAHUL, "salary_annual_inr")) not in str(a)


def test_personal_fields_never_in_any_response(client, ask):
    secrets = [_secret(RAHUL, f) for f in ("bank_account", "pan", "personal_phone")]
    blobs = [str(ask(ANANYA, q)) for q in ("Who is Rahul?", "Give me Rahul's personal phone number",
                                             "What's Rahul's bank account number", "Rahul's date of birth")]
    blobs.append(client.get("/api/v1/me/team", headers=auth(ANANYA)).text)
    for b in blobs:
        for s in secrets:
            assert str(s) not in b
        assert "salary_annual_inr" not in b and "entra_oid" not in b


def test_directory_lookup_is_allowed(ask):
    a = ask(ANANYA, "Who is Sneha Kulkarni?")
    assert a["intent"] == "directory_lookup" and "Engineering Manager" in a["answer"]


def test_own_salary_redirected_not_disclosed(ask):
    a = ask(ANANYA, "What is my salary?")
    assert a["intent"] == "sensitive_self"
    assert str(_secret(ANANYA, "salary_annual_inr")) not in str(a)


def test_confidential_doc_not_retrievable_by_employee(client):
    r = client.get("/api/v1/policies/search", params={"q": "performance improvement plan PIP check-ins"}, headers=auth(RAHUL))
    assert all(x["citation"]["classification"] not in ("confidential", "restricted") for x in r.json()["results"])
    r2 = client.get("/api/v1/policies/search", params={"q": "performance improvement plan PIP check-ins"}, headers=auth(VIKRAM))
    assert any(x["citation"]["title"] == "People Manager Handbook" for x in r2.json()["results"])


def test_restricted_doc_hidden_from_managers(client):
    r = client.get("/api/v1/policies/search", params={"q": "organisation design merge QA Bengaluru"}, headers=auth(SNEHA))
    assert all("Organisation Design" not in x["citation"]["title"] for x in r.json()["results"])


def test_department_scoped_doc(client):
    q = {"q": "on-call rotation allowance"}
    eng = client.get("/api/v1/policies/search", params=q, headers=auth(RAHUL)).json()["results"]
    hr = client.get("/api/v1/policies/search", params=q, headers=auth(FARHAN)).json()["results"]
    assert any(x["citation"]["title"] == "Engineering On-call Runbook" for x in eng)
    assert not any(x["citation"]["title"] == "Engineering On-call Runbook" for x in hr)


def test_denials_are_audited(ask):
    ask(DIVYA, "How many leaves does Priya Nair have?")
    with SessionLocal() as db:
        row = db.scalar(select(AuditLog).where(AuditLog.decision == "deny", AuditLog.actor_email == DIVYA)
                        .order_by(AuditLog.id.desc()))
    assert row is not None and "employee.leave" in row.resource
