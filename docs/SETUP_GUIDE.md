# BioAnalyzer Package - Complete Setup Guide

This guide documents the actual steps taken to successfully build and run the BioAnalyzer Package system. Based on testing on Ubuntu Linux with Docker.

## System Requirements

- OS: Mac, Windows and Ubuntu Linux (tested on 6.14.0-33-generic)
- Docker: Version 28.5.1+ with Docker Compose support
- Python: 3.8+ (for local installation, optional)
- Memory: Minimum 2GB RAM recommended
- Storage: 1GB free space

## Step-by-Step Setup

### Step 1: Project Preparation

```bash
# Navigate to project directory
cd /path/to/BioAnalyzer-Backend

# Verify project structure
ls -la
# Should show: cli.py, main.py, install.sh, docker-compose.yml, etc.
```

### Step 2: Install CLI Commands

```bash
# Make install script executable
chmod +x install.sh

# Run installation script
./install.sh
```

### Step 3: Docker Setup (Recommended)

Since modern Linux distributions have externally managed Python environments, Docker is the recommended approach:

```bash
docker compose build
```

### Step 4: Start Application

```bash
docker compose up -d
```

### Step 5: Verification

#### Check Container Status
```bash
docker compose ps
```

#### Test API Health
```bash
curl http://localhost:8000/health
```

#### Test CLI Commands
```bash
export PATH="$PATH:/home/<computer_user_name>/.local/bin"
BioAnalyzer fields
```

#### Test System Status
```bash
BioAnalyzer status
```

## Access Points

| Service | URL |
|---------|-----|
| API Server | http://localhost:8000 |
| API Documentation | http://localhost:8000/docs |
| Health Check | http://localhost:8000/health |
| Fields Info | http://localhost:8000/api/v1/fields |

## Configuration

### Environment Variables (Optional)

The system works without API keys, but for full functionality:

```bash
# Set in your shell or .env file
export GEMINI_API_KEY="your_gemini_api_key"
export NCBI_API_KEY="your_ncbi_api_key"
export EMAIL="your_email@example.com"
```

### Exposing the API beyond your machine

The two Compose files have different defaults:

| | `docker-compose.yml` (development, `BioAnalyzer start`) | `docker-compose.prod.yml` (production) |
|---|---|---|
| API keys | optional: the API is open unless `BIOANALYZER_API_KEYS` is set | **required**: without `BIOANALYZER_API_KEYS` the API refuses to start |
| Port 8000 published on | every interface (`0.0.0.0`) | **loopback only** (`127.0.0.1`) |
| Redis | not published on the host | not published on the host |

Both port bindings can be changed with `BIOANALYZER_BIND_ADDRESS` and
`BIOANALYZER_PORT` in `.env`. Production mode is what `ENVIRONMENT=production`
selects (the production Compose file sets it), so the same rule applies to
production deployments started any other way.

#### Network architecture (production)

```
 clients ── HTTPS :443 ──► reverse proxy on the host (nginx, Caddy, ...)
                              │  http://127.0.0.1:8000  (loopback only)
                              ▼
   ┌─────────────── Docker network bioanalyzer-net ────────────────┐
   │  bioanalyzer-package :8000          redis :6379               │
   │  (API key required,                 (unused by the app,        │
   │   rate limit per client IP)          no host port)             │
   └────────────────────────────────────────────────────────────────┘
```

- Only the reverse proxy faces the network. It terminates HTTPS and forwards
  to the loopback port.
- Redis is reachable only from containers on `bioanalyzer-net` (as
  `redis:6379`). The app does not use it today, and it has no password, so it
  is not published on the host in either Compose file.
- For direct remote access without a proxy (e.g. on a closed lab network), set
  `BIOANALYZER_BIND_ADDRESS=0.0.0.0` deliberately, and keep API keys on.

#### API keys

Generate long random keys, one per client, so you can revoke one without
touching the others:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

```bash
# server (.env next to the Compose file)
BIOANALYZER_API_KEYS=key-for-alice,key-for-ci      # accepted keys, comma-separated
# client (CLI, scripts/curator_daily_pipeline.py)
BIOANALYZER_API_KEY=key-for-alice                  # sent as the X-API-Key header
```

- **When keys are required.** `BIOANALYZER_REQUIRE_API_KEYS` unset means
  required in production (`ENVIRONMENT=production`) and optional elsewhere.
  `true` requires keys in any environment (use it for a development Compose
  stack that others can reach). `false` turns the check off, even in
  production; the server then logs a warning at every start.
- **Missing keys stop the server.** It exits with code 78 and one line,
  `ERROR: API keys are required here ...`, instead of serving an open API.
  Under Compose the container keeps restarting (`docker ps` shows
  `Restarting (78)`) and never becomes healthy; `docker logs` shows the line.
- **Rotating a key:** add the new key to `BIOANALYZER_API_KEYS`, restart, move
  clients over, then remove the old key and restart again.
- **Storage:** keep keys in `.env` (it is in `.gitignore`) or your platform's
  secret store. Keys shorter than 20 characters get a startup warning.
- **Never in logs:** key values don't appear in logs or error responses. The
  values of `BIOANALYZER_API_KEYS`, `BIOANALYZER_API_KEY` and the LLM/NCBI key
  variables are masked wherever they occur in logged text.
- **Public routes:** `/`, `/health`, `/api/v1/`, `/api/v1/health` and
  `/api/v1/ping` stay public for health checks. The `/docs` page and its
  `/openapi.json` also load without a key (they describe the API but run
  nothing). Every other endpoint needs the key; in `/docs`, enter it under
  **Authorize**.

#### Upgrading an existing production deployment

Two production defaults changed. Before you restart with the new
`docker-compose.prod.yml`:

1. **Keys.** Add `BIOANALYZER_API_KEYS` to `.env` and give each client its
   `BIOANALYZER_API_KEY`. To keep running without keys for now, set
   `BIOANALYZER_REQUIRE_API_KEYS=false` instead; the server warns at startup.
2. **Port.** The API is no longer reachable from other machines on port 8000.
   Put a reverse proxy in front (below), or set
   `BIOANALYZER_BIND_ADDRESS=0.0.0.0` to keep the old behaviour.
3. **Redis.** Anything that used Redis on host port 6379 can no longer reach
   it. Nothing in BioAnalyzer does.

#### Reverse proxy and client IPs

The rate limiter keys clients by IP address. It ignores
`X-Forwarded-For`/`X-Real-IP` unless the request comes from an address in
`TRUSTED_PROXIES` (default: none).

- Without that setting, every client behind the proxy shares the proxy's
  limit.
- With `TRUSTED_PROXIES=*`, any client could send its own `X-Forwarded-For`
  and skip the limit.

Set it to the address the proxy's requests come from:

- **API in Docker, proxy on the host.** Requests to the published port arrive
  from the Docker network's gateway, not from 127.0.0.1. Trust that one
  address:

  ```bash
  docker network inspect bioanalyzer-package_bioanalyzer-net \
    -f '{{(index .IPAM.Config 0).Gateway}}'    # e.g. 172.25.0.1
  # .env: TRUSTED_PROXIES=172.25.0.1
  ```

  Not the whole subnet: any container on that network could then send its
  own `X-Forwarded-For` and skip the limit (verified: 15 of 15 requests
  passed a limit of 10). With only the gateway trusted, such a container is
  limited like any client, and the host-side proxy still gets one bucket per
  real client. Check the address again if the network is ever recreated.
- **Proxy in a container on the same network.** Give it a fixed address (an
  `ipv4_address` on a network with a declared subnet) and trust only that.
- **API run directly on the host** (`python main.py`, nginx on the same host):
  `TRUSTED_PROXIES=127.0.0.1`.

The API itself listens on `0.0.0.0:8000` inside its container. That is what
lets Docker's port forwarding and other containers on `bioanalyzer-net`
reach it. What limits exposure is the host-side port binding
(`127.0.0.1:8000` in production), not the address inside the container.

A minimal nginx site (HTTPS settings omitted):

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;   # the real client
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;                         # analyses can take minutes
}
```

#### One worker process

Run the API with a single worker (`UVICORN_WORKERS=1`, the default). URL
analysis jobs, their job limit and the rate-limit counters are kept in each
worker's memory. With N workers:

- a client gets N times its rate limit;
- up to N × `URL_ANALYSIS_MAX_CONCURRENT_JOBS` jobs can run at once;
- `/analysis-status` can answer 404 for a job another worker owns.

All three were observed with two workers. See "Multiple workers" in
`docs/DEVELOPER_GUIDE.md` before raising it.

#### `/api/v1/analyze-url`

This endpoint fetches arbitrary public web pages and runs an LLM over them.
Its limits (models a caller may choose, concurrent jobs, download sizes,
timeouts) are the `URL_ANALYSIS_*` settings in `.env.example`. By default only
the endpoint's own Gemini models are accepted; set `URL_ANALYSIS_ALLOWED_MODELS`
to allow others.

### Docker Configuration

The system uses these Docker settings:
- **Port**: 8000 (all interfaces in `docker-compose.yml`, loopback only in
  `docker-compose.prod.yml`; see above)
- **Volumes**: cache, logs, results directories
- **Health Check**: Every 30 seconds
- **Restart Policy**: unless-stopped

## 🧪 Testing Commands

### API Testing
```bash
# Health check
curl http://localhost:8000/health

# Get field information
curl http://localhost:8000/api/v1/fields

# Analyze a paper (replace with real PMID)
curl http://localhost:8000/api/v1/analyze/12345678
```

### CLI Testing
```bash
# Show help
BioAnalyzer help

# Show fields
BioAnalyzer fields

# Check status
BioAnalyzer status

# Analyze paper (replace with real PMID)
BioAnalyzer analyze 12345678
```

## 🐛 Troubleshooting

### Issue: Python Environment Conflicts
**Problem**: `externally-managed-environment` error
**Solution**: Use Docker (recommended) or install python3-venv
```bash
sudo apt install python3.12-venv python3-full
python3 -m venv .venv
source .venv/bin/activate
```

### Issue: Docker Compose Not Found
**Problem**: `docker-compose command not found`
**Solution**: Use newer Docker Compose syntax
```bash
docker compose build    # Instead of docker-compose build
docker compose up -d    # Instead of docker-compose up -d
```

### Issue: CLI Command Not Found
**Problem**: `BioAnalyzer command not found`
**Solution**: Add to PATH
```bash
export PATH="$PATH:/home/<computer_user_bame>/.local/bin"
# Or restart terminal after running ./install.sh
```

### Issue: Container Not Starting
**Problem**: Container fails to start
**Solution**: Check logs and restart
```bash
docker compose logs
docker compose restart
```

### Issue: API Not Responding
**Problem**: API endpoints return errors
**Solution**: Check container health
```bash
docker compose ps
docker compose logs --tail=20
```

## System Status After Setup

✅ **Docker**: Available and working  
✅ **Package Container**: Running and healthy  
✅ **API Server**: Responding on port 8000  
✅ **CLI Commands**: Installed and functional  
✅ **Health Check**: All systems operational  
✅ **API Documentation**: Available at /docs  

## Next Steps

1. **Configure API Keys** (optional): Set GEMINI_API_KEY and NCBI_API_KEY for full functionality
2. **Test Analysis**: Try analyzing real PMIDs using the CLI or API
3. **Explore Documentation**: Visit http://localhost:8000/docs for interactive API documentation
4. **Batch Processing**: Test analyzing multiple papers at once


**Setup completed successfully! 🧬**  
