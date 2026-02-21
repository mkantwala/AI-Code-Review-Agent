from google.adk.agents.llm_agent import LlmAgent
from vertexai import agent_engines
from google.adk.agents.invocation_context import InvocationContext
import google.auth
from github import Auth, GithubIntegration
from google.cloud import secretmanager
from typing import override
import json
import logging
import asyncio
from google.adk.tools import ToolContext, FunctionTool

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Support both package-style and direct imports (for flexibility in different deployment contexts)
try:
    from agent.app_utils.env_config import get_required_env, get_optional_env
    from agent.prompts import *
    from agent.models import *
    from agent.utils import *


except ImportError:
    from app_utils.env_config import get_required_env, get_optional_env
    from prompts import *
    from models import *
    from utils import *



# BigQuery configuration for telemetry
DATASET_ID = get_required_env("DATASET_ID", "The BigQuery dataset ID for telemetry")
TABLE_ID = get_optional_env("TABLE_ID") or "code_review_agent"
DATE_STORE_REGION = get_required_env("DATA_STORE_REGION", "The region where the Vertex AI Search data store is located (e.g., us)")
PROJECT_ID = get_optional_env("PROJECT_ID")
MODEL_NAME = get_required_env("MODEL_NAME", "The Gemini model to use (e.g., gemini-2.5-flash)")

APP_ID_GITHUB = get_required_env("APP_ID_GITHUB", "The GitHub app ID")
INSTALLATION_ID_GITHUB = get_required_env("INSTALLATION_ID_GITHUB", "The GitHub installation ID")

SECRET_MANAGER_PROJECT_ID = get_required_env("SECRET_MANAGER_PROJECT_ID", "The project ID for the Secret Manager")
SECRET_MANAGER_SECRET_NAME = get_required_env("SECRET_MANAGER_SECRET_NAME", "The secret name for the GitHub private key")


def github_file_contents(
    filename: str,
    start_line: int = None,
    end_line: int = None,
    diff_details: str = "HEAD",
    tool_context: ToolContext = None,
):
    """Fetch file content with line numbers from the PR repository.

    Use when the diff lacks context (imports, patterns, surrounding code).
    Uses GithubManager.get_file_lines() from utils directly.

    Args:
        filename: Repo-relative path (e.g. "src/auth.py").
        start_line: Optional 1-based start line (inclusive).
        end_line: Optional 1-based end line (inclusive).
        diff_details: "HEAD" (current PR state) or "BASE" (before PR).
        tool_context: Injected by the framework.

    Returns:
        File content with line numbers, or an error message string.
    """
    try:
        if not tool_context or not getattr(tool_context, "session", None):
            logger.warning("[github_file_contents] Missing tool_context or session")
            return "Error: Invalid tool context (missing session)."
        state = getattr(tool_context.session, "state", None) or {}
        repo_name = state.get("repo_name")
        pr_number = state.get("pr_number")
        if not repo_name or not pr_number:
            logger.warning("[github_file_contents] Missing repo_name or pr_number in session state")
            return "Error: repo_name or pr_number not found in session state."

        latest_commit_sha = state.get("latest_commit_sha")
        manager = GithubManager()
        pr = manager.get_pull_request(repo_name, pr_number)
        if pr is None:
            logger.warning(f"[github_file_contents] Could not load PR repo={repo_name} pr={pr_number}")
            return "Error: Could not load pull request."

        if diff_details == "HEAD":
            ref = latest_commit_sha if latest_commit_sha else pr.head.sha
            if not latest_commit_sha:
                logger.debug(f"[github_file_contents] Using pr.head.sha fallback for HEAD ref")
        else:
            base = getattr(pr, "base", None)
            ref = getattr(base, "sha", None) if base else None
            if not ref:
                ref = pr.head.sha
                logger.debug("[github_file_contents] Using pr.head.sha fallback for BASE ref")

        result = manager.get_file_lines(
            repo_name, filename, start_line=start_line, end_line=end_line, ref=ref
        )
        if result is None:
            logger.warning(f"[github_file_contents] Could not read file filename={filename} ref={diff_details}")
            return f"Error: Could not read file {filename} at ref {diff_details}."
        return result
    except Exception as e:
        logger.exception(f"[github_file_contents] Unexpected error: {e}")
        return f"Error: Failed to fetch file ({type(e).__name__}: {e})"


fetch_file_contents = FunctionTool(func=github_file_contents)


# No output_schema: Gemini 400 when schema has too many states; we parse JSON from text instead.
git_diff_analysis_agent = LlmAgent(
    model="gemini-2.5-flash-lite",
    name="git_diff_analysis_agent",
    description="Analyses a batch of file diffs and provides review of the changes in the batch.",
    instruction=GIT_FILE_ANALYSIS_PROMPT,
    output_schema=GitDiffAnalysisOutput,
    tools=[fetch_file_contents],
)

class PRAnalysisAgent(LlmAgent):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)


    async def _collect_analysis_batch(
        self,
        file_batch: list,
        ctx: InvocationContext,
    ) -> list:
        """Run git_diff_analysis_agent on a batch of up to 3 files; return list of FlatIssue or fallback dicts."""
        if not file_batch:
            logger.warning("[CodeReviewAgent] _collect_analysis_batch called with empty file_batch")
            return []

        # Build batch input with safe key access
        parts_parts = []
        for f in file_batch:
            if not isinstance(f, dict):
                logger.warning(f"[CodeReviewAgent] Skipping non-dict batch item: {type(f)}")
                continue
            fn = f.get("filename") or f.get("file_path") or "(unknown)"
            content = f.get("fine_grained_content") or f.get("patch") or ""
            parts_parts.append(f"filename: {fn}\n\npatch:\n{content}")
        if not parts_parts:
            logger.warning("[CodeReviewAgent] No valid batch items; skipping sub-agent call")
            return []

        batch_input = "\n\n---\n\n".join(parts_parts)
        filenames = [f.get("filename") or f.get("file_path") or "?" for f in file_batch if isinstance(f, dict)]
        commit_sha = (getattr(ctx.session, "state", None) or {}).get("latest_commit_sha", "unknown")
        commit_display = commit_sha[:7] if isinstance(commit_sha, str) and len(commit_sha) >= 7 else commit_sha
        logger.info(f"[CodeReviewAgent] Analyzing batch: {filenames} at commit {commit_display}")

        try:
            sub_ctx = ctx.copy()
            parts = getattr(sub_ctx.user_content, "parts", None) if getattr(sub_ctx, "user_content", None) else None
            if not parts or not len(parts):
                logger.error("[CodeReviewAgent] No user_content.parts available for sub-agent input")
                return [{"filename": fn, "analysis": "(no input parts)"} for fn in filenames]
            parts[0].text = batch_input
        except Exception as e:
            logger.exception(f"[CodeReviewAgent] Failed to prepare sub_ctx: {e}")
            return [{"filename": fn, "analysis": f"(prep error: {e})"} for fn in filenames]

        final_text = ""
        try:
            async for event in git_diff_analysis_agent.run_async(sub_ctx):
                if getattr(event, "is_final_response", lambda: False)():
                    event_parts = getattr(getattr(event, "content", None), "parts", None) or []
                    if event_parts and getattr(event_parts[0], "text", None):
                        final_text = event_parts[0].text
        except Exception as e:
            logger.exception(f"[CodeReviewAgent] Sub-agent run_async failed: {e}")
            return [{"filename": fn, "analysis": f"(agent error: {e})"} for fn in filenames]

        # Parse structured batch output; tolerate malformed JSON and invalid per-issue payloads
        result_list = []
        raw = (final_text or "").strip()
        if raw.startswith("```"):
            lines = raw.split("\n")
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            raw = "\n".join(lines) if lines else raw

        if not raw:
            logger.warning("[CodeReviewAgent] Empty response from file analyzer; attaching placeholder per file")
            for f in file_batch:
                if isinstance(f, dict):
                    result_list.append({"filename": f.get("filename", "?"), "analysis": "(no analysis returned)"})
            return result_list

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            logger.warning(f"[CodeReviewAgent] Batch output is not valid JSON: {e}")
            for f in file_batch:
                if isinstance(f, dict):
                    result_list.append({"filename": f.get("filename", "?"), "analysis": final_text or "(parse error)"})
            return result_list

        flat = []
        try:
            if isinstance(parsed, list) and parsed:
                first = parsed[0]
                if isinstance(first, dict) and "issues" in first:
                    for entry in parsed:
                        if not isinstance(entry, dict):
                            continue
                        file_path = entry.get("file_path") or entry.get("filename") or ""
                        for issue in entry.get("issues") or []:
                            if not isinstance(issue, dict):
                                continue
                            try:
                                flat.append(FlatIssue.model_validate({**issue, "file_path": file_path}))
                            except Exception as ie:
                                logger.debug(f"[CodeReviewAgent] Skipping invalid issue in {file_path}: {ie}")
                    if flat:
                        return flat
                # List of FlatIssue-like dicts
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    try:
                        flat.append(FlatIssue.model_validate(item))
                    except Exception as ie:
                        logger.debug(f"[CodeReviewAgent] Skipping invalid list item: {ie}")
                if flat:
                    return flat
            if isinstance(parsed, dict) and "file_analyses" in parsed:
                for item in parsed["file_analyses"] or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        flat.append(FlatIssue.model_validate(item))
                    except Exception as ie:
                        logger.debug(f"[CodeReviewAgent] Skipping invalid file_analysis item: {ie}")
                if flat:
                    return flat
        except Exception as e:
            logger.warning(f"[CodeReviewAgent] Error building flat list from parsed output: {e}")

        if not flat:
            logger.warning("[CodeReviewAgent] No valid FlatIssue parsed; falling back to raw text per file")
            for f in file_batch:
                if isinstance(f, dict):
                    result_list.append({"filename": f.get("filename", "?"), "analysis": final_text or "(no structured output)"})
        return flat if flat else result_list




    @override
    async def _run_async_impl(self, ctx: InvocationContext):
        session = getattr(ctx, "session", None)
        events = getattr(session, "events", None) or []
        is_initial_message = (
            len(events) == 1
            and getattr(events[0], "author", None) == "user"
        )

        if is_initial_message:
            state = getattr(session, "state", None)
            if state is None:
                logger.error("[CodeReviewAgent] Session has no state; cannot process initial message")
            else:
                state["previous_findings"] = "No previous findings (this is the first batch)."

            logger.info("[CodeReviewAgent] This is the initial message of the conversation")
            user_content = getattr(ctx, "user_content", None)
            parts = getattr(user_content, "parts", None) if user_content else None
            input_text = ""
            if not parts or len(parts) == 0:
                logger.error("[CodeReviewAgent] No user_content.parts; cannot read input")
            else:
                input_text = getattr(parts[0], "text", None) or ""

            if not input_text and state is not None:
                state["per_file_analysis"] = "[]"
                state["previous_findings"] = "No input provided."
                logger.warning("[CodeReviewAgent] Empty input text; skipping batch processing")
            elif input_text:
                try:
                    input_data = PRAnalysisInput.model_validate_json(input_text)
                    logger.info("[CodeReviewAgent] Input data validated successfully")
                except Exception as e:
                    logger.exception("[CodeReviewAgent] Error validating input data: %s", e)
                    if state is not None:
                        state["per_file_analysis"] = "[]"
                        state["previous_findings"] = f"Input validation failed: {e}"
                    # Still yield from root agent so it can produce an error response
                else:
                    if state is not None:
                        state["github_details"] = input_data

                    logger.debug("[CodeReviewAgent] Fetching file diff from the PR")
                    github_manager = GithubManager()
                    pr = github_manager.get_pull_request(input_data.repo_name, input_data.pr_number)
                    if pr is None:
                        logger.error("[CodeReviewAgent] Could not load pull request; skipping batches")
                        if state is not None:
                            state["per_file_analysis"] = "[]"
                            state["previous_findings"] = "Could not load pull request."
                    else:
                        branch = getattr(pr.head, "ref", None) or "main"
                        if state is not None:
                            state["repo_name"] = input_data.repo_name
                            state["pr_number"] = input_data.pr_number
                            state["branch"] = branch
                            state["pr_title"] = getattr(pr, "title", None) or ""
                            state["pr_description"] = getattr(pr, "body", None) or ""

                        try:
                            batches = github_manager.get_incremental_batches(
                                repo_name=input_data.repo_name,
                                pr_number=input_data.pr_number,
                                token_threshold=7000,
                            )
                        except Exception as e:
                            logger.exception("[CodeReviewAgent] get_incremental_batches failed: %s", e)
                            batches = []
                            if state is not None:
                                state["per_file_analysis"] = "[]"
                                state["previous_findings"] = f"Failed to get batches: {e}"

                        if not isinstance(batches, list):
                            logger.warning("[CodeReviewAgent] get_incremental_batches did not return a list; using []")
                            batches = []

                        logger.info("[CodeReviewAgent] %s batches created. Processing sequentially...", len(batches))

                        for i, batch in enumerate(batches, 1):
                            if not isinstance(batch, dict):
                                logger.warning("[CodeReviewAgent] Skipping non-dict batch at index %s", i)
                                continue
                            base_sha = batch.get("base_sha") or ""
                            head_sha = batch.get("head_sha") or ""
                            file_count = batch.get("file_count", 0)
                            estimated_tokens = batch.get("estimated_tokens", 0)
                            batch_files = batch.get("files") or []

                            logger.info(
                                "[CodeReviewAgent] === Processing batch %s/%s ===", i, len(batches)
                            )
                            logger.info(
                                "[CodeReviewAgent] Commit range: %s...%s",
                                base_sha[:7] if len(base_sha) >= 7 else base_sha,
                                head_sha[:7] if len(head_sha) >= 7 else head_sha,
                            )
                            logger.info(
                                "[CodeReviewAgent] Files in batch: %s, Tokens: ~%s",
                                file_count,
                                estimated_tokens,
                            )

                            if state is not None:
                                state["latest_commit_sha"] = head_sha

                            try:
                                batch_result = await self._collect_analysis_batch(
                                    ctx=ctx, file_batch=batch_files
                                )
                            except Exception as e:
                                logger.exception("[CodeReviewAgent] _collect_analysis_batch failed: %s", e)
                                batch_result = []

                            logger.info("[CodeReviewAgent] Batch %s returned %s findings", i, len(batch_result))

                            try:
                                serialized = [
                                    item.model_dump() if hasattr(item, "model_dump") else item
                                    for item in batch_result
                                ]
                                analysis_json = json.dumps(serialized, indent=2)
                            except (TypeError, ValueError) as e:
                                logger.warning("[CodeReviewAgent] Serialization failed: %s; using []", e)
                                serialized = []
                                analysis_json = "[]"

                            if state is not None:
                                state["per_file_analysis"] = analysis_json
                                state["previous_findings"] = (
                                    analysis_json if serialized
                                    else "No previous findings or this is the first batch."
                                )
                            logger.info("[CodeReviewAgent] Batch %s complete. Updated previous_findings.", i)

                        logger.info("[CodeReviewAgent] All %s batches processed. Final findings stored.", len(batches))

        async for event in super()._run_async_impl(ctx):
            yield event


root_agent = PRAnalysisAgent(
    model=MODEL_NAME,
    name='code_review_agent',
    description='A code review assistant that analyzes the PR and the code changes and verifies them.',
    instruction=ROOT_PROMPT,
    output_schema=PRAnalysisOutput,
)



app = agent_engines.AdkApp(agent=root_agent)
