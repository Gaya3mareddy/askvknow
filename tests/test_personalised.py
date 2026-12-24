"""Personalised answers for the signed-in employee (new-joiner scenarios from the brief)."""
from sqlalchemy import select

from app.db import SessionLocal
from app.models import Employee, LeaveBalance

from .conftest import ANANYA, VIKRAM


def test_who_is_my_manager(ask):
    a = ask(ANANYA, "Who is my manager?")
    assert a["intent"] == "manager"
    assert "Vikram Iyer" in a["answer"]
    assert a["citations"], "answers must cite their source"


def test_where_collect_laptop(ask):
    a = ask(ANANYA, "Where should I collect my laptop?")
    assert a["intent"] == "laptop"
    assert "IT Asset Desk" in a["answer"] and "Tower B" in a["answer"]


def test_how_many_leaves_matches_hr_data(ask):
    a = ask(ANANYA, "How many leaves do I have?")
    assert a["intent"] == "leave_balance"
    with SessionLocal() as db:
        emp = db.scalar(select(Employee).where(Employee.email == ANANYA))
        rows = db.scalars(select(LeaveBalance).where(LeaveBalance.employee_id == emp.id,
                                                     LeaveBalance.leave_code.in_(["CL", "SL"]))).all()
        total = round(sum(r.entitled - r.used - r.pending for r in rows), 1)
    # earned leave isn't usable in probation, so it's excluded from the usable total and explained
    assert f"You have {total:g} day" in a["answer"]
    assert "Not usable yet: Earned Leave" in a["answer"]


def test_who_are_my_teammates(ask):
    a = ask(ANANYA, "Who are my teammates?")
    names = {m["name"] for m in a["data"]["teammates"]}
    assert names == {"Rahul Sharma", "Priya Nair", "Arjun Patel"}
    assert "Ananya Rao" not in names


def test_department_designation_office(ask):
    assert "Engineering" in ask(ANANYA, "Which department am I in?")["answer"]
    assert "Software Engineer" in ask(ANANYA, "What is my designation?")["answer"]
    assert "HITEC City" in ask(ANANYA, "What is my office address?")["answer"]


def test_new_joiner_not_eligible_for_wfh_or_el(ask):
    w = ask(ANANYA, "Can I work from home?")
    assert w["data"]["wfh"]["eligible"] is False
    e = ask(ANANYA, "Am I eligible for earned leave?")
    el = [r for r in e["data"]["eligibility"] if r["code"] == "EL"][0]
    assert el["eligible"] is False


def test_holidays_attendance_onboarding_training_probation(ask):
    assert ask(ANANYA, "What is the next holiday?")["intent"] == "holidays"
    assert ask(ANANYA, "Show my attendance")["intent"] == "attendance"
    ob = ask(ANANYA, "What is my onboarding checklist?")
    assert "onboarding steps done" in ob["answer"] and "Up next:" in ob["answer"]
    assert any(t["title"] == "Collect your laptop" for t in ob["data"]["tasks"])
    assert "Information Security" in ask(ANANYA, "What trainings are due?")["answer"]
    assert "probation" in ask(ANANYA, "When does my probation end?")["answer"].lower()


def test_policy_answer_has_citation(ask):
    a = ask(ANANYA, "How many days of earned leave can I carry forward?")
    assert a["citations"][0]["title"] == "Leave Policy"
    assert "30 days" in a["answer"]


def test_contacts_and_it_support(ask):
    assert "itsupport@" in ask(ANANYA, "Who do I contact for IT issues?")["answer"]
    a = ask(ANANYA, "How do I reset my password?")
    assert a["citations"] and "sspr" in a["answer"]


def test_follow_up_keeps_context(ask):
    a1 = ask(ANANYA, "How many leaves do I have?")
    a2 = ask(ANANYA, "and sick leave?", conv=a1["conversation_id"])
    assert a2["intent"] == "leave_balance"
    assert [r["code"] for r in a2["data"]["leave"]] == ["SL"]


def test_multilingual_hindi_and_telugu(ask):
    hi = ask(ANANYA, "मेरे मैनेजर कौन हैं?")
    assert hi["language"] == "hi" and "Vikram Iyer" in hi["answer"] and "मैनेजर" in hi["answer"]
    te = ask(ANANYA, "నా మేనేజర్ ఎవరు?")
    assert te["language"] == "te" and "Vikram Iyer" in te["answer"]


def test_unanswerable_escalates_to_hr(ask):
    a = ask(ANANYA, "Can I bring my pet dog to the office on Fridays?")
    assert a["intent"] == "escalated"
    assert a["escalation"]["ticket"].startswith("HR-")


def test_manager_sees_direct_reports(ask):
    a = ask(VIKRAM, "Who are my direct reports?")
    assert {"Ananya Rao", "Rahul Sharma", "Priya Nair", "Arjun Patel"} == {r["name"] for r in a["data"]["direct_reports"]}
