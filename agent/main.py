"""Fixer-agent FastAPI service (simplified dummy-fix mode for git auth testing).

POST /fix takes {repository, pr_number, open_pr} and runs:
sandbox from the custom image → clone + checkout the PR head inside it →
MCP connect → **dummy file change** (replaces agent/pytest loop) →
commit + push (with x-access-token auth fix) → fix PR → dummy comment on original PR.

This simplified version is used to isolate and debug git-push authentication
issues inside the sandbox without invoking any model. Once auth is resolved,
the agent loop can be rolled back in from main.py.backup.

Run:  python agent/main.py

Prereqs (assumed running):
-  OPENSANDBOX_INSECURE_SERVER=YES opensandbox-server                            (localhost:8080)
- opensandbox-mcp --domain localhost:8080 --protocol http --transport streamable-http (localhost:8000/mcp)
"""

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from github import Auth, Github
from google.adk.tools.mcp_tool.mcp_toolset import (
    McpToolset,
    StreamableHTTPConnectionParams,
)
from opensandbox.models.execd import RunCommandOpts

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from opensandbox.config import ConnectionConfig  # noqa: E402 (needs dotenv first)
from opensandbox.sandbox import Sandbox  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

host = os.getenv("HOST", "0.0.0.0")
port = int(os.getenv("PORT", "8081"))

PROJECT_PATH = "/root/project"
MCP_URL = os.getenv("OPENSANDBOX_MCP_URL", "http://localhost:8000/mcp")

app = FastAPI()


async def run_cmd(
    sandbox: Sandbox,
    name: str,
    command: str,
    working_dir: str | None = None,
    timeout_s: int = 120,
) -> tuple[int, str]:
    """Run a command in the sandbox; return (exit_code, combined output)."""
    opts = RunCommandOpts(
        working_directory=working_dir,
        timeout=timedelta(seconds=timeout_s),
    )
    execution = await sandbox.commands.run(command, opts=opts)
    stdout = "\n".join(m.text for m in execution.logs.stdout or [])
    stderr = "\n".join(m.text for m in execution.logs.stderr or [])
    output = stdout if not stderr else f"{stdout}\n[stderr]\n{stderr}"
    logger.info(f"[cmd ] {name} -> exit {execution.exit_code}")
    return execution.exit_code or 0, output


@app.post("/fix")
async def fix_endpoint(request: Request):
    body = await request.json()
    logger.info(f"Received fix request: {body}")

    repository = body.get("repository")
    pr_number = body.get("pr_number")
    github_token = os.getenv("GITHUB_TOKEN")

    if not repository:
        raise HTTPException(status_code=400, detail="repository is required")
    if "/" not in repository:
        raise HTTPException(status_code=400, detail="repository must be owner/name")
    if pr_number is None:
        raise HTTPException(status_code=400, detail="pr_number is required")
    try:
        pr_number = int(pr_number)
    except ValueError:
        raise HTTPException(status_code=400, detail="pr_number must be an integer")
    if not github_token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN env var is required")

    session_name = uuid.uuid4().hex[:8]
    logger.info(f"Session: fixer-dummy-{session_name}")

    toolset: McpToolset | None = None
    sandbox: Sandbox | None = None
    fix_pr = None
    try:
        # --- PR metadata (fail fast before creating anything) ---------------
        auth = Auth.Token(github_token)
        g = Github(auth=auth)
        repo = g.get_repo(repository)
        pr = repo.get_pull(pr_number)
        logger.info(f"PR #{pr_number}: {pr.title!r}, head: {pr.head.ref!r}, base: {pr.base.ref!r}")

        # --- MCP connect -----------------------------------------------------
        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=MCP_URL),
        )
        tools = await toolset.get_tools()
        logger.info(f"[main ] connected to sandbox MCP at {MCP_URL}")
        logger.info(f"{len(tools)} tools available")

        # --- Sandbox ----------------------------------------------------------
        image = os.getenv("OPENSANDBOX_IMAGE", "ghcr.io/vvaswani/fixer-agent-sandbox:latest")
        config = ConnectionConfig(
            domain=os.getenv("OPENSANDBOX_DOMAIN", "localhost:8080"),
        )
        envs = {
            "DATABASE_URL": "postgresql://postgres:postgres@localhost:5432/postgres",
        }
        sandbox = await Sandbox.create(
            image,
            connection_config=config,
            env=envs,
        )
        logger.info(f"Created sandbox {sandbox.id} (image={image})")

        # Run the image's entrypoint manually to start services (e.g. PostgreSQL).
        # The entrypoint script ends with `wait`, which would block the exec
        # session indefinitely, so we background it and poll for readiness.
        await run_cmd(
            sandbox, "start-services",
            "/entrypoint.sh",
            timeout_s=120,
        )

        # --- Bootstrap: clone + checkout PR head ------------------------------
        # NOTE: use x-access-token: prefix so git treats the token as the
        # password (not the username), avoiding an interactive password prompt.
        # GIT_TERMINAL_PROMPT=0 prevents any interactive credential prompt.
        clone_url = f"https://x-access-token:{github_token}@github.com/{repository}.git"
        code, out = await run_cmd(
            sandbox,
            "clone-repo",
            f"GIT_TERMINAL_PROMPT=0 git clone {clone_url} {PROJECT_PATH}",
            timeout_s=300,
        )
        if code != 0:
            raise RuntimeError(f"clone-repo failed:\n{out}")

        code, out = await run_cmd(
            sandbox,
            "fetch-pr",
            f"GIT_TERMINAL_PROMPT=0 git fetch origin pull/{pr_number}/head:pr-{pr_number}",
            working_dir=PROJECT_PATH,
        )
        if code != 0:
            raise RuntimeError(f"fetch-pr failed:\n{out}")

        code, out = await run_cmd(
            sandbox,
            "checkout-pr",
            f"git checkout pr-{pr_number}",
            working_dir=PROJECT_PATH,
        )
        if code != 0:
            raise RuntimeError(f"checkout-pr failed:\n{out}")

        # --- Dummy fix: write a single marker file ---------------------------
        # This replaces the agent/pytest fix loop. It makes a trivial change
        # to exercise the git commit + push workflow without any model.
        fix_branch = f"fix/pr-{pr_number}-{uuid.uuid4().hex[:6]}"
        logger.info(f"Creating fix branch: {fix_branch}")

        code, out = await run_cmd(
            sandbox, "create-fix-branch",
            f"git checkout -B {fix_branch}",
            working_dir=PROJECT_PATH,
            timeout_s=30,
        )
        if code != 0:
            raise RuntimeError(f"create-fix-branch failed:\n{out}")

        code, out = await run_cmd(
            sandbox, "write-marker",
            f'echo "Dummy fix for PR #{pr_number} at $(date -u +%Y-%m-%dT%H:%M:%SZ)" > fix-dummy.md',
            working_dir=PROJECT_PATH,
            timeout_s=30,
        )
        if code != 0:
            raise RuntimeError(f"write-marker failed:\n{out}")

        code, out = await run_cmd(
            sandbox, "git-add",
            "git add -A",
            working_dir=PROJECT_PATH,
            timeout_s=30,
        )
        if code != 0:
            raise RuntimeError(f"git-add failed:\n{out}")

        # --- Ship: commit + push ----------------------------------------------
        git_steps = [
            ("git-config-email", 'git config user.email "fixer-agent@example.com"', 30),
            ("git-config-name", 'git config user.name "Fixer Agent"', 30),
            (
                "git-commit",
                f'git commit -m "fix: dummy change for PR #{pr_number}"',
                30,
            ),
        ]
        nothing_to_commit = False
        for sname, command, t in git_steps:
            code, out = await run_cmd(sandbox, sname, command, working_dir=PROJECT_PATH, timeout_s=t)
            if sname == "git-commit" and code == 1:
                logger.info("Nothing to commit, skipping fix PR")
                nothing_to_commit = True
                break
            if code != 0:
                raise RuntimeError(f"{sname} failed:\n{out}")

        if not nothing_to_commit:
            push_url = f"https://x-access-token:{github_token}@github.com/{repository}.git"
            code, out = await run_cmd(
                sandbox,
                "git-push",
                f"GIT_TERMINAL_PROMPT=0 git push --force {push_url} {fix_branch}",
                working_dir=PROJECT_PATH,
                timeout_s=120,
            )
            if code != 0:
                raise RuntimeError(f"git-push failed:\n{out}")
            logger.info("Fix branch pushed")

            fix_pr = repo.create_pull(
                title=f"fix: dummy fix for PR #{pr_number}",
                body=(
                    f"Automated dummy fix for PR #{pr_number}.\n\n"
                    f"Fix branch: `{fix_branch}`"
                ),
                head=fix_branch,
                base=pr.head.ref,
            )
            logger.info(f"Fix PR created: {fix_pr.html_url}")

        # --- Comment on original PR -------------------------------------------
        # Simplified: post a single dummy comment instead of the structured
        # error/diff/solution format.
        timestamp = datetime.now(timezone.utc).strftime("%d-%m-%Y %H:%M:%S UTC")
        fix_pr_section = f"**Fix PR:** {fix_pr.html_url}\n\n" if fix_pr else ""

        comment_text = (
            f"<!-- AI_FIX_COMMENT -->\n"
            f"**Test fix (dummy mode):**\n\n"
            f"This is a dummy comment from the simplified fixer agent.\n\n"
            f"Fix branch: `{fix_branch}`\n\n"
            f"{fix_pr_section}"
            f"---\n*Automated fix generated at {timestamp}*"
        )
        comment = pr.create_issue_comment(comment_text)
        logger.info(f"Comment posted: {comment.html_url}")

        result = {
            "status": "success",
            "repository": repository,
            "pr_number": pr_number,
            "fix_branch": fix_branch,
            "comment_url": comment.html_url,
        }
        if fix_pr:
            result["fix_pr_url"] = fix_pr.html_url
        return result

    except Exception as error:
        logger.error(f"{type(error).__name__}: {error}")
        raise HTTPException(status_code=500, detail=str(error) or "Unknown error")

    finally:
        if toolset is not None:
            try:
                await toolset.close()
            except Exception as e:
                logger.warning(f"MCP close failed: {e}")
        if sandbox is not None:
            try:
                await sandbox.destroy()
                logger.info("Sandbox destroyed")
            except Exception as e:
                logger.warning(f"Sandbox destroy failed: {e}")


if __name__ == "__main__":
    print(f"Server listening on {host}:{port}")
    uvicorn.run(app, host=host, port=port)

"""
curl -X POST "http://localhost:8081/fix" \
  -H "Content-Type: application/json" \
  -d '{
    "repository": "owner/repo-name",
    "pr_number": 1
  }'
"""
