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

## Stored analysis results

Running an analysis again returns the same result. A hosted LLM can answer the
same prompt differently each time, whatever the temperature or seed, so the
guarantee comes from storing the result, not from the model.

`app/services/cache_manager.py` keeps results in the `analysis_results` table
of `cache/analysis_cache.db`, one row per PMID and *fingerprint*. The rules
live in `app/services/bugsigdb_analyzer/cache_policy.py`:

- **A finished result is reused without a time limit** while its fingerprint is
  the same. The fingerprint is a hash of everything that shapes the answer: the
  pipeline (v1 or v2), the configured model, the extraction and disambiguation
  prompts, the settings `USE_FULLTEXT`, `INCLUDE_INDEX_TERMS`, `LLM_TEMPERATURE`
  and `LLM_SEED`, the Condition matching settings and vocabulary, the grounding
  backend, v2's RAG options, and `PIPELINE_VERSION`.
- **Raise `PIPELINE_VERSION`** (in `cache_policy.py`) when a code change alters
  results, for example new lookup keys in `app/normalization/`. Nothing detects
  that automatically. Every paper is then analysed again the next time it is
  requested, with one or more LLM calls each.
- **`refresh=true`** (v1 and v2; `--refresh` in the CLI) analyses again and
  replaces the stored result.
- Old fingerprints' rows are kept. Switching back to an earlier model returns
  its earlier results.
- `in_bugsigdb` is looked up on every request, not taken from the stored row.
- Requests for the same paper wait for each other, so two at once make one
  analysis. This works within one process (see `UVICORN_WORKERS=1`).

Some results are not final:

- **Heuristic (regex fallback) results are never stored**, so the LLM is asked
  again next time.
- **Incomplete results** are reused for `INCOMPLETE_CACHE_VALIDITY_HOURS`
  (default 1), then retried. A result is incomplete when the full-text fetch
  failed (`metadata.full_text_status = "failed"`), when OLS, the NCBI taxonomy,
  the embedding model, the disambiguation call or a RAG step failed
  (`metadata.failures`, collected by `app/utils/run_failures.py`), or when the
  LLM's JSON had none of the expected fields. A retry reuses the stored LLM
  answer if the paper's text is the same, and returns the stored result if it
  gets no further. An incomplete result never replaces a finished one.
- Papers that are not in PMC, and runs with `USE_FULLTEXT=0`, are complete.

The row's `metadata` also records the LLM's raw answer and `answered_by`, the
model the provider says replied. That can differ from the configured name when
a provider redirects a retired model. It is a record only and does not trigger
a new analysis.

What a stored result does not notice: later changes to the paper in PubMed or
PMC (new MeSH terms, full text released after an embargo) and a newer ontology
store. Use `refresh` for those.

### Rows from before fingerprints

The older `analysis_cache` table has one row per PMID, with no record of the
prompt or settings. It is no longer written by the analysis pipelines and
nothing in it is deleted or converted. v1 still serves a row from it for
`CACHE_VALIDITY_HOURS` (default 24) if the configured model made it and v2 did
not; after that the paper is analysed once more and stored in the new table. An
older container sharing the file keeps working on the old table.

## Daily curator pipeline state

`scripts/curator_daily_pipeline.py` (run daily by
`.github/workflows/curator-daily-update.yml`) records its progress in the
state file (`--state-file`, `data/curator_analyzed_pmids.json` in the
workflow). The keys are described at the top of the script. In short:

- A PMID is added to `analyzed_pmids` only after its row has been written to
  the output CSV.
- `pending_pmids` is written before any analysis starts. A run that is
  killed leaves its PMIDs there, and the next run analyses them first.
- Failed PMIDs (`failed_attempts`, `failed_at`) and parked ones (`given_up`)
  are retried from the state file whether or not the PubMed search still
  returns them. Before, a PMID was retried only if the search returned it
  again, so a paper that failed and then aged out of the search window was
  never analysed.
- Retry policy flags (defaults in brackets):
  - `--retry-interval-hours` [0, i.e. the next run]
  - `--max-failed-runs` [3]: failures before a PMID is parked
  - `--give-up-cooldown-days` [30]: wait before a parked PMID is tried again
  - `--max-retries-per-run` [100]
  - `--no-retry-failed`: turns retrying from the state file off
- An HTTP 400 means the API rejected the PMID itself. It goes to
  `invalid_pmids` and is retried only with `--no-skip-analyzed`.
- The file is replaced atomically: written to a temporary file, then renamed.
- Both files are written atomically (temporary file, then rename), so a
  killed run never leaves a half-written file.
- `--max-pmids-per-run` and `--max-runtime-minutes` bound a run. PMIDs they
  leave over stay pending and go first next time; they never count as
  failures. The workflow stops starting papers after 85 minutes, before its
  100-minute step timeout, so a slow day still publishes what it did.

What the workflow commits after the pipeline step:

| Pipeline step | Commits |
|---|---|
| succeeded | CSV and state ("daily curator predictions update") |
| failed or timed out, CSV untouched | state only ("record curator pipeline state after a failed run"), so failures and pending PMIDs carry over |
| failed or timed out after writing the CSV | nothing (warning in the log) |
| skipped, run cancelled, or job timed out | nothing (the step doesn't run) |
| manual run with **publish** off | nothing; the files are in the run's `curator-output-<run id>` artifact |

So curator-desk, which publishes the CSV from `main`, only ever sees a CSV
from a successful run.

The workflow only analyses anything when the repository secrets
`GEMINI_API_KEY` and `NCBI_API_KEY` (and ideally `BIOANALYZER_EMAIL`) are
set; otherwise `check-secrets` skips the job. As of 2026-12-08 they were not
set, so every scheduled run had skipped it.

Workflow safety properties (pinned by `tests/test_deployment_config.py`):

- The workflow token is read-only; only `analyze-and-publish` can write.
- Secrets reach only the steps that use them (API start, pipeline), never
  `pip install`.
- The checkout doesn't keep the token; only the commit step uses it.
- The pipeline step's 100-minute timeout fires before the job's 120, so a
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
- Manual inputs are checked before anything is installed: `max_results` must
  be 1-500 (the discovery query matches about 60,000 papers),
  `max_pmids` a whole number.
- Actions are pinned to full commit SHAs (the commit each version tag pointed
  to on 2026-12-08); dependencies are pinned by `requirements.lock.txt`.

### Testing the daily workflow

The job needs repository secrets `GEMINI_API_KEY` and `NCBI_API_KEY`
(optionally `BIOANALYZER_EMAIL`). Until they exist, every run skips it.
Then, with this workflow on a branch (it must also exist on the default
branch for **Run workflow** to be offered; `main` has the older copy, which
is enough, since the run uses the branch's version):

1. Create a test branch from this branch: `git switch -c curator-workflow-test`,
   then `git push -u origin curator-workflow-test`.
2. **Dry run.** Actions → *Curator Desk daily update* → *Run workflow*.
   Pick the test branch, `max_results` 5, `max_pmids` 2, and untick
   **publish**. Or: `gh workflow run curator-daily-update.yml --ref
   curator-workflow-test -f max_results=5 -f max_pmids=2 -f publish=false`.
   Check that it succeeds, the log shows 2 papers analysed, and the
   `curator-output-<run id>` artifact holds a CSV with 2 rows and a state
   file. Nothing is pushed.
3. **Publishing run on the test branch.** The same with **publish** ticked.
   The bot's commit lands on `curator-workflow-test`, never on `main`.
   Check the commit's two files. (While the old `notify-curator-desk.yml` is
   on `main`, a successful run on any branch triggers a curator-desk
   rebuild. It rebuilds from `main`, so nothing it publishes changes.)
4. **Failure path (optional).** On the test branch only, change the
   pipeline step's `run:` to end with `exit 1`, push, and run with
   **publish** ticked. The commit step should commit only
   `data/curator_analyzed_pmids.json`, with the "after a failed run"
   message, and leave the CSV alone. (Don't break the repository secrets to
   force a failure: they are shared with the 03:00 UTC scheduled run.)
5. Delete the test branch. The first scheduled run on `main` then analyses
   up to 50 papers. There is no backlog: no state file exists on `main` yet.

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
