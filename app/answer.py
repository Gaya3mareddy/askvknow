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
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import analytics, audit, graph, hr_service as hr, knowledge, llm, render, requests_svc as rq, scope_guard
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
    user: dict = field(default_factory=dict)  # who is asking (from Entra + HR record), for personal replies
    action: dict | None = None  # a draft that needs the user's explicit confirmation
    card_override: dict | None = None
    plain: str = ""  # plain-text fallback of `answer` for channels that don't render markdown

    def to_dict(self) -> dict:
        from . import cards
        d = self.__dict__.copy()
        d.pop("card_override", None)
        d["card"] = self.card_override or cards.build(self.intent, self.data, citations=self.citations,
                                                       escalation=self.escalation, blocked=self.blocked)
        return scrub_payload(d)


# ----------------------------------------------------------------------------- intents
INTENTS: list[tuple[str, re.Pattern]] = [
    ("escalate", re.compile(r"\b(talk|speak|chat) to (an? )?(hr|human|person|someone|it)\b|\braise (a |an )?(ticket|request|case)\b|\bescalate\b", re.I)),
    ("direct_reports", re.compile(r"\b(my (direct )?reports|direct reports|who reports to me|my reportees)\b", re.I)),
    ("manager", re.compile(r"\b(manager|boss|supervisor|reporting to|report to|reports? to)\b|मैनेजर|प्रबंधक|మేనేజర్", re.I)),
    ("team", re.compile(r"\b(team ?mates?|team members?|my team|colleagues|peers|co-?workers)\b|टीम|సహోద్యోగ|టీమ్", re.I)),
    ("it_support", re.compile(r"\b(install\w*|not working|isn'?t working|broken|crash\w*|error|slow|keeps? (disconnecting|crashing)|won'?t (start|connect|open))\b", re.I)),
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


HELP_RE = re.compile(r"^\s*(what can (you|wellb) (do|help( me)? with)|what do you do|how can you help( me)?|help|help me|"
                     r"what are your (features|capabilities)|what can i ask( you)?)\s*[?.!]*\s*$", re.I)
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
        "body": [{"type": "TextBlock", "weight": "Bolder", "text": f"WellB escalation {ticket} ({queue})"},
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
    view = {"mode": render.mode_of(question)}
    if view["mode"] != "standard" and not render.MORE_RE.match(question):
        question = render.strip_mode_words(question) or question  # "explain X in detail" -> search for X

    # "more" / "show everything": re-run the previous question (through every check again) in detailed mode
    if render.MORE_RE.match(question):
        prev = db.scalar(select(ConversationTurn).where(ConversationTurn.conversation_id == conv,
                                                         ConversationTurn.employee_id == me.id)
                         .order_by(ConversationTurn.id.desc()).limit(1)) if conversation_id else None
        if prev and prev.intent not in _NO_REPLAY and not prev.intent.startswith("request"):
            question, masked_q, pii_kinds = prev.question, prev.question, []
        else:
            view["mode"] = "standard"
            return _finish_simple(db, p, me, Answer(
                "Tell me what you'd like more detail on, for example *my leave balance* or *the WFH policy*.",
                "clarify", suggestions=["How many leaves do I have?", "What is the WFH policy?"], **base), masked_q, corr)

    def finish(ans: Answer, decision: str = "allow", reason: str = "", resource: str = "") -> Answer:
        ans.dataset = hr.dataset_label(db)
        ans.user = _user_context(db, p, me)
        _present(ans, question, view["mode"])
        allow_e, allow_p = _allow_lists(ans.data, {"email": me.email})
        ans.answer, leaked = mask_pii(ans.answer, allow_e, allow_p)
        ans.data = json.loads(mask_pii(json.dumps(ans.data, ensure_ascii=False), allow_e, allow_p)[0])
        if pii_kinds and not ans.blocked:
            ans.answer += ("\n\n_Note: your message contained sensitive details (" + ", ".join(pii_kinds) +
                           "). I've masked them in our records - please avoid sharing them in chat._")
        ans.plain = render.plain(ans.answer)
        turn_slots = dict(ans.data.get("_slots", {}), _h=ans.plain.split("\n", 1)[0][:160])
        db.add(ConversationTurn(conversation_id=conv, employee_id=me.id, question=masked_q, intent=ans.intent,
                                slots=json.dumps(turn_slots)))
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

    # 2b. thanks / off-topic (before any HR intent, so "manager of Manchester United" isn't about *your* manager)
    if scope_guard.is_ack(question):
        return finish(Answer(f"You're welcome, {_first(me.full_name)}! Anything else I can help with?", "ack", **base))
    if scope_guard.off_topic_category(question) and scope_guard.classify(question, has_intent=False) == "out":
        return finish(Answer(scope_guard.REJECT, "out_of_scope", **base), "out_of_scope",
                      "not an organisation question: " + (scope_guard.off_topic_category(question) or ""))

    # 2c. self-service requests: confirm / cancel a draft, approve, create
    pending_draft = rq.last_draft(db, p, conv) if conversation_id else None
    if pending_draft and rq.CONFIRM_RE.match(question):
        return finish(_request_submitted(db, p, pending_draft.ref, base))
    if pending_draft and rq.CANCEL_RE.match(question):
        r = rq.cancel(db, p, pending_draft.ref)
        return finish(Answer(f"Cancelled draft **{r.ref}**. Nothing was submitted.", "request_cancelled", **base))
    if (rq.CONFIRM_RE.match(question) or rq.CANCEL_RE.match(question)) and len(question.split()) <= 4:
        return finish(Answer("There's no draft request waiting in this conversation. To start one, say for example "
                             "\"apply casual leave on Monday\" or \"raise an IT ticket: my VPN keeps disconnecting\".",
                             "request_invalid", **base))
    m = rq.DECIDE_RE.search(question)
    if m:
        try:
            r = rq.decide(db, p, m.group(2), m.group(1).lower() == "approve")
        except rq.RequestError as exc:
            return finish(Answer(str(exc), "denied", blocked=True, **base), "deny", str(exc), m.group(2).upper())
        d = rq.describe(db, r)
        return finish(Answer(f"**{r.ref}** for {d['employee']} ({d['type']}, {d['start']} to {d['end']}) is now **{r.status}**.",
                             "request_decided", data={"request": d}, **base), resource=r.ref)
    if re.search(r"\b(pending|waiting) (approvals?|requests?)\b|\bapprovals? (pending|waiting)\b|\bto approve\b", question, re.I):
        reqs = rq.pending_for_approver(db, p)
        rows = [rq.describe(db, r) for r in reqs]
        txt = ("Waiting for your approval:\n" + "\n".join(
            f"- **{x['ref']}** {x['employee']}: {x['type']} {x['start']}" + (f" to {x['end']}" if x['end'] != x['start'] else "")
            + f" ({x['days']:g} day{'s' if x['days'] != 1 else ''})" for x in rows)
            + "\n\nSay \"approve LR-...\" or \"reject LR-...\".") if rows else "Nothing is waiting for your approval."
        return finish(Answer(txt, "approvals", data={"approvals": rows}, **base))
    if re.search(r"\b(my|status of my) (requests?|leave requests?|tickets?|applications?)\b", question, re.I):
        rows = [rq.describe(db, r) for r in rq.mine(db, p, open_only=False)]
        txt = ("Your recent requests:\n" + "\n".join(f"- **{x['ref']}** {x['type']} {x['start'] or ''} - {x['status']}" for x in rows)) \
            if rows else "You have no requests yet."
        return finish(Answer(txt, "my_requests", data={"requests": rows}, **base))
    kind = rq.kind_of(question)
    if kind and not re.search(r"\b(how|policy|rules?|can i|eligible|process)\b", question, re.I):
        try:
            r = rq.draft(db, p, kind, question, conv)
        except rq.RequestError as exc:
            return finish(Answer(str(exc), "request_invalid", suggestions=["How many leaves do I have?"], **base))
        d = rq.describe(db, r)
        what = (f"**{d['type']}** from **{d['start']}** to **{d['end']}** ({d['days']:g} working day{'s' if d['days'] != 1 else ''}), "
                f"approver: {d['approver']}") if r.kind != "it_ticket" else f"an **IT ticket**: \"{d['reason']}\""
        ans = Answer(f"I've prepared {what}. Draft **{r.ref}** is **not submitted yet**. Reply **confirm** to submit it "
                     "or **cancel** to discard it.", "request_draft", data={"request": d}, **base)
        ans.action = {"type": "confirm_request", "request_ref": r.ref, "operation": "submitRequest",
                      "summary": f"{d['type']} {d['start'] or ''}".strip()}
        return finish(ans, resource=r.ref)

    # 2c''. what can you do?
    if HELP_RE.search(question):
        return finish(Answer("", "help", **base))

    # 2c'. conversation-to-report
    if render.REPORT_RE.search(question):
        return finish(Answer("", "report", data={"turns": _conversation_turns(db, me, conv) if conversation_id else []},
                             **base))

    # 2d. daily briefing
    if re.search(r"\b(brief me|briefing|my day|what'?s (new|up|on) (today|for me)|today'?s (summary|update)|daily (summary|update))\b", question, re.I):
        return finish(_briefing(db, p, me, base))

    # 2e. branch & organisation questions (headcount, attendance, seats, branch heads, leave today ...)
    last_turn = db.scalar(select(ConversationTurn).where(ConversationTurn.conversation_id == conv,
                                                         ConversationTurn.employee_id == me.id)
                          .order_by(ConversationTurn.id.desc()).limit(1)) if conversation_id else None
    bm = analytics.br.resolve(db, question)
    metric = analytics.detect(question, bm.found or bool(bm.unknown))
    personal = re.search(r"\b(i|my|me|mine|am i)\b", question, re.I) and not re.search(
        r"\b(my team|our|branch|branches|office|employees|people|everyone|company|organi[sz]ation)\b", question, re.I)
    org_slots = {}
    if not metric and last_turn and last_turn.intent == "org_stats" and (
            FOLLOW_UP.match(question) or bm.found or analytics.period_of(question, "")) and classify(question) is None:
        org_slots = json.loads(last_turn.slots or "{}")
        metric = org_slots.get("metric")
    if metric and not personal:
        res = analytics.answer(db, p, question, metric=metric, slots=org_slots)
        ans = Answer(res.text, "org_stats" if not res.denied else "denied", data=res.data, blocked=res.denied,
                     citations=[] if res.denied else [{"id": 1, "title": "HR data service", "section": f"Branch analytics - {res.metric}",
                                                      "uri": "hr://analytics/" + res.metric, "classification": "internal"}], **base)
        ans.card_override = res.card
        ans.data["_slots"] = res.slots
        return finish(ans, "deny" if res.denied else "allow", res.reason, f"analytics.{res.metric}")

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
                             "sensitive_self", data={"contact": {"email": contact}}, **base),
                      reason="self sensitive data redirected")

    # 4. intent (+ follow-up) ---------------------------------------------------------------
    intent = classify(question)
    slots: dict = {}
    if (intent is None and len(question.split()) <= 4) or FOLLOW_UP.match(question):
        last = db.scalar(select(ConversationTurn).where(ConversationTurn.conversation_id == conv,
                                                         ConversationTurn.employee_id == me.id)
                         .order_by(ConversationTurn.id.desc()).limit(1))
        if last and last.intent not in ("blocked", "restricted", "denied", "escalated", "sensitive_self", "out_of_scope",
                                        "clarify", "ack", "org_stats", "briefing", "approvals", "my_requests") \
                and not last.intent.startswith("request"):
            intent = intent or last.intent
            if intent == last.intent:
                slots = json.loads(last.slots or "{}")
    if intent == "leave_balance" or intent == "leave_eligibility":
        lt = leave_type_in(question)
        if lt:
            slots["leave_type"] = lt
    if intent is None:  # nothing matched: is it a work question at all?
        verdict = scope_guard.classify(question, has_intent=False)
        if verdict == "out":
            return finish(Answer(scope_guard.REJECT, "out_of_scope", **base), "out_of_scope", "classifier: off topic")
        slots["_scope"] = verdict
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
        return Answer(t("greeting", lang, first=first), intent, data={"_nudges": _nudges(db, p, me)}, suggestions=[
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
        return Answer(txt, intent, citations=[dict(hr_src, id=1, section="Leave balances")],
                      data={"leave": rows, "_not_usable": blocked, "_usable_total": total},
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
                      "escalated", escalation={"ticket": esc.ticket, "queue": queue},
                      data={"contact": {"email": _queue_contact(db, me, queue)}}, **base)

    # policy / benefits / it_support / fallback -> secure RAG
    return _rag(db, p, me, intent, question, lang, base)


def _rag(db: Session, p: Principal, me: Employee, intent: str, question: str, lang: str, base: dict) -> Answer:
    s = get_settings()
    hits = [h for h in knowledge.search(db, p, question, k=max(s.rag_top_k, 1)) if h.relevant()]
    if not hits and intent == "policy" and scope_guard.classify(question, has_intent=False) == "unsure":
        return Answer(scope_guard.UNSURE, "clarify", suggestions=["How many leaves do I have?", "What is the WFH policy?",
                                                                 "Where do I collect my laptop?"], **base)
    if not hits:
        queue = "IT" if intent == "it_support" else "HR"
        esc = create_escalation(db, p, question, queue)
        return Answer(t("escalated", lang, ticket=esc.ticket, queue=queue, contact=_queue_contact(db, me, queue)),
                      "escalated", escalation={"ticket": esc.ticket, "queue": queue},
                      data={"contact": {"email": _queue_contact(db, me, queue)}}, **base)
    cits = [knowledge.citation(h, i + 1) for i, h in enumerate(hits)]
    excerpts = [h.chunk.text.strip() for h in hits]
    text = llm.summarise(question, excerpts, lang)
    if text is None:  # extractive answer: the best sections in full, so Copilot can write a complete reply
        top = hits[0]
        text = f"From **{top.source.title}** - {top.chunk.section}:\n\n{excerpts[0]}"
        shown, budget = 1, 2400 - len(excerpts[0])
        for i, h in enumerate(hits[1:], 2):
            close = h.rank >= 0.6 * top.rank
            if close and len(excerpts[i - 1]) <= budget:
                text += f"\n\nAlso from **{h.source.title}** - {h.chunk.section}:\n\n{excerpts[i - 1]}"
                budget -= len(excerpts[i - 1])
                shown = i
        if len(hits) > shown:
            text += "\n\nRelated: " + "; ".join(f"{c['title']} - {c['section']}" for c in cits[shown:])
    data: dict = {"excerpts": [{"id": i + 1, "title": h.source.title, "section": h.chunk.section, "text": e}
                               for i, (h, e) in enumerate(zip(hits, excerpts))],
                  "search": "smart" if any(h.similarity for h in hits) else "keyword"}
    if intent == "it_support":
        data["it_contacts"] = hr.get_contacts(db, me, "IT")
    return Answer(text, intent if intent != "policy" else "policy", citations=cits, data=data,
                  suggestions=["Talk to HR"], **base)


def _user_context(db: Session, p: Principal, me: Employee) -> dict:
    """Who is asking, from the signed-in identity and the HR record (never from the question)."""
    mgr = me.manager
    roles = sorted(r for r in p.roles if r != "employee") or ["employee"]
    return {"first_name": _first(me.full_name), "name": me.full_name, "designation": me.designation,
            "department": me.department.name if me.department else "", "branch": me.location.name if me.location else "",
            "city": me.location.city if me.location else "", "team": me.team or "",
            "manager": mgr.full_name if mgr else "", "roles": roles,
            "has_reports": bool(db.scalar(select(func.count()).select_from(Employee).where(Employee.manager_id == me.id))),
            "new_joiner": (hr.today() - me.join_date).days <= 30}


def _request_submitted(db: Session, p: Principal, ref: str, base: dict) -> Answer:
    try:
        r = rq.confirm(db, p, ref)
    except rq.RequestError as exc:
        return Answer(str(exc), "request_invalid", **base)
    d = rq.describe(db, r)
    if r.kind == "it_ticket":
        txt = f"Submitted IT ticket **{r.ref}**. The IT service desk will contact you."
    else:
        txt = (f"Submitted **{r.ref}**: {d['type']} {d['start']} to {d['end']} ({d['days']:g} day{'s' if d['days'] != 1 else ''}). "
               f"It's now **pending** with {d['approver']}.")
    return Answer(txt, "request_submitted", data={"request": d}, **base)


def submit_request(db: Session, p: Principal, ref: str) -> dict:
    """Used by the Copilot action submitRequest (Copilot shows its own confirmation before calling it)."""
    ans = _request_submitted(db, p, ref, dict(language="en", conversation_id="", correlation_id=uuid.uuid4().hex[:16]))
    ans.user = _user_context(db, p, p.employee)
    ans.dataset = hr.dataset_label(db)
    return ans.to_dict()


def _briefing(db: Session, p: Principal, me: Employee, base: dict) -> Answer:
    from datetime import date as _d, datetime as _dt, timedelta as _td
    first = _first(me.full_name)
    today = _d.today()
    lines, data = [], {}
    from .models import Attendance
    att = db.scalar(select(Attendance).where(Attendance.employee_id == me.id, Attendance.day == today))
    if att:
        lines.append(f"Today ({today.strftime('%a %d %b')}): marked **{att.status}**" + (f", checked in {att.check_in}" if att.check_in else ""))
    hol = hr.get_holidays(db, me, limit=1)
    if hol:
        lines.append(f"Next holiday: **{hol[0]['name']}** on {hol[0]['day']}, {hol[0]['date']}")
        data["next_holiday"] = hol[0]
    try:
        bal = hr.get_leave_balance(db, p, me)
        data["leave"] = bal
        lines.append("Leave: " + ", ".join(f"{r['type']} {_n(r['available'])}" for r in bal))
    except hr.AccessDenied:
        pass
    approvals = rq.pending_for_approver(db, p)
    if approvals:
        lines.append(f"**{len(approvals)}** request(s) waiting for your approval (" + ", ".join(r.ref for r in approvals[:3]) + ")")
    mine = [r for r in rq.mine(db, p) if r.status in ("Pending", "Open")]
    if mine:
        lines.append("Your open requests: " + ", ".join(f"{r.ref} ({r.status})" for r in mine[:3]))
    ob = hr.get_onboarding(db, p, me)
    due = [t for t in ob["trainings"] if t["status"] != "Completed" and t["due"] and t["due"] <= (today + _td(days=14)).isoformat()]
    if due:
        lines.append("Trainings due soon: " + ", ".join(f"{t['course']} ({t['due']})" for t in due[:3]))
    if (today - me.join_date).days <= 30:
        pending = [t for t in ob["tasks"] if t["status"] != "Done"]
        done = len(ob["tasks"]) - len(pending)
        lines.append(f"Onboarding: {done} of {len(ob['tasks'])} done" + (f"; next: **{pending[0]['title']}**" if pending else ""))
    changed = [k for k in knowledge.permitted_sources(db, p) if k.updated_at and k.updated_at.date() >= today - _td(days=14)
               and k.version > 1]
    if changed:
        lines.append("Policy updates: " + ", ".join(f"{k.title} (v{k.version})" for k in changed[:3]))
        data["policy_updates"] = [k.title for k in changed]
    txt = f"Good {'morning' if _dt.now().hour < 12 else 'day'}, {first}! Here's your briefing:\n" + \
        "\n".join(f"- {x}" for x in lines)
    return Answer(txt, "briefing", data=data, suggestions=["Show my pending approvals", "Apply casual leave tomorrow"], **base)


# ----------------------------------------------------------------------------- presentation
_NO_REPLAY = {"blocked", "restricted", "denied", "escalated", "sensitive_self", "out_of_scope", "clarify", "ack"}

_TOPIC = {"leave_balance": "leave", "leave_eligibility": "leave", "team_leave": "leave", "holidays": "holidays",
          "manager": "people", "team": "people", "direct_reports": "people", "directory_lookup": "people",
          "profile": "my profile", "policy": "policies", "benefits": "benefits", "wfh": "WFH", "it_support": "IT help",
          "laptop": "IT help", "contacts": "contacts", "onboarding": "onboarding", "training": "training",
          "approvals": "approvals", "my_requests": "requests", "org_stats": "branch analytics", "attendance": "attendance",
          "office": "office", "briefing": "briefing", "probation": "probation"}


def _present(ans: Answer, question: str, mode: str) -> None:
    """Hand the authorised result to the Adaptive Response Design Engine (presentation only)."""
    ctx = render.Ctx(question=question, mode=mode, lang=ans.language, user=ans.user, original=ans.answer)
    ans.answer, ans.suggestions = render.render(ans.intent, ans.data, ctx, escalation=ans.escalation, blocked=ans.blocked)
    for k in [k for k in ans.data if k.startswith("_") and k != "_slots"]:
        ans.data.pop(k, None)


def _finish_simple(db: Session, p: Principal, me: Employee, ans: Answer, masked_q: str, corr: str) -> Answer:
    ans.user = _user_context(db, p, me)
    ans.dataset = hr.dataset_label(db)
    ans.plain = render.plain(ans.answer)
    audit.record(db, action="askvknow.ask", decision="allow", principal=p, resource=ans.intent, reason="",
                 correlation_id=corr, detail={"question": masked_q, "intent": ans.intent})
    return ans


def _conversation_turns(db: Session, me: Employee, conv: str) -> list[dict]:
    rows = db.scalars(select(ConversationTurn).where(ConversationTurn.conversation_id == conv,
                                                     ConversationTurn.employee_id == me.id)
                      .order_by(ConversationTurn.id)).all()
    out = []
    for r in rows:
        if r.intent == "report":
            continue
        try:
            head = json.loads(r.slots or "{}").get("_h", "")
        except ValueError:
            head = ""
        out.append({"q": r.question[:90], "a": head, "topic": _TOPIC.get(r.intent, "")})
    return out[-25:]


def _nudges(db: Session, p: Principal, me: Employee) -> list[str]:
    """One or two things worth knowing right now, for the personalised greeting."""
    out = []
    try:
        n = len(rq.pending_for_approver(db, p))
        if n:
            out.append(f"**{n}** request{'s' if n != 1 else ''} waiting for your approval")
        hol = hr.get_holidays(db, me, limit=1)
        if hol:
            from datetime import date as _d
            days = (_d.fromisoformat(hol[0]["date"]) - hr.today()).days
            if 0 <= days <= 7:
                out.append(f"**{hol[0]['name']}** is " + ("today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days"))
        if (hr.today() - me.join_date).days <= 30:
            ob = hr.get_onboarding(db, p, me)
            pending = [t for t in ob["tasks"] if t["status"] != "Done"]
            if pending:
                out.append(f"Next onboarding step: **{pending[0]['title']}**")
    except Exception:  # nudges are optional; never fail a greeting
        pass
    return out[:2]
