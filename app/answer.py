"""Answer engine: gateway checks -> intent -> authorised data -> cited answer.

Pipeline for each question (all enforcement happens in code, before data access):
  1. prompt-injection check            -> block + audit
  2. restricted-topic check (role-aware) -> block / escalate + audit
  3. other-employee detection          -> rbac.authorize() per resource, sensitive fields always refused
  4. intent routing (with follow-up memory per conversation)
  5. data from HR service / Graph / permission-trimmed knowledge base, with citations
  6. output scrubbing (PII masking except directory data the caller may see) + audit
"""
from __future__ import annotations

import json
import re
import secrets
import uuid
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, graph, hr_service as hr, knowledge, llm
from .auth import Principal
from .config import get_settings
from .gateway import (SENSITIVE_FIELD_TERMS, TEAM_DATA_TERMS, detect_injection, detect_pii, mask_pii,
                      match_restricted, scrub_payload)
from .i18n import detect_language, t
from .models import ConversationTurn, Employee, Escalation, RestrictedTopic
from .rbac import authorize


@dataclass
class Answer:
    answer: str
    intent: str
    language: str
    conversation_id: str
    citations: list[dict] = field(default_factory=list)
    data: dict = field(default_factory=dict)
    escalation: dict | None = None
    blocked: bool = False
    suggestions: list[str] = field(default_factory=list)
    correlation_id: str = ""
    dataset: str = ""  # "SYNTHETIC TEST DATA - ..." while the demo dataset is loaded

    def to_dict(self) -> dict:
        from . import cards
        d = self.__dict__.copy()
        d["card"] = cards.build(self.intent, self.data, citations=self.citations, escalation=self.escalation,
                                blocked=self.blocked)
        return scrub_payload(d)


# ----------------------------------------------------------------------------- intents
INTENTS: list[tuple[str, re.Pattern]] = [
    ("escalate", re.compile(r"\b(talk|speak|chat) to (an? )?(hr|human|person|someone|it)\b|\braise (a |an )?(ticket|request|case)\b|\bescalate\b", re.I)),
    ("direct_reports", re.compile(r"\b(my (direct )?reports|direct reports|who reports to me|my reportees)\b", re.I)),
    ("manager", re.compile(r"\b(manager|boss|supervisor|reporting to|report to|reports? to)\b|मैनेजर|प्रबंधक|మేనేజర్", re.I)),
    ("team", re.compile(r"\b(team ?mates?|team members?|my team|colleagues|peers|co-?workers)\b|टीम|సహోద్యోగ|టీమ్", re.I)),
    ("laptop", re.compile(r"\b(laptop|machine|device|asset)s?\b.{0,30}\b(collect|pick|get|receive|where)|\b(collect|pick up|get)\b.{0,20}\blaptop|\b(my|assigned|which|what) (laptop|asset)s?\b|\basset tag\b|लैपटॉप|ల్యాప్‌టాప్", re.I)),
    ("policy", re.compile(r"\b(unused|carry|carried|lapse|lapses|encash\w*|next year|notice period|how much notice|notice do i|rules? for|allowed to|what happens if|budget|sponsor\w*|reimburs\w*|retakes?|exam fee|referrals?|refer a)\b|\b(polic(y|ies)|carry forward|carried forward|encash\w*|how (do|can|should) i apply|how to apply|procedure|process for|rules? (for|on|about))\b|नीति|పాలసీ", re.I)),
    ("leave_eligibility", re.compile(r"\b(eligib\w*|entitled|can i (take|apply|avail))\b.{0,40}\b(leave|maternity|paternity|sabbatical)|\b(maternity|paternity|bereavement|sabbatical)\b", re.I)),
    ("leave_balance", re.compile(r"\b(leaves|leave balance|time off|pto|days off)\b|\b(how many|my|remaining|available|pending)\b.{0,25}\bleave\b|\bleave\b.{0,15}\b(balance|left|remaining|available|do i have)\b|छुट्टी|छुट्टियां|అవకాశ|సెలవ", re.I)),
    ("holidays", re.compile(r"\b(holidays?|festival|public holiday|bank holiday|holiday list|holiday calendar)\b|त्योहार|अवकाश सूची|పండుగ", re.I)),
    ("attendance", re.compile(r"\b(attendance|check[- ]?ins?|punch(ed)?|absent|present days)\b|हाजिरी|హాజరు", re.I)),
    ("wfh", re.compile(r"\b(wfh|work from home|working from home|remote work|hybrid)\b|घर से काम|ఇంటి నుండి", re.I)),
    ("probation", re.compile(r"\b(probation|confirmation)\b|परिवीक्षा|ప్రొబేషన్", re.I)),
    ("training", re.compile(r"\b(trainings?|courses?|learning|lms|certifications?|mandatory modules?)\b|प्रशिक्षण|శిక్షణ", re.I)),
    ("onboarding", re.compile(r"\b(onboarding|first (day|week)|joining formalities|induction|new joiner|checklist)\b", re.I)),
    ("office", re.compile(r"\b(office (location|address)|where is (the |my )?office|which office|office address|reception|parking)\b|ऑफिस|ఆఫీస్", re.I)),
    ("department", re.compile(r"\b(department|dept|hr partner|hrbp|business partner|department head)\b|विभाग|విభాగ", re.I)),
    ("profile", re.compile(r"\b(designation|job title|my (role|title|position)|employee (id|code|number)|emp code|joining date|date of joining|employment type)\b", re.I)),
    ("it_support", re.compile(r"\b(vpn|wi-?fi|password reset|reset (my )?password|mfa|authenticator|outlook|printer|software|install|it support|it help|helpdesk|access request)\b", re.I)),
    ("contacts", re.compile(r"\b(contacts?|who (do|should) i (contact|reach|call|email)|payroll team|posh|facilities|security desk|emergency)\b", re.I)),
    ("benefits", re.compile(r"\b(benefits?|insurance|medical cover|health cover|reimbursement|allowance|gym|meal|cab|transport|referral bonus)\b", re.I)),
    ("greeting", re.compile(r"^\s*(hi|hello|hey|good (morning|afternoon|evening)|namaste|नमस्ते|నమస్తే)\b[\s!.?]*$", re.I)),
]

LEAVE_TYPES = {"CL": r"casual", "SL": r"sick|medical leave", "EL": r"earned|privilege|annual",
               "ML": r"maternity", "PL": r"paternity", "CO": r"comp(ensatory)?[- ]?off", "BL": r"bereavement"}
# Company programme words that contain "bonus"/"pay" but are policy questions, not personal pay data
_POLICY_MONEY = re.compile(r"\breferr\w*\b.{0,30}\bbonus\b|\bbonus\b.{0,30}\breferr\w*\b", re.I)


def _sensitive(question: str) -> bool:
    return bool(SENSITIVE_FIELD_TERMS.search(_POLICY_MONEY.sub(" ", question)))


FOLLOW_UP = re.compile(r"^\s*(and|what about|how about|also|then|aur|और|మరి)\b", re.I)


def classify(question: str) -> str | None:
    for name, pat in INTENTS:
        if pat.search(question):
            return name
    return None


def leave_type_in(q: str) -> str | None:
    for code, pat in LEAVE_TYPES.items():
        if re.search(rf"\b({pat})\b", q, re.I):
            return code
    return None


# ----------------------------------------------------------------------------- helpers
def _first(name: str) -> str:
    return name.split()[0] if name else ""


def _mentioned_employees(db: Session, question: str, me: Employee) -> list[Employee]:
    q = question.lower()
    found = []
    for e in db.scalars(select(Employee).where(Employee.is_active.is_(True))):
        if e.id == me.id:
            continue
        full = e.full_name.lower()
        first = _first(full)
        if full in q or (len(first) >= 4 and re.search(rf"\b{re.escape(first)}('s|s')?\b", q)):
            found.append(e)
    return found


def _allow_lists(*cards) -> tuple[set[str], set[str]]:
    emails, phones = set(), set()

    def walk(o):
        if isinstance(o, dict):
            if o.get("email"):
                emails.add(o["email"])
            for key in ("work_phone", "phone"):
                if o.get(key):
                    phones.add(o[key])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for c in cards:
        walk(c)
    return emails, phones


def _n(x) -> str:
    return f"{x:g}" if isinstance(x, (int, float)) else str(x)


def leave_lines(rows: list[dict], lang: str) -> str:
    return "\n".join(t("leave_line", lang, **{k: _n(v) for k, v in r.items()}) for r in rows)


def _card_line(c: dict) -> str:
    return f"- **{c['name']}**, {c['designation']} ({c['email']})"


def _notify(webhook: str, ticket: str, queue: str, who: str, text: str) -> bool:
    if not webhook:
        return False
    card = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
        "type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [{"type": "TextBlock", "weight": "Bolder", "text": f"AskVKnow escalation {ticket} ({queue})"},
                 {"type": "TextBlock", "wrap": True, "text": f"From: {who}"},
                 {"type": "TextBlock", "wrap": True, "text": text}]}}]}
    try:
        return httpx.post(webhook, json=card, timeout=10).status_code < 300
    except httpx.HTTPError:
        return False


def create_escalation(db: Session, p: Principal, question: str, queue: str) -> Escalation:
    s = get_settings()
    masked, _ = mask_pii(question)
    esc = Escalation(ticket=f"{queue}-{secrets.token_hex(3).upper()}", employee_id=p.employee.id, queue=queue,
                     question=masked)
    db.add(esc)
    db.commit()
    hook = s.hr_escalation_webhook if queue == "HR" else s.it_escalation_webhook
    esc.notified = _notify(hook, esc.ticket, queue, f"{p.employee.full_name} <{p.employee.email}>", masked)
    db.commit()
    audit.record(db, action="escalation.create", decision="allow", principal=p, resource=esc.ticket,
                 detail={"queue": queue, "notified": esc.notified})
    return esc


def _queue_contact(db: Session, me: Employee, queue: str) -> str:
    cs = hr.get_contacts(db, me, queue)
    return cs[0]["email"] if cs else "your HR team"


# ----------------------------------------------------------------------------- main entry
def ask(db: Session, p: Principal, question: str, conversation_id: str | None = None,
        locale: str | None = None) -> Answer:
    s = get_settings()
    me: Employee = p.employee
    corr = uuid.uuid4().hex[:16]
    lang = detect_language(question, locale)
    conv = conversation_id or uuid.uuid4().hex
    masked_q, pii_kinds = mask_pii(question)
    base = dict(language=lang, conversation_id=conv, correlation_id=corr)

    def finish(ans: Answer, decision: str = "allow", reason: str = "", resource: str = "") -> Answer:
        ans.dataset = hr.dataset_label(db)
        allow_e, allow_p = _allow_lists(ans.data, {"email": me.email})
        ans.answer, leaked = mask_pii(ans.answer, allow_e, allow_p)
        ans.data = json.loads(mask_pii(json.dumps(ans.data, ensure_ascii=False), allow_e, allow_p)[0])
        if pii_kinds and not ans.blocked:
            ans.answer += ("\n\n_Note: your message contained sensitive details (" + ", ".join(pii_kinds) +
                           "). I've masked them in our records - please avoid sharing them in chat._")
        db.add(ConversationTurn(conversation_id=conv, employee_id=me.id, question=masked_q, intent=ans.intent,
                                slots=json.dumps(ans.data.get("_slots", {}))))
        ans.data.pop("_slots", None)
        db.commit()
        audit.record(db, action="askvknow.ask", decision=decision, principal=p, resource=resource or ans.intent,
                     reason=reason, correlation_id=corr,
                     detail={"question": masked_q, "intent": ans.intent, "citations": [c["title"] for c in ans.citations],
                             "input_pii": pii_kinds, "output_masked": leaked})
        return ans

    # 1. prompt injection -----------------------------------------------------------
    verdict = detect_injection(question)
    if verdict.blocked(s.injection_block_threshold):
        return finish(Answer(t("blocked_injection", lang), "blocked", blocked=True, **base),
                      "block", "prompt-injection: " + ",".join(verdict.reasons), "gateway.injection")

    # 2. restricted topics ------------------------------------------------------------
    topics = db.scalars(select(RestrictedTopic)).all()
    hit = match_restricted(question, topics, p.roles)
    if hit:
        ans = Answer(hit.message, "restricted", blocked=True, **base)
        if hit.action.startswith("escalate"):
            queue = "IT" if hit.action == "escalate_it" else "HR"
            esc = create_escalation(db, p, question, queue)
            ans.escalation = {"ticket": esc.ticket, "queue": queue}
            ans.answer += f" (Ticket {esc.ticket} raised with {queue}.)"
        return finish(ans, "block", f"restricted topic: {hit.name}", "gateway.restricted_topic")

    # 3. questions about other employees ----------------------------------------------
    others = _mentioned_employees(db, question, me)
    if others:
        target = others[0]
        if SENSITIVE_FIELD_TERMS.search(question):  # strict for other people, even "referral bonus"
            return finish(Answer(t("denied_other", lang, what="personal or compensation details"), "denied",
                                 blocked=True, **base), "deny", "sensitive field about another employee",
                          f"employee:{target.emp_code}")
        if re.search(r"\b(laptops?|asset tags?|assets?)\b", question, re.I):
            d = authorize(db, p, "employee.assets", target)
            if not d.allowed:
                return finish(Answer("I can't share another employee's laptop or asset details. If you need them for "
                                     "work, the IT service desk can help.", "denied", blocked=True, **base),
                              "deny", d.reason, f"employee.assets:{target.emp_code}")
            lap = hr.get_laptop(db, p, target)
            txt = (f"**{target.full_name}** ({target.emp_code}) has a **{lap['model']}**, asset tag {lap['asset_tag']}, "
                   f"status: {lap['status']} (since {lap['allocated_on']})." if lap
                   else f"No current laptop is recorded for **{target.full_name}**.")
            return finish(Answer(txt, "team_laptop", data={"employee": target.full_name, "laptop": lap},
                                 citations=[{"id": 1, "title": "IT asset register", "section": "Laptop allocations",
                                             "uri": "it://assets/" + target.emp_code, "classification": "internal"}],
                                 **base), reason=d.reason, resource=f"employee.assets:{target.emp_code}")
        if TEAM_DATA_TERMS.search(question):
            resource = ("employee.attendance" if re.search(r"attendance|absent", question, re.I)
                        else "employee.leave" if re.search(r"leave", question, re.I) else "employee.profile")
            d = authorize(db, p, resource, target)
            if not d.allowed:
                return finish(Answer(t("denied_other", lang, what="leave, attendance or employment details"),
                                     "denied", blocked=True, **base), "deny", d.reason, f"{resource}:{target.emp_code}")
            if resource == "employee.leave":
                rows = hr.get_leave_balance(db, p, target)
                lines = leave_lines(rows, lang)
                return finish(Answer(f"Leave balance for **{target.full_name}** ({'your direct report' if target.manager_id == me.id else 'HR access'}):\n{lines}",
                                     "team_leave", data={"employee": target.full_name, "leave": rows},
                                     citations=[{"id": 1, "title": "HR data service", "section": "Leave balances",
                                                 "uri": "hr://employee/" + target.emp_code, "classification": "internal"}],
                                     **base),
                              reason=d.reason, resource=f"{resource}:{target.emp_code}")
            if resource == "employee.attendance":
                att = hr.get_attendance(db, p, target)
                return finish(Answer(f"Attendance for **{target.full_name}** (last {att['period_days']} days): " +
                                     ", ".join(f"{k}: {v}" for k, v in att["summary"].items()), "team_attendance",
                                     data={"employee": target.full_name, "attendance": att}, **base),
                              reason=d.reason, resource=f"{resource}:{target.emp_code}")
            prof = hr.get_profile(db, p, target)
            return finish(Answer(f"**{target.full_name}**: joined {prof.get('join_date')}, probation ends "
                                 f"{prof.get('probation_end') or 'n/a'}.", "team_profile", data={"profile": prof}, **base),
                          reason=d.reason)
        # directory-level info (like the Teams people card) is allowed for everyone
        card = hr.get_profile(db, p, target) if authorize(db, p, "employee.profile", target).allowed \
            else hr.directory_card(target)
        mgr = hr.directory_card(target.manager)
        txt = (f"**{card['name']}** is {card['designation']} in {card['department']}, based at {card['office']}. "
               f"Email: {card['email']}." + (f" Reports to {mgr['name']}." if mgr else ""))
        return finish(Answer(txt, "directory_lookup", data={"employee": card, "manager": mgr,
                                                             "source": "Employee directory"}, **base))

    # own sensitive data -> never served by the bot; point to the system of record
    if _sensitive(question) and re.search(r"\b(my|mine|i)\b|मेरा|मेरी|నా", question, re.I):
        contact = _queue_contact(db, me, "Payroll") if re.search(r"salar|ctc|pay|bonus|bank|pan|वेतन|సైల|జీతం", question, re.I) \
            else _queue_contact(db, me, "HR")
        return finish(Answer("For your security I don't show salary, bank, tax-ID or other personal records in chat. "
                             f"Please use the HR self-service portal (payslips and tax documents) or contact {contact}.",
                             "sensitive_self", **base), reason="self sensitive data redirected")

    # 4. intent (+ follow-up) ---------------------------------------------------------------
    intent = classify(question)
    slots: dict = {}
    if intent is None or FOLLOW_UP.match(question):
        last = db.scalar(select(ConversationTurn).where(ConversationTurn.conversation_id == conv,
                                                         ConversationTurn.employee_id == me.id)
                         .order_by(ConversationTurn.id.desc()).limit(1))
        if last and last.intent not in ("blocked", "restricted", "denied", "escalated", "sensitive_self"):
            intent = intent or last.intent
            if intent == last.intent:
                slots = json.loads(last.slots or "{}")
    if intent == "leave_balance" or intent == "leave_eligibility":
        lt = leave_type_in(question)
        if lt:
            slots["leave_type"] = lt
    intent = intent or "policy"

    # 5. execute --------------------------------------------------------------------------
    try:
        ans = _execute(db, p, me, intent, question, lang, slots, base)
    except hr.AccessDenied as exc:
        return finish(Answer("You don't have access to that information.", "denied", blocked=True, **base),
                      "deny", exc.reason, exc.resource)
    ans.data["_slots"] = slots
    return finish(ans)


def _graph_or_hr(p: Principal, db: Session, me: Employee) -> dict | None:
    if not graph.enabled():
        return None
    try:
        return graph.me_bundle(p.raw_token)
    except graph.GraphUnavailable:
        return None


def _execute(db: Session, p: Principal, me: Employee, intent: str, question: str, lang: str, slots: dict,
             base: dict) -> Answer:
    first = _first(me.full_name)
    hr_src = {"title": "HR data service", "section": "", "uri": "hr://employee/me", "classification": "internal"}

    if intent == "greeting":
        return Answer(t("greeting", lang, first=first), intent, suggestions=[
            "Who is my manager?", "How many leaves do I have?", "Where do I collect my laptop?"], **base)

    if intent in ("manager", "team", "direct_reports"):
        g = _graph_or_hr(p, db, me)
        src = dict(hr_src, title=g["source"] if g else "HR data service (directory)")
        if intent == "manager":
            mgr = (g or {}).get("manager") if g else hr.get_manager(db, p, me)
            txt = t("manager", lang, **mgr) if mgr else t("no_manager", lang)
            return Answer(txt, intent, citations=[dict(src, id=1)], data={"manager": mgr},
                          suggestions=["Who are my teammates?", "Who is my HR partner?"], **base)
        if intent == "team":
            mates = g["teammates"] if g else hr.get_teammates(db, p, me)
            mgr = (g or {}).get("manager") if g else hr.get_manager(db, p, me)
            txt = t("team", lang, count=len(mates), manager=mgr["name"] if mgr else "-",
                    lines="\n".join(_card_line(c) for c in mates)) if mates else "I couldn't find teammates on your record."
            return Answer(txt, intent, citations=[dict(src, id=1)], data={"teammates": mates, "manager": mgr}, **base)
        reps = g["direct_reports"] if g else hr.get_direct_reports(db, p, me)
        txt = (f"You have {len(reps)} direct report{'' if len(reps) == 1 else 's'}:\n" + "\n".join(_card_line(c) for c in reps)) if reps \
            else "No one reports to you on record."
        return Answer(txt, intent, citations=[dict(src, id=1)], data={"direct_reports": reps}, **base)

    if intent == "department":
        d = hr.get_department(db, p, me)
        txt = f"You're in **{d['department']}**."
        if d["head"]:
            txt += f" Department head: {d['head']['name']} ({d['head']['email']})."
        if d["hr_partner"]:
            txt += f" Your HR business partner: {d['hr_partner']['name']} ({d['hr_partner']['email']})."
        return Answer(txt, intent, citations=[dict(hr_src, id=1)], data=d, **base)

    if intent == "profile":
        prof = hr.get_profile(db, p, me)
        txt = (f"You're **{prof['designation']}** in {prof['department']} (employee ID {prof['emp_code']}), "
               f"{prof['employment_type']}, {prof['work_mode']}, at {prof['office']}. Joined {prof['join_date']}.")
        return Answer(txt, intent, citations=[dict(hr_src, id=1)], data={"profile": prof}, **base)

    if intent == "leave_balance":
        rows = hr.get_leave_balance(db, p, me)
        if slots.get("leave_type"):
            rows = [r for r in rows if r["code"] == slots["leave_type"]] or rows
        elig = {r["code"]: r for r in hr.get_leave_eligibility(db, p, me)}
        usable = [r for r in rows if elig.get(r["code"], {}).get("eligible", True)]
        total = round(sum(r["available"] for r in usable), 1)
        txt = t("leave", lang, year=rows[0]["year"] if rows else "", total=_n(total),
                lines=leave_lines(rows, lang)) if rows else "No leave balance found on your record."
        blocked = [f"{r['type']} ({'; '.join(elig[r['code']]['why_not'])})" for r in rows
                   if r["code"] in elig and not elig[r["code"]]["eligible"]]
        if blocked:
            txt += "\n\nNot usable yet: " + ", ".join(blocked) + ". Balances are pro-rated in your joining year."
        return Answer(txt, intent, citations=[dict(hr_src, id=1, section="Leave balances")], data={"leave": rows},
                      suggestions=["Am I eligible for earned leave?", "What's the leave policy?"], **base)

    if intent == "leave_eligibility":
        rows = hr.get_leave_eligibility(db, p, me)
        if slots.get("leave_type"):
            rows = [r for r in rows if r["code"] == slots["leave_type"]] or rows
        lines = [f"- {r['type']}: {'✅ eligible' if r['eligible'] else '❌ not yet - ' + '; '.join(r['why_not'])}"
                 + (f" (apply {r['notice_days']} days ahead)" if r["notice_days"] else "") for r in rows]
        hits = knowledge.search(db, p, "leave policy eligibility " + question, k=1)
        cits = [dict(hr_src, id=1, section="Leave eligibility")] + [knowledge.citation(h, 2) for h in hits]
        return Answer("Your leave eligibility:\n" + "\n".join(lines) + (" [2]" if hits else ""), intent,
                      citations=cits, data={"eligibility": rows}, **base)

    if intent == "holidays":
        rows = hr.get_holidays(db, me)
        if not rows:
            return Answer("There are no more holidays listed for your office this year.", intent, **base)
        if re.search(r"\bnext\b|अगला|తదుపరి", question, re.I):
            h = rows[0]
            txt = f"The next holiday is **{h['name']}** on {h['day']}, {h['date']}" + (" (optional)." if h["optional"] else ".")
        else:
            txt = f"Upcoming holidays for {me.location.name}:\n" + "\n".join(
                f"- {h['date']} ({h['day']}): {h['name']}" + (" - optional" if h["optional"] else "") for h in rows)
        return Answer(txt, intent, citations=[dict(hr_src, id=1, title="Holiday calendar", uri="hr://holidays")],
                      data={"holidays": rows}, **base)

    if intent == "attendance":
        a = hr.get_attendance(db, p, me)
        txt = f"Your attendance for the last {a['period_days']} days: " + (
            ", ".join(f"{k} {v}" for k, v in sorted(a["summary"].items())) or "no records yet") + "."
        return Answer(txt, intent, citations=[dict(hr_src, id=1, section="Attendance")], data={"attendance": a}, **base)

    if intent == "wfh":
        w = hr.get_wfh_eligibility(db, p, me)
        txt = (f"Yes - you can work from home up to **{w['days_per_week']} days a week**. {w['notes']}" if w["eligible"]
               else "You're not eligible for WFH yet: " + "; ".join(w["why_not"]) +
               f". Once eligible, your department allows {w['policy_days_per_week']} days a week.")
        hits = knowledge.search(db, p, "work from home policy", k=1)
        return Answer(txt + (" [2]" if hits else ""), intent,
                      citations=[dict(hr_src, id=1, section="WFH eligibility")] + [knowledge.citation(h, 2) for h in hits],
                      data={"wfh": w}, **base)

    if intent == "probation":
        prof = hr.get_profile(db, p, me)
        end = prof.get("probation_end")
        txt = (f"Your probation {'ends' if prof.get('in_probation') else 'ended'} on **{end}**." if end
               else "You're not on probation.")
        hits = knowledge.search(db, p, "probation confirmation policy " + question, k=1)
        if hits:
            txt += f" {hits[0].chunk.text.strip()[:300]} [2]"
        return Answer(txt, intent, citations=[dict(hr_src, id=1)] + [knowledge.citation(h, 2) for h in hits],
                      data={"probation_end": end, "in_probation": prof.get("in_probation")}, **base)

    if intent in ("laptop", "office"):
        o = hr.get_office(db, me)
        it = hr.get_contacts(db, me, "IT")
        if intent == "laptop":
            try:
                lap = hr.get_laptop(db, p, me)
            except hr.AccessDenied:
                lap = None
            txt = t("laptop", lang, point=o["laptop_collection_point"], office=o["office"], hours=o["laptop_collection_hours"])
            if lap and lap["status"] == "Ready for collection":
                txt += f"\n\nYour laptop, a **{lap['model']}** (asset tag {lap['asset_tag']}), is ready for you to collect."
            elif lap and lap["status"] == "In repair":
                txt = (f"Your laptop, a **{lap['model']}** (asset tag {lap['asset_tag']}), is with IT for repair. "
                       f"Ask about it at **{lap['collection_point']}** ({lap['office']}), {lap['collection_hours']}.")
            elif lap:
                txt = (f"You already have a **{lap['model']}** (asset tag {lap['asset_tag']}), issued on {lap['allocated_on']}. "
                       f"For repairs or a replacement, go to **{lap['collection_point']}** ({lap['office']}), "
                       f"{lap['collection_hours']}, or contact the IT service desk.")
            return Answer(txt, intent, citations=[dict(hr_src, id=1, title="IT asset register & office data", uri="it://assets/me")],
                          data={"office": o, "laptop": lap, "it_contacts": it}, **base)
        else:
            txt = f"Your office is **{o['office']}**: {o['address']}. Reception: {o['reception']}."
        return Answer(txt, intent, citations=[dict(hr_src, id=1, title="Office & facilities data", uri="hr://locations")],
                      data={"office": o, "it_contacts": it}, **base)

    if intent == "onboarding" or intent == "training":
        ob = hr.get_onboarding(db, p, me)
        if intent == "training":
            tr = ob["trainings"]
            txt = ("Your trainings:\n" + "\n".join(f"- {x['course']} - {x['status']}" + (f", due {x['due']}" if x["due"] else "")
                                                     + (" (mandatory)" if x["mandatory"] else "") for x in tr)) if tr else "No trainings assigned."
            return Answer(txt, intent, citations=[dict(hr_src, id=1, section="Trainings")], data={"trainings": tr}, **base)
        pending = [x for x in ob["tasks"] if x["status"] != "Done"]
        txt = "Your onboarding checklist:\n" + "\n".join(
            f"- Day {x['day']}: {x['title']} ({x['owner']}) - {x['status']}" for x in ob["tasks"])
        if pending:
            txt += f"\n\nNext up: **{pending[0]['title']}** - {pending[0]['details']}"
        return Answer(txt, intent, citations=[dict(hr_src, id=1, section="Onboarding")], data=ob,
                      suggestions=["Where do I collect my laptop?", "What trainings are due?"], **base)

    if intent == "contacts":
        cat = next((c for c in ("IT", "Payroll", "POSH", "Facilities", "Security", "HR")
                    if re.search(c, question, re.I)), None)
        cs = hr.get_contacts(db, me, cat)
        txt = "Important contacts:\n" + "\n".join(f"- {c['category']}: {c['name']} - {c['email']}"
                                                   + (f", {c['phone']}" if c["phone"] else "") + (f" ({c['hours']})" if c["hours"] else "")
                                                   for c in cs)
        return Answer(txt, intent, citations=[dict(hr_src, id=1, title="Internal contacts", uri="hr://contacts")],
                      data={"contacts": cs}, **base)

    if intent == "escalate":
        queue = "IT" if re.search(r"\b(it|laptop|vpn|password|access|software|email)\b", question, re.I) else "HR"
        esc = create_escalation(db, p, question, queue)
        return Answer(t("escalated", lang, ticket=esc.ticket, queue=queue, contact=_queue_contact(db, me, queue)),
                      "escalated", escalation={"ticket": esc.ticket, "queue": queue}, **base)

    # policy / benefits / it_support / fallback -> secure RAG
    return _rag(db, p, me, intent, question, lang, base)


def _rag(db: Session, p: Principal, me: Employee, intent: str, question: str, lang: str, base: dict) -> Answer:
    s = get_settings()
    hits = [h for h in knowledge.search(db, p, question, k=max(s.rag_top_k, 1)) if h.relevant()]
    if not hits:
        queue = "IT" if intent == "it_support" else "HR"
        esc = create_escalation(db, p, question, queue)
        return Answer(t("escalated", lang, ticket=esc.ticket, queue=queue, contact=_queue_contact(db, me, queue)),
                      "escalated", escalation={"ticket": esc.ticket, "queue": queue}, **base)
    cits = [knowledge.citation(h, i + 1) for i, h in enumerate(hits)]
    excerpts = [h.chunk.text.strip() for h in hits]
    text = llm.summarise(question, excerpts, lang)
    if text is None:  # extractive answer: the best sections in full, so Copilot can write a complete reply
        top = hits[0]
        text = f"From **{top.source.title}** - {top.chunk.section}:\n\n{excerpts[0]} [1]"
        shown, budget = 1, 2400 - len(excerpts[0])
        for i, h in enumerate(hits[1:], 2):
            close = h.rank >= 0.6 * top.rank
            if close and len(excerpts[i - 1]) <= budget:
                text += f"\n\nAlso from **{h.source.title}** - {h.chunk.section}:\n\n{excerpts[i - 1]} [{i}]"
                budget -= len(excerpts[i - 1])
                shown = i
        if len(hits) > shown:
            text += "\n\nRelated: " + "; ".join(f"{c['title']} - {c['section']} [{c['id']}]" for c in cits[shown:])
    data: dict = {"excerpts": [{"id": i + 1, "title": h.source.title, "section": h.chunk.section, "text": e}
                               for i, (h, e) in enumerate(zip(hits, excerpts))],
                  "search": "smart" if any(h.similarity for h in hits) else "keyword"}
    if intent == "it_support":
        data["it_contacts"] = hr.get_contacts(db, me, "IT")
    return Answer(text, intent if intent != "policy" else "policy", citations=cits, data=data,
                  suggestions=["Talk to HR"], **base)
