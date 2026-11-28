# LogSense AI Agent Service

Story 1 of the delivery backlog: **a technician's message becomes a structured,
traceable maintenance record.**

```
message ──▶ raw record ──▶ extraction ──▶ machine ──▶ confidence ──▶ record
            (immutable)     (LLM)          resolution   routing       or review queue
```

Covers backlog stories `LS-060`, `LS-061`, `LS-063`, `LS-064`, `LS-070`, `LS-040`,
`LS-041`. WhatsApp delivery (`LS-170`–`LS-174`) is Story 2 — the pipeline is already
shaped for it, which is why ingestion is idempotent on a provider message id.

## Run it in 30 seconds — no API key needed

The deterministic offline adapter means you can review the whole pipeline before any
provider credentials or Meta onboarding exist.

```bash
cd services/ai-agent
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

.venv/bin/python -m logsense_ai.cli --provider fake demo
```

```
  [Ramesh] Line 3 ka conveyor motor band tha, bearing change kiya, 2 ghante
      AUTO-APPROVED  confidence=0.88
      machine: Line 3 Conveyor Motor

  [Suresh] MTR brng noise L3 conv, replcd 6205ZZ, algnmnt chk, OK
      -> PENDING_REVIEW  confidence=0.88
      flags:   machine_ambiguous: Line 3 Conveyor Motor (1.00) vs Line 3 Conveyor Gearbox (1.00)

  [Priya] लाइन 2 कैपिंग मोटर गरम हो रहा था, बेयरिंग बदला, डेढ़ घंटा बंद
      AUTO-APPROVED  confidence=0.88
      machine: Line 2 Capping Motor
  ...
  auto-approved 4/6 (67%)  |  2 queued for review
```

Both queued messages are queued for *correct* reasons. `"L3 conv"` genuinely could be
the Line 3 conveyor **motor** or its **gearbox** — a human decides once, an alias is
written, and the question is never asked again. `"machine kharab hai"` genuinely says
nothing. **Refusing to guess is the feature.**

## Run it against a real model

```bash
cp .env.example .env    # put your key in .env — it is git-ignored
.venv/bin/python -m logsense_ai.cli demo
```

Two providers are supported behind one port. Adding the second required **no change to
any call site** — extraction, the Copilot and the guardrail neither know nor care which
provider answered.

```bash
# OpenAI
LOGSENSE_LLM_PROVIDER=openai LOGSENSE_LLM_API_KEY=sk-...

# Google Gemini
LOGSENSE_LLM_PROVIDER=gemini LOGSENSE_LLM_API_KEY=AQ...
LOGSENSE_LLM_MODEL_EXTRACT=gemini-3-flash-preview
LOGSENSE_LLM_THINKING_BUDGET=0     # extraction is mechanical; thinking costs 30% latency
```

### Measured against live Gemini

`gemini-3-flash-preview`, the six demo messages:

| | Deterministic fake | Live Gemini |
|---|---|---|
| Auto-approved | 4/6 (67%) | **4/6 (67%)** |
| Devanagari message confidence | 0.88 | **0.92** |
| Latency per row | ~10ms | 13.7s → **9.7s** with thinking off |
| Cost per 1,000 rows | — | ~₹22 *(at the configured rate table — set it for your provider)* |

The real model and the offline stand-in agree on the headline number, and the real one
is *better* on Devanagari. The two rejections were correct in both cases: one genuinely
ambiguous machine, one message that says nothing.

A Copilot answer, cross-checked claim by claim against SQL:

| Model's claim | SQL |
|---|---|
| "4 breakdown records" | 4 |
| "MTBF 92.0 days" | 92.0 |
| "MTTR 3.23 hours" | 3.23 |
| "2.5 to 4.2 hours" | 2.5 – 4.2 |

Its one causal sentence — *"lubrication ki kami ya galat alignment ki wajah se"* — was
placed in a `HYPOTHESIS` block with the disclaimer attached, unprompted.

**Caveats worth knowing.** `gemini-3-flash-preview` is a preview model and returns 503
"high demand" intermittently, which the adapter retries. Google retires model aliases
without notice (`gemini-2.5-flash` is already closed to new users), so a retired alias
is treated as a permanent failure rather than retried forever. And the cost figures use
the configured rate table, whose defaults are OpenAI's — set them for your provider or
the numbers will be wrong.

## Ask it something (the AI part)

```bash
.venv/bin/python -m logsense_ai.cli --provider fake ask-demo
.venv/bin/python -m logsense_ai.cli --provider fake ask "6205ZZ bearing kahan lagi hai?" --trace
```

```
  Q: Line 3 conveyor motor kitni baar fail hua?
     intent=REPEATED_FAILURES  machine=Line 3 Conveyor Motor
     tools: reliability_kpis, machine_history

   [        ] Found 4 maintenance records matching this question.
   [  CALC  ] Mean interval between breakdowns 92.0 days over 4 breakdowns;
              mean repair time 3.23 hours.
              (4 records · 3/4 with a value)
   [  FACT  ] Recent records:
              - 2026-10-29: Bearing Failure — Bearing replaced
   [ GUESS  ] The intervals between these failures are regular, which can indicate
              a wear-driven or alignment-related cause rather than random failure.
              This is a hypothesis and requires engineering validation.
```

Every figure above came from SQL and was re-checked against that SQL after the model
wrote the sentence. `CALC` carries its coverage; `FACT` carries citations to real rows;
`GUESS` carries a disclaimer and may contain no numbers of its own.

### Why you can trust the numbers

The model never does arithmetic. It understands the question and phrases the answer;
every figure is computed by `analytics/` and injected as data. After composition, a
deterministic guardrail re-reads the answer and rejects anything ungrounded:

| Check | On violation |
|---|---|
| Every numeral in `FACT`/`CALCULATED` appears in this run's tool output | block dropped, action logged |
| Every `FACT` block has a resolvable citation | block dropped |
| Causal language outside a `HYPOTHESIS` | force-relabelled, disclaimer attached |
| A `HYPOTHESIS` contains no new numerals | numeral replaced with `[unavailable]` |
| No records matched | says "no data, not zero downtime" |

Point a deliberately lying model at it and watch:

```bash
.venv/bin/python -m pytest tests/test_copilot.py -k hallucinated -q
```

The fake asserts *"Total downtime was 999.9 hours across 4242 records"*, cites a
record that does not exist, and claims a root cause. What reaches the user is the real
figure, no uncited claim, and the causal sentence demoted to a labelled hypothesis.

### API

```bash
curl -s localhost:8000/api/v1/assistant/ask -H 'content-type: application/json' -d '{
  "plant_id": "<id>",
  "question": "Line 3 ke conveyor motor pe pichle 2 saal mein kya kya hua?",
  "include_trace": false
}' | jq
```

`blocks[].label` is the trust contract: a client renders its badge straight from the
label and never decides for itself what counts as a fact. `include_trace` is opt-in so
a mobile client is not forced to download the full step trace.

## Database

SQLite by default so there is nothing to install. For MySQL or PostgreSQL, set the URL
and credentials — **a JDBC URL works as-is**, so the connection string can be pasted
straight from a Java-side config:

```bash
.venv/bin/pip install -e ".[mysql]"        # or ".[postgres]"

export LOGSENSE_DATABASE_URL='jdbc:mysql://127.0.0.1:3306/mip_db?useSSL=false&serverTimezone=UTC'
export LOGSENSE_DB_USERNAME='mip_user'
export LOGSENSE_DB_PASSWORD='...'          # keep it out of the URL

.venv/bin/alembic upgrade head
```

Credentials are deliberately **not** part of the URL: that value is logged and reported
on `/health`, so it is password-masked there and the credentials live in their own
settings. Translation drops JDBC-only flags a Python driver rejects
(`createDatabaseIfNotExist`, `serverTimezone`, `allowPublicKeyRetrieval`), percent-escapes
the password (an unescaped `@` otherwise splits off the host and fails as a *DNS* error,
not an auth one), and forces `utf8mb4` — MySQL's 3-byte `utf8` alias cannot store
Devanagari, so a Hindi machine name would be silently corrupted.

`createDatabaseIfNotExist=true` is intentionally not honoured. Creating a schema as a
side effect of connecting hides a real decision; create the database once, deliberately,
and let migrations manage what is inside it.

### Verified against MySQL, not assumed

The suite runs on in-memory SQLite by default (fast, no services). Point it at the real
engine to catch dialect bugs — collation, JSON handling, `VARCHAR` index limits,
timezone-naive `DATETIME`:

```bash
export LOGSENSE_TEST_DATABASE_URL='mysql+pymysql://user:pw@127.0.0.1:3306/logsense_test?charset=utf8mb4'
.venv/bin/python -m pytest -q
```

All tests pass on both. On MySQL 10.11 the schema keeps `utf8mb4_unicode_ci`, the
`NOT NULL` + `RESTRICT` provenance constraint and every `CHECK`; `डेढ़ घंटा` round-trips
and still parses to 1.5 hours.

## Run the API

```bash
.venv/bin/alembic upgrade head
.venv/bin/python -m logsense_ai.cli seed
.venv/bin/uvicorn logsense_ai.api.main:app --reload     # docs at /docs
```

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/messages` | Ingest one technician message |
| `GET /api/v1/plants/{id}/records` | Records that were accepted |
| `GET /api/v1/plants/{id}/review-queue` | Extractions needing a human, worst first |
| `POST /api/v1/assistant/ask` | Ask a question, get a verified, cited answer |
| `GET /api/v1/raw-records/{id}` | **View Source** — the original message, verbatim |
| `GET /health` | Liveness + configured provider |

## What is enforced, not just intended

| Principle | How it is enforced |
|---|---|
| Raw data is immutable | `raw_records` is written once; `RESTRICT` FK blocks deletion while referenced — proven by a test that fails without it |
| Every record has provenance | `maintenance_records.raw_record_id` is `NOT NULL`. A record without a source is unrepresentable |
| Low confidence goes to a human | Multiplicative scoring against a per-plant threshold; ambiguity blocks approval regardless of score |
| Never guess a number | Downtime is parsed deterministically or left `null`. Null is counted in coverage; zero would corrupt every total |
| Retries never duplicate | Ingestion is idempotent on `(source, external_id)` — a WhatsApp redelivery cannot double a plant's downtime |
| Provider outage loses nothing | The raw record is **committed** before the LLM is called (a flush would be undone by the rollback); failures become retryable rows |
| A dead end fails fast | An exhausted quota or bad key is not retried — the error says "add credits", not "provider unavailable" after 6s of backoff |
| Tenancy from day one | `tenant_id` on every table from the first migration; resolution is plant-scoped |

## Layout

```
src/logsense_ai/
  config.py            settings; every secret from the environment
  dburl.py             JDBC -> SQLAlchemy translation, password redaction
  db.py                engine, session scope, declarative base
  domain/              enums + ORM models (the invariants live here)
  llm/                 provider port, OpenAI + Gemini adapters, deterministic fake
  extraction/          Hinglish dictionary, schema, prompts, service
  resolution/          exact → alias → fuzzy machine resolver
  analytics/           deterministic SQL statistics — every number starts here
  agent/               tool registry, budgeted runtime, guardrail, Copilot
  ingest/              pipeline + confidence scoring
  api/                 FastAPI surface
  cli.py               demo / ingest / show
```

## Development

```bash
.venv/bin/python -m pytest -q --cov=logsense_ai   # 191 tests, 88% coverage
.venv/bin/ruff check src tests
.venv/bin/ruff format src tests
```

Tests never call a live provider: CI that depends on someone else's uptime is CI that
fails during their incident.

## Notes for the next story

- **The dictionary is the moat, not the model.** `extraction/dictionary.py` is shared by
  extraction and (from Story 3) search, so the two can never disagree about what
  `brng` means. Devanagari entries need the Devanagari block in the tokeniser — a plain
  `\w` splits `मोटर` into `म` + `टर` and silently kills every Hindi/Marathi entry.
- **Fuzzy scoring is fragile.** `partial_token_set_ratio` and `WRatio` both saturate at
  ~100 for every candidate on these strings; only `token_set_ratio` discriminates. Name
  and asset code are scored separately — concatenating them dilutes an exact match.
- **The semantic (embedding) resolution stage is deliberately absent.** It needs an
  embedding provider and a backfill job; the first three stages carry most plants and
  alias learning closes the gap faster.
- **Alias learning is not wired up yet.** The `machine_aliases` table and the resolver
  stage exist; the validation action that *writes* an alias from a human correction is
  `LS-072`, in Story 3.
