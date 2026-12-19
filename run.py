"""Answer every question in questions.csv and write answers.csv.

    python run.py                       # uses GEMINI_API_KEY, writes answers.csv
    python run.py --reaudit             # re-run the knowledge-base contradiction audit first
    python run.py --ids Q08,Q23,Q44     # only these questions (saves API quota)
    python run.py --limit 5             # only the first 5 questions
    python run.py --questions my.csv --out my_answers.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from answerbot.config import load_dotenv

load_dotenv()  # must run before answerbot.llm reads GEMINI_MODEL

from answerbot.audit import run_audit  # noqa: E402
from answerbot.bot import FALLBACK_ANSWER, Answer, AnswerBot  # noqa: E402
from answerbot.knowledge_base import KnowledgeBase
from answerbot.llm import DEFAULT_MODEL, GeminiClient

ROOT = Path(__file__).parent


def safe_answer(bot: AnswerBot, qid: str, question: str) -> Answer:
    """One failed API call must not lose the whole batch: record it and carry on."""
    try:
        return bot.answer(qid, question)
    except Exception as e:
        print(f"  {qid}: API error, not answered: {str(e)[:120]}", file=sys.stderr)
        return Answer(qid, question, FALLBACK_ANSWER, [], "error", [f"API error: {str(e)[:200]}"])


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--articles", type=Path, default=ROOT / "articles")
    p.add_argument("--questions", type=Path, default=ROOT / "questions.csv")
    p.add_argument("--out", type=Path, default=None,
                   help="default: answers.csv, or answers_sample.csv when --ids/--limit is used")
    p.add_argument("--ids", default="", help="comma-separated question ids to run, e.g. Q01,Q18")
    p.add_argument("--limit", type=int, default=0, help="run only the first N questions")
    p.add_argument("--audit-file", type=Path, default=ROOT / "kb_audit.json")
    p.add_argument("--reaudit", action="store_true", help="re-run the contradiction audit")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args()

    kb = KnowledgeBase.load(args.articles)
    try:
        llm = GeminiClient(model=args.model, cache_dir=None if args.no_cache else ROOT / ".cache")
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.reaudit or not args.audit_file.exists():
        print(f"Auditing {len(kb.articles)} articles for contradictions...")
        run_audit(kb, llm, args.audit_file)
    for line in kb.apply_audit_file(args.audit_file):
        print("  KB:", line)
    print(f"Using {len(kb.active)} of {len(kb.articles)} articles (model: {args.model})\n")

    with args.questions.open(encoding="utf-8-sig", newline="") as f:
        questions = [(r["id"].strip(), r["question"].strip()) for r in csv.DictReader(f)]
    subset = bool(args.ids or args.limit)
    if args.ids:
        wanted = {i.strip().upper() for i in args.ids.split(",") if i.strip()}
        if unknown := wanted - {q[0] for q in questions}:
            print(f"error: unknown question ids {sorted(unknown)}", file=sys.stderr)
            return 2
        questions = [q for q in questions if q[0] in wanted]
    if args.limit:
        questions = questions[: args.limit]
    if args.out is None:
        args.out = ROOT / ("answers_sample.csv" if subset else "answers.csv")
    print(f"Answering {len(questions)} question(s): about {len(questions)}-{2 * len(questions)} Gemini calls "
          "(cached answers are free)\n")

    bot = AnswerBot(kb, llm)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        answers = list(pool.map(lambda q: safe_answer(bot, *q), questions))

    with args.out.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "answer", "article_ids"])
        for a in answers:
            w.writerow([a.id, a.answer, ";".join(a.article_ids)])

    detail_path = args.out.with_name(args.out.stem + "_detailed.json")
    detail_path.write_text(json.dumps([a.__dict__ for a in answers], indent=2, ensure_ascii=False), encoding="utf-8")

    for a in answers:
        mark = {"answered": "OK ", "not_covered": "N/C", "declined": "DEC", "fallback": "IDK", "error": "ERR"}[a.status]
        print(f"[{mark}] {a.id} {a.question[:70]}")
        print(f"       -> {a.answer[:160]}{'...' if len(a.answer) > 160 else ''}  [{';'.join(a.article_ids)}]")
        for fl in a.review_flags:
            print(f"       ! {fl}")

    counts = {s: sum(a.status == s for a in answers) for s in ("answered", "not_covered", "declined", "fallback", "error")}
    could_not = len(answers) - counts["answered"]
    print("\n" + "=" * 60)
    print(f"Questions:            {len(answers)}")
    print(f"Answered:             {counts['answered']}")
    print(f"Could not answer:     {could_not}")
    print(f"  not covered by articles: {counts['not_covered']}")
    print(f"  declined (unsafe / off-topic): {counts['declined']}")
    print(f"  failed checks, said 'I don't know': {counts['fallback']}")
    if counts["error"]:
        print(f"  API errors (rerun to retry; finished answers are cached): {counts['error']}")
    print(f"Answers flagged for human review: {sum(bool(a.review_flags) for a in answers)}")
    print(f"Wrote {args.out} and {detail_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
