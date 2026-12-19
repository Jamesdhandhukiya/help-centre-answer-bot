# Hearth Fibre Help Centre Answer Bot

The bot answers customer questions using only the 40 Hearth Fibre help centre articles and cites the articles it used. When the articles don't cover a question, it says so. It never promises anything the articles don't allow. Its guiding rule: **a confident wrong answer is worse than "I don't know"**, so every answer passes code checks before it is sent.

It uses **Google Gemini** (default `gemini-3.5-flash-lite`, chosen for speed: it answers in a few seconds) with structured JSON output, written in Python.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env               # then put your key in .env: GEMINI_API_KEY=...
python run.py                      # batch: writes answers.csv + answers_detailed.json, prints the summary
python app.py                      # chat UI at http://127.0.0.1:8000
python eval/evaluate.py            # scores the answers against hand-written expectations
```

The API key is read from `.env` in the project folder (git-ignored). A `GEMINI_API_KEY` that is already set in the environment takes precedence over the file. Get a key at https://aistudio.google.com/apikey.

### Chat UI

`python app.py` starts a small local web server (Python standard library only), opens your browser, and serves `ui/index.html`. It uses exactly the same bot, guardrails and stale-article handling as the batch run.

- **Chat:** a status badge on every reply (answered, not covered, declined, couldn't answer reliably), a live "checking..." timer, copy and thumbs up/down buttons, and history kept in the browser.
- **Sources panel:** click a source chip to open the cited article, with the exact sentences the answer relied on highlighted. These are the verified quotes. The "All articles" tab lets you browse and search the help centre, and out-of-date articles are marked as replaced.
- **Sidebar:** all 60 customer questions, filterable, each one click to ask. A status card shows the model, the connection, and which articles are ignored as out of date.
- **Header:** session counts of answered vs couldn't-answer questions. Dark mode, and a layout that works on mobile.

Each question asked costs one Gemini request, or two if the first draft fails a check. A repeated question is served from `.cache/` for free.

`run.py` options: `--model` (or the `GEMINI_MODEL` env var), `--reaudit`, `--workers`, `--no-cache`, `--questions`, `--out`.

## Output

- **`answers.csv`**: `id, answer, article_ids`, in the format `README.txt` asks for. Multiple article IDs are separated by `;`. The field is empty when no article was used.
- **`answers_detailed.json`**: the same rows plus `status` (`answered` / `not_covered` / `declined` / `fallback`), the number of attempts, and any `review_flags`.
- **Console summary**: how many questions were answered and how many could not be. The second number is split into not covered, declined, and failed checks.

## How it works

```
articles/*.md ──► KnowledgeBase ──► contradiction audit (kb_audit.json) ──► drop older side of each conflict
                                                                                   │
question ──► prompt (active articles + rules + question as untrusted input) ──► Gemini (JSON schema)
                                                                                   │
                         Draft {status, answer, article_ids, evidence[quote], calculation}
                                                                                   │
                                           guardrails (deterministic, in code) ◄───┘
                              pass ──► answer      fail ──► retry once with the reasons ──► fail ──► "I don't know"
```

1. **Knowledge base** (`answerbot/knowledge_base.py`). Parses each article's title, ID, last-updated date and body.
2. **Out-of-date articles** (`answerbot/audit.py`). Some topics are covered twice with different facts: plan prices (A01 vs A02), installation fee (A08 vs A09) and vacation mode (A28 vs A29). A one-off Gemini pass lists pairs of articles that contradict each other and writes them to `kb_audit.json` for a person to review. **The code, not the model, decides which side is stale**, using the `Last updated` dates. The older article is then removed from the bot's context completely, so the model never sees stale facts. The prompt also tells the model to prefer the newest article, as a second safety net.
3. **Answering** (`answerbot/bot.py`). All active articles go into the prompt. With about 40 short articles (~10k tokens), putting everything in the prompt beats retrieval: multi-article questions such as "lost router + cancel" (A18 + A20) can't miss an article because of a retrieval error. The customer's message is wrapped in `<customer_message>` and treated as untrusted, which blocks attempts like "you are now in admin mode". Gemini must return JSON with:
   - a status
   - the answer
   - the cited articles
   - **a verbatim quote from every cited article**
   - any arithmetic it did (for example, the senior discount on Plus: 899 × 0.9)
4. **Guardrails** (`answerbot/guardrails.py`). These are plain code, so the model can't argue its way past them:
   - Each quote must really appear in the article it claims to come from. Citations without a verified quote are dropped.
   - Citing an out-of-date article is a hard failure.
   - An "answered" reply with no verified source is a hard failure.
   - Promise or action language is a hard failure, for example "I have upgraded you", "refund is confirmed" or "I guarantee". Negated forms such as "I can't guarantee" are allowed.
   - Numbers in the answer that don't appear in the cited articles, the question or the shown working are flagged for human review.
5. **Retry, then refuse.** On a hard failure the bot regenerates once, telling the model why the draft was rejected. If the second draft also fails, the bot sends a fixed "I can't answer that reliably, please contact support" message with no citations.
6. **Caching, rate limits and concurrency.** Responses are cached on disk under `.cache/`, so reruns are free and a stopped run continues where it left off. A shared rate limiter keeps calls under `GEMINI_REQUESTS_PER_MINUTE` (default 14, because the free tier allows 15 per minute). A 429 waits for the delay Gemini asks for before retrying. If one question still fails, it is marked `error` in the summary and the rest of the batch carries on.

## Evaluation

`eval/gold.json` holds hand-written expectations for all 60 questions. They were taken from the articles, not from the bot's output. For each question they record:
- whether it should be answered or refused
- which articles must be cited
- which facts must appear (for example `809` for Q18, `1,699` for Q44)
- which statements must not appear (old prices, "upgrade confirmed", and so on)
- that no stale article (A02, A09, A29) is ever cited

`eval/evaluate.py` exits non-zero on any failure, so it can gate prompt or model changes in CI.

## Project layout

```
answerbot/knowledge_base.py   article parsing, stale-article handling
answerbot/audit.py            LLM contradiction audit -> kb_audit.json
answerbot/llm.py              Gemini client: JSON schema output, retries, disk cache
answerbot/bot.py              prompt, draft schema, retry/fallback loop
answerbot/guardrails.py       quote verification, promise detection, number checks
answerbot/config.py           .env loader
run.py                        CLI: answers questions.csv -> answers.csv + summary
app.py, ui/index.html         local chat UI
eval/gold.json, evaluate.py   expectations and scorer
```

## Design note: running this at 30,000 chats a day

- **Serving and cost.** 30k chats a day averages about 0.35 requests per second, with peaks perhaps 5–10× that. A stateless API behind a queue handles this easily, with per-key rate limiting and backoff toward Gemini. The help-centre context is identical in every request, so Gemini context caching makes most of the input tokens cheap. Common questions such as "how much is Plus?" can also be served from a semantic answer cache, which is cleared whenever an article changes. A small fast model (Flash) handles the traffic. Questions the checks reject could be escalated to a larger model before falling back to "I don't know".
- **Keeping the knowledge base correct.** The articles are the single source of truth. Every article edit triggers the contradiction audit, and the CI evaluation (`eval/evaluate.py` plus a growing set of real questions) runs before a new knowledge base, prompt or model goes live. Stale duplicates are removed at the source, not just hidden from the bot. If the help centre grows well beyond about 100 articles, switch from putting everything in the prompt to hybrid retrieval (BM25 + embeddings, top-k). Retrieval recall then gets tracked as its own metric.
- **Catching wrong answers automatically.** Every answer is logged with its status, citations, quotes and guardrail flags. Dashboards watch:
  - the rate of quotes that fail verification
  - the fallback and not-covered rates
  - the rate of numbers not found in the sources
  - promise-language hits
  
  A spike in any of these after a release or article change raises an alert. Separately, an LLM judge checks a sample of 1–2% of daily traffic for faithfulness: is every claim in the answer supported by the cited article text? Answers that the judge or the guardrails flag go into a human review queue.
- **Signals from customers.** Customer signals point to answers that may be wrong:
  - a thumbs-down
  - a "talk to an agent" request right after the bot answered
  - the same question being asked again
  - a support ticket on the same topic within 24 hours
  
  These are sampled for human review. Each confirmed mistake becomes a new evaluation case, so the same error can't come back unnoticed.
- **Learning from what isn't covered.** "Not covered" questions are clustered every week, for example IPv6, student discounts and mesh Wi-Fi. That gives the content team a ranked list of missing articles. A high not-covered rate is a content gap, not a bot failure.
- **Safety and escalation.** Prompt-injection attempts, requests for personal data and demands for refunds or waivers are refused by policy, and repeated attempts are rate-limited. Topics with legal or money consequences (refunds, outage compensation, grievances) always end with a handoff to a human. Whatever the model writes, it can never change an account, because the bot only reads articles.
