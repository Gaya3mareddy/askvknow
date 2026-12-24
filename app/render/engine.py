"""Adaptive Response Design Engine.

The answer pipeline (security gateway -> intent -> authorised data / RAG) is unchanged: it still decides *what*
may be said. This engine only decides *how* it is presented. For each intent it picks a template that turns the
already-authorised `data` into a WellB layout (headline, meta line, body, note, follow-ups), in a concise or a
detailed mode. Intents without a template keep the pipeline's own text, wrapped in the same structure.

Templates never fetch data and never add facts: they only rearrange what the pipeline returned, so permissions,
masking and auditing stay exactly where they were.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .style import View, bar, bullets, kv, num, plain, plural, steps, table

try:  # India time for greetings and countdowns (the server runs in UTC)
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    _TZ = None

CONCISE_ROWS = 5

DETAIL_RE = re.compile(r"\b(in detail|detailed|details|full|everything|explain|complete|all of (it|them)|elaborate)\b", re.I)
BRIEF_RE = re.compile(r"\b(brief(ly)?|short|quick(ly)?|tl;?dr|in one line|one[- ]liner|just the)\b", re.I)
MORE_RE = re.compile(r"^\s*(more|show more|tell me more|more (details?|info)|details|expand( that| this)?|full (list|details|answer)|"
                     r"show (all|everything|me everything)|see all|give me more|go on|in detail|"
                     r"explain (this|that|it)( in (more )?detail| more)?)\s*(please|pls)?\s*[.!?]*\s*$", re.I)
REPORT_RE = re.compile(r"\b(summari[sz]e|recap|report|minutes|export|write up)\b.{0,30}\b(this|our|the)\b.{0,12}\b(chat|conversation|discussion)\b|"
                       r"\b(chat|conversation) (report|summary|recap)\b", re.I)


_MODE_WORDS = re.compile(r"\b(please\s+)?(explain|elaborate( on)?|in (full )?detail|detailed|in full|briefly|in brief|"
                         r"quickly|in one line|tl;?dr|short(ly)?)\b[,:]?", re.I)


def strip_mode_words(question: str) -> str:
    q = _MODE_WORDS.sub(" ", question or "")
    return re.sub(r"\s+", " ", re.sub(r"^\W+", "", q)).strip()


def mode_of(question: str) -> str:
    if MORE_RE.match(question or "") or DETAIL_RE.search(question or ""):
        return "detailed"
    if BRIEF_RE.search(question or ""):
        return "concise"
    return "standard"


@dataclass
class Ctx:
    question: str
    mode: str = "standard"            # concise | standard | detailed
    lang: str = "en"
    user: dict = field(default_factory=dict)
    original: str = ""                # the pipeline's own text (fallback / passages)
    now: datetime | None = None

    @property
    def detailed(self) -> bool:
        return self.mode == "detailed"

    @property
    def limit(self) -> int | None:
        return None if self.detailed else (3 if self.mode == "concise" else CONCISE_ROWS)

    @property
    def first(self) -> str:
        return self.user.get("first_name") or "there"

    @property
    def roles(self) -> set[str]:
        return set(self.user.get("roles") or [])

    @property
    def is_manager(self) -> bool:
        return bool(self.user.get("has_reports")) or bool(self.roles & {"admin", "hr", "branch_admin"})

    def clock(self) -> datetime:
        return self.now or (datetime.now(_TZ) if _TZ else datetime.now())


TEMPLATES: dict[str, callable] = {}


def template(*intents: str):
    def deco(fn):
        for i in intents:
            TEMPLATES[i] = fn
        return fn
    return deco


def _take(rows: list, ctx: Ctx) -> tuple[list, bool]:
    lim = ctx.limit
    if lim is None or len(rows) <= lim:
        return rows, False
    return rows[:lim], True


def _days_until(iso: str, ctx: Ctx) -> int | None:
    try:
        return (date.fromisoformat(iso) - ctx.clock().date()).days
    except (TypeError, ValueError):
        return None


def _when(n: int | None) -> str:
    return {None: "", 0: "today", 1: "tomorrow"}.get(n, f"in {n} days" if n and n > 1 else "")


def _pretty_date(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
        return d.strftime("%a %d %b %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return iso or "-"


def _person_meta(p: dict) -> list[str]:
    return [p.get("designation", ""), p.get("department", ""), p.get("office", "")]


def _contact(p: dict) -> str:
    bits = [p.get("email", ""), p.get("work_phone", "") or p.get("phone", "")]
    return " · ".join(b for b in bits if b)


# ----------------------------------------------------------------------------- follow-ups
def follow_ups(intent: str, ctx: Ctx, data: dict) -> list[str]:
    """Context- and role-aware next questions (never more than three)."""
    mgr = ctx.user.get("manager") or ""
    new = ctx.user.get("new_joiner")
    base = {
        "greeting": (["What's on my onboarding checklist?", "Where do I collect my laptop?", "Who is my manager?"] if new
                     else ["Brief me on my day", "How many leaves do I have?", "When is the next holiday?"]),
        "manager": ["Who are my teammates?", "Who is my HR partner?", "What's my employee ID?"],
        "team": ["Who is my manager?", "Who is my HR partner?"],
        "direct_reports": ["Show my pending approvals", "Brief me on my day"],
        "profile": ["Who is my manager?", "When does my probation end?", "Where is my office?"],
        "leave_balance": ["Apply casual leave tomorrow", "Am I eligible for earned leave?", "When is the next holiday?"],
        "leave_eligibility": ["How many leaves do I have?", "What's the leave policy?"],
        "holidays": ["How many leaves do I have?", "Apply casual leave tomorrow"],
        "attendance": ["Can I work from home?", "How many leaves do I have?"],
        "wfh": ["What is the WFH policy?", "Show my attendance"],
        "probation": ["What trainings are due?", "Am I eligible for earned leave?"],
        "laptop": ["IT contacts", "My VPN isn't working"],
        "office": ["Where do I collect my laptop?", "IT contacts"],
        "onboarding": ["Where do I collect my laptop?", "What trainings are due?", "Who is my manager?"],
        "training": ["What's on my onboarding checklist?", "Talk to HR"],
        "contacts": ["My VPN isn't working", "Where is my office?"],
        "department": ["Who is my manager?", "Who are my teammates?"],
        "policy": ["Explain this in detail", "Talk to HR"],
        "benefits": ["Explain this in detail", "Talk to HR"],
        "it_support": ["Explain this in detail", "IT contacts"],
        "approvals": ["Brief me on my day", "Who reports to me?"],
        "my_requests": ["Apply casual leave tomorrow", "How many leaves do I have?"],
        "request_draft": [],
        "request_submitted": ["Show my requests", "How many leaves do I have?"],
        "request_decided": ["Show my pending approvals"],
        "org_stats": ["Attendance today by branch", "Who is on leave today?", "Headcount by branch"],
        "briefing": ["Show my pending approvals", "Show my requests"],
        "escalated": ["Show my requests", "IT contacts"],
        "denied": ["What can you help me with?", "How many leaves do I have?"],
        "restricted": ["What can you help me with?"],
        "help": ["How many leaves do I have?", "Brief me on my day", "What is the WFH policy?"],
        "sensitive_self": ["How many leaves do I have?", "Talk to HR"],
        "out_of_scope": ["How many leaves do I have?", "What is the WFH policy?", "Who is my manager?"],
        "clarify": ["How many leaves do I have?", "What is the WFH policy?", "Where do I collect my laptop?"],
        "directory_lookup": ["Who is my manager?", "Who are my teammates?"],
        "report": [],
    }.get(intent, ["Talk to HR"])
    out = list(base)
    if intent == "manager" and not mgr:
        out = ["Who are my teammates?", "Who is my HR partner?"]
    if intent == "help" and ctx.is_manager:
        out = ["Show my pending approvals", "Who reports to me?", "Brief me on my day"]
    if ctx.is_manager and intent in ("greeting", "leave_balance", "briefing") and "Show my pending approvals" not in out:
        out.insert(0 if intent == "greeting" else len(out), "Show my pending approvals")
    if intent in ("policy", "benefits", "it_support") and ctx.detailed:
        out = [x for x in out if not x.startswith("Explain")]
    asked = (ctx.question or "").strip().lower().rstrip("?")
    return [x for x in dict.fromkeys(out) if x.lower().rstrip("?") != asked][:3]


# ----------------------------------------------------------------------------- templates
@template("greeting")
def _greeting(data: dict, ctx: Ctx) -> View:
    h = ctx.clock().hour
    part = "morning" if h < 12 else "afternoon" if h < 17 else "evening"
    u = ctx.user
    lines = []
    if u.get("new_joiner"):
        lines.append("Welcome to VKnowTech. I'll help you settle in: your checklist, laptop, people and policies.")
    else:
        lines.append(f"I'm WellB. Ask me about your team, leave, holidays, policies or IT help.")
    nudges = data.get("_nudges") or []
    return View(f"Good {part}, {ctx.first}", meta=[u.get("designation", ""), u.get("branch", "")],
                body=[" ".join(lines), bullets(nudges) if nudges else ""])


@template("manager")
def _manager(data: dict, ctx: Ctx) -> View:
    m = data.get("manager")
    if not m:
        return View("There's no reporting manager on your record",
                    body=["If that looks wrong, HR can update it."])
    v = View(f"{m['name']} is your manager", meta=_person_meta(m))
    contact = _contact(m)
    if ctx.detailed:
        v.body.append(kv([("Email", m.get("email")), ("Phone", m.get("work_phone")), ("Team", m.get("team")),
                          ("Office", m.get("office"))]))
    elif contact:
        v.body.append(contact)
    return v


def _people_rows(people: list[dict]) -> list[list]:
    return [[f"**{p['name']}**", p.get("designation", ""), p.get("email", "")] for p in people]


@template("team")
def _team(data: dict, ctx: Ctx) -> View:
    mates = data.get("teammates") or []
    mgr = data.get("manager") or {}
    if not mates:
        return View("I couldn't find teammates on your record")
    shown, more = _take(mates, ctx)
    lead = f"**{mgr['name']}**" + (f" · {mgr.get('designation')}" if mgr.get("designation") else "") if mgr else "Your manager"
    tree = [f"- {lead}", f"    - **You** · {ctx.user.get('designation', '')}".rstrip(" ·")]
    tree += [f"    - {p['name']} · {p.get('designation', '')}" for p in shown]
    if more:
        tree.append(f"    - _and {len(mates) - len(shown)} more_")
    v = View(f"You're one of {len(mates) + 1} in {mgr.get('name', 'your manager').split()[0]}'s team" if mgr
             else f"You have {plural(len(mates), 'teammate')}",
             meta=[ctx.user.get("team", ""), ctx.user.get("department", "")], body=["\n".join(tree)],
             more_available=more)
    if ctx.detailed:
        v.body.append(table(["Name", "Role", "Email"], _people_rows(mates)))
    return v


@template("direct_reports")
def _reports(data: dict, ctx: Ctx) -> View:
    reps = data.get("direct_reports") or []
    if not reps:
        return View("No one reports to you on record")
    shown, more = _take(reps, ctx)
    tree = [f"- **You** · {ctx.user.get('designation', '')}".rstrip(" ·")] + \
           [f"    - {p['name']} · {p.get('designation', '')}" for p in shown]
    if more:
        tree.append(f"    - _and {len(reps) - len(shown)} more_")
    v = View(f"You have {plural(len(reps), 'direct report')}", body=["\n".join(tree)], more_available=more)
    if ctx.detailed:
        v.body.append(table(["Name", "Role", "Email"], _people_rows(reps)))
    return v


@template("profile", "team_profile")
def _profile(data: dict, ctx: Ctx) -> View:
    p = data.get("profile") or {}
    if not p:
        return None
    mine = not p.get("name") or p.get("name") == ctx.user.get("name")
    v = View((f"You're {ctx.user.get('name') or p.get('name', '')}, {p.get('designation', '')}" if mine
              else f"{p['name']}, {p.get('designation', '')}").strip(" ,"),
             meta=[f"ID {p['emp_code']}" if p.get("emp_code") else "", p.get("department", ""), p.get("office", "")])
    rows = [("Employee ID", p.get("emp_code")), ("Joined", _pretty_date(p.get("join_date", "")) if p.get("join_date") else ""),
            ("Employment", p.get("employment_type")), ("Work mode", p.get("work_mode"))]
    if ctx.detailed:
        rows += [("Team", p.get("team")), ("Seat", p.get("seat")), ("Email", p.get("email")), ("Phone", p.get("work_phone")),
                 ("Probation ends", _pretty_date(p["probation_end"]) if p.get("probation_end") else "")]
    v.body.append(kv(rows))
    if mine and p.get("in_probation") and p.get("probation_end"):
        v.note = f"You're on probation until {_pretty_date(p['probation_end'])}."
    return v


@template("leave_balance", "team_leave")
def _leave(data: dict, ctx: Ctx) -> View:
    rows = data.get("leave") or []
    if not rows:
        return View("No leave balance found on your record", body=["HR can check this for you."])
    total = data.get("_usable_total")
    if total is None:
        total = round(sum(r["available"] for r in rows), 1)
    who = data.get("employee")
    year = rows[0].get("year", "")
    head = (f"{who} has {plural(total, 'day')} of leave left" if who else f"You have {plural(total, 'day')} of leave you can use")
    if len(rows) == 1:
        r = rows[0]
        head = (f"{num(r['available'])} of {num(r['entitled'])} {r['type'].lower()} days left" if not who
                else f"{who}: {num(r['available'])} of {num(r['entitled'])} {r['type'].lower()} days left")
    tbl = [[r["type"], f"**{num(r['available'])}** of {num(r['entitled'])}", bar(r["available"], r["entitled"]),
            num(r["used"]) + (f" (+{num(r['pending_approval'])} pending)" if r.get("pending_approval") else "")]
           for r in rows]
    v = View(head, meta=[f"Leave year {year}" if year else "", plural(len(rows), "leave type")],
             body=[table(["Type", "Left", "Balance", "Used"], tbl, align_right=(1, 3))])
    blocked = data.get("_not_usable") or []
    if blocked:
        v.note = "Not usable yet: " + "; ".join(blocked) + "."
    elif not who:
        if total == 0:
            v.note = "You've used all your leave for this year. Talk to your manager before planning time off."
        elif total <= 2:
            v.note = "Running low, so it's worth planning ahead."
        elif total >= 10:
            v.note = "Plenty left. A long weekend might be due."
    return v


@template("leave_eligibility")
def _eligibility(data: dict, ctx: Ctx) -> View:
    rows = data.get("eligibility") or []
    if not rows:
        return None
    ok = [r for r in rows if r["eligible"]]
    if len(rows) == 1:
        r = rows[0]
        head = f"Yes, you're eligible for {r['type'].lower()}" if r["eligible"] else f"Not yet eligible for {r['type'].lower()}"
    else:
        head = f"You're eligible for {len(ok)} of {plural(len(rows), 'leave type')}"
    tbl = [[r["type"], "Eligible" if r["eligible"] else "Not yet",
            ("; ".join(r["why_not"]) if not r["eligible"] else (r.get("notes") or "")),
            f"{r['notice_days']} days" if r.get("notice_days") else "-"] for r in rows]
    v = View(head, body=[table(["Leave", "Status", "Details", "Notice"], tbl)])
    if len(rows) == 1 and rows[0].get("notes") and not rows[0]["eligible"]:
        v.note = rows[0]["notes"]
    return v


@template("holidays")
def _holidays(data: dict, ctx: Ctx) -> View:
    rows = data.get("holidays") or []
    if not rows:
        return View("No more holidays are listed for your office this year")
    nxt = rows[0]
    n = _days_until(nxt["date"], ctx)
    head = f"Next holiday: {nxt['name']}, {_when(n)}" if _when(n) else f"Next holiday: {nxt['name']}"
    v = View(head, meta=[_pretty_date(nxt["date"]), "optional" if nxt.get("optional") else "",
                         ctx.user.get("branch", "")])
    only_next = re.search(r"\bnext\b", ctx.question or "", re.I) and not ctx.detailed
    rest = rows[1:]
    if not only_next and rest:
        shown, more = _take(rest, ctx)
        v.body.append(table(["Date", "Holiday"],
                            [[_pretty_date(h["date"]).rsplit(" ", 1)[0],
                              h["name"] + (" (optional)" if h.get("optional") else "")] for h in shown]))
        v.more_available = more
    elif only_next and rest:
        v.more_available = True
    if n is not None and 0 <= n <= 3:
        v.note = "Almost there." if n else "Enjoy the day off."
    return v


@template("attendance", "team_attendance")
def _attendance(data: dict, ctx: Ctx) -> View:
    a = data.get("attendance") or {}
    summ = a.get("summary") or {}
    days = sum(summ.values())
    who = data.get("employee")
    if not days:
        return View("No attendance recorded yet", meta=[f"Last {a.get('period_days', 30)} days"])
    order = sorted(summ.items(), key=lambda kv_: -kv_[1])
    v = View(f"{who + ': ' if who else ''}{plural(days, 'day')} recorded in the last {a.get('period_days', 30)} days",
             body=[table(["Status", "Days", "Share"], [[k, str(c), bar(c, days)] for k, c in order], align_right=(1,))])
    recent = a.get("recent") or []
    if ctx.detailed and recent:
        v.body.append(table(["Date", "Status", "In", "Out"],
                            [[_pretty_date(r["date"]).rsplit(" ", 1)[0], r["status"], r.get("in") or "-", r.get("out") or "-"]
                             for r in recent[:10]]))
    elif recent:
        v.more_available = True
    return v


@template("wfh")
def _wfh(data: dict, ctx: Ctx) -> View:
    w = data.get("wfh") or {}
    if not w:
        return None
    if w.get("eligible"):
        v = View(f"Yes, up to {plural(w['days_per_week'], 'day')} a week from home", meta=[w.get("work_mode", "")])
        if w.get("notes"):
            v.body.append(w["notes"])
    else:
        v = View("Not yet: WFH isn't open to you right now", meta=[w.get("work_mode", "")],
                 body=[bullets([x[0].upper() + x[1:] for x in w.get("why_not", [])])])
        if w.get("policy_days_per_week"):
            v.note = f"Once eligible, your department allows {plural(w['policy_days_per_week'], 'day')} a week."
    return v


@template("probation")
def _probation(data: dict, ctx: Ctx) -> View:
    end = data.get("probation_end")
    if not end:
        return View("You're not on probation")
    n = _days_until(end, ctx)
    if data.get("in_probation"):
        head = f"Your probation ends {_pretty_date(end)}" + (f" ({_when(n)})" if n and n > 1 else "")
    else:
        head = f"Your probation ended on {_pretty_date(end)}"
    v = View(head)
    passage = _first_passage(ctx.original)
    if passage:
        v.body.append(passage if ctx.detailed else _short(passage))
        v.more_available = not ctx.detailed and len(passage) > len(_short(passage))
    return v


@template("laptop")
def _laptop(data: dict, ctx: Ctx) -> View:
    o = data.get("office") or {}
    lap = data.get("laptop")
    it = (data.get("it_contacts") or [{}])[0]
    if lap and lap.get("status") == "Ready for collection":
        v = View("Your laptop is ready to collect", meta=[lap.get("model", ""), f"Asset {lap.get('asset_tag', '')}"])
    elif lap and lap.get("status") == "In repair":
        v = View("Your laptop is with IT for repair", meta=[lap.get("model", ""), f"Asset {lap.get('asset_tag', '')}"])
    elif lap:
        v = View(f"You have a {lap.get('model', 'company laptop')}",
                 meta=[f"Asset {lap.get('asset_tag', '')}", f"issued {_pretty_date(lap.get('allocated_on', ''))}"])
    else:
        v = View("Collect your laptop at the IT asset desk", meta=[o.get("office", "")])
    where = (lap or {}).get("collection_point") or o.get("laptop_collection_point")
    hours = (lap or {}).get("collection_hours") or o.get("laptop_collection_hours")
    v.body.append(kv([("Where", where), ("Hours", hours), ("Office", (lap or {}).get("office") or o.get("office"))]))
    if not lap or lap.get("status") == "Ready for collection":
        v.note = "Bring your offer letter or employee ID. IT will set up MFA with you."
    if ctx.detailed and it:
        v.body.append(f"**IT Service Desk:** {_contact(it)}" + (f" ({it.get('hours')})" if it.get("hours") else ""))
    return v


@template("office")
def _office(data: dict, ctx: Ctx) -> View:
    o = data.get("office") or {}
    if not o:
        return None
    v = View(f"Your office is {o.get('office', '')}", meta=[o.get("city", ""), o.get("working_hours", "")],
             body=[kv([("Address", o.get("address")), ("Reception", o.get("reception")), ("IT desk", o.get("it_desk"))])])
    if ctx.detailed and o.get("facilities"):
        v.body.append(f"**Facilities:** {o['facilities']}")
    elif o.get("facilities"):
        v.more_available = True
    return v


@template("onboarding")
def _onboarding(data: dict, ctx: Ctx) -> View:
    tasks = data.get("tasks") or []
    if not tasks:
        return None
    done = [t for t in tasks if t["status"] == "Done"]
    pending = [t for t in tasks if t["status"] != "Done"]
    v = View(f"{len(done)} of {len(tasks)} onboarding steps done" if pending else "Onboarding complete",
             meta=[bar(len(done), len(tasks), 10) + f" {round(100 * len(done) / len(tasks))}%"])
    if pending:
        nx = pending[0]
        v.body.append(f"**Up next:** {nx['title']} ({nx['owner']}, day {nx['day']}). {nx.get('details', '')}".strip())
    timeline = tasks if ctx.detailed else (pending[1:CONCISE_ROWS + 1] if pending else [])
    if timeline:
        v.body.append(table(["Day", "Step", "Owner", "Status"],
                            [[f"Day {t['day']}", t["title"], t["owner"], t["status"]] for t in timeline]))
    v.more_available = not ctx.detailed and len(tasks) > len(timeline) + (1 if pending else 0)
    if not pending:
        v.note = "Nice work. You've finished every onboarding step."
    return v


@template("training")
def _training(data: dict, ctx: Ctx) -> View:
    tr = data.get("trainings") or []
    if not tr:
        return View("No trainings are assigned to you")
    open_ = [x for x in tr if x["status"] != "Completed"]
    overdue = [x for x in open_ if x.get("due") and (_days_until(x["due"], ctx) or 0) < 0]
    head = (f"{plural(len(open_), 'training')} to finish" if open_ else "All trainings completed")
    shown, more = _take(tr, ctx)
    v = View(head, meta=[f"{len(overdue)} overdue" if overdue else "", f"{len(tr) - len(open_)} completed"],
             body=[table(["Course", "Due", "Status"],
                         [[x["course"], _pretty_date(x["due"]).rsplit(" ", 1)[0] if x.get("due") else "-",
                           x["status"] + (" · required" if x.get("mandatory") else "")] for x in shown])],
             more_available=more)
    v.note = f"{overdue[0]['course']} is past its due date." if overdue else ""
    return v


@template("contacts")
def _contacts(data: dict, ctx: Ctx) -> View:
    cs = data.get("contacts") or []
    if not cs:
        return None
    if len(cs) == 1:
        c = cs[0]
        return View(f"{c['category']}: {c['name']}", meta=[c.get("hours", "")],
                    body=[kv([("Email", c.get("email")), ("Phone", c.get("phone"))])])
    return View(f"{plural(len(cs), 'contact')} for your office",
                body=[table(["Team", "Contact", "Email", "Hours"],
                            [[c["category"], c["name"], c.get("email", ""), c.get("hours", "")] for c in cs])])


@template("department")
def _department(data: dict, ctx: Ctx) -> View:
    if not data.get("department"):
        return None
    v = View(f"You're in {data['department']}")
    pairs = []
    if data.get("head"):
        pairs.append(("Department head", f"{data['head']['name']} ({data['head'].get('email', '')})"))
    if data.get("hr_partner"):
        pairs.append(("HR partner", f"{data['hr_partner']['name']} ({data['hr_partner'].get('email', '')})"))
    v.body.append(kv(pairs))
    return v


@template("directory_lookup")
def _directory(data: dict, ctx: Ctx) -> View:
    e = data.get("employee") or {}
    if not e:
        return None
    v = View(f"{e['name']} is {e.get('designation', '')}".strip(), meta=[e.get("department", ""), e.get("office", "")],
             body=[_contact(e)])
    if data.get("manager"):
        v.body.append(f"Reports to **{data['manager']['name']}** · {data['manager'].get('designation', '')}".rstrip(" ·"))
    return v


@template("team_laptop")
def _team_laptop(data: dict, ctx: Ctx) -> View:
    lap = data.get("laptop")
    who = data.get("employee", "")
    if not lap:
        return View(f"No current laptop is recorded for {who}")
    return View(f"{who} has a {lap.get('model', 'laptop')}",
                meta=[f"Asset {lap.get('asset_tag', '')}", lap.get("status", ""), f"since {_pretty_date(lap.get('allocated_on', ''))}"])


# requests & approvals ---------------------------------------------------------------
def _dates(r: dict) -> str:
    if not r.get("start"):
        return "-"
    s, e = _pretty_date(r["start"]).rsplit(" ", 1)[0], _pretty_date(r.get("end") or r["start"]).rsplit(" ", 1)[0]
    return s if s == e else f"{s} – {e}"


@template("approvals")
def _approvals(data: dict, ctx: Ctx) -> View:
    rows = data.get("approvals") or []
    if not rows:
        return View("All clear: nothing is waiting for your approval")
    shown, more = _take(rows, ctx)
    v = View(f"{plural(len(rows), 'request')} waiting for your approval",
             body=[table(["Request", "Employee", "Type", "Dates"],
                         [[f"**{r['ref']}**", r["employee"], f"{r['type']} ({plural(r['days'], 'day')})", _dates(r)]
                          for r in shown])],
             note=f"Reply **approve {shown[0]['ref']}** or **reject {shown[0]['ref']}**.", more_available=more)
    return v


@template("my_requests")
def _my_requests(data: dict, ctx: Ctx) -> View:
    rows = data.get("requests") or []
    if not rows:
        return View("You have no requests yet")
    open_ = [r for r in rows if r["status"] in ("Draft", "Pending", "Open")]
    shown, more = _take(rows, ctx)
    return View(f"{plural(len(open_), 'open request')} of {len(rows)}" if open_ else f"{plural(len(rows), 'request')}, all closed",
                body=[table(["Request", "Type", "Dates", "Status"],
                            [[f"**{r['ref']}**", r["type"], _dates(r), r["status"]] for r in shown])],
                more_available=more)


@template("request_draft")
def _draft(data: dict, ctx: Ctx) -> View:
    r = data.get("request") or {}
    if not r:
        return None
    if r.get("kind") == "it_ticket":
        body = kv([("Ticket", r.get("ref")), ("Issue", r.get("reason"))])
        head = "Ready to raise this IT ticket"
    else:
        body = kv([("Leave", r.get("type")), ("Dates", _dates(r)), ("Working days", num(r.get("days", 0))),
                   ("Approver", r.get("approver")), ("Draft", r.get("ref"))])
        head = f"Ready to apply for {r.get('type', 'leave').lower()}"
    return View(head, meta=["Not submitted yet"], body=[body],
                note="Reply **confirm** to submit or **cancel** to discard it.")


@template("request_submitted", "request_decided")
def _request_status(data: dict, ctx: Ctx) -> View:
    r = data.get("request") or {}
    if not r:
        return None
    if r.get("kind") == "it_ticket":
        return View(f"IT ticket {r['ref']} submitted", body=["The IT service desk will contact you."])
    status = r.get("status", "")
    head = (f"{r['ref']} is now {status.lower()}" if status in ("Approved", "Rejected")
            else f"Submitted {r['ref']}: pending with {r.get('approver', 'your approver')}")
    return View(head, meta=[r.get("type", ""), _dates(r), plural(r.get("days", 0), "day")],
                body=[f"For **{r['employee']}**." if status in ("Approved", "Rejected") and r.get("employee") else ""])


# security outcomes -------------------------------------------------------------------
@template("denied", "restricted", "sensitive_self", "blocked")
def _protected(data: dict, ctx: Ctx) -> View:
    heads = {"sensitive_self": "I keep salary, bank and ID details out of chat",
             "blocked": "I can't help with that request"}
    v = View(heads.get(data.get("_intent"), "That information is protected"), body=[ctx.original])
    if data.get("_intent") in ("denied", "restricted"):
        v.note = "Access comes from your Microsoft sign-in and role, not from what's typed in chat."
    return v


@template("help")
def _help(data: dict, ctx: Ctx) -> View:
    rows = [["You and your team", "Manager, teammates, profile, HR partner"],
            ["Time off", "Leave balance and eligibility, holidays, applying for leave"],
            ["Working", "WFH rules, attendance, office and facilities"],
            ["Policies", "Answers from company policy documents"],
            ["IT help", "Laptop collection, VPN and access issues, IT tickets"],
            ["Getting started", "Onboarding checklist and trainings"]]
    if ctx.is_manager:
        rows.insert(1, ["For managers", "Approvals, direct reports, daily briefing"])
    if ctx.roles & {"admin", "hr", "branch_admin"}:
        rows.append(["Branch analytics", "Headcount, attendance and leave by branch"])
    return View(f"Here's what I can do for you, {ctx.first}", body=[table(["Area", "Ask me about"], rows)],
                note="Add **in detail** to any question for the full answer, or **briefly** for a one-liner.")


@template("out_of_scope")
def _out_of_scope(data: dict, ctx: Ctx) -> View:
    return View("That's outside what I cover", body=["I help with work topics: your team, leave, holidays, WFH, "
                                                      "policies, IT help and onboarding."])


@template("escalated")
def _escalated(data: dict, ctx: Ctx) -> View:
    esc = data.get("_escalation") or {}
    head = f"I've passed this to {esc.get('queue', 'HR')}" + (f": ticket {esc['ticket']}" if esc.get("ticket") else "")
    return View(head, body=[ctx.original])


# knowledge (RAG) --------------------------------------------------------------------
_FROM = re.compile(r"^(?:Also from|From) \*\*[^*\n]+\*\*(?: - [^\n]*)?:\s*$", re.M)


def _first_passage(text: str) -> str:
    parts = [p.strip() for p in re.split(r"\n\s*\n", _FROM.sub("", text or "")) if p.strip()]
    parts = [p for p in parts if not p.startswith("Related:")]
    return parts[0] if parts else ""


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", text.strip()) if s.strip()]


def _short(text: str, limit: int = 320) -> str:
    out = ""
    for s in _sentences(text):
        if out and len(out) + len(s) > limit:
            break
        out = (out + " " + s).strip()
    return out or text[:limit]


@template("policy", "benefits")
def _policy(data: dict, ctx: Ctx) -> View:
    ex = data.get("excerpts") or []
    if not ex:
        return None
    top = ex[0]
    llm_text = ctx.original and not ctx.original.lstrip().startswith("From **")
    passage = ctx.original.strip() if llm_text else top["text"].strip()
    sec = top.get("section") or ""
    v = View(top["title"] + (f": {sec}" if sec and sec.lower() not in top["title"].lower() else ""))
    if ctx.detailed or llm_text:
        v.body.append(passage)
        if not llm_text:
            others = [e for e in ex[1:] if e["text"].strip() and e["text"].strip() != passage][:2]
            for e in others:
                v.body.append(f"**{e['title']}: {e.get('section', '')}**".replace(": **", "**") + "\n\n" + e["text"].strip())
    else:
        short = _short(passage, 260 if ctx.mode == "concise" else 360)
        v.body.append(short)
        v.more_available = len(short) < len(passage) or len(ex) > 1
    return v


@template("it_support")
def _it(data: dict, ctx: Ctx) -> View:
    ex = data.get("excerpts") or []
    if not ex:
        return None
    top = ex[0]
    llm_text = ctx.original and not ctx.original.lstrip().startswith("From **")
    v = View(f"Let's fix it: {top.get('section') or top['title']}")
    if llm_text:
        v.body.append(ctx.original.strip())
    else:
        sents = _sentences(top["text"])
        v.body.append(steps(sents if ctx.detailed or len(sents) <= 6 else sents[:6]))
        v.more_available = not ctx.detailed and (len(sents) > 6 or len(ex) > 1)
        if ctx.detailed:
            for e in ex[1:3]:
                v.body.append(f"**{e.get('section') or e['title']}:** {e['text'].strip()}")
    it = (data.get("it_contacts") or [{}])[0]
    if it:
        v.note = f"Still stuck? **{it.get('name', 'IT Service Desk')}**: {_contact(it)}" + \
                 (f" ({it['hours']})" if it.get("hours") else "") + ". Or say **raise an IT ticket:** and describe the problem."
    return v


# analytics & briefing -----------------------------------------------------------------
@template("org_stats")
def _org(data: dict, ctx: Ctx) -> View:
    by = data.get("by_branch")
    total = data.get("total")
    if isinstance(by, dict) and by and isinstance(total, (int, float)) and "date" not in data and len(by) > 1:
        top = max(by.values()) or 1
        rows = sorted(by.items(), key=lambda kv_: -kv_[1])
        shown, more = _take(rows, ctx) if not ctx.detailed else (rows, False)
        return View(f"{plural(total, 'employee')} across {plural(len(by), 'branch', 'branches')}",
                    meta=[data.get("department") or "", f"scope: {data.get('scope')}" if data.get("scope") else ""],
                    body=[table(["Branch", "Employees", "Share"], [[b, str(n), bar(n, top)] for b, n in shown],
                                align_right=(1,))], more_available=more)
    return None  # analytics already returns well-formed tables for the other metrics


@template("briefing")
def _briefing(data: dict, ctx: Ctx) -> View:
    lines = [l[2:] for l in (ctx.original or "").splitlines() if l.startswith("- ")]
    h = ctx.clock().hour
    part = "morning" if h < 12 else "afternoon" if h < 17 else "evening"
    rows = []
    for l in lines:
        k, _, rest = l.partition(":")
        rows.append([k.strip(), rest.strip() or "-"] if rest else ["Update", l])
    return View(f"Good {part}, {ctx.first}. Here's your day", meta=[ctx.clock().strftime("%A %d %B").replace(" 0", " ")],
                body=[table(["Item", "Today"], rows) if rows else ctx.original])


@template("report")
def _report(data: dict, ctx: Ctx) -> View:
    turns = data.get("turns") or []
    if not turns:
        return View("There's nothing to summarise yet", body=["Ask me a few questions first, then say **summarise this chat**."])
    v = View("Conversation report", meta=[ctx.user.get("name", ""), ctx.clock().strftime("%d %b %Y"), plural(len(turns), "question")],
             body=[table(["#", "You asked", "WellB answered"], [[str(i), t["q"], t["a"] or "-"] for i, t in enumerate(turns, 1)])])
    topics = sorted({t["topic"] for t in turns if t.get("topic")})
    if topics:
        v.body.append("**Topics covered:** " + ", ".join(topics))
    v.note = "To save it, open **⋯** under this message and choose **Export to**."
    return v


# ----------------------------------------------------------------------------- engine
NO_TEMPLATE_WRAP = {"ack", "request_cancelled", "request_invalid", "clarify"}


def render(intent: str, data: dict, ctx: Ctx, *, escalation: dict | None = None, blocked: bool = False) -> tuple[str, list[str]]:
    """Return (markdown, follow_ups) for an answer. Falls back to the pipeline's text if a template can't apply."""
    d = dict(data or {})
    d["_intent"] = intent
    if escalation:
        d["_escalation"] = escalation
    fn = TEMPLATES.get(intent)
    view = None
    if fn and ctx.lang == "en":
        try:
            view = fn(d, ctx)
        except (KeyError, TypeError, ValueError, IndexError):
            view = None  # never let presentation break an answer
    fups = follow_ups(intent, ctx, d)
    if view is None:
        if intent in NO_TEMPLATE_WRAP or ctx.lang != "en":
            return ctx.original, fups
        text = ctx.original.rstrip()
        if fups:
            text += "\n\n_Try next:_ " + " · ".join(fups)
        return text, fups
    view.follow_ups = fups
    return view.markdown(), fups


__all__ = ["Ctx", "render", "mode_of", "strip_mode_words", "MORE_RE", "REPORT_RE", "TEMPLATES", "plain"]
