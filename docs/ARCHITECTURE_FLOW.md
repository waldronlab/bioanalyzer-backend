# BioAnalyzer - Complete Architecture & Flow Documentation

## Table of Contents
1. [System Overview](#system-overview)
2. [Architecture Diagram](#architecture-diagram)
3. [User Workflows](#user-workflows)
4. [Component Details](#component-details)
5. [Data Flow](#data-flow)
6. [CLI Commands Reference](#cli-commands-reference)
7. [API Endpoints](#api-endpoints)
8. [Performance Characteristics](#performance-characteristics)

---

## System Overview

**BioAnalyzer** is an AI-powered tool for analyzing scientific papers to determine their readiness for BugSigDB curation. It supports two primary workflows:

1. **PMID-based Analysis** (Original) - User enters PMID, LLM automatically extracts all required fields
2. **URL-based Analysis** (Enhanced) - User enters study URL, system scrapes, processes images, and extracts data

### Core Capabilities
- ✅ Automated extraction of 6 essential BugSigDB fields
- ✅ **Multi-Provider LLM Support** via LiteLLM (OpenAI, Anthropic, Gemini, Ollama, Llamafile)
- ✅ **Advanced RAG** with contextual summarization and chunk re-ranking
- ✅ **Versioned API** (v1 for backward compatibility, v2 with RAG features)
- ✅ Visual LLM integration for image analysis
- ✅ Vector-based semantic search
- ✅ Agent-based orchestration for complex extraction
- ✅ Support for local (OLLAMA) and cloud LLMs

---

## Architecture Diagram

```mermaid
graph TB
    subgraph "User Interface Layer"
        CLI[CLI Commands]
    end
    
    subgraph "API Layer - Port 8000"
        FASTAPI[FastAPI Server]
        PMID_ROUTER[PMID Analysis Router]
        URL_ROUTER[URL Analysis Router]
        SYSTEM_ROUTER[System Router]
    end
    
    subgraph "Service Layer"
        direction TB
        
        subgraph "PMID Workflow"
            RETRIEVER[PubMedRetriever]
            CACHE[CacheManager<br/>SQLite]
            CHUNKER_SVC[ChunkingService]
            ADV_RAG[AdvancedRAGService]
            CONTEXT_SUM[ContextualSummarization]
            RERANKER[ChunkReRanker]
            UNIFIED_QA[UnifiedQA]
            LLM_MGR[LLMProviderManager<br/>LiteLLM]
            PAPERQA[PaperQAAgent]
            GEMINI[GeminiQA]
        end
        
        subgraph "URL Workflow"
            SCRAPER[WebScraperService<br/>html2text]
            IMG_PROC[ImageProcessorService<br/>Processed Image Data]
            CONVERTER[ConverterService]
            CHUNKER[ChunkingService]
            VECTOR[VectorStoreService<br/>Numpy/Qdrant]
            ORCHESTRATOR[AgentOrchestrator<br/>agent_query]
        end
    end
    
    subgraph "External Services"
        NCBI[NCBI E-Utilities<br/>PubMed/PMC]
        GEMINI_API[Google Gemini API]
        OPENAI_API[OpenAI API]
        ANTHROPIC_API[Anthropic API]
        OLLAMA_API[OLLAMA<br/>Local LLMs]
        LLAMAFILE[Llamafile<br/>Local LLMs]
    end
    
    subgraph "Data Storage"
        SQLITE[(SQLite Cache)]
        QDRANT[(Qdrant Vector DB<br/>Optional)]
    end
    
    CLI --> FASTAPI
    WEB --> FASTAPI
    
    FASTAPI --> PMID_ROUTER
    FASTAPI --> URL_ROUTER
    FASTAPI --> SYSTEM_ROUTER
    
    PMID_ROUTER --> RETRIEVER
    RETRIEVER --> NCBI
    RETRIEVER --> CACHE
    CACHE --> SQLITE
    
    PMID_ROUTER --> CHUNKER_SVC
    CHUNKER_SVC --> ADV_RAG
    ADV_RAG --> CONTEXT_SUM
    ADV_RAG --> RERANKER
    CONTEXT_SUM --> LLM_MGR
    RERANKER --> LLM_MGR
    ADV_RAG --> UNIFIED_QA
    UNIFIED_QA --> LLM_MGR
    UNIFIED_QA --> PAPERQA
    UNIFIED_QA --> GEMINI
    LLM_MGR --> GEMINI_API
    LLM_MGR --> OPENAI_API
    LLM_MGR --> ANTHROPIC_API
    LLM_MGR --> OLLAMA_API
    LLM_MGR --> LLAMAFILE
    
    URL_ROUTER --> SCRAPER
    SCRAPER --> IMG_PROC
    IMG_PROC --> CONVERTER
    CONVERTER --> CHUNKER
    CHUNKER --> VECTOR
    VECTOR --> QDRANT
    VECTOR --> ORCHESTRATOR
    
    PAPERQA --> GEMINI_API
    GEMINI --> GEMINI_API
    IMG_PROC --> GEMINI_API
    ORCHESTRATOR --> GEMINI_API
    
    VECTOR -.OLLAMA.-> OLLAMA_API
    ORCHESTRATOR -.OLLAMA.-> OLLAMA_API
    
    style CLI fill:#e1f5ff
    style WEB fill:#e1f5ff
    style FASTAPI fill:#fff3e0
    style SCRAPER fill:#f3e5f5
    style ORCHESTRATOR fill:#f3e5f5
    style GEMINI_API fill:#e8f5e9
    style OLLAMA_API fill:#e8f5e9
```

---

## User Workflows

### Workflow 1: PMID-Based Analysis (Simple)

**User Action:** Enter PMID → LLM does everything

```mermaid
sequenceDiagram
    participant User
    participant CLI/Web
    participant API
    participant Retriever
    participant NCBI
    participant UnifiedQA
    participant LLM
    
    User->>CLI/Web: Enter PMID
    CLI/Web->>API: POST /api/v1/analyze/{pmid}
    API->>Retriever: Fetch paper data
    Retriever->>NCBI: Query PubMed/PMC
    NCBI-->>Retriever: Title, Abstract, Full Text
    Retriever-->>API: Paper content
    
    API->>UnifiedQA: Analyze for 6 fields
    UnifiedQA->>LLM: Extract Host Species
    LLM-->>UnifiedQA: Result
    UnifiedQA->>LLM: Extract Body Site
    LLM-->>UnifiedQA: Result
    UnifiedQA->>LLM: Extract Condition
    LLM-->>UnifiedQA: Result
    UnifiedQA->>LLM: Extract Sequencing Type
    LLM-->>UnifiedQA: Result
    UnifiedQA->>LLM: Extract Sample Size
    LLM-->>UnifiedQA: Result
    
    UnifiedQA-->>API: Complete analysis
    API-->>CLI/Web: Results with 5 fields
    CLI/Web-->>User: Display results
```

**CLI Command:**
```bash
BioAnalyzer analyze 12345678
```

**Result:** User gets all 6 BugSigDB fields automatically extracted.

---

### Workflow 2: URL-Based Analysis (Enhanced - 7 Steps)

**User Action:** Enter URL → Complete automated workflow

```mermaid
sequenceDiagram
    participant User
    participant API
    participant Scraper
    participant ImageProc
    participant Converter
    participant Chunker
    participant VectorStore
    participant Orchestrator
    participant LLM
    
    User->>API: POST /api/v1/analyze-url
    Note over API: Job ID created
    API-->>User: Job ID + Status
    
    Note over API,LLM: Step 1-2: Scraping
    API->>Scraper: Scrape URL
    Scraper->>Scraper: HTML → Markdown
    Scraper->>Scraper: Download files
    Scraper-->>API: MD + Images + Files
    
    Note over API,LLM: Step 3: Image Processing
    API->>ImageProc: Process images
    ImageProc->>LLM: Describe images
    LLM-->>ImageProc: Descriptions
    ImageProc-->>API: Processed image objects
    
    Note over API,LLM: Step 4: Conversion
    API->>Converter: Merge content
    Converter-->>API: Enhanced Markdown
    
    Note over API,LLM: Step 5: Vectorization
    API->>Chunker: Chunk markdown
    Chunker-->>API: Text chunks
    API->>VectorStore: Generate embeddings
    VectorStore->>LLM: Embed chunks
    LLM-->>VectorStore: Embeddings
    VectorStore-->>API: Stored vectors
    
    Note over API,LLM: Step 6: Extraction
    API->>Orchestrator: Extract experiments
    Orchestrator->>LLM: Query for experiments
    LLM-->>Orchestrator: Experiment list
    Orchestrator->>LLM: Extract signatures
    LLM-->>Orchestrator: Signatures
    Orchestrator-->>API: Complete analysis
    
    Note over API,LLM: Step 7: Complete
    API-->>User: Results ready
    User->>API: GET /api/v1/analysis-result/{job_id}
    API-->>User: Experiments + Signatures
```

**CLI Command (Sample URL):**
```bash
BioAnalyzer analyze-url https://journals.org/study-001 \
  --embedding-model gemini/text-embedding-004 \
  --llm-model gemini/gemini-2.0-flash \
  --format table
```

**REST Alternative:**
```bash
curl -X POST http://localhost:8000/api/v1/analyze-url \
  -H "Content-Type: application/json" \
  -d '{"url": "https://study-url.com"}'
```

---

## Component Details

### 1. Data Retrieval Layer

#### PubMedRetriever
- **Purpose:** Fetch paper data from NCBI
- **APIs Used:** E-utilities (esearch, efetch, esummary)
- **Caching:** SQLite-based cache to avoid redundant API calls
- **Output:** Title, Abstract, Full Text (when available)

#### WebScraperService
- **Purpose:** Scrape study URLs
- **Technology:** `html2text` (from Paper-QA) + `requests`
- **Features:**
  - HTML → Markdown conversion
  - Link extraction (images, files)
  - Async file downloading
  - Size limits (50MB default)

---

### 2. Processing Layer

#### ImageProcessorService
- **Purpose:** Process images for visual LLM
- **Technology:** Lightweight processed-image dataclass + base64 data URLs
- **Features:**
  - Image downloading and caching
  - RFC 2397 data URL generation for LLM input
  - Visual LLM description generation

#### ConverterService
- **Purpose:** Merge all content into enhanced markdown
- **Features:**
  - Appends image descriptions
  - Extracts file content
  - Creates structured document

#### ChunkingService
- **Purpose:** Split text for vector storage
- **Technology:** Paper-QA's `chunk_text()` with tiktoken
- **Configuration:**
  - Default: 3000 chars per chunk
  - Overlap: 100 chars
  - Preserves media references

---

### 3. AI/LLM Layer

#### LLMProviderManager
- **Purpose:** Unified interface for multiple LLM providers via LiteLLM
- **Supported Providers:**
  - OpenAI (GPT-4, GPT-4o, GPT-3.5-turbo)
  - Anthropic (Claude 3.5 Sonnet, Claude 3 Opus)
  - Google Gemini (Gemini 2.0 Flash, Gemini Pro)
  - Ollama (local models: llama3, mistral, etc.)
  - Llamafile (local llamafile models)
- **Features:**
  - Auto-detection from environment variables
  - Provider switching
  - Unified API across providers
- **Dependencies:** litellm

#### UnifiedQA
- **Purpose:** Unified interface for LLM interactions
- **Backends, in the order `chat()` actually tries them** (`chat()` is what
  the main analysis pipeline calls - verified against
  `app/models/unified_qa.py`):
  1. `PaperQAAgent` - tried first when available and a Gemini API key is set
  2. `LLMProviderManager` (LiteLLM, multi-provider) - tried if Paper-QA is
     unavailable or errors
  3. `GeminiQA` - direct Gemini API call, last resort
- **Features:** Chat, question answering, image analysis

#### AdvancedRAGService
- **Purpose:** Advanced RAG with contextual summarization and chunk re-ranking
- **Components:**
  - `ContextualSummarizationService` - Query-aware summaries
  - `ChunkReRanker` - Relevance-based chunk ranking
- **Methods:**
  - Keyword-based re-ranking (fast, no LLM)
  - LLM-based re-ranking (accurate)
  - Hybrid (combines both)
- **Use Case:** v2 API endpoints for improved field extraction accuracy

#### AgentOrchestrator
- **Purpose:** Orchestrate complex extraction workflows
- **Technology:** Paper-QA's `agent_query` system
- **Workflow:**
  1. Extract experiments (metadata)
  2. Extract signatures per experiment
  3. Validate and score results

---

### 4. Storage Layer

#### CacheManager (PMID Workflow)
- **Technology:** SQLite
- **Tables:**
  - `analysis_results` - Analysis results, per paper and model/prompt/settings
  - `analysis_cache` - Results from older versions (read only)
  - `paper_metadata` - Paper metadata
  - `full_text_cache` - Full text content

#### VectorStoreService (URL Workflow)
- **Options:**
  - `NumpyVectorStore` - In-memory (fast, simple)
  - `QdrantVectorStore` - Persistent option exists in `VectorStoreService`,
    but `study_analysis.py` (this service's only caller) always hardcodes
    `store_type="numpy"` - Qdrant is not actually used by the URL workflow
    today, despite being a real, working code path.
- **Embeddings:**
  - Gemini: `text-embedding-004`
  - OLLAMA: `nomic-embed-text`
  - SentenceTransformer: `all-MiniLM-L6-v2`

---

## Data Flow

### PMID Analysis Data Flow

#### v1 API Flow (Simple Analysis)

```
PMID Input
    ↓
PubMedRetriever
    ↓
[Check Cache]
    ↓ (miss)
NCBI API Call
    ↓
Parse XML Response
    ↓
Extract: Title, Abstract, Full Text
    ↓
[Store in Cache]
    ↓
Text Preparation (title + abstract + full text)
    ↓
For each of 6 fields:
    ↓
UnifiedQA → LLMProviderManager → LLM (Gemini/OpenAI/Anthropic/Ollama)
    ↓
Parse Response
    ↓
Validate & Score
    ↓
Aggregate Results
    ↓
[Store in Cache]
    ↓
Return JSON:
{
  "pmid": "...",
  "fields": {
    "host_species": {...},
    "body_site": {...},
    ...
  }
}
```

#### v2 API Flow (RAG-Enhanced Analysis)

```
PMID Input
    ↓
PubMedRetriever
    ↓
[Check Cache]
    ↓ (miss)
NCBI API Call
    ↓
Parse XML Response
    ↓
Extract: Title, Abstract, Full Text
    ↓
[Store in Cache]
    ↓
Text Preparation + Chunking (if full text > 1000 chars)
    ├── ChunkingService → Create chunks (3000 chars, 100 overlap)
    └── Prepare analysis text
    ↓
For each of 6 fields:
    ↓
AdvancedRAGService:
    ├── ChunkReRanker → Rank chunks by relevance
    │   └── Method: keyword/llm/hybrid
    └── ContextualSummarizationService
        ├── Query: "What host species is being studied?"
        ├── Generate query-aware summaries of top K chunks
        ├── Extract key points
        └── [Cache summaries]
    ↓
UnifiedQA → LLM with contextual context
    ↓
Parse Response
    ↓
Validate & Score
    ↓
Aggregate Results + RAG Stats
    ↓
[Store in Cache]
    ↓
Return JSON:
{
  "pmid": "...",
  "fields": {
    "host_species": {...},
    "body_site": {...},
    ...
  },
  "rag_stats": {
    "chunks_processed": 15,
    "chunks_used": 10,
    "summary_cache_hits": 3
  }
}
```

### URL Analysis Data Flow

```
URL Input
    ↓
WebScraperService
    ├→ HTML Fetch
    ├→ html2text Conversion
    ├→ Link Extraction
    └→ File Download
    ↓
{markdown, images[], files[]}
    ↓
ImageProcessorService
    ├→ Download Images
    ├→ Create processed image objects
    └→ Visual LLM Description
    ↓
ConverterService
    ├→ Merge Markdown
    ├→ Append Image Descriptions
    └→ Add File Content
    ↓
Enhanced Markdown
    ↓
ChunkingService
    ├→ Split by tiktoken
    └→ Create Text objects
    ↓
VectorStoreService
    ├→ Generate Embeddings
    └→ Store Vectors
    ↓
AgentOrchestrator
    ├→ Query: Find Experiments
    ├→ Extract: Metadata
    ├→ Query: Find Signatures
    └→ Validate Results
    ↓
StudyAnalysisResult:
{
  "experiments": [...],
  "signatures": [...],
  "curation_ready": true/false
}
```

---

## CLI Commands Reference

### Setup Commands

```bash
# Build Docker containers
BioAnalyzer build

# Start application
BioAnalyzer start

# Stop application
BioAnalyzer stop

# Restart application
BioAnalyzer restart

# Check system status
BioAnalyzer status
```

### Analysis Commands (PMID Workflow)

```bash
# Analyze single paper
BioAnalyzer analyze 12345678

# Analyze multiple papers
BioAnalyzer analyze 12345678,87654321

# Analyze from file
BioAnalyzer analyze --file pmids.txt

# With output format
BioAnalyzer analyze 12345678 --format json
BioAnalyzer analyze 12345678 --format csv
BioAnalyzer analyze 12345678 --format table

# Save to file
BioAnalyzer analyze 12345678 --output results.json
```

### Analysis Commands (URL Workflow)

```bash
# Analyze a single study URL
BioAnalyzer analyze-url https://journals.org/sample-study

# Analyze and save JSON output
BioAnalyzer analyze-url https://journals.org/sample-study --format json --output study.json

# Analyze from file with multiple URLs
BioAnalyzer analyze-url --file urls.txt --embedding-model ollama/nomic-embed-text
```

### Retrieval Commands

```bash
# Retrieve paper data
BioAnalyzer retrieve 12345678

# Retrieve multiple
BioAnalyzer retrieve 12345678,87654321

# From file
BioAnalyzer retrieve --file pmids.txt
```

### Q&A Commands

```bash
# Ask a question
BioAnalyzer qa "What is the microbiome?"

# Interactive mode
BioAnalyzer qa --interactive
BioAnalyzer qa  # Same as --interactive
```

### Information Commands

```bash
# Show help
BioAnalyzer help

# Show field information
BioAnalyzer fields
```

---

## Command-Oriented Flowcharts

### PMID CLI Flow (`BioAnalyzer analyze 30599284 --format json`)

```mermaid
flowchart LR
    CLI["CLI\nBioAnalyzer analyze 30599284 --format json"]
    API["FastAPI\nGET/POST /api/v1/analyze/{pmid}"]
    CACHE["CacheManager\nSQLite (stored results)"]
    RETR["PubMedRetriever\nNCBI / PMC"]
    QA["UnifiedQA\nGemini or PaperQA agent"]
    OUTPUT["CLI Output\n6 BugSigDB fields"]

    CLI --> API --> CACHE
    CACHE -->|Cache hit| OUTPUT
    CACHE -->|Cache miss| RETR --> QA --> CACHE
    QA --> OUTPUT
```

### URL CLI Flow (`BioAnalyzer analyze-url https://journals.org/study-001 --format table`)

```mermaid
flowchart TD
    CLI["CLI\nBioAnalyzer analyze-url https://journals.org/study-001 --format table"]
    START["POST /api/v1/analyze-url"]
    STATUS["GET /api/v1/analysis-status/{job_id}"]
    RESULT["GET /api/v1/analysis-result/{job_id}"]
    SCRAPE["WebScraperService\nhtml2text + downloads"]
    VIS["ImageProcessorService\nVisual LLM descriptions"]
    CONVERT["ConverterService\nEnhanced Markdown"]
    CHUNK["ChunkingService\nPaper-QA chunk_text"]
    VECTOR["VectorStoreService\nNumpy/Qdrant"]
    AGENT["AgentOrchestrator\nagent_query"]
    OUTPUT["CLI Output\nExperiments & Signatures"]

    CLI --> START --> SCRAPE --> VIS --> CONVERT --> CHUNK --> VECTOR --> AGENT
    AGENT --> RESULT --> OUTPUT
    CLI --> STATUS
```

### Performance Timeline (`BioAnalyzer analyze 30599284`)

```mermaid
gantt
    dateFormat  s
    axisFormat  %Ss
    title PMID Workflow Performance (BioAnalyzer analyze 30599284)

    section Steps
    Cache lookup                 :done,    cache, 0,2
    PubMed metadata retrieval    :active,  pubmed, 2,10
    PMC full text (if available) :         pmc,   10,12
    Six-field LLM extraction     :         qa,    12,30
    Result aggregation           :         agg,   30,33
```

---

## API Endpoints

### PMID Analysis Endpoints

#### v1 API (Backward Compatible - Simple Analysis)
```http
# Analyze by PMID (GET or POST)
GET /api/v1/analyze/{pmid}
POST /api/v1/analyze/{pmid}

# Get field information
GET /api/v1/fields
GET /api/v1/fields/{field_name}
```

#### v2 API (RAG-Enhanced Analysis)
```http
# Analyze with default RAG settings
GET /api/v2/analyze/{pmid}

# Analyze with custom RAG configuration
POST /api/v2/analyze
Body: {
  "pmid": "12345678",
  "rag_config": {
    "enabled": true,
    "summary_length": "medium",
    "summary_quality": "balanced",
    "rerank_method": "hybrid",
    "top_k_chunks": 10
  }
}

# Batch analysis with RAG
POST /api/v2/analyze/batch
Body: {
  "pmids": ["12345678", "87654321"],
  "rag_config": {
    "enabled": true
  }
}

# Get RAG configuration
GET /api/v2/rag/config
```

### URL Analysis Endpoints (New)

```http
# Start URL analysis
POST /api/v1/analyze-url
Body: {
  "url": "https://study-url.com",
  "embedding_model": "ollama/nomic-embed-text",
  "llm_model": "gemini/gemini-2.0-flash"
}

# Check analysis status
GET /api/v1/analysis-status/{job_id}

# Get analysis results
GET /api/v1/analysis-result/{job_id}
```

### System Endpoints

```http
# Health check
GET /health
GET /api/v1/health

# System metrics
GET /api/v1/metrics

# Configuration
GET /api/v1/config
```

---

## Performance Characteristics

### PMID Analysis Performance

#### v1 API (Simple Analysis)
| Metric | Value | Notes |
|--------|-------|-------|
| **Average Time** | 2-5s | Depends on full text availability |
| **Cache Hit** | <1s | Instant if cached |
| **API Calls** | 3-5 | NCBI + LLM calls |
| **Accuracy** | 85-90% | For well-structured papers |

#### v2 API (RAG-Enhanced Analysis)
| Metric | Value | Notes |
|--------|-------|-------|
| **Average Time** | 5-10s | Includes RAG processing |
| **Cache Hit** | <1s | Instant if cached |
| **API Calls** | 3-5 + RAG calls | NCBI + LLM + Summarization |
| **Accuracy** | 90-95% | Improved with contextual summarization |
| **RAG Overhead** | +3-5s | Chunking, re-ranking, summarization |

**Bottlenecks:**
- NCBI API rate limits (3 requests/second)
- LLM response time (5-10s per field)
- Full text retrieval (when available)
- RAG processing (v2 only): chunking, re-ranking, summarization

### URL Analysis Performance

| Metric | Value | Notes |
|--------|-------|-------|
| **Average Time** | 60-120s | Full workflow |
| **Scraping** | 5-10s | HTML fetch + conversion |
| **Image Processing** | 10-30s | Depends on image count |
| **Vectorization** | 10-20s | Embedding generation |
| **Extraction** | 20-40s | Agent queries |

**Bottlenecks:**
- Image downloading (network speed)
- Visual LLM calls (5-10s per image)
- Vector embedding (depends on chunk count)
- Agent orchestration (multiple LLM calls)

### Optimization Strategies

1. **Caching:**
   - SQLite cache for PMID results
   - Image cache to avoid re-downloading
   - Vector store persistence

2. **Parallel Processing:**
   - Async image downloads
   - Batch embedding generation
   - Background job processing

3. **Local Models:**
   - OLLAMA for embeddings (faster, free)
   - Local SentenceTransformer models
   - Reduces API costs

---

## Technology Stack

### Package (API)
- **Framework:** FastAPI
- **Language:** Python 3.8+
- **LLM Integration:** litellm (via Paper-QA)
- **Vector Storage:** Numpy/Qdrant
- **Caching:** SQLite
- **Async:** aiohttp, asyncio

### External Services
- **NCBI E-Utilities:** PubMed/PMC data
- **Google Gemini:** LLM and embeddings
- **OLLAMA:** Local LLM option

### Paper-QA Integration
- Processed image dataclass - Image handling
- `agent_query` - Orchestration
- `embedding_model_factory` - Embeddings
- `chunk_text` - Text chunking
- `NumpyVectorStore`/`QdrantVectorStore` - Vectors

---

## Deployment

### Docker Deployment

```bash
# Build
docker build -t bioanalyzer-package .

# Run
docker run -d \
  --name bioanalyzer-api \
  -p 8000:8000 \
  -e GEMINI_API_KEY=your_key \
  -e NCBI_API_KEY=your_key \
  -e EMAIL=your@email.com \
  bioanalyzer-package
```

### Environment Variables

```bash
# Required
GEMINI_API_KEY=your_gemini_api_key
NCBI_API_KEY=your_ncbi_api_key
EMAIL=your_email@example.com

# Optional
OLLAMA_HOST=http://localhost:11434
QDRANT_PATH=./qdrant_data
API_TIMEOUT=60
LOG_LEVEL=INFO
```

---

## Future Enhancements

1. **Streaming Progress + Notifications:**
   - Websocket updates for long-running URL jobs
   - Optional Slack / email notifications when jobs finish

2. **Batch URL Scheduler:**
   - Process multiple study URLs concurrently with retry policies
   - Persistent queue backed by Redis or Postgres

3. **Human-in-the-Loop Validation:**
   - Guided review UI for experiments/signatures
   - Export-ready BugSigDB submission packages

4. **Advanced Document Inputs:**
   - Direct PDF uploads with automatic parsing
   - Multilingual study detection & translation

---

## Summary

BioAnalyzer provides two complementary workflows:

1. **Simple PMID Input** → Automated field extraction (original)
2. **URL Input** → Complete study analysis with images (enhanced)

Both workflows leverage Paper-QA's proven patterns and support both cloud (Gemini) and local (OLLAMA) LLMs, providing flexibility for different use cases and deployment scenarios.

The system is designed to be:
- **User-friendly:** Simple CLI commands
- **Flexible:** Multiple LLM options
- **Efficient:** Caching and async processing
- **Extensible:** Modular architecture
- **Production-ready:** Docker deployment, health checks, monitoring
