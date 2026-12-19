"""Thin Gemini wrapper: structured JSON output, retries, and an on-disk cache.

The cache makes reruns free and repeatable (same prompt -> same stored answer),
which matters when you iterate on guardrails or the evaluation script.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Type, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")


class RateLimiter:
    """Keeps requests under N per rolling minute across all threads (free tier: 15/min)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.sent: deque[float] = deque()
        self.lock = threading.Lock()

    def wait(self) -> None:
        if self.per_minute <= 0:
            return
        while True:
            with self.lock:
                now = time.monotonic()
                while self.sent and now - self.sent[0] >= 60:
                    self.sent.popleft()
                if len(self.sent) < self.per_minute:
                    self.sent.append(now)
                    return
                delay = 60 - (now - self.sent[0]) + 0.1
            time.sleep(delay)


def _retry_after(err: Exception) -> float | None:
    """Gemini 429s say how long to wait ("Please retry in 42.6s" / retryDelay '42s')."""
    m = re.search(r"retry in ([\d.]+)s", str(err)) or re.search(r"retryDelay'?: '?(\d+)s", str(err))
    return float(m.group(1)) if m else None


class GeminiClient:
    def __init__(self, model: str = DEFAULT_MODEL, cache_dir: Path | None = None, max_retries: int = 6):
        from google import genai  # imported lazily so offline tests don't need the SDK

        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            raise RuntimeError("Set GEMINI_API_KEY (get one at https://aistudio.google.com/apikey)")
        self._genai = genai
        # Hard per-request timeout so a slow or overloaded model can never hang the app.
        timeout_ms = int(float(os.environ.get("GEMINI_TIMEOUT_SECONDS", "60")) * 1000)
        self.client = genai.Client(http_options=genai.types.HttpOptions(timeout=timeout_ms))
        self.model = model
        self.cache_dir = cache_dir
        self.max_retries = max_retries
        self.limiter = RateLimiter(int(os.environ.get("GEMINI_REQUESTS_PER_MINUTE", "14")))
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, system: str, user: str, schema: Type[BaseModel]) -> Path | None:
        if not self.cache_dir:
            return None
        key = json.dumps([self.model, system, user, schema.model_json_schema()], sort_keys=True)
        return self.cache_dir / (hashlib.sha256(key.encode()).hexdigest()[:24] + ".json")

    def generate(self, system: str, user: str, schema: Type[T]) -> T:
        cache = self._cache_path(system, user, schema)
        if cache and cache.exists():
            return schema.model_validate_json(cache.read_text(encoding="utf-8"))

        types = self._genai.types
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=0.0,
            response_mime_type="application/json",
            response_schema=schema,
        )
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            self.limiter.wait()
            try:
                resp = self.client.models.generate_content(model=self.model, contents=user, config=config)
                result = resp.parsed if isinstance(resp.parsed, schema) else schema.model_validate_json(resp.text)
                if cache:
                    cache.write_text(result.model_dump_json(indent=2), encoding="utf-8")
                return result
            except Exception as e:  # rate limits, 5xx, malformed JSON
                code = getattr(e, "code", None)
                if isinstance(code, int) and 400 <= code < 500 and code != 429:
                    raise RuntimeError(f"Gemini rejected the request ({code}): {e}") from e
                if code == 429 and "PerDay" in str(e):
                    raise RuntimeError("Daily Gemini quota used up; try again tomorrow or use another key.") from e
                last_err = e
                wait = _retry_after(e) if code == 429 else None
                wait = (wait + 1) if wait else min(30, 2 ** attempt) + random.random()
                print(f"  [gemini] attempt {attempt + 1} failed ({code or type(e).__name__}), "
                      f"retrying in {wait:.0f}s", file=sys.stderr)
                time.sleep(wait)
        raise RuntimeError(f"Gemini call failed after {self.max_retries} attempts: {last_err}")
