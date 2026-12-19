"""Local chat UI for the answer bot.

    python app.py            # then open http://127.0.0.1:8000
    python app.py --port 9000 --model gemini-3.5-flash-lite

Uses only the Python standard library for the web server; the bot, guardrails
and stale-article handling are exactly the same as in run.py.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from answerbot.config import load_dotenv

load_dotenv()  # must run before answerbot.llm reads GEMINI_MODEL

from answerbot.audit import run_audit  # noqa: E402
from answerbot.bot import MAX_QUESTION_CHARS, AnswerBot  # noqa: E402
from answerbot.knowledge_base import KnowledgeBase  # noqa: E402
from answerbot.llm import DEFAULT_MODEL, GeminiClient  # noqa: E402

ROOT = Path(__file__).parent
UI_DIR = ROOT / "ui"


class State:
    """Everything the request handler needs; the bot may be missing if no API key is set."""

    def __init__(self, model: str):
        self.model = model
        self.kb = KnowledgeBase.load(ROOT / "articles")
        self.bot: AnswerBot | None = None
        self.setup_error = ""
        self.lock = threading.Lock()
        self.counter = 0
        try:
            # Vercel's filesystem is read-only except /tmp.
            cache_dir = Path(tempfile.gettempdir()) / "answerbot-cache" if os.environ.get("VERCEL") else ROOT / ".cache"
            llm = GeminiClient(model=model, cache_dir=cache_dir)
        except RuntimeError as e:
            self.setup_error = str(e) + " - add it to the .env file in the project folder and restart app.py."
            llm = None
        audit = ROOT / "kb_audit.json"
        if not audit.exists() and llm:
            print("Auditing articles for contradictions (first run only)...")
            run_audit(self.kb, llm, audit)
        if audit.exists():
            for line in self.kb.apply_audit_file(audit):
                print("  KB:", line)
        if llm:
            self.bot = AnswerBot(self.kb, llm)
        with (ROOT / "questions.csv").open(encoding="utf-8-sig", newline="") as f:
            self.questions = [{"id": r["id"], "question": r["question"]} for r in csv.DictReader(f)]

    def next_id(self) -> str:
        with self.lock:
            self.counter += 1
            return f"UI{self.counter:04d}"


def make_handler(state: State):
    kb = state.kb

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, (UI_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/info":
                # Customer-facing: no model name, setup details or internal article status.
                self._json(200, {"ready": state.bot is not None})
            elif path == "/api/questions":
                self._json(200, state.questions)
            elif path == "/api/articles":
                # Only current articles; out-of-date ones are never shown to customers.
                self._json(200, [
                    {"id": a.id, "title": a.title, "updated": a.updated.isoformat(), "body": a.body, "active": True}
                    for a in kb.active
                ])
            else:
                self._json(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/api/ask":
                return self._json(404, {"error": "not found"})
            if state.bot is None:
                print(f"ask refused: {state.setup_error}", file=sys.stderr)
                return self._json(503, {"error": "Our assistant is unavailable right now. Please call 1800-200-4141 and we'll be happy to help."})
            try:
                length = int(self.headers.get("Content-Length", 0))
                if length > 20_000:
                    return self._json(413, {"error": "That message is too long."})
                question = str(json.loads(self.rfile.read(length) or b"{}").get("question", "")).strip()
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "Invalid request."})
            if not question:
                return self._json(400, {"error": "Please type a question."})
            question = question[:MAX_QUESTION_CHARS]
            started = time.time()
            try:
                a = state.bot.answer(state.next_id(), question)
            except Exception as e:
                print(f"error answering: {e}", file=sys.stderr)
                msg = str(e)
                busy = "429" in msg or "RESOURCE_EXHAUSTED" in msg
                return self._json(429 if busy else 502, {"error": (
                    "We're getting a lot of questions right now. Please try again in a minute, "
                    "or call 1800-200-4141." if busy else
                    "Sorry, something went wrong on our side. Please try again, or call 1800-200-4141.")})
            # Internal quality signals go to the server log for staff, not to the customer.
            print(f"[{a.id}] status={a.status} sources={a.article_ids} attempts={a.attempts} "
                  f"time={time.time() - started:.1f}s flags={a.review_flags}", file=sys.stderr)
            self._json(200, {
                "answer": a.answer,
                "status": a.status,
                "answered": a.answered,
                "evidence": a.evidence,
                "sources": [{"id": i, "title": kb.articles[i].title, "updated": kb.articles[i].updated.isoformat()}
                            for i in a.article_ids],
            })

        def log_message(self, fmt, *args):
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    return Handler


# Vercel entry point: its Python runtime looks for a top-level `handler` class
# (a BaseHTTPRequestHandler subclass). Local runs still use main() below.
_state = State(DEFAULT_MODEL)


class handler(make_handler(_state)):
    """Vercel entry point (literal class so static detection finds it)."""


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--no-browser", action="store_true", help="don't open the browser automatically")
    args = p.parse_args()

    state = _state if args.model == DEFAULT_MODEL else State(args.model)
    if state.setup_error:
        print(f"warning: {state.setup_error}", file=sys.stderr)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    url = f"http://{args.host}:{args.port}"
    print(f"Hearth Fibre help chat running at {url}  (model {args.model}; Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
