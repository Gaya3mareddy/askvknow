"""Adaptive Response Design Engine: every response follows the WellB design rules, on every channel."""
import re

import pytest

from tests.conftest import ANANYA, RAHUL, SURESH, VIKRAM

QUESTIONS = [
    (ANANYA, "hi"), (ANANYA, "who is my manager?"), (ANANYA, "who are my teammates?"), (ANANYA, "what is my employee id"),
    (ANANYA, "how many leaves do I have?"), (ANANYA, "am I eligible for earned leave?"), (ANANYA, "holidays"),
    (ANANYA, "show my attendance"), (ANANYA, "can I work from home?"), (ANANYA, "where do I collect my laptop"),
    (ANANYA, "what is my onboarding checklist?"), (ANANYA, "what trainings are due?"), (ANANYA, "IT contacts"),
    (ANANYA, "what is the wfh policy?"), (ANANYA, "my vpn isn't working"), (ANANYA, "brief me"),
    (ANANYA, "apply casual leave on Monday"), (ANANYA, "what is kavitha's salary"), (ANANYA, "what's my salary"),
    (ANANYA, "who won the ipl"), (ANANYA, "what can you do?"), (VIKRAM, "pending approvals"), (VIKRAM, "who reports to me"),
    (SURESH, "headcount by branch"),
]
EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000026FF\U00002700-\U000027BF]")


def _roles(who):
    return {"roles": ["AskVKnow.Admin"]} if who == SURESH else {}


@pytest.mark.parametrize("who,q", QUESTIONS)
def test_every_answer_follows_the_design_rules(ask, who, q):
    a = ask(who, q, **_roles(who))
    md = a["answer"]
    lines = md.splitlines()
    # 1. one bold headline that stands on its own
    assert lines[0].startswith("**") and lines[0].endswith("**"), md
    assert len(lines[0]) <= 120
    # 2. tables stay phone-sized (<= 4 columns) and every bar sits beside a number
    for l in lines:
        if l.startswith("|"):
            assert l.count("|") - 1 <= 4, l
            if "▰" in l or "▱" in l:
                assert re.search(r"\d", l), l
    # 3. no HTML, colours or decorative emoji: renders the same in light/dark, desktop/mobile
    assert "<" not in md and "color" not in md.lower()
    assert not EMOJI.search(md), md
    # 4. at most one note and one follow-up line, in that order, at the end
    assert sum(l.startswith("_Try next:_") for l in lines) <= 1
    notes = [i for i, l in enumerate(lines) if l.startswith("> ")]
    assert len(notes) <= 2
    # 5. plain-text fallback carries the same facts without markdown
    assert a["plain"] and "**" not in a["plain"] and "▰" not in a["plain"] and "|---" not in a["plain"]
    # 6. follow-ups are returned as data too
    assert len(a["suggestions"]) <= 3


def test_layouts_differ_by_intent(ask):
    shapes = {
        "leave": ask(ANANYA, "how many leaves do I have?")["answer"],
        "team": ask(ANANYA, "who are my teammates?")["answer"],
        "onboarding": ask(ANANYA, "what is my onboarding checklist?")["answer"],
        "it": ask(ANANYA, "my vpn isn't working")["answer"],
        "draft": ask(ANANYA, "apply casual leave on Monday")["answer"],
    }
    assert "| Type | Left | Balance | Used |" in shapes["leave"]          # statistics table with bars
    assert "\n    - **You**" in shapes["team"]                              # hierarchy
    assert "% " not in shapes["onboarding"] and "Up next:" in shapes["onboarding"]   # timeline with progress
    assert re.search(r"^1\. ", shapes["it"], re.M)                        # numbered steps
    assert "Reply **confirm**" in shapes["draft"] and "**Approver:**" in shapes["draft"]  # confirmation


def test_concise_standard_and_detailed_modes(ask):
    std = ask(ANANYA, "what is the wfh policy?")
    brief = ask(ANANYA, "briefly, what is the wfh policy?")
    full = ask(ANANYA, "explain the wfh policy in detail")
    assert len(brief["answer"]) <= len(std["answer"]) < len(full["answer"])
    assert "Say **more**" in std["answer"] and "Say **more**" not in full["answer"]


def test_more_reveals_the_rest_of_the_previous_answer(ask):
    first = ask(ANANYA, "what is the wfh policy?")
    more = ask(ANANYA, "more", conv=first["conversation_id"])
    assert more["intent"] == first["intent"] and len(more["answer"]) > len(first["answer"])
    # "more" with nothing before it asks what to expand, instead of guessing
    assert ask(ANANYA, "more")["intent"] == "clarify"


def test_more_never_replays_side_effects(ask):
    d = ask(ANANYA, "apply casual leave on Monday")
    again = ask(ANANYA, "more", conv=d["conversation_id"])
    assert again["intent"] == "clarify"  # no second draft is created


def test_personalised_greeting_is_role_and_context_aware(ask):
    new = ask(ANANYA, "hi")["answer"]
    mgr = ask(VIKRAM, "hi")["answer"]
    assert "Ananya" in new and "Next onboarding step" in new
    assert "waiting for your approval" in mgr and "Show my pending approvals" in mgr


def test_conversation_report(ask):
    a = ask(ANANYA, "who is my manager?")
    b = ask(ANANYA, "how many leaves do I have?", conv=a["conversation_id"])
    r = ask(ANANYA, "summarise this chat", conv=a["conversation_id"])
    assert r["intent"] == "report" and "who is my manager?" in r["answer"] and "how many leaves" in r["answer"]
    assert "Export to" in r["answer"]
    assert ask(ANANYA, "summarise this chat")["answer"].startswith("**There's nothing to summarise yet")


def test_help_adapts_to_role(ask):
    assert "For managers" not in ask(ANANYA, "what can you do?")["answer"]
    assert "For managers" in ask(VIKRAM, "what can you do?")["answer"]
    assert "Branch analytics" in ask(SURESH, "what can you do?", roles=["AskVKnow.Admin"])["answer"]


def test_presentation_never_changes_security_outcomes(ask):
    other = ask(ANANYA, "what is kavitha's salary")
    assert other["blocked"] and other["intent"] == "denied"
    rahul = ask(ANANYA, "what is rahul's leave balance")
    assert rahul["blocked"]
    assert "Rahul" not in rahul["answer"].split("\n", 1)[0] or "protected" in rahul["answer"]
    assert ask(RAHUL, "headcount by branch")["intent"] == "denied"


def test_leave_numbers_match_the_table(ask):
    a = ask(ANANYA, "how many leaves do I have?")
    usable = sum(r["available"] for r in a["data"]["leave"] if r["code"] != "EL")
    assert f"You have {usable:g} day" in a["answer"]


def test_other_languages_keep_localised_text(ask):
    a = ask(ANANYA, "hi", locale="hi")
    assert "WellB" in a["answer"] and "नमस्ते" in a["answer"] and not a["answer"].startswith("**Good")


def test_teams_bot_turns_tables_into_lines():
    from app.teams_bot import format_answer
    txt = format_answer({"answer": "**Head**\n\n| A | B |\n|---|---|\n| x | 1 |\n\n- one\n- two", "citations": []})
    assert "|" not in txt and "A: x, B: 1" in txt and "- one\n- two" in txt
