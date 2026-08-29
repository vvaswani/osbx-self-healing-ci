"""Fixer-agent FastAPI service.

POST /fix takes {repository, pr_number[, pytest_output][, open_pr][, debug]} and runs:
sandbox from the custom image → clone + checkout the PR head inside it →
connect to the OpenSandbox MCP server → agent/pytest fix loop
(prompts.AGENT_INSTRUCTION + prompts.DEBUG_MESSAGE) → stacked fix PR against
the PR's head branch → structured comment on the original PR.

`pytest_output` is optional: callers that already ran failing tests (CI) paste
their log so the agent acts first; otherwise the service runs one baseline
pytest to capture the current failure state before looping. Every agent turn
is verified by a pytest run inside the sandbox.

`debug` is optional (default false): when true, the agent's intermediate
thinking / model commentary is streamed to the service log as [think] lines.

Run:  python agent/main.py

Prereqs (assumed running):
-  OPENSANDBOX_INSECURE_SERVER=YES opensandbox-server                            (localhost:8080)
- opensandbox-mcp --domain localhost:8080 --protocol http --transport streamable-http [--api-key <guessme>]  (localhost:8000/mcp)
"""

import asyncio
import json
import logging
import os
import traceback
import uuid
from datetime import datetime, timedelta, timezone

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from github import Auth, Github
from google.adk.agents import Agent
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.adk.tools.mcp_tool.mcp_toolset import (
    McpToolset,
    StreamableHTTPConnectionParams,
)
from google.genai import types
from opensandbox.models.execd import RunCommandOpts

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from opensandbox.config import ConnectionConfig  # noqa: E402 (needs dotenv first)
from opensandbox.sandbox import Sandbox  # noqa: E402
from prompts import AGENT_INSTRUCTION, DEBUG_MESSAGE  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

host = os.getenv("HOST", "0.0.0.0")
port = int(os.getenv("PORT", "8081"))

PROJECT_PATH = "/root/project"
APP_PATH = f"{PROJECT_PATH}/app"

BOT_COMMENT_MARKER = "<!-- AI_FIX_COMMENT -->"
OUTDATED_COMMENT_FLAG = "> **This comment is outdated and has been superseded.**"
MAX_ITERATIONS = 5
# Cap on caller-provided pytest output (CI pastes its failing log here)
PYTEST_INPUT_MAX_CHARS = 40000
# Tail of pytest output shown to the agent each turn (head is usually boilerplate)
PYTEST_OUTPUT_TO_LLM_CHARS = 10000
# Per-turn wall-clock limit for one agent fix round
AGENT_TURN_TIMEOUT_S = int(os.getenv("AGENT_TURN_TIMEOUT", "2000"))

APP_NAME = "fixer_app"
AGENT_NAME = "fixer_agent"
USER_ID = "local"
DEFAULT_MODEL = "openrouter/deepseek/deepseek-chat-v3.1:free"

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


def _cap(text: str, lines: int) -> str:
    stripped = text.strip()
    all_lines = stripped.splitlines()
    if len(all_lines) <= lines:
        return stripped
    return "\n".join(all_lines[:lines]) + f"\n... ({len(all_lines) - lines} more lines)"


async def run_agent_turn(
    runner: InMemoryRunner, session, message: types.Content, debug: bool = False
) -> str:
    """Run one agent turn; log tool calls and return the final response text.

    When *debug* is True, intermediate text events (the agent's chain-of-thought
    or model commentary) are streamed to the log as ``[think]`` lines.
    """
    description = ""
    async for event in runner.run_async(
        user_id=session.user_id,
        session_id=session.id,
        new_message=message,
    ):
        if event.content is None:
            continue
        for part in event.content.parts or []:
            if getattr(part, "function_call", None):
                args = json.dumps(part.function_call.args)
                logger.info(f"[tool ] {part.function_call.name}({args})")
            elif part.text:
                if event.is_final_response():
                    description = part.text.strip()
                elif debug:
                    logger.info(f"[think ] {part.text.strip()}")
    return description


@app.post("/fix")
async def fix_endpoint(request: Request):
    body = await request.json()
    logger.info(f"Received fix request: {body}")

    repository = body.get("repository")
    pr_number = body.get("pr_number")
    open_pr = body.get("open_pr", True)
    debug = body.get("debug", False)
    pytest_output_in = body.get("pytest_output") or ""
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
    if len(pytest_output_in) > PYTEST_INPUT_MAX_CHARS:
        pytest_output_in = pytest_output_in[-PYTEST_INPUT_MAX_CHARS:]
    if not github_token:
        raise HTTPException(status_code=400, detail="GITHUB_TOKEN env var is required")

    session_name = uuid.uuid4().hex[:8]
    session_id = f"{AGENT_NAME}-{session_name}"

    toolset: McpToolset | None = None
    sandbox: Sandbox | None = None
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
        logger.info(f"{len(tools)} tools: {[t.name for t in tools]}")

        # --- Sandbox ----------------------------------------------------------
        image = os.getenv("OPENSANDBOX_IMAGE", "ghcr.io/vvaswani/fixer-agent-sandbox:latest")
        config = ConnectionConfig(
            domain=os.getenv("OPENSANDBOX_DOMAIN", "localhost:8080"),
            # api_key=os.getenv("OPENSANDBOX_API_KEY") or None,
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
        code, out = await run_cmd(
            sandbox,
            "clone-repo",
            f"git clone https://{github_token}@github.com/{repository}.git {PROJECT_PATH}",
            timeout_s=300,
        )
        if code != 0:
            raise RuntimeError(f"clone-repo failed:\n{out}")

        code, out = await run_cmd(
            sandbox,
            "fetch-pr",
            f"git fetch origin pull/{pr_number}/head:pr-{pr_number}",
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

        # App deps live with the app (repo root first, then app/)
        code, out = await run_cmd(
            sandbox,
            "install-deps",
            (
                "[ -f requirements.txt ] && pip install -r requirements.txt"
                f" || [ -f {APP_PATH}/requirements.txt ] && pip install -r {APP_PATH}/requirements.txt"
                " || true"
            ),
            working_dir=PROJECT_PATH,
            timeout_s=600,
        )
        if code != 0:
            raise RuntimeError(f"install-deps failed:\n{out}")

        # --- Fix loop ---------------------------------------------------------
        agent = Agent(
            name=AGENT_NAME,
            model=LiteLlm(model=os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)),
            instruction=AGENT_INSTRUCTION.format(sandbox_id=sandbox.id),
            tools=list(tools),
        )
        runner = InMemoryRunner(agent=agent, app_name=APP_NAME)
        session = await runner.session_service.create_session(
            app_name=APP_NAME, user_id=USER_ID, session_id=session_id
        )
        logger.info(f"Session ready: {session.id}")

        fix_description = ""
        initial_failures = ""
        iteration = 0

        # Failure state to start from: caller-supplied log (agent acts first),
        # or one baseline run to capture the current state.
        if pytest_output_in:
            exit_code = 1
            pytest_output = pytest_output_in
            initial_failures = pytest_output_in
            logger.info("Using pytest output from request; starting fix loop")
        else:
            logger.info(f"Baseline pytest run (attempt 0/{MAX_ITERATIONS})")
            exit_code, pytest_output = await run_cmd(
                sandbox,
                "pytest-0",
                "pytest --tb=short -q",
                working_dir=APP_PATH,
                timeout_s=600,
            )
            initial_failures = pytest_output

        for iteration in range(1, MAX_ITERATIONS + 1):
            if exit_code == 0:
                logger.info(f"All tests pass after {iteration - 1} fix attempt(s)")
                break

            if iteration == MAX_ITERATIONS:
                raise RuntimeError(
                    f"Could not fix all tests after {MAX_ITERATIONS} attempts.\n"
                    f"Last pytest output:\n{pytest_output[-4000:]}"
                )

            logger.info(f"Tests failing, asking agent to fix (attempt {iteration}/{MAX_ITERATIONS})")
            user_message = types.Content(
                role="user",
                parts=[
                    types.Part(
                        text=DEBUG_MESSAGE.format(
                            iteration=iteration,
                            max_iterations=MAX_ITERATIONS,
                            pytest_output=pytest_output[-PYTEST_OUTPUT_TO_LLM_CHARS:],
                        )
                    )
                ],
            )

            try:
                fix_description = await asyncio.wait_for(
                    run_agent_turn(runner, session, user_message, debug=debug),
                    timeout=AGENT_TURN_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"Agent turn {iteration} timed out after {AGENT_TURN_TIMEOUT_S}s"
                )

            logger.info(f"Running pytest to verify (attempt {iteration}/{MAX_ITERATIONS})")
            exit_code, pytest_output = await run_cmd(
                sandbox,
                f"pytest-{iteration}",
                "pytest --tb=short -q",
                working_dir=APP_PATH,
                timeout_s=600,
            )

        # --- Diff of changes ---------------------------------------------------
        _, diff_text = await run_cmd(
            sandbox, "get-diff", "git diff HEAD", working_dir=PROJECT_PATH
        )

        # --- Ship: stacked fix PR ----------------------------------------------
        fix_pr = None
        if open_pr:
            fix_branch = f"fix/pr-{pr_number}-{uuid.uuid4().hex[:6]}"
            logger.info(f"Committing and pushing fix branch: {fix_branch}")

            git_steps = [
                ("git-config-email", 'git config user.email "fixer-agent@example.com"', 30),
                ("git-config-name", 'git config user.name "Fixer Agent"', 30),
                ("git-checkout-fix", f"git checkout -B {fix_branch}", 30),
                ("git-add", "git add -A", 30),
                (
                    "git-commit",
                    f'git commit -m "fix: resolve test failures in PR #{pr_number}"',
                    30,
                ),
            ]
            nothing_to_commit = False
            for name, command, t in git_steps:
                code, out = await run_cmd(sandbox, name, command, working_dir=PROJECT_PATH, timeout_s=t)
                if name == "git-commit" and code == 1:
                    logger.info("Nothing to commit, skipping fix PR")
                    nothing_to_commit = True
                    break
                if code != 0:
                    raise RuntimeError(f"{name} failed:\n{out}")

            if not nothing_to_commit:
                code, out = await run_cmd(
                    sandbox,
                    "git-push",
                    f"git push --force https://{github_token}@github.com/{repository}.git {fix_branch}",
                    working_dir=PROJECT_PATH,
                    timeout_s=120,
                )
                if code != 0:
                    raise RuntimeError(f"git-push failed:\n{out}")
                logger.info("Fix branch pushed")

                fix_pr = repo.create_pull(
                    title=f"fix: resolve test failures in PR #{pr_number} [agent]",
                    body=(
                        f"Automated fix for failing tests in #{pr_number}.\n\n"
                        f"**Changes made:**\n{fix_description}"
                    ),
                    head=fix_branch,
                    base=pr.head.ref,
                )
                logger.info(f"Fix PR created: {fix_pr.html_url}")

        # --- Comment on original PR ---------------------------------------------
        for comment in pr.get_issue_comments():
            if BOT_COMMENT_MARKER in comment.body and OUTDATED_COMMENT_FLAG not in comment.body:
                logger.info(f"Marking previous comment {comment.id} as outdated")
                comment.edit(f"{OUTDATED_COMMENT_FLAG}\n\n{comment.body}")

        timestamp = datetime.now(timezone.utc).strftime("%d-%m-%Y %H:%M:%S UTC")
        problem = next(
            (
                line.strip()
                for line in initial_failures.splitlines()
                if line.startswith("E ")
            ),
            "Test failures detected",
        )

        fix_pr_section = f"**Fix PR:** {fix_pr.html_url}\n\n" if fix_pr else ""

        comment_text = (
            f"{BOT_COMMENT_MARKER}\n"
            f"**Problem:** {problem}\n\n"
            f"**Error log:**\n```\n{_cap(initial_failures, 50)}\n```\n\n"
            f"**Solution:** {fix_description or 'No fixes were necessary'}\n\n"
            f"{fix_pr_section}"
            f"**Diff:**\n```diff\n{_cap(diff_text, 200)}\n```\n\n"
            f"---\n*Automated fix generated at {timestamp}*"
        )
        comment = pr.create_issue_comment(comment_text)
        logger.info(f"Comment posted: {comment.html_url}")

        result = {
            "status": "success",
            "repository": repository,
            "pr_number": pr_number,
            "iterations": iteration,
            "comment_url": comment.html_url,
        }
        if fix_pr:
            result["fix_pr_url"] = fix_pr.html_url
        return result

    except Exception as error:
        traceback.print_exc()
        logger.error(f"{type(error)} - {repr(error)}")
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
    "pr_number": 1,
    "debug": true
  }'
"""
