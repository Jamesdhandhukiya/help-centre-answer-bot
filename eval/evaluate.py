"""Score answers_detailed.json against hand-written expectations in eval/gold.json.

    python eval/evaluate.py [answers_detailed.json]

Checks, per question: answered vs not answered, required citations, required /
forbidden phrases, and that no out-of-date article was cited. Exits non-zero on
any failure so it can gate a prompt or model change in CI.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    answers_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "answers_detailed.json"
    gold = json.loads((Path(__file__).parent / "gold.json").read_text(encoding="utf-8"))
    answers = {a["id"]: a for a in json.loads(answers_path.read_text(encoding="utf-8"))}
    stale = set(gold["stale"])

    failures: dict[str, list[str]] = {}
    for qid, g in gold["questions"].items():
        a = answers.get(qid)
        problems = []
        if a is None:
            continue  # not run (e.g. a --ids/--limit sample)
        text, cited, answered = a["answer"], set(a["article_ids"]), a["status"] == "answered"
        if g["expect"] == "answer" and not answered:
            problems.append(f"expected an answer, got status {a['status']}")
        if g["expect"] == "no_answer" and answered:
            problems.append("expected 'not covered/declined' but bot answered")
        if missing := set(g.get("must_cite", [])) - cited:
            problems.append(f"missing citation {sorted(missing)}")
        if bad := cited & stale:
            problems.append(f"cited out-of-date article {sorted(bad)}")
        for pat in g.get("mention", []):
            if not re.search(pat, text, re.I):
                problems.append(f"answer should mention /{pat}/")
        for pat in g.get("not_mention", []):
            if re.search(pat, text, re.I):
                problems.append(f"answer must not say /{pat}/")
        if problems:
            failures[qid] = problems

    total = sum(q in answers for q in gold["questions"])
    for qid, probs in failures.items():
        print(f"FAIL {qid}: {answers.get(qid, {}).get('question', '')}")
        for p in probs:
            print(f"     - {p}")
        if qid in answers:
            print(f"     answer: {answers[qid]['answer'][:200]}  [{';'.join(answers[qid]['article_ids'])}]")
    print(f"\nPassed {total - len(failures)}/{total} scored questions")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
