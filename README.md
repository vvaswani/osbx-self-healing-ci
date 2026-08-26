# Self-Healing CI

A self-healing CI system built on [OpenSandbox](https://github.com/ryanrjohnston/opensandbox) and [MCP](https://modelcontextprotocol.io/). When the agent is invoked on a pull request, it creates an ephemeral sandbox, diagnoses the failures, fixes the source code, and opens a fix branch + PR comment, all automatically.

## Example

- Deliberately broken PR: https://github.com/vvaswani/osbx-self-healing-ci/pull/6
- Agent diagnosis: https://github.com/vvaswani/osbx-self-healing-ci/pull/6#issuecomment-5431021036
- Agent fix: https://github.com/vvaswani/osbx-self-healing-ci/pull/7

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     GitHub PR                               │
│         (tests fail → webhook)                              │
└───────────────┬─────────────────────────────────────────────┘
                │ POST /fix
                ▼
┌─────────────────────────────────────────────────────────────┐
│  Agent Service (agent/main.py, port 8081)                   │
│  ┌──────────┐  ┌──────────────┐  ┌──────────────────────┐   │
│  │ FastAPI  │  │ Google ADK   │  │ OpenSandbox MCP      │   │
│  │  /fix    │  │  agent       │  │  Toolset (@8000)     │   │
│  │ endpoint │  │  (LLM via    │  │  connects to         │   │
│  │          │  │  OpenRouter) │  │  opensandbox-server  │   │
│  └──────────┘  └──────┬───────┘  └──────────────────────┘   │
│                        │                                    │
│                        ▼                                    │
│  1. Create sandbox (fixer-agent-sandbox image)              │
│  2. Run entrypoint (starts PostgreSQL)                      │
│  3. Clone PR repo + checkout PR head                        │
│  4. Run pytest baseline                                     │
│  5. Agent loop: fix → pytest → verify (up to 5 iters)       │
│  6. Push fix branch + post PR comment                       │
└─────────────────────────────────────────────────────────────┘
                │
                ▼
┌─────────────────────────────────────────────────────────────┐
│  Sandbox (Docker container @localhost:8080)                 │
│  ┌──────────────────────────────────────────────────┐       │
│  │ fixer-agent-sandbox:latest                       │       │
│  │  - Python 3.11-slim base                         │       │
│  │  - PostgreSQL (started via entrypoint.sh)        │       │
│  │  - git, curl, libpq-dev                          │       │
│  └──────────────────────────────────────────────────┘       │
└─────────────────────────────────────────────────────────────┘
```

## Monorepo structure

```
osbx-self-healing-ci/
├── app/                    # FastAPI application (the code under test)
│   ├── Dockerfile          # Container image for the app
│   ├── docker-compose.yml  # Local dev: app + PostgreSQL
│   ├── .env                # App env (DB credentials)
│   ├── main.py             # FastAPI app factory (create_app)
│   ├── routers.py          # API routes
│   ├── models.py           # SQLAlchemy models
│   ├── repositories.py     # Data access layer
│   ├── dependencies.py     # DB dependency injection
│   ├── conftest.py         # pytest fixtures (sys.path fix for imports)
│   ├── pytest.ini          # pytest config (pythonpath=.)
│   ├── test_main.py        # Unit tests
│   └── db.sql              # Schema initialization
│
├── agent/                  # Self-healing agent service
│   ├── .env                # Agent env (API keys, sandbox config)
│   ├── .env.example        # Template for .env
│   ├── requirements.txt    # google-adk[mcp], litellm, opensandbox, etc.
│   ├── main.py             # FastAPI service with /fix endpoint
│   └── prompts.py          # AGENT_INSTRUCTION + DEBUG_MESSAGE
│
├── sandbox/                # Docker image for agent's execution sandbox
│   ├── Dockerfile          # python:3.11-slim + PostgreSQL
│   └── entrypoint.sh       # Starts PostgreSQL on container start
│
├── .gitignore
└── README.md
```

## Prerequisites

- Docker (with buildx for multi-platform)
- Python 3.11+
- OpenRouter API key
- GitHub token with `repo` scope (read + push to fix branches)

## Local setup

### 1. Build the sandbox image

```bash
cd sandbox
docker build -t fixer-agent-sandbox:latest .
```

### 2. Configure and start the OpenSandbox server

The agent needs an OpenSandbox server running on `localhost:8080`. Initialize its config with an API key:

```bash
opensandbox-server init-config ~/.sandbox.toml
# Edit ~/.sandbox.toml and set:
#   api_key = "guessme"   (or any secret you choose)
#   host = "0.0.0.0"
#   port = 8080
opensandbox-server --config ~/.sandbox.toml
```

### 3. Start the OpenSandbox MCP server

The OpenSandbox MCP server bridges the agent's tools (file read/write, command execution) to the OpenSandbox server. It needs the same API key:

```bash
opensandbox-mcp \
  --domain localhost:8080 \
  --protocol http \
  --transport streamable-http \
  --api-key guessme
```

> The `--api-key` must match the key in `~/.sandbox.toml`.

### 4. Install agent dependencies and run the agent service

```bash
cd agent
cp .env.example .env        # edit with your real API keys
pip install -r requirements.txt
python main.py              # starts FastAPI on port 8081
```

The service will log `Session ready` on startup. When you POST to `/fix`, it will:
1. Create a sandbox from `fixer-agent-sandbox:latest`
2. Run `/entrypoint.sh` to start PostgreSQL inside the sandbox
3. Clone the PR's repository and checkout the PR head
4. Run pytest to capture the baseline failures
5. Run the Google ADK agent (up to 5 iterations) to fix the code
6. Push the changes to a new `fixer/heal-*` branch
7. Post a structured comment on the PR describing the fix

### 5. Run the self-healing agent on a PR branch.

`POST /fix`

**Request body:**
| Field           | Type     | Required | Default | Description                                      |
|-----------------|----------|----------|---------|--------------------------------------------------|
| `repository`     | string   | yes      | —       | `"owner/repo"`                                   |
| `pr_number`      | integer  | yes      | —       | GitHub PR number                                 |
| `pytest_output`  | string   | no       | `""`    | Caller-supplied failing test log (CI paste)      |
| `open_pr`        | boolean  | no       | `true`  | Whether to open/fix the PR                       |
| `debug`          | boolean  | no       | `false` | Stream agent thinking as `[think]` log lines     |

A sample request:

```bash
curl -sf -X POST localhost:8081/fix \
  -H 'Content-Type: application/json' \
  -d '{
    "repository": "myorg/myrepo",
    "pr_number": 12,
    "debug": true
  }'
```

## Environment variables

### agent/.env

```bash
OPENROUTER_API_KEY=sk-or-v1-...        # Required: LLM access
GITHUB_TOKEN=ghp_...                   # Required: GitHub API access
OPENROUTER_MODEL=...                   # Optional: LLM model override
OPENSANDBOX_DOMAIN=localhost:8080      # Optional: sandbox server address
OPENSANDBOX_API_KEY=guessme            # Optional: must match server config
OPENSANDBOX_IMAGE=fixer-agent-sandbox:latest  # Optional: sandbox image
HOST=0.0.0.0                           # Optional: agent service bind
PORT=8081                              # Optional: agent service port
```
