# BioAnalyzer Package

[![CI/CD Pipeline](https://github.com/waldronlab/bioanalyzer-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/waldronlab/bioanalyzer-backend/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)](https://python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.104+-green.svg)](https://fastapi.tiangolo.com)
[![Docker](https://img.shields.io/badge/Docker-20.0+-blue.svg)](https://docker.com)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

BioAnalyzer finds papers that are likely to be curatable into
[BugSigDB](https://bugsigdb.org), the manually curated database of published
microbial signatures. It searches PubMed, screens each record with one LLM
call, and writes a searchable list of papers. It uses PubMed data only (title,
abstract, index terms and publication types), so it can screen large result
sets.

Works on Ubuntu with Docker. Python 3.8+ for local installs.

**Documentation:** [docs/](docs/)

## What It Does and Does Not Do

**It does:**

- Search PubMed, or take a list of PMIDs, and screen the records.
- Flag papers that probably report a microbial signature (taxa that differ in
  abundance between groups). The flag favours recall: it also passes papers
  that compare groups without naming taxa in the abstract.
- Tag each paper with host species, body region and condition category, so
  people can search and filter the list.

**It does not:**

- Curate papers. Nobody enters curation values or ontology terms here; that
  happens in BugSigDB.
- Produce the signatures (lists of taxa) that go into BugSigDB. The optional URL
  analysis lists the ones it finds in a paper, but nothing imports them.
- Need full text. Fetching it from PMC is possible, but optional and off by
  default.

The scope rule for new work: *does this help someone find or filter papers
worth curating?* If it only makes a final curation value more exact, leave it
out.

### Related tools

| Tool | Input | What it produces |
|---|---|---|
| BioAnalyzer (this repo) | PubMed records | A list of papers likely to be curatable, with tags to filter by |
| [curator-desk](https://github.com/waldronlab/curator-desk) | BioAnalyzer's daily output | A public web page to browse the papers and send feedback on them as GitHub issues |
| [BugSigDB](https://bugsigdb.org) | Published papers, read by curators | The curated signatures themselves |
| [metacurator](https://github.com/seandavi/metacurator) | One paper and its supplements | A sample-level metadata table with ontology terms (alpha) |

metacurator starts where BioAnalyzer stops: it needs a paper someone has
already chosen, and works on its samples. BioAnalyzer helps choose the paper.

### How well it works

Measured on 2026-12-24 with `gemini-2.5-flash`, two runs
([#159](https://github.com/waldronlab/bioanalyzer-backend/pull/159)):

| Test set | `Likely signature` = yes |
|---|---|
| 245 papers a curator marked as having signatures | 98–99% |
| 100 papers the same curator marked as not having them | 12–13 papers |
| 200 papers already in BugSigDB | 197 papers |

These sets are not a random sample of PubMed. On 300 random 2024 microbiome
papers, 61% of the 239 that are not reviews were flagged, but nobody has
labelled them yet, so the precision on a broad search is unknown. The model's
answers also drift: the same earlier prompt passed 23 of the 100 "no" papers in
November and 12 in December.

## Quick Start

### Prerequisites

- Docker 20.0+ (recommended) or Python 3.8+
- NCBI API key (required)
- At least one LLM API key: Gemini (easiest), OpenAI, Anthropic, or Ollama (local)

### Docker (Recommended)

```bash
git clone https://github.com/waldronlab/bioanalyzer-backend.git
cd bioanalyzer-backend

chmod +x install.sh
./install.sh

BioAnalyzer build
BioAnalyzer start
BioAnalyzer status   # confirm running
```

API docs at `http://localhost:8000/docs` when the API is running.

#### Custom API host/port (no hardcoded localhost)

The CLI and dev/ops scripts read the API URL from `BIOANALYZER_API_URL`.

You can set it to either the **root URL** (recommended) or the **`/api/v1` base**:

```bash
# Root URL
export BIOANALYZER_API_URL="http://127.0.0.1:8001"

# Or /api/v1 base
export BIOANALYZER_API_URL="http://127.0.0.1:8001/api/v1"
```

### Local Install

```bash
git clone https://github.com/waldronlab/bioanalyzer-backend.git
cd bioanalyzer-backend

python3 -m venv .venv
source .venv/bin/activate

pip install -e .

# Set API keys
export NCBI_API_KEY=your_key
export GEMINI_API_KEY=your_key
```

## Usage

### Find papers

`screen` is the main command. It doesn't need the API server, only the Docker
image (`BioAnalyzer build`) or a full local install.

```bash
# Screen the 200 most recent hits of a PubMed search
BioAnalyzer screen --query "meconium AND microbiome" --max 200 -o screen.csv

# Screen a random sample of a large search
BioAnalyzer screen --query "microbiome[tiab] AND 2024[pdat]" --sample 300 --seed 7 -o sample.csv

# Screen a list of PMIDs
BioAnalyzer screen --pmids-file pmids.txt -o screen.csv
```

The CSV has one row per paper. Filter on `Likely signature`, or on
`Signature in abstract` for a stricter list. The
[CLI reference](docs/CLI_DOCUMENTATION.md#bioanalyzer-screen) explains every
column.

### Browse the list

The table opens `data/candidate_papers.csv` by default:

```bash
BioAnalyzer screen --query "meconium AND microbiome" -o data/candidate_papers.csv
BioAnalyzer run table    # http://localhost:8501
```

The table is a ranked list of papers with search and filters. The only input is
a verdict on the whole paper (curatable, not curatable or uncertain) and a
comment.

A daily GitHub Actions job runs `screen` on new PubMed papers and writes
`data/candidate_papers.csv`. That file appears only once the job has run, and
the job's repository secrets are not set yet.

### Optional: look at single papers

These commands are outside the main purpose. They look at one paper in more
detail and are much slower than `screen`. All but `retrieve` need the API
(`BioAnalyzer start`).

```bash
# Extract five fields: host species, body site, condition, sequencing type, sample size
BioAnalyzer analyze 12345678
BioAnalyzer analyze --file pmids.txt --format csv -o predictions.csv

# Analyze a study from its URL instead of a PMID
BioAnalyzer analyze-url https://www.ncbi.nlm.nih.gov/pmc/articles/PMC4315977/

# Fetch a paper's PubMed/PMC data without an LLM call
BioAnalyzer retrieve 12345678
```

The same analysis is available over HTTP:

```bash
curl http://localhost:8000/api/v1/analyze/12345678                   # v1
curl "http://localhost:8000/api/v2/analyze/12345678?use_rag=true"    # v2: adds RAG steps
```

v2 re-ranks and summarizes chunks of the text before extraction, which costs
more LLM calls. The benchmarks linked here do not compare it with v1.

## Configuration

### Required

- `NCBI_API_KEY` - Get from [NCBI account settings](https://www.ncbi.nlm.nih.gov/account/settings/)
- `EMAIL` - Contact email for NCBI requests

### LLM Provider

Set one of:
- `GEMINI_API_KEY` - Google Gemini (recommended, cheapest)
- `OPENAI_API_KEY` - OpenAI
- `ANTHROPIC_API_KEY` - Anthropic
- `OLLAMA_BASE_URL` - Local Ollama (default: http://localhost:11434)

Auto-detects provider from available keys. Override with `LLM_PROVIDER=gemini|openai|anthropic|ollama`.

### RAG Settings (optional, v2 API)

```bash
# Fast (good for batch jobs)
export RAG_SUMMARY_QUALITY=fast
export RAG_RERANK_METHOD=keyword
export RAG_TOP_K_CHUNKS=5

# Balanced (default, good tradeoff)
export RAG_SUMMARY_QUALITY=balanced
export RAG_RERANK_METHOD=hybrid
export RAG_TOP_K_CHUNKS=10

# High (slower, more expensive)
export RAG_SUMMARY_QUALITY=high
export RAG_RERANK_METHOD=llm
export RAG_TOP_K_CHUNKS=20
```

### Other Settings

- `USE_FULLTEXT=true` - Also fetch full text from PMC for `analyze` (default: off). Slower, and not more accurate where we measured it: on two 100-paper BugSigDB test sets, PubMed data alone scored as well or better on Condition (58/61% against 55/61%) and host species (96/97% against 90/93%) ([#146](https://github.com/waldronlab/bioanalyzer-backend/pull/146)). `screen` never uses full text.
- `API_TIMEOUT=30` - Request timeout in seconds
- `CACHE_VALIDITY_HOURS=24` - How long to cache results

## Architecture

```
app/
├── api/               # FastAPI routes (v1, v2, URL analysis, system)
├── services/
│   ├── fast_screen.py         # `screen`: PubMed search, one LLM call per record, CSV
│   ├── bugsigdb_check.py      # Is this PMID already in BugSigDB?
│   ├── data_retrieval.py      # PubMed/PMC fetching for `analyze`
│   ├── bugsigdb_analyzer/     # Five-field extraction for `analyze`
│   ├── advanced_rag.py        # RAG steps (v2)
│   └── cache_manager.py       # SQLite cache
├── normalization/     # Body regions, condition categories, ontology lookups
├── models/            # LLM wrappers (LiteLLM)
└── utils/             # Helpers
```

**How `screen` works:**
1. Search PubMed, or read the PMID list.
2. Fetch the records in batches of up to 200.
3. Make one LLM call per record, with no ontology lookups.
4. Write one CSV row per paper, and the full record to a JSONL file if asked.

The optional per-paper analysis is described in
[docs/ARCHITECTURE_FLOW.md](docs/ARCHITECTURE_FLOW.md).

## LLM Providers

Uses LiteLLM for provider abstraction. Supports:
- **Gemini** - Good balance of cost and quality
- **OpenAI** - Expensive but reliable
- **Anthropic** - Good for complex reasoning
- **Ollama** - Free but requires local setup
- **Llamafile** - Self-contained local models

Gemini is the default because it's cheap and works well for this use case.

## Performance

Median time per paper, measured in November 2026 for
[#147](https://github.com/waldronlab/bioanalyzer-backend/pull/147) with
`gemini-2.5-flash`:

- `screen`: 1.2–1.5 seconds, with 8 LLM calls in parallel by default (the
  prompt has changed since, adding about 6%)
- `analyze`: about 19 seconds

`screen` does not cache its results. The cache for `analyze` is below.

It is SQLite-based, stored in `cache/analysis_cache.db`. Results valid for 24 hours by default.

## Validation & Benchmarking

The screening benchmarks are described under [How well it works](#how-well-it-works). An older workflow scores the five fields from `analyze` against curator annotations:

- **Ground truth**: Expert annotations in `feedback.csv` for the five core BugSigDB curation fields  
- **Predictions**: BioAnalyzer outputs in a predictions CSV (e.g. `analysis_results.csv` or `new.csv`), already aligned by PMID with the ground-truth file (the `align_pmids.py` script this step used to reference no longer exists in the repo - align manually or write a one-off script for now)
- **Evaluation**: `scripts/eval/confusion_matrix_analysis.py` computes 3-class confusion matrices (`ABSENT`, `PARTIALLY_PRESENT`, `PRESENT`) and per-field accuracy  
- **Outputs**: Metrics and PNG confusion matrices are written to `confusion_matrix_results/`

`create_validation_dataset.py`, previously used to flatten results into a `Study, PMID, Experiment, Outcome of the experiment, Prediction` CSV for the `Deliverables/` folder, no longer exists in the repo either.

## Development

```bash
# Install dev dependencies
pip install -e .[dev]

# Run tests
pytest

# Format code
black .

# Lint
flake8 .
```

### Adding Features

- Services go in `app/services/`
- API routes in `app/api/routers/`
- CLI commands go in `scripts/cli.py` (root `cli.py` is just a backward-compat shim)
- API request/response models go in `app/api/models/`

See [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) for extension
workflows and [docs/FOLDER_STRUCTURE.md](docs/FOLDER_STRUCTURE.md) for the
full directory map. Contributing changes? See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Troubleshooting

**Import errors:**
- Use Docker, or ensure virtual environment is activated
- Check Python version (3.8+)

**API not responding:**
```bash
docker compose ps
docker compose logs
```

**Missing API keys:**
- Check `.env` file or environment variables
- System will warn but continue (with limited functionality)

**Rate limiting:**
- NCBI enforces 3 requests/second. We throttle automatically.
- LLM providers have their own limits. Check your quota.

## Documentation

All documentation lives in the **[docs/](docs/)** folder:

- **Getting started:** [QUICKSTART](docs/QUICKSTART.md), [SETUP_GUIDE](docs/SETUP_GUIDE.md), [QUICK_REFERENCE](docs/QUICK_REFERENCE.md)
- **CLI:** [CLI_DOCUMENTATION](docs/CLI_DOCUMENTATION.md)
- **Curator table:** [CURATOR_TABLE_USER_GUIDE](docs/CURATOR_TABLE_USER_GUIDE.md), [CURATOR_TABLE_DESIGN](docs/CURATOR_TABLE_DESIGN.md)
- **Per-paper analysis (optional):** [ARCHITECTURE_FLOW](docs/ARCHITECTURE_FLOW.md), [RAG_GUIDE](docs/RAG_GUIDE.md)
- **Development:** [DEVELOPER_GUIDE](docs/DEVELOPER_GUIDE.md), [FOLDER_STRUCTURE](docs/FOLDER_STRUCTURE.md), [TESTING](docs/TESTING.md), [CONTRIBUTING](CONTRIBUTING.md)

When the API is running, interactive API docs: **http://localhost:8000/docs**

## License

MIT License - see [LICENSE](LICENSE) file.
