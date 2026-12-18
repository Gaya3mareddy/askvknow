"""Fixed answer cards.

Every askVKnow result carries a `card`: a title, an optional subtitle and a list of facts (label -> value)
built straight from the HR data. Microsoft 365 Copilot shows it with the Adaptive Card template in
ai-plugin.json, so numbers, dates and names appear exactly as stored - Copilot can't reword them.
"""
from __future__ import annotations

MAX_FACTS = 12


def _f(title: str, value) -> dict:
    v = "" if value is None else value
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return {"title": str(title)[:60], "value": str(v)[:200] or "-"}


def _days(n) -> str:
    n = int(n) if isinstance(n, float) and float(n).is_integer() else n
    return f"{n} day" if n == 1 else f"{n} days"


def _person(p: dict | None) -> list[dict]:
    if not p:
        return []
    return [x for x in (_f("Name", p.get("name")), _f("Designation", p.get("designation")),
                        _f("Department", p.get("department")), _f("Email", p.get("email")),
                        _f("Phone", p.get("work_phone")), _f("Office", p.get("office"))) if x["value"] != "-"]


def build(intent: str, data: dict, *, citations: list | None = None, escalation: dict | None = None,
          blocked: bool = False) -> dict:
    d = data or {}
    facts: list[dict] = []
    title, subtitle = "AskVKnow", ""

    if blocked:
        title, subtitle = "Not available", "Blocked by company data-protection policy"
    elif escalation:
        title = f"{escalation.get('queue', 'HR')} ticket raised"
        facts = [_f("Ticket", escalation.get("ticket")), _f("Team", escalation.get("queue"))]
    elif intent == "leave_balance" and d.get("leave"):
        rows = d["leave"]
        title = "Your leave balance"
        subtitle = f"Year {rows[0].get('year', '')}".strip()
        for r in rows:
            extra = f" ({_days(r['pending_approval'])} pending)" if r.get("pending_approval") else ""
            facts.append(_f(r.get("type") or r.get("code"),
                            f"{_days(r.get('available'))} left of {r.get('entitled'):g}{extra}"))
    elif intent == "manager" and d.get("manager"):
        title, facts = "Your manager", _person(d["manager"])
    elif intent in ("team", "direct_reports"):
        people = d.get("teammates") if intent == "team" else d.get("direct_reports")
        title = "Your teammates" if intent == "team" else "Your direct reports"
        subtitle = f"{len(people or [])} people"
        facts = [_f(p.get("name"), " · ".join(x for x in (p.get("designation"), p.get("email")) if x)) for p in people or []]
    elif intent == "holidays" and d.get("holidays"):
        title = "Upcoming holidays"
        facts = [_f(f"{h.get('date')} ({str(h.get('day', ''))[:3]})", h.get("name") + (" - optional" if h.get("optional") else ""))
                 for h in d["holidays"]]
    elif intent == "profile" and d.get("profile"):
        p = d["profile"]
        title, subtitle = p.get("name") or "Your profile", p.get("emp_code") or ""
        facts = [_f("Designation", p.get("designation")), _f("Department", p.get("department")),
                 _f("Office", p.get("office")), _f("Joined", p.get("join_date")),
                 _f("Employment", p.get("employment_type")), _f("Work mode", p.get("work_mode"))]
        if p.get("probation_end"):
            facts.append(_f("Probation ends", p.get("probation_end")))
    elif intent == "wfh" and d.get("wfh"):
        w = d["wfh"]
        title = "Work from home"
        subtitle = "You're eligible" if w.get("eligible") else "Not eligible yet"
        facts = [_f("Your WFH days per week", w.get("days_per_week")), _f("Policy allows", w.get("policy_days_per_week"))]
        facts += [_f("Reason", r) for r in w.get("why_not") or []]
    elif intent == "laptop":
        lap, off = d.get("laptop") or {}, d.get("office") or {}
        title = "Your laptop"
        if lap:
            facts += [_f("Model", lap.get("model")), _f("Asset tag", lap.get("asset_tag")), _f("Status", lap.get("status"))]
            if lap.get("collection_point") and not off:
                facts += [_f("Collect from", lap.get("collection_point")), _f("Hours", lap.get("collection_hours"))]
        if off:
            facts += [_f("Collect from", off.get("laptop_collection_point")), _f("Hours", off.get("laptop_collection_hours")),
                      _f("IT desk", off.get("it_desk"))]
    elif intent == "attendance" and d.get("attendance"):
        a = d["attendance"]
        title, subtitle = "Your attendance", f"Last {a.get('period_days', 30)} days"
        facts = [_f(k, _days(v)) for k, v in (a.get("summary") or {}).items()]
    elif intent == "contacts" and d.get("contacts"):
        title = "Contacts"
        facts = [_f(c.get("name") or c.get("category"),
                    " · ".join(x for x in (c.get("email"), c.get("phone"), c.get("hours")) if x)) for c in d["contacts"]]
    elif intent == "onboarding" and d.get("tasks"):
        tasks = d["tasks"]
        done = sum(1 for t in tasks if t.get("status") == "Done")
        title, subtitle = "Your onboarding checklist", f"{done} of {len(tasks)} done"
        facts = [_f(("✓ " if t.get("status") == "Done" else "○ ") + t.get("title", ""), f"Day {t.get('day')} · {t.get('owner')}")
                 for t in tasks]
    elif intent == "training" and d.get("trainings"):
        title = "Your trainings"
        facts = [_f(t.get("course"), f"{t.get('status')} · due {t.get('due') or '-'}") for t in d["trainings"]]
    elif intent in ("request_draft", "request_submitted", "request_decided") and d.get("request"):
        r = d["request"]
        title = {"request_draft": "Draft - not submitted yet", "request_submitted": "Request submitted",
                 "request_decided": f"Request {r.get('status', '').lower()}"}[intent]
        subtitle = r.get("ref", "")
        facts = [_f("Type", r.get("type")), _f("Dates", f"{r.get('start')} to {r.get('end')}" if r.get("start") else "-"),
                 _f("Working days", r.get("days")), _f("Approver", r.get("approver")), _f("Status", r.get("status"))]
    elif intent == "approvals":
        title, subtitle = "Waiting for your approval", f"{len(d.get('approvals') or [])} request(s)"
        facts = [_f(a.get("ref"), f"{a.get('employee')} · {a.get('type')} {a.get('start')}") for a in d.get("approvals") or []]
    elif intent == "my_requests":
        title = "Your requests"
        facts = [_f(a.get("ref"), f"{a.get('type')} {a.get('start') or ''} · {a.get('status')}") for a in d.get("requests") or []]
    elif intent == "briefing":
        title = "Your daily briefing"
        if d.get("next_holiday"):
            facts.append(_f("Next holiday", f"{d['next_holiday']['name']} ({d['next_holiday']['date']})"))
        for r in d.get("leave") or []:
            facts.append(_f(r.get("type"), f"{_days(r.get('available'))} left"))
        for t in d.get("policy_updates") or []:
            facts.append(_f("Policy updated", t))
    elif intent in ("out_of_scope", "clarify"):
        title, subtitle = "Work topics only", "HR · leave · WFH · policies · IT · onboarding · branches"
    elif d.get("excerpts") or citations:
        title = "Sources"
        subtitle = "From approved company documents"
        facts = [_f(f"[{c.get('id')}]", f"{c.get('title')}" + (f" - {c['section']}" if c.get("section") else "")
                    + (f" (effective {c['effective']})" if c.get("effective") else ""))
                 for c in (citations or [])]
    if len(facts) > MAX_FACTS:
        more = len(facts) - MAX_FACTS + 1
        facts = facts[:MAX_FACTS - 1] + [_f("…", f"{more} more")]
    return {"title": title, "subtitle": subtitle, "facts": facts}
