"""Loads help centre articles and works out which ones are out of date.

Each article file looks like:

    # Title
    <blank>
    Article: A01
    Last updated: 2026-06-02
    <blank>
    body...
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


@dataclass
class Article:
    id: str
    title: str
    updated: date
    body: str
    superseded_by: str | None = None  # set when a newer article contradicts this one
    conflict_note: str = ""

    @property
    def active(self) -> bool:
        return self.superseded_by is None

    def render(self) -> str:
        return (
            f'<article id="{self.id}" title="{self.title}" last_updated="{self.updated.isoformat()}">\n'
            f"{self.body}\n</article>"
        )


_HEADER = re.compile(
    r"^#\s*(?P<title>.+?)\s*$.*?^Article:\s*(?P<id>A\d+)\s*$.*?^Last updated:\s*(?P<date>\d{4}-\d{2}-\d{2})\s*$",
    re.M | re.S,
)


def parse_article(text: str) -> Article:
    m = _HEADER.search(text)
    if not m:
        raise ValueError("article is missing its title / Article: / Last updated: header")
    body = text[m.end():].strip()
    return Article(
        id=m["id"],
        title=m["title"],
        updated=date.fromisoformat(m["date"]),
        body=body,
    )


@dataclass
class KnowledgeBase:
    articles: dict[str, Article] = field(default_factory=dict)

    @classmethod
    def load(cls, folder: Path) -> "KnowledgeBase":
        kb = cls()
        for path in sorted(folder.glob("*.md")):
            art = parse_article(path.read_text(encoding="utf-8"))
            if art.id in kb.articles:
                raise ValueError(f"duplicate article id {art.id} in {path}")
            kb.articles[art.id] = art
        if not kb.articles:
            raise ValueError(f"no articles found in {folder}")
        return kb

    @property
    def active(self) -> list[Article]:
        return [a for a in self.articles.values() if a.active]

    def apply_conflicts(self, conflicts: list[dict]) -> list[str]:
        """Mark the older article of each conflicting pair as superseded.

        The conflict list comes from an LLM audit (see audit.py) and is
        reviewed by a human, but the decision about *which* side is stale is
        made here from the dates, not trusted from the model.
        Returns human-readable log lines.
        """
        log = []
        for c in conflicts:
            a, b = self.articles.get(c.get("article_a")), self.articles.get(c.get("article_b"))
            if not a or not b or a.id == b.id:
                log.append(f"ignored conflict with unknown ids: {c}")
                continue
            if a.updated == b.updated:
                log.append(f"{a.id} and {b.id} conflict but share a date; both kept, needs human review")
                continue
            old, new = (a, b) if a.updated < b.updated else (b, a)
            old.superseded_by = new.id
            old.conflict_note = c.get("detail", "")
            log.append(f"{old.id} ({old.updated}) superseded by {new.id} ({new.updated}): {old.conflict_note}")
        return log

    def apply_audit_file(self, path: Path) -> list[str]:
        data = json.loads(path.read_text(encoding="utf-8"))
        return self.apply_conflicts(data.get("conflicts", []))

    def render_active(self) -> str:
        return "\n\n".join(a.render() for a in self.active)
