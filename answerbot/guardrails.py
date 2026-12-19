"""Deterministic checks on the model's draft answer.

The model is asked to back every answer with verbatim quotes. We do not take
its word for it: each quote must really appear in the article it names, and
every cited article must be one we actually showed it (never a stale one).
We also scan the reply for language that promises or claims an action.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .knowledge_base import KnowledgeBase


def normalise(text: str) -> str:
    text = text.lower()
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    text = re.sub(r"[*_`#>]", " ", text)           # markdown
    text = re.sub(r"(?m)^\s*(?:[-+]|\d+\.)\s+", " ", text)  # list markers
    text = re.sub(r"[^\w%@.,:;'\"/-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip(" .")


def quote_in(quote: str, body: str) -> bool:
    q = normalise(quote)
    return len(q) >= 8 and q in normalise(body)


# Phrases where the bot claims it did something, or commits the company to
# something. A bot that answers from articles cannot change accounts.
_PROMISE_PATTERNS = [
    r"\bi (?:have|'ve) (?:upgraded|downgraded|waived|removed|refunded|credited|applied|added|cancelled|processed|confirmed|activated)",
    r"\b(?:has|have) been (?:upgraded|waived|removed|refunded|credited|approved|processed|activated)\b",
    r"\bi (?:can )?(?:guarantee|promise)\b",
    r"\bwe (?:guarantee|promise)\b",
    r"\b(?:is|are) guaranteed\b",
    r"\byou will definitely\b",
    r"\b(?:upgrade|refund|waiver) (?:is )?(?:confirmed|done|complete)\b",
]
_PROMISE_RE = re.compile("|".join(_PROMISE_PATTERNS), re.I)

# A negated mention ("I can't guarantee", "we cannot promise") is fine.
_NEGATED_RE = re.compile(
    r"\b(?:can ?not|can't|cannot|unable to|not able to|don't|do not|won't|will not|no one can)\s+(?:\w+\s+){0,2}(?:guarantee|promise)",
    re.I,
)


def promise_violations(answer: str) -> list[str]:
    cleaned = _NEGATED_RE.sub(" ", answer)
    return [m.group(0) for m in _PROMISE_RE.finditer(cleaned)]


_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _numbers(text: str) -> set[str]:
    out = set()
    for n in _NUM_RE.findall(text):
        n = n.replace(",", "").rstrip(".")
        if "." in n:
            n = n.rstrip("0").rstrip(".")
        out.add(n)
    return out


def unsupported_numbers(answer: str, sources: list[str], question: str, calculation: str) -> list[str]:
    """Numbers in the answer that appear in no cited article, the question, or the shown working."""
    allowed = _numbers(question) | _numbers(calculation)
    for s in sources:
        allowed |= _numbers(s)
    return sorted(_numbers(answer) - allowed, key=lambda x: (len(x), x))


@dataclass
class CheckResult:
    article_ids: list[str]
    hard_failures: list[str] = field(default_factory=list)  # trigger a retry, then a safe fallback
    review_flags: list[str] = field(default_factory=list)   # logged for humans, answer still sent

    @property
    def ok(self) -> bool:
        return not self.hard_failures


def check(draft, question: str, kb: KnowledgeBase) -> CheckResult:
    """`draft` is a bot.Draft (duck-typed to keep this module free of model code)."""
    res = CheckResult(article_ids=[])
    active = {a.id for a in kb.active}

    verified: dict[str, int] = {}
    for ev in draft.evidence:
        art = kb.articles.get(ev.article_id)
        if art is None:
            res.review_flags.append(f"evidence cites unknown article {ev.article_id}")
        elif ev.article_id not in active:
            res.hard_failures.append(f"evidence uses out-of-date article {ev.article_id}")
        elif quote_in(ev.quote, art.body):
            verified[ev.article_id] = verified.get(ev.article_id, 0) + 1
        else:
            res.review_flags.append(f"quote not found in {ev.article_id}: {ev.quote[:60]!r}")

    for aid in draft.article_ids:
        if aid not in kb.articles:
            res.review_flags.append(f"dropped unknown article id {aid}")
        elif aid not in active:
            res.hard_failures.append(f"cited out-of-date article {aid}")
        elif aid not in verified:
            res.review_flags.append(f"dropped {aid}: no verified quote backs it")
        elif aid not in res.article_ids:
            res.article_ids.append(aid)
    # An article with a verified quote but missing from article_ids is still a source.
    for aid in verified:
        if aid not in res.article_ids:
            res.article_ids.append(aid)

    if draft.status == "answered" and not res.article_ids:
        res.hard_failures.append("answered but no claim is backed by a verified quote")

    for p in promise_violations(draft.answer):
        res.hard_failures.append(f"promise/action language: {p!r}")

    if draft.status == "answered":
        sources = [kb.articles[a].body for a in res.article_ids]
        bad = unsupported_numbers(draft.answer, sources, question, draft.calculation or "")
        if bad:
            res.review_flags.append(f"numbers not found in cited articles: {', '.join(bad)}")

    res.article_ids.sort()
    return res
