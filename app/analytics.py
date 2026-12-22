"""Administrative intelligence: branch and organisation questions answered from the database.

  "How many employees work in Gachibowli?"          headcount
  "Who manages our Hyderabad branches?"             branch_manager
  "Compare attendance across Hyderabad branches"    attendance
  "Which branch has available seats?"               seats
  "How many employees are on leave today?"          on_leave_today
  plus branch_list, branch_info, departments, new_joiners, assets

Every figure is computed live with SQL. Who may see what is decided here, from the signed-in user's roles
(never from the question):
  super admin / admin, HR  -> every branch
  branch admin             -> only the branches assigned to them in Admin > Branches (default: their own branch)
  IT                       -> IT asset figures for every branch
  manager                  -> their own team only (attendance, leave today, new joiners)
  everyone                 -> branch directory facts (address, hours, facilities, holidays, branch head)
Names of people are never listed in bulk: at most MAX_NAMES per answer, and only where the role allows.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import branches as br
from .auth import Principal
from .models import (Attendance, BranchAdmin, Department, Employee, EmployeeRequest, LaptopAllocation, Location,
                     Setting)

MAX_NAMES = 15
EVERYONE = {"branch_contacts", "branch_list", "branch_info", "branch_manager", "departments", "branch_holidays", "branch_wfh"}
ADMIN_ROLES = {"admin", "super_admin", "hr"}

METRICS = [  # order matters: first match wins
    ("branch_contacts", r"\b(it|hr|facilities|admin|security|payroll)\b.{0,15}\b(manager|person|contact|desk|head|team|support|people|executive|engineer|in charge)\b|\bwho (handles|looks after)\b.{0,20}\b(it|hr|facilities)\b"),
    ("on_leave_today", r"\b(on|taking|took) leave (today|now)\b|\bleave today\b|\bwho(?:'s| is| are)? (off|out|absent|on leave) today\b|\babsent today\b|\bon leave\b.{0,20}\btoday\b"),
    ("assets", r"\b(spare|available|in[- ]stock|free) laptops?\b|\blaptops? (stock|inventory|in repair)\b|\bit assets?\b|\blaptops? (by|per|across) branch"),
    ("seats", r"\bseats?\b|\bseating\b|\bdesks? (available|free|left)\b|\boccupancy\b|\bcapacity\b"),
    ("attendance", r"\battendance\b|\b(present|in (the )?office|working from home|wfh) today\b|\bhow many (came|are in)\b"),
    ("new_joiners", r"\bnew (joiners?|hires?|employees)\b|\bjoined (this|last) (week|month)\b|\brecent(ly)? joined\b"),
    ("headcount", r"\bhow many (employees|people|staff|members|engineers|developers)\b|\bheadcount\b|\bhead count\b|\bemployee (count|strength)\b|\bnumber of (employees|people|staff)\b|\bstrength\b|\bhow big is\b|\bteam size\b"),
    ("branch_manager", r"\bwho (manages|heads|runs|leads|is in charge of)\b|\bbranch (heads?|managers?)\b|\b(head|manager) of (the |our )?\w[\w ]{0,25}(branch|office|campus|branches)\b"),
    ("departments", r"\b(which|what) (departments|teams)\b|\b(departments|teams) (in|at)\b"),
    ("branch_list", r"\b(which|what|list|all|our) (branches|offices|locations|campuses)\b|\bhow many (branches|offices)\b|\bbranches do we have\b|\bwhere are our offices\b"),
    ("branch_holidays", r"\bholidays?\b"),
    ("branch_wfh", r"\b(wfh|work from home|remote work)\b.{0,15}\b(policy|rule|days|allowed)\b|\b(policy|rule)\b.{0,15}\b(wfh|work from home)\b"),
    ("branch_info", r"\baddress\b|\bworking hours\b|\boffice (hours|timings?)\b|\btimings?\b|\bfacilities\b|\bparking\b|\bcafeteria\b|\bgym\b|\bphone number\b|\bcontact (number|details)\b|\bwhere is\b|\blocation of\b|\bdirections\b|\btell me about\b|\bdetails of\b"),
]
_METRIC_RE = [(name, re.compile(rx, re.I)) for name, rx in METRICS]
PERIOD_RE = [
    ("today", r"\btoday\b|\bright now\b|\bnow\b"),
    ("yesterday", r"\byesterday\b"),
    ("this_week", r"\bthis week\b"),
    ("last_week", r"\blast week\b|\bprevious week\b"),
    ("this_month", r"\bthis month\b|\bmonth to date\b"),
    ("last_month", r"\blast month\b|\bprevious month\b"),
]


def detect(question: str, has_branch: bool) -> str | None:
    """Which org/branch metric a question asks for. Branch-directory metrics need a branch named in the question."""
    for name, rx in _METRIC_RE:
        if rx.search(question):
            if name in ("branch_info", "branch_holidays", "branch_wfh", "departments", "branch_contacts") and not has_branch:
                continue
            if name == "branch_manager" and not (has_branch or re.search(r"\bbranch(es)?\b", question, re.I)):
                continue
            if name in ("headcount", "seats", "attendance") and not (
                    has_branch or re.search(r"\b(branch(es)?|office|organi[sz]ation|company|org|overall|total|all|across|each|every|my team|our team|team)\b",
                                            question, re.I)):
                continue
            return name
    return None


def period_of(question: str, default: str) -> str:
    m = re.search(r"\blast (\d{1,2}) days\b", question, re.I)
    if m:
        return f"last_{min(int(m.group(1)), 90)}_days"
    for name, rx in PERIOD_RE:
        if re.search(rx, question, re.I):
            return name
    return default


def period_range(period: str) -> tuple[date, date, str]:
    t = date.today()
    if period == "today":
        return t, t, "today"
    if period == "yesterday":
        d = t - timedelta(days=1)
        return d, d, "yesterday"
    if period == "this_week":
        return t - timedelta(days=t.weekday()), t, "this week"
    if period == "last_week":
        s = t - timedelta(days=t.weekday() + 7)
        return s, s + timedelta(days=6), "last week"
    if period == "this_month":
        return t.replace(day=1), t, "this month"
    if period == "last_month":
        end = t.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, "last month"
    m = re.match(r"last_(\d+)_days", period)
    n = int(m.group(1)) if m else 30
    return t - timedelta(days=n), t, f"the last {n} days"


# --------------------------------------------------------------------------- who may see what
@dataclass
class Scope:
    kind: str                      # all | branches | team | none
    branch_ids: set[int] = field(default_factory=set)
    team_ids: set[int] = field(default_factory=set)
    label: str = ""


def scope_for(db: Session, p: Principal, metric: str) -> Scope:
    if metric in EVERYONE:
        return Scope("all", label="everyone")
    if p.roles & ADMIN_ROLES or (metric == "assets" and "it" in p.roles):
        return Scope("all", label="super admin" if "super_admin" in p.roles else ("HR" if "hr" in p.roles else
                                                                               "IT" if "it" in p.roles else "admin"))
    if "branch_admin" in p.roles:
        ids = set(db.scalars(select(BranchAdmin.location_id).where(func.lower(BranchAdmin.email) == p.email.lower())))
        if not ids and p.employee:
            ids = {p.employee.location_id}
        return Scope("branches", branch_ids=ids, label="branch admin")
    if "manager" in p.roles and metric in ("attendance", "on_leave_today", "new_joiners", "headcount") and p.employee:
        team = _team_ids(db, p.employee.id)
        return Scope("team", team_ids=team, label="manager (your team)")
    return Scope("none")


def _team_ids(db: Session, manager_id: int) -> set[int]:
    """Direct and indirect reports."""
    out, frontier = set(), {manager_id}
    for _ in range(6):
        nxt = set(db.scalars(select(Employee.id).where(Employee.manager_id.in_(frontier), Employee.is_active.is_(True))))
        nxt -= out
        if not nxt:
            break
        out |= nxt
        frontier = nxt
    return out


# --------------------------------------------------------------------------- freshness of synthetic attendance
_fresh_day: date | None = None


def ensure_fresh(db: Session) -> None:
    """For the synthetic dataset only: make sure attendance exists up to today (dates move, the seed doesn't)."""
    global _fresh_day
    if _fresh_day == date.today():
        return
    row = db.get(Setting, "dataset")
    if row and row.value.startswith("SYNTHETIC"):
        from .seed_branches import fill_attendance
        if fill_attendance(db):
            db.commit()
    _fresh_day = date.today()


# --------------------------------------------------------------------------- result
@dataclass
class Result:
    text: str
    metric: str
    data: dict = field(default_factory=dict)
    denied: bool = False
    reason: str = ""
    card: dict | None = None
    slots: dict = field(default_factory=dict)


def _table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def _pct(a: float, b: float) -> str:
    return f"{(100 * a / b):.0f}%" if b else "-"


def answer(db: Session, p: Principal, question: str, *, metric: str | None = None, slots: dict | None = None) -> Result:
    slots = dict(slots or {})
    match = br.resolve(db, question)
    if match.found:
        slots["branch_codes"] = [b.code for b in match.branches]
        slots["group"] = match.group
    elif slots.get("branch_codes"):  # follow-up without a new branch: keep the earlier one
        locs = [x for x in br.all_branches(db) if x.code in slots["branch_codes"]]
        match = br.BranchMatch(branches=locs, group=slots.get("group", ""))
    metric = metric or slots.get("metric") or detect(question, match.found) or "branch_list"
    slots["metric"] = metric
    default_period = "today" if metric == "on_leave_today" else "last_30_days"
    slots["period"] = period_of(question, slots.get("period") or default_period) if metric not in ("on_leave_today",) else "today"
    if match.unknown and not match.found:
        allb = br.all_branches(db)
        return Result(f"We don't have a branch in **{match.unknown}**. Our branches are: {br.names(allb)}.",
                      metric, data={"branches": [b.name for b in allb]}, slots=slots)

    scope = scope_for(db, p, metric)
    if scope.kind == "none":
        return Result("Branch and organisation figures like this are available to administrators, HR and branch "
                      "administrators. I go by the roles in your Microsoft sign-in, not what's typed in chat. "
                      "For your own details, ask about *my* leave, attendance or team.",
                      metric, denied=True, reason=f"no role for metric {metric}", slots=slots)

    if scope.kind == "team" and match.found:
        return Result("As a manager you can see figures for your own team. Branch-wide numbers are available to "
                      "administrators, HR and branch administrators. Try \"How many people in my team are on leave today?\"",
                      metric, denied=True, reason="manager asked for branch figures", slots=slots)
    all_locs = br.all_branches(db)
    targets = match.branches or all_locs
    hidden: list[Location] = []
    if scope.kind == "branches":
        hidden = [b for b in targets if b.id not in scope.branch_ids]
        targets = [b for b in targets if b.id in scope.branch_ids]
        if not targets:
            mine = [b.name for b in all_locs if b.id in scope.branch_ids]
            return Result(f"You're a branch administrator for **{', '.join(mine) or 'no branch yet'}**, so I can't share "
                          f"figures for {br.names(hidden)}. Ask a super administrator if you need wider access.",
                          metric, denied=True, reason="branch admin outside assigned branches", slots=slots)
    fn = {"headcount": _headcount, "branch_manager": _managers, "attendance": _attendance, "seats": _seats,
          "on_leave_today": _on_leave, "branch_list": _branch_list, "branch_info": _branch_info,
          "departments": _departments, "new_joiners": _new_joiners, "assets": _assets,
          "branch_holidays": _branch_holidays, "branch_wfh": _branch_wfh, "branch_contacts": _branch_contacts}[metric]
    if metric in ("attendance", "on_leave_today"):
        ensure_fresh(db)
    res = fn(db, p, scope, targets, match, slots, question)
    res.slots = slots
    notes = []
    if hidden:
        notes.append(f"Not shown: {br.names(hidden)} (outside the branches you administer).")
    if match.corrected:
        notes.append("(I read " + ", ".join(f"\"{k}\" as {v.title()}" for k, v in match.corrected.items()) + ".)")
    if notes:
        res.text += "\n\n" + " ".join(notes)
    res.data.setdefault("scope", scope.label)
    return res


def _emp_q(scope: Scope, locs: list[Location]):
    q = select(Employee).where(Employee.is_active.is_(True))
    if scope.kind == "team":
        return q.where(Employee.id.in_(scope.team_ids or {-1}))
    return q.where(Employee.location_id.in_([b.id for b in locs]))


def _scope_note(scope: Scope) -> str:
    return " (your team)" if scope.kind == "team" else ""


# --------------------------------------------------------------------------- metrics
def _headcount(db, p, scope, locs, match, slots, question) -> Result:
    dept = _dept_in(db, question)
    emps = db.scalars(_emp_q(scope, locs)).all()
    if dept:
        emps = [e for e in emps if e.department_id == dept.id]
    by_branch = Counter(e.location_id for e in emps)
    rows = [[b.name, by_branch.get(b.id, 0)] for b in locs if scope.kind != "team" or by_branch.get(b.id)]
    total = len(emps)
    what = f"{dept.name} employees" if dept else "employees"
    if scope.kind == "team":
        text = f"Your team has **{total}** {what} (direct and indirect reports)."
    elif len(locs) == 1:
        text = f"**{total}** {what} work at **{locs[0].name}**."
    else:
        where = f"the {match.group} branches" if match.group else ("all branches" if len(locs) > 1 else locs[0].name)
        text = f"**{total}** {what} across {where}:\n\n" + _table(["Branch", "Employees"], rows)
    facts = [{"title": r[0], "value": str(r[1])} for r in rows]
    if len(locs) == 1 and not dept and scope.kind != "team":
        depts = Counter(e.department.name for e in emps).most_common(6)
        text += "\n\nLargest departments: " + ", ".join(f"{n} ({c})" for n, c in depts) + "."
    return Result(text, "headcount", data={"total": total, "by_branch": dict((r[0], r[1]) for r in rows),
                                           "department": dept.name if dept else None},
                  card={"title": f"Headcount{_scope_note(scope)}", "subtitle": f"{total} {what}", "facts": facts})


def _managers(db, p, scope, locs, match, slots, question) -> Result:
    rows, facts = [], []
    for b in locs:
        head = db.get(Employee, b.branch_head_id) if b.branch_head_id else None
        rows.append([b.name, head.full_name if head else "-", head.designation if head else "", head.email if head else ""])
        facts.append({"title": b.name, "value": f"{head.full_name} ({head.designation})" if head else "-"})
    if len(locs) == 1:
        h = rows[0]
        text = f"**{h[1]}** ({h[2]}, {h[3]}) manages **{locs[0].name}**."
    else:
        intro = f"Our {match.group} branches are managed by:" if match.group else "Branch heads:"
        text = intro + "\n\n" + _table(["Branch", "Branch head", "Designation", "Email"], rows)
        if match.group and not re.search(r"\bbranches\b", question, re.I):
            text += f"\n\n{match.group} has {len(locs)} branches, so I've listed all of them. Name one (e.g. {locs[0].short_name}) for just that branch."
    return Result(text, "branch_manager", data={"branch_heads": [{"branch": r[0], "name": r[1], "designation": r[2],
                                                                  "email": r[3]} for r in rows]},
                  card={"title": "Branch heads", "subtitle": match.group or "", "facts": facts})


def _attendance(db, p, scope, locs, match, slots, question) -> Result:
    start, end, label = period_range(slots["period"])
    emps = db.scalars(_emp_q(scope, locs)).all()
    ids = {e.id for e in emps}
    loc_of = {e.id: e.location_id for e in emps}
    rows = db.execute(select(Attendance.employee_id, Attendance.status).where(
        Attendance.day >= start, Attendance.day <= end, Attendance.employee_id.in_(ids or {-1}))).all()
    stats: dict[int, Counter] = defaultdict(Counter)
    for emp_id, st in rows:
        stats[loc_of[emp_id]][st] += 1
    table, facts, data = [], [], []
    groups = [b for b in locs if stats.get(b.id)] if scope.kind == "team" else locs
    for b in groups:
        c = stats.get(b.id, Counter())
        total = sum(c.values())
        attended = c["Present"] + c["WFH"]
        table.append([b.name, _pct(attended, total), _pct(c["Present"], total), _pct(c["WFH"], total),
                      _pct(c["Leave"], total), _pct(c["Not checked in"] + c["Absent"], total)])
        facts.append({"title": b.name, "value": f"{_pct(attended, total)} attended · {_pct(c['Present'], total)} in office"})
        data.append({"branch": b.name, "records": total, "attendance_rate": round(attended / total, 3) if total else None,
                     "in_office": c["Present"], "wfh": c["WFH"], "leave": c["Leave"],
                     "not_checked_in": c["Not checked in"] + c["Absent"]})
    best = max(data, key=lambda d: d["attendance_rate"] or 0) if len(data) > 1 else None
    head = f"Attendance {label}{_scope_note(scope)}"
    text = f"**{head}** (share of working days):\n\n" + _table(
        ["Branch", "Attended", "In office", "WFH", "Leave", "Not checked in"], table)
    if best and best["attendance_rate"] is not None:
        text += f"\n\nHighest attendance: **{best['branch']}**."
    return Result(text, "attendance", data={"period": label, "from": start.isoformat(), "to": end.isoformat(), "branches": data},
                  card={"title": head, "subtitle": f"{start.isoformat()} to {end.isoformat()}", "facts": facts})


def _seats(db, p, scope, locs, match, slots, question) -> Result:
    table, facts, data = [], [], []
    for b in locs:
        used = db.scalar(select(func.count(Employee.id)).where(Employee.location_id == b.id, Employee.is_active.is_(True),
                                                               Employee.seat != ""))
        free = max(b.seating_capacity - used, 0)
        table.append([b.name, b.seating_capacity, used, free, _pct(used, b.seating_capacity)])
        facts.append({"title": b.name, "value": f"{free} free of {b.seating_capacity}"})
        data.append({"branch": b.name, "capacity": b.seating_capacity, "allocated": used, "available": free})
    with_space = [d for d in data if d["available"] > 0]
    text = "**Seating**\n\n" + _table(["Branch", "Capacity", "Allocated", "Available", "Occupancy"], table)
    if len(data) > 1:
        if with_space:
            top = max(with_space, key=lambda d: d["available"])
            text += f"\n\nMost space: **{top['branch']}** ({top['available']} seats free)."
        full = [d["branch"] for d in data if d["available"] == 0]
        if full:
            text += f" Full: {', '.join(full)}."
    elif data:
        text = (f"**{data[0]['branch']}** has **{data[0]['available']}** free seats "
                f"({data[0]['allocated']} of {data[0]['capacity']} allocated).")
    return Result(text, "seats", data={"branches": data}, card={"title": "Seat availability", "subtitle": "", "facts": facts})


def _on_leave(db, p, scope, locs, match, slots, question) -> Result:
    today = date.today()
    emps = {e.id: e for e in db.scalars(_emp_q(scope, locs))}
    on_leave = set(db.scalars(select(Attendance.employee_id).where(Attendance.day == today, Attendance.status == "Leave",
                                                                   Attendance.employee_id.in_(list(emps) or [-1]))))
    approved = db.scalars(select(EmployeeRequest).where(EmployeeRequest.kind == "leave", EmployeeRequest.status == "Approved",
                                                        EmployeeRequest.start_date <= today, EmployeeRequest.end_date >= today,
                                                        EmployeeRequest.employee_id.in_(list(emps) or [-1]))).all()
    on_leave |= {r.employee_id for r in approved}
    by_branch = Counter(emps[i].location_id for i in on_leave)
    if today.weekday() >= 5:
        return Result("Today is a weekend, so nobody is marked on leave.", "on_leave_today", data={"total": 0})
    rows = [[b.name, by_branch.get(b.id, 0), sum(1 for e in emps.values() if e.location_id == b.id)] for b in locs
            if scope.kind != "team" or by_branch.get(b.id)]
    total = len(on_leave)
    if scope.kind == "team":
        text = f"**{total}** {'person' if total == 1 else 'people'} in your team {'is' if total == 1 else 'are'} on leave today."
    else:
        text = f"**{total}** employees are on leave today" + (f" at {locs[0].name}." if len(locs) == 1 else ":\n\n" +
                                                               _table(["Branch", "On leave", "Employees"], rows))
    names = sorted(emps[i].full_name for i in on_leave)
    show_names = scope.kind == "team" or len(locs) == 1
    if show_names and names:
        text += "\n\nOn leave: " + ", ".join(names[:MAX_NAMES]) + (f" and {len(names) - MAX_NAMES} more" if len(names) > MAX_NAMES else "") + "."
    return Result(text, "on_leave_today", data={"date": today.isoformat(), "total": total,
                                                "by_branch": {r[0]: r[1] for r in rows},
                                                "names": names[:MAX_NAMES] if show_names else []},
                  card={"title": f"On leave today{_scope_note(scope)}", "subtitle": today.isoformat(),
                        "facts": [{"title": r[0], "value": str(r[1])} for r in rows] or [{"title": "Total", "value": str(total)}]})


def _branch_list(db, p, scope, locs, match, slots, question) -> Result:
    allb = br.all_branches(db)
    by_city = defaultdict(list)
    for b in allb:
        by_city[(b.state, b.city)].append(b)
    lines = [f"- **{city}, {state}**: " + ", ".join(x.short_name + (" (HQ)" if x.is_hq else "") for x in bs)
             for (state, city), bs in by_city.items()]
    text = f"We have **{len(allb)} branches** in {len(by_city)} cities:\n" + "\n".join(lines)
    return Result(text, "branch_list", data={"branches": [br.branch_card(db, b) for b in allb]},
                  card={"title": f"{len(allb)} branches", "subtitle": "", "facts": [
                      {"title": b.name, "value": b.city + ", " + b.state} for b in allb]})


def _branch_info(db, p, scope, locs, match, slots, question) -> Result:
    cards = [br.branch_card(db, b) for b in locs]
    if len(cards) == 1:
        c = cards[0]
        head = c["branch_head"]
        text = (f"**{c['branch']}** ({c['city']}, {c['state']})\n- Address: {c['address']}\n- Working hours: {c['working_hours']}\n"
                f"- Facilities: {c['facilities']}\n- Reception: {c['reception']} · Phone: {c['phone']}"
                + (f"\n- Branch head: {head['name']} ({head['email']})" if head else ""))
    else:
        text = (f"{match.group} has {len(cards)} branches:\n" if match.group else "") + "\n".join(
            f"- **{c['branch']}**: {c['address']} · {c['working_hours']}" for c in cards)
        if match.group:
            text += "\n\nTell me which one you mean for full details (facilities, contacts, branch head)."
    return Result(text, "branch_info", data={"branches": cards},
                  card={"title": cards[0]["branch"] if len(cards) == 1 else f"{match.group or 'Branches'}",
                        "subtitle": cards[0]["address"] if len(cards) == 1 else "",
                        "facts": ([{"title": "Working hours", "value": cards[0]["working_hours"]},
                                   {"title": "Phone", "value": cards[0]["phone"]},
                                   {"title": "Branch head", "value": (cards[0]["branch_head"] or {}).get("name", "-")}]
                                  if len(cards) == 1 else [{"title": c["branch"], "value": c["working_hours"]} for c in cards])})


def _branch_holidays(db, p, scope, locs, match, slots, question) -> Result:
    parts, data = [], {}
    for b in locs[:3]:
        hs = br.holidays(db, b, date.today())
        data[b.name] = hs
        parts.append(f"**{b.name}**:\n" + "\n".join(f"- {h['date']} ({h['day'][:3]}): {h['name']}" + (" - optional" if h["optional"] else "")
                                                 for h in hs))
    return Result("Upcoming holidays\n\n" + "\n\n".join(parts), "branch_holidays", data={"holidays": data},
                  card={"title": f"Holidays - {locs[0].short_name if len(locs) == 1 else match.group or 'branches'}",
                        "subtitle": "", "facts": [{"title": h["date"], "value": h["name"]} for h in data[locs[0].name]]})


def _branch_wfh(db, p, scope, locs, match, slots, question) -> Result:
    from .models import WfhRule
    rules = db.scalars(select(WfhRule)).all()
    depts = {d.id: d.name for d in db.scalars(select(Department))}
    lines = []
    default = next((r for r in rules if r.location_id is None and r.department_id is None), None)
    for b in locs:
        own = [r for r in rules if r.location_id == b.id]
        txt = "; ".join(f"{depts.get(r.department_id, 'All departments')}: {r.days_per_week} day(s)/week - {r.notes}" for r in own) \
            or f"Company rule: {default.days_per_week if default else '-'} day(s)/week (some departments differ)"
        if own and default:
            dept_rules = ", ".join(f"{depts.get(r.department_id)} {r.days_per_week}" for r in rules
                                   if r.location_id is None and r.department_id is not None)
            txt += f"; everyone else: company rule {default.days_per_week} day(s)/week" + (f" (department rules: {dept_rules})" if dept_rules else "")
        lines.append(f"- **{b.name}**: {txt}")
    return Result("WFH rules by branch:\n" + "\n".join(lines) + "\n\nWFH starts after the minimum service period and "
                  "isn't available during probation. Ask \"Can I work from home?\" for your own eligibility.",
                  "branch_wfh", data={"rules": lines})


def _departments(db, p, scope, locs, match, slots, question) -> Result:
    out = {}
    for b in locs:
        c = Counter(e.department.name for e in db.scalars(select(Employee).where(Employee.location_id == b.id,
                                                                                  Employee.is_active.is_(True))))
        out[b.name] = sorted(c)
    text = "\n".join(f"- **{k}**: {', '.join(v)}" for k, v in out.items())
    return Result("Departments by branch:\n" + text, "departments", data={"departments": out})


def _new_joiners(db, p, scope, locs, match, slots, question) -> Result:
    start, end, label = period_range(slots["period"] if slots.get("period") != "last_30_days" else "last_30_days")
    emps = [e for e in db.scalars(_emp_q(scope, locs)) if start <= e.join_date <= end]
    by_branch = Counter(e.location.name for e in emps)
    text = f"**{len(emps)}** new joiners {label}{_scope_note(scope)}" + (
        ":\n\n" + _table(["Branch", "New joiners"], [[k, v] for k, v in by_branch.most_common()]) if by_branch else ".")
    if scope.kind == "team" or len(locs) == 1:
        text += "\n\n" + "\n".join(f"- {e.full_name}, {e.designation} (joined {e.join_date.isoformat()})"
                                   for e in sorted(emps, key=lambda x: x.join_date)[:MAX_NAMES])
    return Result(text, "new_joiners", data={"total": len(emps), "by_branch": dict(by_branch)})


def _assets(db, p, scope, locs, match, slots, question) -> Result:
    table, facts = [], []
    for b in locs:
        c = Counter(s for (s,) in db.execute(select(LaptopAllocation.status).where(
            LaptopAllocation.collection_location_id == b.id)).all())
        table.append([b.name, b.spare_laptops, c["Allocated"], c["Ready for collection"], c["In repair"]])
        facts.append({"title": b.name, "value": f"{b.spare_laptops} spare · {c['In repair']} in repair"})
    text = "**Laptops by branch**\n\n" + _table(["Branch", "Spare", "Allocated", "Waiting for collection", "In repair"], table)
    return Result(text, "assets", data={"branches": table}, card={"title": "IT assets", "subtitle": "", "facts": facts})


def _branch_contacts(db, p, scope, locs, match, slots, question) -> Result:
    """HR / IT / facilities people and desks at a branch (directory information, like the Teams people card)."""
    want = next((k for k, rx in (("IT", r"\bit\b"), ("HR", r"\bhr\b|payroll"), ("Facilities", r"facilities|admin"),
                                 ("Security", r"security")) if re.search(rx, question, re.I)), None)
    dept_name = {"IT": "IT", "HR": "Human Resources", "Facilities": "Operations"}.get(want or "")
    parts, data = [], {}
    for b in locs[:3]:
        staff = [e for e in db.scalars(select(Employee).where(Employee.location_id == b.id, Employee.is_active.is_(True)))
                 if dept_name and e.department and e.department.name == dept_name]
        lead = None
        if staff:  # the most senior person reachable: the on-site staff's manager if they sit elsewhere
            mgr = staff[0].manager
            lead = mgr if mgr and all(x.id != mgr.id for x in staff) else None
        desks = [c for c in br.contacts(db, b) if not want or c["category"] == want]
        lines = [f"- {e.full_name}, {e.designation} ({e.email})" for e in staff[:8]]
        if lead:
            lines.append(f"- Reports to: {lead.full_name}, {lead.designation} at {lead.location.name} ({lead.email})")
        lines += [f"- {c['name']}: {c['email']}" + (f", {c['phone']}" if c["phone"] else "") + (f" ({c['hours']})" if c["hours"] else "")
                  for c in desks]
        data[b.name] = {"people": [{"name": e.full_name, "designation": e.designation, "email": e.email} for e in staff[:8]],
                        "lead": {"name": lead.full_name, "designation": lead.designation, "email": lead.email} if lead else None, "desks": desks}
        parts.append(f"**{b.name}**" + (f" - {want}" if want else "") + ":\n" + ("\n".join(lines) or "- No one listed"))
    note = ("\n\nThere is no separate IT manager at this branch; on-site IT staff report to the person shown."
            if want == "IT" and any(v["lead"] for v in data.values()) else "")
    return Result("\n\n".join(parts) + note, "branch_contacts", data={"contacts": data})


def _dept_in(db: Session, question: str):
    q = question.lower()
    for d in db.scalars(select(Department)):
        n = d.name.lower()
        if n in q or (n == "engineering" and re.search(r"\bengineers?\b|\bdevelopers?\b", q)) \
                or (n == "human resources" and re.search(r"\bhr\b", q)) or (n == "it" and re.search(r"\bit (team|staff|department)\b", q)):
            return d
    return None
