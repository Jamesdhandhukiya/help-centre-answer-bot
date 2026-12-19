"""One-off knowledge-base audit: find articles that contradict each other.

Run once whenever the help centre changes. The output (kb_audit.json) is meant
to be read by a person and committed; the bot then drops the older article of
each conflicting pair so the model never sees stale facts.
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from .knowledge_base import KnowledgeBase
from .llm import GeminiClient


class Conflict(BaseModel):
    article_a: str = Field(description="Article id, e.g. A01")
    article_b: str = Field(description="Article id, e.g. A02")
    topic: str
    detail: str = Field(description="The specific facts that disagree, quoting both articles")


class AuditResult(BaseModel):
    conflicts: list[Conflict]


AUDIT_SYSTEM = """You audit a customer help centre for contradictions.
List every pair of articles that state DIFFERENT facts about the same thing
(prices, speeds, fees, limits, durations, eligibility, procedures).
Only list real contradictions where a customer would get a different answer
depending on which article they read. Do not list articles that merely cover
related topics or add detail without disagreeing. Do not decide which is
correct; just report the pair and the facts that disagree."""


def run_audit(kb: KnowledgeBase, llm: GeminiClient, out_path: Path) -> AuditResult:
    everything = "\n\n".join(a.render() for a in kb.articles.values())
    result = llm.generate(AUDIT_SYSTEM, f"<help_centre>\n{everything}\n</help_centre>", AuditResult)
    out_path.write_text(json.dumps(result.model_dump(), indent=2), encoding="utf-8")
    return result
