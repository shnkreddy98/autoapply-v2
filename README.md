# autoapply-v2

[![tests](https://github.com/shnkreddy98/autoapply-v2/actions/workflows/tests.yml/badge.svg)](https://github.com/shnkreddy98/autoapply-v2/actions/workflows/tests.yml)

An LLM pipeline that finds job postings, tailors a resume to each one without
inventing experience, and fills the application in a real browser. It stops at the
final Submit for a person to review.

I built it for my own job search, and it has submitted 36 real applications across
Greenhouse, Ashby, Workday, iCIMS and custom career sites. Most of the work
went into the parts that make agents hard to trust: reliability on hostile pages,
measuring behaviour instead of eyeballing it, and keeping the model's claims true.

```mermaid
flowchart LR
    search["search/<br/>Brave discovery,<br/>budget-capped"] --> db[("Postgres<br/>jobs · user_jobs · RLS")]
    cli["autoapply CLI"] --> db
    db --> capture["JD capture<br/>(browser)"]
    capture --> queue[["tailor queue<br/>SKIP LOCKED"]]
    queue --> tailor["ai-assist tailor<br/>+ grounding guard"]
    tailor --> minio[("MinIO<br/>resumes · JDs")]
    tailor --> apply{"apply"}
    apply -->|det| det["det-autofill<br/>rules first,<br/>one-shot LLM fallback"]
    apply -->|agent| proxy["pruning MCP proxy<br/>→ Playwright MCP"]
    det --> review["pause before Submit<br/>(noVNC review)"]
    proxy --> review
```

## Design decisions

**Give the model page text, not the accessibility tree.** Small models flail on a
1,000-line ARIA snapshot and hallucinate element refs. The agent talks to a pruning
MCP proxy (`auto-browse/proxy/`) that returns only the visible text of a page. When
the model needs to act, it asks for the refs of specific labels (`fetch_aria`). Cheap
models then fill forms reliably, at about $0.02 per application on the bench below.

**Rules first, the LLM as a fallback.** `det-autofill/` classifies each form field
from its attributes, label and section against a rule table mined from 1,465 real
form fragments. It answers from the candidate's profile and calls the model once per
page, only for the fields it could not resolve. The rules alone answer 85.5% of
required fields, against an 80% CI gate.

**Tailoring is grounded, and the code enforces it, not only the prompt.** The tailor
rewrites a resume's summary, weakest bullets and Skills ordering for one JD through a
`replace` tool. Every edit goes through `ai-assist/grounding.py`, a deterministic
check that refuses any tool, metric or proper noun the base resume does not contain,
and tells the model which terms to drop. Terms it refused are the JD requirements the
candidate lacks, and they show up in `autoapply status` before you apply. An earlier
prompt (#18) told the model to treat the JD's tools as ones the candidate had used,
and it wrote a tool the candidate never touched into a real job's bullet. Removing
that instruction was not enough, because a prompt is a request, not a guarantee. The
guard is (see `ai-assist/tests/test_grounding.py`).

**A person stays in the loop.** By default the agent stops before the final Submit;
`--autosubmit` is an explicit opt-in. A captcha, an emailed code it cannot read, or
a question only the candidate can answer sends a push notification with a noVNC link,
and the run resumes on its own once the step is done. `autoapply continue JOB`
resumes an interrupted run from the live page. The live ATS check refuses to click
anything that reads like a final Submit.

**Measure it.** There are three layers:
- **Apply bench** (`auto-browse/bench/`): 20 local copies of real ATS forms, a
  synthetic applicant, and an answer key per field. It scores what the form actually
  received. A run where any model call failed is marked INVALID and left out of the
  means, and an "unbacked" column counts personal facts an engine made up.
- **Coverage gate** (`det-autofill/det_autofill/coverage.py`): rule coverage over
  the mined fragments.
- **Live ATS check** (`auto-browse/tools/ats_check.py`): one real posting per ATS,
  filled up to (never past) Submit, to catch the real sites changing.

**Multi-tenant from the schema up.** `jobs` is global and deduplicated by
normalized URL; ownership lives in `user_jobs`, and Postgres row-level security
isolates the per-user tables. Workers claim tailoring rows with
`FOR UPDATE SKIP LOCKED`, so any number of them can run against one queue. `api/`
adds Google Sign-In and sessions on top. It is built and tested, not deployed.

**Model-agnostic.** Every LLM call goes through an OpenAI-shaped interface: OpenRouter
(default), a self-hosted Ollama image (`open-model/`), or a Claude / ChatGPT
subscription through `claude -p` / `codex exec`, where tool calls are relayed as JSON
(`common/common/llm_cli.py`).

## Results

| What | Result | Reproduce |
|---|---|---|
| Rules-only fill, required fields (1,465 fragments, ~25 ATS) | **85.5%** answered, 87.2% matched (gate 80%) | `cd det-autofill && uv run python -m det_autofill.coverage` |
| Apply bench, agent engine (DeepSeek V4.1 Flash), 20 sites | **95.6%** mean score, 99.4% of required fields, 20/20 submitted, $0.40 total | `cd auto-browse && uv run python -m bench run --engine agent --model deepseek/deepseek-v4.1-flash` |
| Apply bench, det engine with no model | 67.5% mean score, free | `uv run python -m bench run --engine det --no-model` |
| Apply bench, det + one-shot LLM | 71.3% mean score, 15 model calls | `uv run python -m bench run --engine det --model deepseek/deepseek-v4.1-flash` |

Bench figures are from 2026-10-01. The gap between the engines is the current
roadmap: the agent is accurate but makes ~40 model calls per form, while det is
nearly free but loses on widgets it has no rule for yet (iCIMS, Workday,
SmartRecruiters).

## Engineering

- Six Python packages, each with its own tests (650+ in total). CI discovers them
  and runs one job per package against real Postgres and MinIO
  (`.github/workflows/tests.yml`).
- Tests run against a throwaway `jobs_test` database. `common.db` refuses to connect
  to anything else under pytest, after an early fixture wiped the live database.
- LLM paths are tested without network or keys: fake `claude` / `codex` executables
  (`common/common/testcli.py`) and scripted model replies drive the real agents.
- PRs read as write-ups of the failure they fix. For example, [#17](https://github.com/shnkreddy98/autoapply-v2/pull/17)
  covers how an unanswered file chooser left the browser in a modal state, so a whole
  batch read empty pages.

## Modules

| Module | What it owns |
|---|---|
| `auto-browse/` | the `autoapply` CLI, JD capture, the apply agent, the pruning MCP proxy, the apply bench |
| `det-autofill/` | the deterministic form filler: field classifier, option matching, fill and verify |
| `ai-assist/` | resume tailoring (with the grounding guard), application answers, cover letters |
| `search/` | Brave-based job discovery with a monthly budget cap |
| `api/` | FastAPI: Google Sign-In, sessions, per-user isolation through Postgres RLS |
| `common/` | shared library: Postgres, RLS, MinIO storage, job queue, LLM CLI adapter |
| `open-model/` | self-hosted, OpenAI-compatible Ollama image |
| `db/init.sql` | the schema |

Not built yet: a web UI (a dispatch-board frontend is in progress on a branch).

---

## Quickstart

Each module is a self-contained Python package managed with `uv`.

### 1. Shared infra (Postgres + MinIO)

```bash
docker compose up -d        # repo root; schema loads from db/init.sql on first boot
```

### 2. Onboard yourself (one-time)

```bash
cd auto-browse
uv run autoapply profile init --docx general.docx          # your facts + first role
uv run autoapply resume add de.docx --label de             # one resume per role
uv run autoapply resume add swe.docx --label swe
```

A profile has two halves. **Facts** — contact, address, work authorization,
relocation, EEO, certifications — are yours and the same for every role;
`profile init` asks for them with autofilled defaults (Enter keeps, `-` clears,
`--yes` accepts all). **Role resumes** are added per role: each `.docx` is stored
with a PDF rendering and parsed by an LLM (needs `OPENROUTER_API_KEY`) into that
role's work history, education and skills. An `.odt` or `.md` works too: it is
converted to `.docx` with LibreOffice first (Markdown needs a LibreOffice with
Markdown import, e.g. 26.2), and only the `.docx` is kept. A PDF is refused, since
tailoring edits the document text. `--docx` on `profile init` adds the
first role (`--label general` by default) and prefills your contact from it.

Roles are never merged. Tailoring, `ask` and the apply profile all use the role a
job was tailored from (`autoapply tailor --label de`), falling back to your default
role (the first one added; change it with `autoapply resume default`). When two
role resumes disagree on an employer's dates or on your current employer,
`resume add` says so. Inspect with `autoapply profile show [--label de]`; the JSON
a form filler reads is `autoapply profile export --label de`.

### 3. The `autoapply` CLI

Runs from `auto-browse/` (`uv run autoapply ...`). One front door over the whole
pipeline:

```bash
uv run autoapply jobs add https://boards.greenhouse.io/acme/jobs/42   # or --file urls.txt
uv run autoapply jobs list [--status jd_ready]     # your jobs only
uv run autoapply tailor                            # capture JDs + tailor resumes
                                                   # (needs auto-browse containers up:
                                                   #  cd auto-browse && docker compose up -d;
                                                   #  + OPENROUTER_API_KEY, LibreOffice)
uv run autoapply status [JOB]                      # pipeline state + scores + posted salary;
                                                   # [NFY] = JD rules out sponsorship and your
                                                   # profile needs it (skip: jobs skip JOB)
uv run autoapply jobs scan                         # re-read captured JDs for those limits and
                                                   # pay bands (free; capture does it for new JDs)
uv run autoapply resume show JOB [--open]          # download the tailored PDF
uv run autoapply cover JOB [--open]                # write a cover letter for the job (paid);
                                                   # stored with it, exported next to the resume
uv run autoapply gmail connect                     # optional: 2FA email access for apply
uv run autoapply apply JOB [--autosubmit]          # run the apply agent
uv run autoapply apply --all [--today]             # batch: every jd_ready job one by one
                                                   # (--today = only jobs added today;
                                                   #  skips already-submitted)
                                                   # desired salary is fitted into the JD's band
                                                   # (watch at http://localhost:6080/vnc.html;
                                                   #  pauses before final submit unless
                                                   #  --autosubmit, then it clicks Submit)
uv run autoapply continue JOB [--autosubmit]       # finish an interrupted run: keeps what
                                                   # the open browser page already has
```

`JOB` is a job id, an id prefix, or the posting URL. With more than one active
user, pass `--user <id|email>`; with a single user it's inferred.

**LLM provider.** Every LLM call (tailoring, `ask`, `cover`, resume parsing, the
apply agent, the det engine's fallback) goes to OpenRouter by default, billed per
call. To run on a Claude or ChatGPT subscription instead, sign in to that CLI once
(`claude`, or `npm i -g @openai/codex && codex login`) and pick it per run or for
good:

```bash
uv run autoapply --llm claude tailor               # `claude -p`, model CLAUDE_CLI_MODEL (default sonnet)
uv run autoapply --llm codex apply JOB             # `codex exec`, model CODEX_CLI_MODEL (default: codex's)
echo LLM_PROVIDER=claude >> auto-browse/.env       # every command, no flag
```

Each call is one stateless CLI run in an empty temp dir with your own CLAUDE.md,
hooks and plugins off and the CLI's tools disabled; tool use (the browser, the
resume editor) is relayed as JSON. Calls count against the plan's usage limits,
and each one starts a CLI process, so a browser-agent run is slower than on the
API. See `common/common/llm_cli.py`.

### 4. Other entry points

```bash
# Search (enqueues results for the single active user)
cd search && uv run python main.py

# Multi-user HTTP API (Google Sign-In; see api/README.md)
cd api && uv run uvicorn api.app:app
```

### 5. Tests

```bash
docker compose up -d                       # Postgres + MinIO, as above
cd ai-assist && uv run --dev pytest -q -rs # same in each package; CI runs exactly this
```

Fixtures create and truncate a separate `jobs_test` database and load `db/init.sql`
into it; they never touch `jobs-db`. No API keys are needed: LLM paths run against
scripted replies and fake CLIs. Browser tests in `auto-browse/` and `det-autofill/`
need `uv run playwright install chromium` once.
