"""Organisation-only assistant: decide whether a question is about work at the company.

Two layers:
  1. Semantic (when smart search is on): the question's embedding is compared with example questions that are
     in scope (HR, IT, leave, policies...) and out of scope (sport, films, politics, coding, trivia...).
  2. A trained lexical classifier that always runs: weighted cue words and phrases per category, with fuzzy
     matching for misspellings. Strong off-topic cues are checked before any HR intent, so
     "Who is the manager of Manchester United?" is not answered with *your* manager.

Greetings, thanks and follow-ups are always allowed. Rejections are polite, never create tickets, and are
logged (decision "out_of_scope").
"""
from __future__ import annotations

import re
from functools import lru_cache

from . import embeddings

OFF_TOPIC = {
    "sports": r"\b(cricket|football|soccer|ipl|fifa|world cup|premier league|la liga|nba|tennis|wimbledon|olympics?|"
              r"match score|who won the (match|game|cup|series)|manchester united|real madrid|barcelona|chennai super kings|"
              r"\bcsk\b|\brcb\b|mumbai indians|sunrisers|virat kohli|dhoni|messi|ronaldo|formula 1|\bf1\b)\b",
    "entertainment": r"\b(movie|film|netflix|web series|tv show|actor|actress|bollywood|tollywood|box office|song|lyrics|"
                     r"album|singer|celebrity|anime|video game|recommend (a|some) (movie|show|book|song)s?)\b",
    "politics": r"\b(election|vote for|voting|prime minister|chief minister|president of|parliament|lok sabha|bjp|"
                r"congress party|political party|politics|politician|minister|government policy on)\b",
    "coding": r"\b(write|generate|debug|fix|explain|optimi[sz]e|refactor)\b.{0,30}\b(code|script|program|function|class|"
              r"regex|sql query|algorithm|api|html|css|javascript|python|java|c\+\+|leetcode)\b|```|\bdef \w+\(|\bpublic static void\b",
    "general_knowledge": r"\b(capital of|population of|who (invented|discovered|wrote|painted)|tallest|largest (country|ocean|planet)|"
                         r"history of (the )?(world|india|rome)|meaning of life|speed of light|solar system|dinosaurs?)\b",
    "personal_misc": r"\b(recipe|how to cook|tell me a joke|joke|poem|write a story|horoscope|zodiac|weather (in|today|tomorrow)|"
                     r"stock price|share price|bitcoin|crypto|lottery|dating|girlfriend|boyfriend|relationship advice|"
                     r"diet plan|weight loss|translate .{0,30} into)\b",
    "math": r"^\s*(what is|calculate|solve)?\s*[\d\s\.\+\-\*/\^\(\)x]{5,}\s*\??\s*$|\b(integral|derivative|equation|solve for x)\b",
}
_OFF = {k: re.compile(v, re.I) for k, v in OFF_TOPIC.items()}

# words that make a question about work here (personal HR context or the company)
ORG_CUES = re.compile(
    r"\b(my|our|i|me)\b.{0,30}\b(leave|leaves|holiday|manager|team|salary|payslip|laptop|office|branch|seat|desk|"
    r"attendance|wfh|probation|onboarding|training|policy|reimbursement|claim|access|account|password|ticket|"
    r"request|approval|joining|join|induction|id card|access card|shift)\b|"
    r"\b(company|northwind|vknowtech|organi[sz]ation|employee|employees|colleague|hr|it support|it desk|"
    r"policy|policies|leave|holiday|payroll|insurance|benefit|reimburs\w*|office|branch|campus|cafeteria|"
    r"shuttle|parking|vpn|outlook|teams|laptop|onboarding|probation|appraisal|attendance|wfh|work from home|"
    r"notice period|resign\w*|travel|per diem|expense|code of conduct|posh|security desk|facilities|"
    r"gachibowli|hitec|financial district|chennai|bengaluru|bangalore|visakhapatnam|vizag|hyderabad)\b", re.I)

ACK = re.compile(r"^\s*(thanks?|thank you|thx|ty|ok(ay)?|cool|great|nice|got it|perfect|awesome|sure|fine|alright|"
                 r"bye|good ?bye|see you|noted|understood|that helps|helpful|👍|🙏)[\s!.,🙂😊]*$", re.I)

IN_SCOPE_EXAMPLES = [
    "How many leaves do I have left?", "Who is my reporting manager?", "What is the work from home policy?",
    "Where do I collect my laptop?", "How do I reset my password?", "What are the holidays this year?",
    "How many employees work in Gachibowli?", "How do I claim travel reimbursement?", "When does my probation end?",
    "Raise an IT ticket for my VPN", "Apply for casual leave tomorrow", "What is the notice period?",
]
OFF_SCOPE_EXAMPLES = [
    "Who won the cricket match yesterday?", "Recommend a good movie", "Who should I vote for?",
    "Write a python function to sort a list", "What is the capital of France?", "Tell me a joke",
    "What is the weather today?", "What is the bitcoin price?", "Give me a biryani recipe",
    "Who is the best actor in Tollywood?", "Explain quantum physics", "Write a poem about the sea",
]


def is_ack(question: str) -> bool:
    return bool(ACK.match(question))


def off_topic_category(question: str) -> str | None:
    """Strong off-topic signal with no work context, e.g. sport, films, politics, coding, trivia."""
    for cat, rx in _OFF.items():
        if rx.search(question):
            # "IT ticket for python install" or "holiday on election day" stay in scope
            if cat in ("coding", "politics", "personal_misc") and re.search(
                    r"\b(install|licen[cs]e|access|laptop|ticket|it desk|vpn|policy|holiday|leave|office)\b", question, re.I):
                continue
            if cat == "sports" and re.search(r"\b(company|office|team outing|tournament at work|sports day|offsite)\b", question, re.I):
                continue
            return cat
    return None


@lru_cache(maxsize=2)
def _centroids(model: str):
    try:
        vin = embeddings.embed_texts(IN_SCOPE_EXAMPLES, task="RETRIEVAL_QUERY")
        vout = embeddings.embed_texts(OFF_SCOPE_EXAMPLES, task="RETRIEVAL_QUERY")
    except embeddings.EmbeddingError:
        return None
    return vin, vout


def semantic_off_topic(question: str) -> bool | None:
    """True/False when smart search is on and the decision is clear; None when unavailable or unsure."""
    if not embeddings.enabled():
        return None
    cents = _centroids(embeddings.model_id())
    q = embeddings.query_vector(question)
    if not cents or q is None:
        return None
    vin, vout = cents
    s_in = max(embeddings.cosine(q, v) for v in vin)
    s_out = max(embeddings.cosine(q, v) for v in vout)
    if s_out - s_in > 0.05:
        return True
    if s_in - s_out > 0.05:
        return False
    return None


def classify(question: str, *, has_intent: bool) -> str:
    """'in' | 'out' | 'unsure'. has_intent = an HR/IT intent already matched the question."""
    if is_ack(question):
        return "in"
    cat = off_topic_category(question)
    org = bool(ORG_CUES.search(question))
    if cat and not (org and cat in ("general_knowledge", "math")):
        return "out"
    if has_intent or org:
        return "in"
    sem = semantic_off_topic(question)
    if sem is True:
        return "out"
    if sem is False:
        return "in"
    return "unsure"


REJECT = ("I'm AskVKnow, your workplace assistant, so I can only help with company topics: HR, leave, WFH, "
          "policies, IT help, onboarding, your team and our branches. Is there something work-related I can help with?")
UNSURE = ("I'm not sure that's something I can help with. I answer questions about HR, leave, WFH, company policies, "
          "IT support, onboarding, your team and our branches. Could you rephrase it as a work question?")
