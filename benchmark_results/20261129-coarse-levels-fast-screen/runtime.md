# Runtime and tokens

## Current pipeline (v1 `analyze`), per paper

17 papers, production settings (PubMed abstract + MeSH, gemini-2.5-flash, temperature 0), cold caches.

| step | median s | mean s | max s |
|---|---|---|---|
| PubMed retrieval | 1.1 | 1.5 | 6.6 |
| extraction LLM call | 9.2 | 10.9 | 22.8 |
| condition disambiguation LLM call (4 of 17 papers) | 0 | 1.8 | 9.0 |
| normalization incl. live OLS/NCBI lookups | 2.1 | 8.2 | 33.4 |
| **total** | **18.9** | **22.9** | **51.8** |

Most of the extraction call is Gemini 2.5 Flash "thinking"; OLS adds 20-30 s tails on some papers.

## Fast mode (`BioAnalyzer screen`), per paper

One batched PubMed fetch per 200 papers, one LLM call per abstract, no ontology lookups, 8 papers in parallel.

| run | papers | thinking | median s | median prompt tokens | median completion tokens |
|---|---|---|---|---|---|
| test sets | 200 | on | 6.6 | 1714 | 1413 |
| test sets | 200 | off | 1.3 | 1790 | 185 |
| screened | 374 | on | 6.8 | 1797 | 1382 |
| screened | 374 | off | 1.2 | 1797 | 162 |
| unscreened sample | 300 | off | 1.1 | 1750 | 155 |
| meconium query | 43 | off | 1.5 | 1794 | 207 |

With thinking off, 10,000 papers take about 18M prompt and 1.9M completion tokens. The fixed instructions come first in the prompt, so Gemini's implicit prompt caching can reuse them.
