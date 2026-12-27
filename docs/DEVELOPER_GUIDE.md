# Developer Guide

Practical, task-oriented notes for extending BioAnalyzer-Backend. 
This guide is about *how to add to it* without breaking conventions that
aren't obvious from reading any single file.

## Environment

```bash
pip install -e .[dev]          # local install with test/lint tooling
./run_tests.sh                 # full suite, inside the prebuilt Docker image (recommended)
pytest tests/ -v                # if you have the full dependency set installed locally
```

Docker is recommended for day-to-day work because the full dependency set
(PyTorch, transformers, sentence-transformers) is heavy; the prebuilt image
already has it. Either path runs the same tests.

## Extending the field-extraction pipeline

The five BugSigDB curation fields (Host Species, Body Site, Condition,
Sequencing Type, Sample Size) flow through a fixed shape end to
end: `app/services/bugsigdb_analyzer/` extracts raw text per field via an
LLM call, then `app/normalization/*.py` maps that raw text to a controlled
vocabulary term, returning a `NormalizedTerm` (`app/normalization/types.py`).

**If you're adding a new normalization rule to an existing field** (e.g. a
new disease alias in `condition.py`, a new sequencing-method alias in
`sequencing_type.py`): add the entry to that module's lookup dict. Two
things to check before you do:

1. **Longest-match lookups pick the longest matching *key*, not the most
   scientifically specific one.** `host_species.py` and `condition.py` both
   had real bugs from this: short, specific terms ("mice", "IBD") lost to
   longer, generic ones ("adult", "controls") that happened to also appear
   in the same sentence. Before adding a new key, ask whether it's a
   generic word that could co-occur with an unrelated specific term in the
   same sentence - if so, it needs the same kind of "specific terms win"
   guard those two modules now have, not a bare lookup entry.
2. Check whether the term is already covered by a *different* key with
   different casing/pluralization rather than adding a near-duplicate.

**If you're adding a wholly new field** (beyond the six BugSigDB fields):
expect to touch, in order: the extraction prompt
(`bugsigdb_analyzer/constants.py`'s `EXTRACTION_PROMPT`), the payload-to-
field-result mapping (`field_extraction.py`'s
`_field_results_from_unified_payload`), a new `app/normalization/<field>.py`
if it needs controlled-vocabulary mapping, the CSV/table column lists in
`scripts/cli_rendering.py`, and the curator-desk CSV contract
(`docs/CURATOR_DESK_CSV_FORMAT.md`) - that last one is consumed by
`curator_table`/`curator_table_r`, so a field rename or column reorder there
is a cross-repo breaking change, not just a local one.

## The `_pkg` self-import pattern (why it exists, when you need it)

`app/services/bugsigdb_analyzer/singletons.py`, `simple_analysis.py`, and
`rag_analysis.py` all start with:

```python
import app.services.bugsigdb_analyzer as _pkg
...
cache_manager = _pkg.get_cache_manager()
```

instead of `from .singletons import get_cache_manager`. This isn't
stylistic - `tests/test_integration.py` patches names like
`@patch("app.services.bugsigdb_analyzer.PubMedRetriever")`, i.e. it patches
the attribute on the *package's* namespace. A direct `from .singletons
import get_cache_manager` binds the name at import time inside that
submodule, and `@patch` on the package wouldn't reach it. Going through
`_pkg.X(...)` defers the lookup to call time, against the package's own
(patchable) namespace.

**If you add a new submodule to this package that needs to call another
function the package re-exports** (anything listed in `__init__.py`'s
`__all__`), use the same `import app.services.bugsigdb_analyzer as _pkg`
pattern rather than a direct relative import - otherwise a test patching
the package-level name silently won't affect your new code.

## Credential masking is mandatory on every exception you log or return

`app/utils/credential_masking.py::mask_exception_message()` must wrap any
exception text that reaches a log line, a returned dict, or an HTTP
response. This has been the single most common bug class found in this
codebase's history (10+ call sites fixed across `bugsigdb_analyzer.py`,
`standalone_pubmed_retriever.py`, `gemini_qa.py`, `study_analysis.py`) -
`except Exception as e: logger.warning(f"...: {e}")` is the wrong pattern
even when the immediate exception looks harmless, because the *type* of
exception that lands in that branch isn't fixed - a future change upstream
could start raising something that embeds a credential, and nothing here
would catch it.

```python
# Wrong
except Exception as e:
    logger.warning(f"Thing failed: {e}")

# Right
except Exception as e:
    logger.warning("Thing failed: %s", mask_exception_message(e))
```

Routers have their own exception handling only when they bypass
`app/api/app.py`'s global handler (currently just
`study_analysis.py`, the global handler already calls `mask_exception_message`, but any *local*
try/except inside a service function still needs its own call before the
masked-or-not text gets logged or stored (e.g. in `job_store`).

## Analysis cache

`app/services/cache_manager.py` keeps one SQLite row per PMID in
`analysis_cache` (`cache/analysis_cache.db`). The rules for what is stored and
for how long live in `app/services/bugsigdb_analyzer/cache_policy.py`:

- Only LLM answers are cached; regex-fallback ("heuristic") results never are.
- A result made from the abstract alone because the PMC full-text fetch failed
  (timeout, NCBI error, unparsable XML) is cached with
  `metadata.full_text_status = "failed"` and the cause in
  `metadata.full_text_error`. It is reused for `INCOMPLETE_CACHE_VALIDITY_HOURS`
  (default 1) instead of `CACHE_VALIDITY_HOURS` (default 24), then recomputed;
  a later full-text result replaces it. It never replaces a fresh full-text
  row. Papers that are not in PMC, or runs with `USE_FULLTEXT=0`, are complete.
- The status is recorded only in the row's `metadata` column. The result
  returned by the API and written to the curator CSV is unchanged.
- Rows written before the status existed have none and count as complete.

### Known limitation: the cache key is the PMID alone

The v1 (`/api/v1/analyze`) and v2 (`/api/v2/analyze`) pipelines, and every
LLM model, read and write the same row. v2 never reads the cache, but it
overwrites the row, so a v1 request within the TTL may be answered with a v2
(RAG) result or one made by a different model. `refresh=true` on v1 bypasses
the cache.

Changing the key needs a migration. It has not been done, because:

- `pmid` is the table's `PRIMARY KEY`, and `INSERT OR REPLACE` relies on it;
- `cache/analysis_cache.db` sits on a bind mount shared by containers that may
  run different versions during a rollout; and
- `tests/test_integration.py` and `tests/test_cache_manager.py` pin the
  current interface.

A safe migration would be: add a new table keyed by
`(pmid, pipeline, model)`; write to it while still reading the old table as a
fallback for one TTL (24 h); then stop reading the old table. No in-place
`ALTER` of `analysis_cache`, so an older container keeps working on the old
table throughout.

## Daily candidate pipeline state

`scripts/candidate_daily_pipeline.py` (run daily by
`.github/workflows/curator-daily-update.yml`) records its progress in the
state file (`--state-file`, `data/candidate_papers_state.json` in the
workflow). It shares its state and retry code with the manual tool
`scripts/curator_daily_pipeline.py`, which describes the keys at the top. In
short:

- A PMID is added to `analyzed_pmids` only after its row has been written to
  the output CSV.
- `pending_pmids` is written before any paper is screened. A run that is
  killed leaves its PMIDs there, and the next run screens them first.
- Failed PMIDs (`failed_attempts`, `failed_at`) and parked ones (`given_up`)
  are retried from the state file whether or not the PubMed search still
  returns them. Before, a PMID was retried only if the search returned it
  again, so a paper that failed and then aged out of the search window was
  never analysed.
- Retry policy. The daily job uses the defaults in brackets; the flags exist
  only on the manual tool:
  - `--retry-interval-hours` [0, i.e. the next run]
  - `--max-failed-runs` [3]: failures before a PMID is parked
  - `--give-up-cooldown-days` [30]: wait before a parked PMID is tried again
  - `--max-retries-per-run` [100]
  - `--no-retry-failed`: turns retrying from the state file off
- Manual tool only: an HTTP 400 means the API rejected the PMID itself. It goes to
  `invalid_pmids` and is retried only with `--no-skip-analyzed`.
- The file is replaced atomically: written to a temporary file, then renamed.
- Both files are written atomically (temporary file, then rename), so a
  killed run never leaves a half-written file.
- `--max-pmids-per-run` and `--max-runtime-minutes` bound a run. PMIDs they
  leave over stay pending and go first next time; they never count as
  failures. The workflow stops screening after 45 minutes, before its
  60-minute step timeout, so a slow day still publishes what it did.

What the workflow commits after the pipeline step:

| Pipeline step | Commits |
|---|---|
| succeeded | CSV and state ("daily candidate papers update") |
| failed or timed out, CSV untouched | state only ("record candidate pipeline state after a failed run"), so failures and pending PMIDs carry over |
| failed or timed out after writing the CSV | nothing (warning in the log) |
| skipped, run cancelled, or job timed out | nothing (the step doesn't run) |
| manual run with **publish** off | nothing; the files are in the run's `candidate-papers-<run id>` artifact |

So curator-desk, which publishes the CSV from `main`, only ever sees a CSV
from a successful run.

The workflow only screens anything when the repository secrets
`GEMINI_API_KEY` and `NCBI_API_KEY` (and ideally `BIOANALYZER_EMAIL`) are
set; otherwise `check-secrets` skips the job. As of 2026-12-08 they were not
set, so every scheduled run had skipped it.

Workflow safety properties (pinned by `tests/test_deployment_config.py`):

- The workflow token is read-only; only `analyze-and-publish` can write.
- Secrets reach only the steps that use them (the pipeline step and the commit step), never
  `pip install`.
- The checkout doesn't keep the token; only the commit step uses it.
- The pipeline step's 60-minute timeout fires before the job's 90, so a
  hung run still reaches the commit step. A cancelled run or a job-level
  timeout skips the commit.
- Runs never overlap (`concurrency`).
- A rebase conflict on `main` fails the commit step without pushing; that
  day's state is lost, and the next run starts from the last committed one.
- It pushes only to the branch the run started on (`HEAD:$GITHUB_REF_NAME`),
  and refuses runs started on a tag.
- `notify-curator-desk.yml` rebuilds curator-desk only after successful runs
  on the default branch. That condition is read from the copy on `main`, so
  it applies once this change is merged.
- Manual inputs are checked before anything is installed: `lookback_days`
  must be 0-90 and `max_pmids` 1-2000 (the discovery query matches about
  60,000 papers).
- Actions are pinned to full commit SHAs (the commit each version tag pointed
  to on 2026-12-08); dependencies are pinned by `requirements.lock.txt`.

### Testing the daily workflow

The workflow runs `scripts/candidate_daily_pipeline.py`. It searches PubMed,
screens each new paper's abstract with one LLM call, and merges the results
into `data/candidate_papers.csv`. It needs no API server. Its state is in
`data/candidate_papers_state.json`: the keys described above, plus
`searched_through`. `scripts/curator_daily_pipeline.py` is now a manual tool.

How the search avoids missing papers:

- Each run searches for papers added to PubMed, or given MeSH terms, since
  the last completed search (`searched_through`) minus 7 days. The first run
  looks back 14 days. If the job is off for a month, the next run covers it.
- MeSH dates count because the query also matches MeSH terms, which PubMed
  often adds weeks after the paper.
- There is no limit on search results. Every hit is saved in `pending_pmids`
  before the date moves forward. `max_pmids` (500) limits only how many are
  screened in one run; the rest go first in the next run.
- In late 2026 the query gained about 35 papers a day, and 74 on the busiest
  day checked, so a normal day is far below the limit.
- Not covered: an older paper that starts to match for another reason, such
  as an abstract added later. To add papers by hand, run the script with
  `--pmids-file`.

Failed or unfetched papers get no row and are retried, with the limits
described above. "In BugSigDB" is refreshed for all rows on every run. If the
BugSigDB export can't be loaded, existing values stay and new rows are blank.
A CSV or state file that is damaged or has the wrong header stops the run;
restore it from git.

The job needs repository secrets `GEMINI_API_KEY` and `NCBI_API_KEY`
(optionally `BIOANALYZER_EMAIL`). Until they exist, every run skips it.
To test it from a branch:

1. Create a test branch from this branch: `git switch -c candidate-workflow-test`,
   then `git push -u origin candidate-workflow-test`.
2. **Dry run.** Actions → *Curator Desk daily update* → *Run workflow*.
   Pick the test branch, `lookback_days` 2, `max_pmids` 2, and untick
   **publish**. Or: `gh workflow run curator-daily-update.yml --ref
   candidate-workflow-test -f lookback_days=2 -f max_pmids=2 -f publish=false`.
   Check that it succeeds, the log shows 2 papers screened, and the
   `candidate-papers-<run id>` artifact holds a CSV with 2 rows and a state
   file with the rest in `pending_pmids`. Nothing is pushed.
3. **Publishing run on the test branch.** The same with **publish** ticked.
   The bot's commit lands on `candidate-workflow-test`, never on `main`.
   Check the commit's two files.
4. **Failure path (optional).** On the test branch only, replace
   `${{ secrets.GEMINI_API_KEY }}` in the pipeline step with a made-up key,
   push, and run with **publish** ticked. No paper can be screened, so the
   step fails. The commit step should commit only
   `data/candidate_papers_state.json`, with the "after a failed run" message,
   and leave the CSV alone. (Don't break the repository secrets to force a
   failure: they are shared with the 03:00 UTC scheduled run.)
5. Delete the test branch. The first scheduled run on `main` then looks back
   14 days, which is about 400 papers and LLM calls. Anything over the limit
   waits for the next run.

Not testable locally, so confirmed only by such a run:

- the token header on the actual push;
- how GitHub reports a step-level timeout in `steps.pipeline.outcome`;
- real runtime and Gemini/NCBI rate limits.

## Dependency versions

`requirements.txt` lists what the project needs. `requirements.lock.txt`
pins every package that list resolves to, dependencies of dependencies
included, at the versions the test suite was verified with. The Dockerfile
and the daily workflow install with both:

```bash
pip install -r requirements.txt -c requirements.lock.txt
```

Without the lock, every build resolved afresh: versions changed from build
to build, and on 2026-12-07 pip spent about 2.5 hours backtracking. To change
a dependency:

1. Edit `requirements.txt`.
2. Build an image without the lock (drop `-c requirements.lock.txt` locally)
   and run the full test suite in it.
3. Regenerate the lock from that image: `pip freeze` in the container, minus
   the project itself and tools not pulled in by `requirements.txt`, plus
   setuptools. A `pip install --dry-run --report` against
   `requirements.txt -c <freeze>` lists exactly what to keep.

CI (`ci.yml`) still installs from `pyproject.toml` without the lock.

**Dependency-review exception for litellm.** The lock pins litellm 1.84.1.
Every version `requirements.txt` allows (`<1.98.0`, because 1.98.0 broke
`import litellm` on Python 3.10) has one of two high-severity advisories:

- GHSA-g5ff-637f-6q2m: below 1.95.0;
- GHSA-7hp6-4w63-5g45: 1.91.0 to 1.100.3.

Both are in LiteLLM's proxy server, which BioAnalyzer neither runs nor
imports (it uses litellm as a library). So `dependency-review.yml` allows
exactly those two IDs, and still fails on anything else.

The first clean release, 1.100.4, can't be adopted alone: it forces `fhlmi`
(Paper-QA's LLM layer) down from 1.11 to 0.45 and `python-dateutil` from
4.0 to 2.9. When moving the lock to litellm >= 1.100.4, remove the
exception. `tests/test_url_fetch_guard.py` fails if app code starts using
`litellm.proxy`.

## Multiple workers

`scripts/main.py` starts `UVICORN_WORKERS` processes (default 1). Three
things live in each process's memory:

- `/analyze-url` jobs (`job_store`);
- the URL-analysis concurrency limit;
- the rate-limit counters.

Checked with two workers (2026-12-08):

| Question | Answer with N workers |
|---|---|
| Can the job limit be exceeded? | Yes: up to N × `URL_ANALYSIS_MAX_CONCURRENT_JOBS` (4 accepted against a limit of 2 with N = 2). |
| Can clients bypass the rate limit? | Partly: a client gets up to N × the limit (20 of 40 requests passed a 10/min limit with N = 2). |
| Can job records conflict? | No: IDs are random UUIDs. But `/analysis-status` and `/analysis-result` return 404 when the request reaches a worker other than the one running the job. |

A single worker is enough for this service, which waits on NCBI and LLM APIs
rather than CPU, so no shared coordination is needed and none is
implemented. If more workers are ever needed:

- **Rate limiting:** enforce it in the reverse proxy (nginx `limit_req` on
  `$binary_remote_addr`), which sees every request. No application change.
- **Jobs:** keep them in a SQLite table in `cache/` (the cache already uses
  SQLite in WAL mode), with the concurrency check as one
  `BEGIN IMMEDIATE … COUNT … INSERT` transaction. Status lookups then work from
  any worker.

Redis would also work, but the app doesn't use it today. It would add a
required service, a password, persistence and backups for state that is
fine to lose on restart, so it isn't recommended for this.

## Test conventions

- Tests mock external calls (PubMed, LLM providers) - there's no live
  network/LLM dependency in the suite. Follow the existing
  `monkeypatch.setattr(requests, "get", ...)` / `@patch(...)` patterns in
  the test file for the module you're touching rather than inventing a new
  mocking approach.
- Markers: `unit`, `integration`, `smoke`, `regression`, `asyncio` (see
  `pytest -m <marker>`).
- When you fix a bug found by reading code (not by a failing test), add a
  regression test in the same commit. Every fix in this codebase's history
  that didn't do this had to be re-verified later anyway - it's cheaper to
  write the test once, at the point where you already understand exactly
  what was wrong.
- Run the *full* suite with `--cov=app --cov-report=term-missing` rather
  than scoping `--cov` to a single submodule when checking coverage for one
  file - scoping coverage while the test imports the full FastAPI app (which
  imports many other submodules) can trigger spurious collection errors
  unrelated to your change.

## Before opening a PR

```bash
black app/ tests/ scripts/cli.py scripts/main.py
flake8 app/ tests/ scripts/cli.py scripts/main.py --max-line-length=120 \
  --extend-ignore=E203,W503,E501,F401,F403,F811,F841,W291,W293,E402,E722,F541
mypy -p app --ignore-missing-imports --no-strict-optional --show-error-codes  # informational; CI doesn't block on this
bandit -r app/ -ll
pytest tests/ -v
```

See [`CONTRIBUTING.md`](../CONTRIBUTING.md) for the PR process itself.
