"""
Code Review Webhook Listener - standalone FastAPI app for Google Cloud.
Calls Vertex AI Agent Engine remotely; no local agent code.
Refactored for robust error handling, structured logging, and safe parsing.
"""
import asyncio
import json
import logging
import os
import re
import sys
from typing import Any, Optional

import dotenv
from fastapi import FastAPI, Request, Header, BackgroundTasks
from fastapi.responses import JSONResponse
from github import Github, Auth
from google.cloud import secretmanager
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import BaseModel, Field

try:
    from webhook.models import RootReviewOutput, CodeDiffAnalysisInput
except ImportError:
    from models import RootReviewOutput, CodeDiffAnalysisInput

# Import the agent
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from agent.agent import root_agent

dotenv.load_dotenv()

# Logging: structured format, level from LOG_LEVEL env (default INFO)
_log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
    force=True,
)
for _name in ("httpx", "httpcore", "urllib3"):
    logging.getLogger(_name).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _safe_repr(value: Any, max_len: int = 500) -> str:
    """Safe string representation for logging; truncate long values."""
    try:
        s = repr(value) if value is not None else "null"
    except Exception:
        s = "<unrepresentable>"
    return s[: max_len - 3] + "..." if len(s) > max_len else s



# --- Safe parsing helpers (never raise; return defaults or None) ---


def _safe_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Coerce value to int; return default on failure."""
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_get(data: dict, *keys: str, default: Any = None) -> Any:
    """Safely get nested dict key; e.g. _safe_get(payload, 'repository', 'full_name')."""
    cur = data
    for key in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return cur if cur is not None else default


def get_secret(secret_name: str) -> str:
    """Get a secret from Secret Manager. Raises on misconfiguration."""
    project_id = os.getenv("SECRET_MANAGER_PROJECT_ID")
    if not project_id:
        raise ValueError("SECRET_MANAGER_PROJECT_ID is required")
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
    response = client.access_secret_version(name=name)
    return response.payload.data.decode("UTF-8")


# Defer secret loading so the container can start and listen on PORT first.
# Cloud Run fails if the app doesn't listen within the startup timeout.
_PRIVATE_KEY_CACHE: Optional[str] = None


def _get_private_key() -> str:
    """Load GitHub private key once (from local file, Secret Manager, or env)."""
    global _PRIVATE_KEY_CACHE
    if _PRIVATE_KEY_CACHE is not None:
        return _PRIVATE_KEY_CACHE

    # Check for local private key file first (via GITHUB_PRIVATE_KEY_PATH env var)
    local_key_path = os.getenv("GITHUB_PRIVATE_KEY_PATH")
    if local_key_path:
        logger.info("Loading private key from local path: %s", local_key_path)
        try:
            with open(local_key_path, "r") as f:
                _PRIVATE_KEY_CACHE = f.read()
                return _PRIVATE_KEY_CACHE
        except Exception as e:
            logger.warning("Failed to read local key from %s: %s; falling back", local_key_path, e)

    secret_name = os.getenv("SECRET_MANAGER_SECRET_NAME")
    if secret_name:
        _PRIVATE_KEY_CACHE = get_secret(secret_name)
    else:
        _PRIVATE_KEY_CACHE = os.getenv("GITHUB_APP_PRIVATE_KEY") or ""
    return _PRIVATE_KEY_CACHE


def _load_env_config() -> tuple[str, Optional[str], Optional[int]]:
    """Load USER, APP_ID, INSTALLATION_ID with safe parsing. INSTALLATION_ID_TEST overrides."""
    user = os.getenv("MYSELF", "default_user")
    app_id = os.getenv("APP_ID_GITHUB") or None
    inst_id = _safe_int(os.getenv("INSTALLATION_ID_GITHUB"))
    test_inst = os.getenv("INSTALLATION_ID_TEST_GITHUB")
    if test_inst is not None:
        inst_id = _safe_int(test_inst, inst_id)
    return user, app_id, inst_id


USER, APP_ID, INSTALLATION_ID = _load_env_config()
logger.info(
    "Config loaded: MYSELF=%s APP_ID=%s INSTALLATION_ID=%s",
    USER,
    "set" if APP_ID else "missing",
    INSTALLATION_ID,
)


def _set_confused_reaction(pr_as_issue: Any, initial_reaction: Any) -> None:
    """Replace 'eyes' with 'confused' on the PR; never raise."""
    if pr_as_issue is None:
        return
    try:
        if initial_reaction is not None:
            pr_as_issue.delete_reaction(initial_reaction.id)
        pr_as_issue.create_reaction("confused")
        logger.info("Set 'confused' reaction on PR")
    except Exception as e:
        logger.warning("Failed to set confused reaction: %s", e)


def get_confidence_badge(score: Any) -> str:
    """Returns a markdown image string for a confidence badge based on score. Safe for invalid score."""
    try:
        s = float(score) if score is not None else 0.0
    except (TypeError, ValueError):
        s = 0.0
    s = max(0.0, min(1.0, s))
    if s >= 0.75:
        color = "green"
    elif s >= 0.5:
        color = "orange"
    elif s >= 0.3:
        color = "yellow"
    else:
        color = "red"
    label = f"LLM%20Confidence%20--%20{int(s * 100)}%25"
    return f"**<sub><sub>![Badge](https://img.shields.io/badge/{label}-{color}?style=flat)</sub></sub>**"


def get_valid_diff_ranges(patch_string: Optional[str]) -> list:
    """
    Parses a git patch and returns a list of line ranges that
    GitHub allows comments on (the '+' side of the diff). Never raises.
    """
    if not patch_string or not isinstance(patch_string, str):
        return []
    try:
        hunk_headers = re.findall(r"@@ -\d+,\d+ \+(\d+),(\d+) @@", patch_string)
        valid_ranges = []
        for start, length in hunk_headers:
            start_line = _safe_int(start)
            length_val = _safe_int(length)
            if start_line is not None and length_val is not None and start_line >= 1 and length_val >= 1:
                valid_ranges.append(range(start_line, start_line + length_val))
        return valid_ranges
    except Exception as e:
        logger.debug("get_valid_diff_ranges failed: %s", e)
        return []


def snap_to_nearest_valid_line(
    line: int,
    valid_ranges: list[range],
    max_distance: int = 2,
) -> int | None:
    """
    If `line` is not in any valid range, returns the nearest valid line within
    `max_distance` (inclusive), or None if none is close enough.
    """
    if any(line in r for r in valid_ranges):
        return line
    best_line: int | None = None
    best_dist: int | None = None
    for r in valid_ranges:
        if line < r.start:
            candidate, dist = r.start, r.start - line
        elif line >= r.stop:
            candidate, dist = r.stop - 1, line - (r.stop - 1)
        else:
            continue
        if dist <= max_distance and (best_dist is None or dist < best_dist):
            best_line, best_dist = candidate, dist
    return best_line


app = FastAPI(
    title="Code Review Webhook Listener",
    description="FastAPI app for GitHub webhooks; calls Vertex AI Agent Engine for code review.",
    version="0.1.0",
)


@app.exception_handler(Exception)
async def global_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Catch any uncaught exception so the app never crashes; log and return safe response."""
    logger.exception("Uncaught exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={"status": "error", "message": "Internal server error"},
    )

def _process_pr_review(gh_payload: dict) -> None:
    """Run code review in background (GitHub client, Vertex AI, post comment). Manages PR reactions: eyes when started, rocket when done, confused on failure. Never raises."""
    pr_as_issue = None
    initial_reaction = None
    repo_name = _safe_get(gh_payload, "repository", "full_name") or ""
    pr_info = gh_payload.get("pull_request") if isinstance(gh_payload.get("pull_request"), dict) else {}
    pr_number = _safe_int(pr_info.get("number"))

    if not repo_name or not pr_number or pr_number < 1:
        logger.warning(
            "Background task skipped: invalid payload repo_name=%s pr_number=%s",
            _safe_repr(repo_name),
            pr_number,
        )
        return

    try:
        logger.info("[repo=%s pr=%s] Starting PR review", repo_name, pr_number)

        try:
            private_key = _get_private_key()
        except Exception as e:
            logger.exception("[repo=%s pr=%s] Failed to load GitHub private key: %s", repo_name, pr_number, e)
            return
        if not APP_ID or not private_key or INSTALLATION_ID is None:
            logger.error(
                "[repo=%s pr=%s] Missing config: APP_ID=%s private_key=%s INSTALLATION_ID=%s",
                repo_name,
                pr_number,
                "set" if APP_ID else "missing",
                "set" if private_key else "missing",
                INSTALLATION_ID,
            )
            return

        try:
            logger.info("[repo=%s pr=%s] Creating GitHub client", repo_name, pr_number)
            auth = Auth.AppAuth(APP_ID, private_key).get_installation_auth(INSTALLATION_ID)
            g = Github(auth=auth)
            repo = g.get_repo(repo_name)
            pull_request = repo.get_pull(pr_number)
            pr_as_issue = pull_request.as_issue()
        except Exception as e:
            logger.exception("[repo=%s pr=%s] GitHub client or repo/PR failed: %s", repo_name, pr_number, e)
            return

        try:
            # Clean up any existing reactions from this bot (configurable bot name)
            bot_name = os.getenv("GITHUB_BOT_NAME", "code-review-bot[bot]")
            for reaction in pr_as_issue.get_reactions():
                if reaction.user.login == bot_name:
                    pr_as_issue.delete_reaction(reaction.id)
            initial_reaction = pr_as_issue.create_reaction("eyes")
            logger.info("[repo=%s pr=%s] Added 'eyes' reaction", repo_name, pr_number)
        except Exception as e:
            logger.warning("[repo=%s pr=%s] Could not add 'eyes' reaction: %s", repo_name, pr_number, e)

        input_data = CodeDiffAnalysisInput(repo_name=repo_name, pr_number=pr_number)
        message_str = input_data.model_dump_json()

        async def _run_agent_and_comment():
            response_text = ""
            try:
                app_name = "code_review_app"
                user_id = "CODE_REVIEW_AGENT"
                runner = InMemoryRunner(
                    agent=root_agent,
                    app_name=app_name,
                )
                session = await runner.session_service.create_session(
                    app_name=app_name, user_id=user_id
                )
                content = types.Content(
                    role="user", parts=[types.Part.from_text(text=message_str)]
                )
                async for event in runner.run_async(
                    user_id=user_id,
                    session_id=session.id,
                    new_message=content,
                ):
                    if event.content and event.content.parts:
                        for part in event.content.parts:
                            if part.text:
                                response_text = part.text
            except Exception as e:
                logger.exception("[repo=%s pr=%s] Agent run failed: %s", repo_name, pr_number, e)

            logger.info("[repo=%s pr=%s] Stream finished, response length=%s", repo_name, pr_number, len(response_text or ""))

            if response_text and len(response_text.strip()) > 0:
                try:
                    root_review_output = RootReviewOutput.model_validate_json(response_text)
                    logger.info("[repo=%s pr=%s] Root review output parsed successfully", repo_name, pr_number)

                    try:
                        pr_files = pull_request.get_files()
                    except Exception as e:
                        logger.warning("[repo=%s pr=%s] get_files failed: %s", repo_name, pr_number, e)
                        pr_files = []

                    file_diff_ranges = {}
                    for f in pr_files:
                        try:
                            path_key = (getattr(f, "filename", None) or "").replace("\\", "/")
                            patch = getattr(f, "patch", None)
                            file_diff_ranges[path_key] = get_valid_diff_ranges(patch)
                        except Exception as e:
                            logger.debug("[repo=%s pr=%s] Skipping file entry: %s", repo_name, pr_number, e)

                    logger.info(
                        "[repo=%s pr=%s] Findings summary: %s",
                        repo_name,
                        pr_number,
                        _safe_repr((root_review_output.findings_summary or "")[:200]),
                    )

                    # Determine findings summary text - use agent's output if present, otherwise fallback
                    findings_summary_text = root_review_output.findings_summary.strip() if root_review_output.findings_summary else ""

                    # If agent didn't provide summary but there are findings, use fallback
                    if not findings_summary_text:
                        if root_review_output.findings:
                            findings_summary_text = "See findings below."
                        else:
                            findings_summary_text = "**LGTM.** No actionable issues found."

                    # Build the collapsible About section
                    github_app_url = os.getenv("GITHUB_APP_URL", "https://github.com/apps/code-review-bot")
                    about_section = (
                        "\n\n<details>\n"
                        "<summary>ℹ️ About AI Code Review in GitHub</summary>\n\n"
                        f"[Your team has set up this bot]({github_app_url}) to review pull requests in this repo. "
                        "Reviews are triggered when you:\n\n"
                        "- **Open** a pull request for review\n"
                        "- **Reopen** a previously closed pull request\n\n"
                        "**How it works:**\n"
                        "- 👀 Bot shows **eyes emoji** when it begins processing your PR\n"
                        "- 🚀 Bot shows **rocket emoji** when review is complete\n"
                        "- 😕 Bot shows **confused emoji** if something fails\n\n"
                        "**Providing Feedback:**\n"
                        "You can react to individual suggestions with 👍 (helpful) or 👎 (not helpful) to help improve the bot.\n\n"
                        "</details>"
                    )

                    # Top-level summary for the review (appears at the top of the unified review entry).
                    review_summary = (
                        "## 💡 AI CODE REVIEWER\n\n"
                        f"### 📝 Summary of PR\n{root_review_output.pr_summary}\n\n"
                        f"### 🔍 Summary of Changes Proposed\n{findings_summary_text}\n\n"
                        f"{about_section}\n\n"
                        "---"
                    )
                    skipped_findings_section = ""

                    review_comments = []
                    for finding in root_review_output.findings:
                        path_normalized = finding.file_path.replace("\\", "/").lstrip("/")
                        target_line = finding.line_end

                        if path_normalized not in file_diff_ranges:
                            logger.warning("[repo=%s pr=%s] Skipping: %s not found in PR files", repo_name, pr_number, path_normalized)
                            suggestion = finding.suggestion or finding.body
                            skipped_findings_section += f"\n- **{finding.title}** (`{path_normalized}` line {target_line}): {suggestion}"
                            continue

                        valid_ranges = file_diff_ranges[path_normalized]
                        is_valid_line = any(target_line in r for r in valid_ranges)
                        if not is_valid_line:
                            snapped = snap_to_nearest_valid_line(target_line, valid_ranges, max_distance=2)
                            if snapped is not None:
                                logger.info(
                                    "[repo=%s pr=%s] Snapping comment %s line %s -> %s",
                                    repo_name,
                                    pr_number,
                                    path_normalized,
                                    target_line,
                                    snapped,
                                )
                                target_line = snapped
                            else:
                                logger.warning(
                                    "[repo=%s pr=%s] Skipping inline comment: %s line %s not in diff hunk",
                                    repo_name,
                                    pr_number,
                                    path_normalized,
                                    target_line,
                                )
                                suggestion = finding.suggestion or finding.body
                                skipped_findings_section += f"\n- **{finding.title}** (`{path_normalized}` line {target_line}): {suggestion}"
                                continue

                        badge = get_confidence_badge(finding.confidence_score)
                        body = (
                            f"{badge} **{finding.title}**\n\n"
                            f"{finding.body}\n\n"
                        )
                        if finding.code and finding.code.strip():
                            body += f"```suggestion\n{finding.code.strip()}\n```\n\n"
                        if finding.suggestion:
                            body += f"**Suggestion:** {finding.suggestion}\n\n"
                        body += "---\n\nFound it useful? React with 👍 / 👎."

                        comment_payload = {
                            "path": path_normalized,
                            "line": target_line,
                            "side": "RIGHT",
                            "body": body,
                        }
                        start_line = finding.line_start
                        if start_line < target_line:
                            start_valid = any(start_line in r for r in valid_ranges)
                            if not start_valid:
                                start_snapped = snap_to_nearest_valid_line(start_line, valid_ranges, max_distance=2)
                                if start_snapped is not None and start_snapped < target_line:
                                    start_line = start_snapped
                                    start_valid = True
                            if start_valid:
                                comment_payload["start_line"] = start_line
                                comment_payload["start_side"] = "RIGHT"
                        review_comments.append(comment_payload)

                    if skipped_findings_section:
                        review_summary += "\n\n### 📑 Findings not attached to diff (line not in hunk)\n"
                        review_summary += skipped_findings_section

                    # Add bottom tagline
                    bottom_tagline = (
                        "\n\n---\n\n"
                        "*This is a code reviewer powered by Gemini AI. Please review the suggestions carefully.*"
                    )
                    review_summary += bottom_tagline

                    # One unified call: single review with summary body + batch inline comments.
                    if review_comments:
                        try:
                            commit = repo.get_commit(pull_request.head.sha)
                            pull_request.create_review(
                                commit=commit,
                                body=review_summary,
                                event="COMMENT",
                                comments=review_comments,
                            )
                            logger.info("[repo=%s pr=%s] Unified review submitted with %s inline comments", repo_name, pr_number, len(review_comments))
                        except Exception as e:
                            logger.warning("[repo=%s pr=%s] Unified review failed (%s), posting as issue comment", repo_name, pr_number, e)
                            pull_request.create_issue_comment(review_summary)
                    else:
                        pull_request.create_issue_comment(review_summary)
                        logger.info("[repo=%s pr=%s] Posted review summary as issue comment (no inline comments)", repo_name, pr_number)

                    try:
                        if initial_reaction is not None:
                            pr_as_issue.delete_reaction(initial_reaction.id)
                        pr_as_issue.create_reaction("rocket")
                        logger.info("[repo=%s pr=%s] Set 'rocket' reaction", repo_name, pr_number)
                    except Exception as e:
                        logger.warning("[repo=%s pr=%s] Failed to set rocket reaction: %s", repo_name, pr_number, e)

                except Exception as e:
                    logger.exception(
                        "[repo=%s pr=%s] Failed to parse agent output: %s | raw snippet: %s",
                        repo_name,
                        pr_number,
                        e,
                        _safe_repr((response_text or "")[:800]),
                    )
                    _set_confused_reaction(pr_as_issue, initial_reaction)
            else:
                logger.info("[repo=%s pr=%s] No response text from agent", repo_name, pr_number)
                _set_confused_reaction(pr_as_issue, initial_reaction)

        logger.info("[repo=%s pr=%s] Running agent and posting comment", repo_name, pr_number)
        asyncio.run(_run_agent_and_comment())

    except Exception as e:
        logger.exception("[repo=%s pr=%s] Background PR review failed: %s", repo_name, pr_number, e)
        _set_confused_reaction(pr_as_issue, initial_reaction)


@app.post("/webhook")
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: Optional[str] = Header(None, alias="X-GitHub-Event"),
) -> JSONResponse:
    """Handle GitHub webhook. Never raises: always returns 200 so GitHub does not retry on our errors."""
    try:
        return await _handle_webhook(request, background_tasks, x_github_event)
    except Exception as e:
        logger.exception("Webhook handler unexpected error: %s", e)
        return JSONResponse(status_code=200, content={"status": "accepted", "error": "internal"})


async def _handle_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_github_event: Optional[str],
) -> JSONResponse:
    try:
        body = await request.body()
    except Exception as e:
        logger.exception("Failed to read webhook body: %s", e)
        return JSONResponse(status_code=200, content={"status": "accepted", "error": "body_read_failed"})

    try:
        raw_data = json.loads(body) if body else {}
    except json.JSONDecodeError as e:
        logger.warning("Invalid webhook JSON: %s | body snippet: %s", e, _safe_repr(body[:500] if body else b""))
        return JSONResponse(status_code=200, content={"status": "accepted", "error": "invalid_json"})

    if not isinstance(raw_data, dict):
        logger.warning("Webhook payload is not a dict: %s", type(raw_data).__name__)
        return JSONResponse(status_code=200, content={"status": "accepted", "error": "invalid_payload"})

    event = (x_github_event or "").strip()
    gh_payload = raw_data.get("payload") if isinstance(raw_data.get("payload"), dict) else raw_data
    logger.info("Webhook received: event=%s", _safe_repr(event))

    if event != "pull_request":
        return JSONResponse(status_code=200, content={"status": "success"})

    action = (gh_payload.get("action") if isinstance(gh_payload.get("action"), str) else "") or ""
    repo_name = _safe_get(gh_payload, "repository", "full_name") or ""
    pr_info = gh_payload.get("pull_request") if isinstance(gh_payload.get("pull_request"), dict) else {}
    pr_number = _safe_int(pr_info.get("number"))

    logger.info(
        "pull_request event: action=%s repo=%s pr=%s title=%s",
        action,
        _safe_repr(repo_name),
        pr_number,
        _safe_repr(pr_info.get("title") if isinstance(pr_info.get("title"), str) else None),
    )

    if action not in ("opened", "reopened"):
        return JSONResponse(status_code=200, content={"status": "success"})

    if not repo_name or not pr_number or pr_number < 1:
        logger.warning("Skipping review: missing repo_name or invalid pr_number (repo=%s pr=%s)", repo_name, pr_number)
        return JSONResponse(status_code=200, content={"status": "success"})

    try:
        background_tasks.add_task(_process_pr_review, gh_payload)
    except Exception as e:
        logger.exception("Failed to schedule background task: %s", e)
        return JSONResponse(status_code=200, content={"status": "accepted", "error": "task_schedule_failed"})

    return JSONResponse(status_code=200, content={"status": "success"})


@app.get("/health")
async def health() -> JSONResponse:
    """Liveness/readiness probe; never raises."""
    try:
        return JSONResponse(status_code=200, content={"status": "healthy", "service": "code-review-webhook-listener"})
    except Exception as e:
        logger.exception("Health check failed: %s", e)
        return JSONResponse(status_code=500, content={"status": "unhealthy", "error": "internal"})


if __name__ == "__main__":
    import uvicorn
    port = _safe_int(os.getenv("PORT"), 8080) or 8080
    logger.info("Starting uvicorn on port %s", port)
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
