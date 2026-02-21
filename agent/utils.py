import os
import google
from google.cloud import secretmanager
import logging
from github import Auth, GithubIntegration
import re
from typing import Dict, List, Tuple
import asyncio
import tiktoken
from concurrent.futures import ThreadPoolExecutor


try:
    from agent.app_utils.env_config import get_required_env, load_env_file
except ImportError:
    from app_utils.env_config import get_required_env, load_env_file

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load .env so SECRET_MANAGER_* are set when running from agent/ or repo root
_agent_dir = os.path.dirname(os.path.abspath(__file__))
for path in (os.path.join(_agent_dir, ".env"), os.path.join(_agent_dir, "..", ".env"), ".env"):
    if os.path.isfile(path):
        load_env_file(path)

APP_ID_GITHUB = get_required_env("APP_ID_GITHUB", "The GitHub app ID")
INSTALLATION_ID_GITHUB = get_required_env("INSTALLATION_ID_GITHUB", "The GitHub installation ID")

SECRET_MANAGER_PROJECT_ID = get_required_env("SECRET_MANAGER_PROJECT_ID", "The project ID for the Secret Manager")
SECRET_MANAGER_SECRET_NAME = get_required_env("SECRET_MANAGER_SECRET_NAME", "The secret name for the GitHub private key")


def get_max_token_count(text: str) -> int:
    """Estimate token count for text using cl100k_base (e.g. GPT-4)."""
    if not text or not text.strip():
        return 0
    encoder = tiktoken.get_encoding("cl100k_base")
    return len(encoder.encode(text))


def remove_unchanged_code(patch: str) -> Dict[str, List[Dict]]:
    if not patch:
        return None # nothing to process

    lines = patch.splitlines()
    result = []
    old_line = new_line = 0
    
    for line in lines:
        # Skip file headers
        if line.startswith("+++") or line.startswith("---"):
            continue
        
        # Simplified hunk header
        hunk_match = re.match(r"^@@ -(\d+),(\d+) \+(\d+),(\d+) @@(.*)$", line)
        if hunk_match:
            old_line = int(hunk_match.group(1))
            new_line = int(hunk_match.group(3))
            context = hunk_match.group(5).strip()
            result.append(f"\n@@ Lines {new_line}-{new_line + int(hunk_match.group(4))}{' | ' + context if context else ''}")
            continue
        
        # Process changes
        if line.startswith("+"):
            result.append(f"{new_line:4d} + {line[1:]}")
            new_line += 1
        elif line.startswith("-"):
            result.append(f"{old_line:4d} - {line[1:]}")
            old_line += 1
        elif line.startswith(" "):
            # Skip unchanged context lines
            old_line += 1
            new_line += 1
    
    return "\n".join(result)


class GithubManager:
    """Production-oriented GitHub API client with in-memory caching to avoid duplicate API calls."""

    def __init__(self, executor_max_workers: int = 4):
        self._PRIVATE_KEY = self._get_private_key()
        self.APP_ID_GITHUB = APP_ID_GITHUB
        self.INSTALLATION_ID_GITHUB = INSTALLATION_ID_GITHUB
        self.AUTH = Auth.AppAuth(self.APP_ID_GITHUB, self._PRIVATE_KEY)
        self.INTEGRATION = GithubIntegration(auth=self.AUTH)
        self.GITHUB = self._get_github_client()
        # Caches: avoid duplicate get_repo / get_pull_request / get_pr_commits within same manager lifetime
        self._repo_cache: Dict[str, object] = {}
        self._pr_cache: Dict[Tuple[str, int], object] = {}
        self._commits_cache: Dict[Tuple[str, int], List[Dict]] = {}
        self._executor = ThreadPoolExecutor(max_workers=executor_max_workers)

    def clear_caches(self) -> None:
        """Clear repo, PR, and commits caches (e.g. after force-push or before new PR)."""
        self._repo_cache.clear()
        self._pr_cache.clear()
        self._commits_cache.clear()


    def _get_private_key(self):
        # Check for local private key file first (via GITHUB_PRIVATE_KEY_PATH env var)
        local_key_path = os.getenv("GITHUB_PRIVATE_KEY_PATH")
        if local_key_path:
            logger.info(f"[GithubManager] Loading private key from local path: {local_key_path}")
            try:
                with open(local_key_path, "r") as f:
                    return f.read()
            except Exception as e:
                logger.warning(f"[GithubManager] Failed to read local key from {local_key_path}: {e}")
                logger.info("[GithubManager] Falling back to Secret Manager")

        try:
            logger.info(f"[GithubManager] Getting private key from Secret Manager")
            credentials, _ = google.auth.default()
            secret_manager_client = secretmanager.SecretManagerServiceClient(credentials=credentials)
            _private_key_response = secret_manager_client.access_secret_version(
                name=f"projects/{SECRET_MANAGER_PROJECT_ID}/secrets/{SECRET_MANAGER_SECRET_NAME}/versions/latest"
            )
            logger.info(f"[GithubManager] Private key retrieved from Secret Manager")
            return _private_key_response.payload.data.decode("UTF-8")

        except Exception as e:
            logger.error(f"[GithubManager] Error getting private key: {e}")
            return None

    def private_key(self):
        return self._PRIVATE_KEY

    def _get_github_client(self):
        try:
            logger.info(f"[GithubManager] Getting GitHub client")
            return self.INTEGRATION.get_github_for_installation(int(self.INSTALLATION_ID_GITHUB))

        except Exception as e:
            logger.error(f"[GithubManager] Error getting GitHub client: {e}")
            return None


    def get_repo(self, repo_name: str):
        try:
            if repo_name in self._repo_cache:
                return self._repo_cache[repo_name]
            if self.GITHUB is None:
                return None
            repo = self.GITHUB.get_repo(repo_name)
            self._repo_cache[repo_name] = repo
            return repo
        except Exception as e:
            logger.error(f"[GithubManager] Error getting repository: {e}")
            return None

    def get_pull_request(self, repo_name: str, pr_number: int):
        try:
            key = (repo_name, pr_number)
            if key in self._pr_cache:
                return self._pr_cache[key]
            repo = self.get_repo(repo_name)
            if repo is None:
                return None
            pr = repo.get_pull(pr_number)
            self._pr_cache[key] = pr
            return pr
        except Exception as e:
            logger.error(f"[GithubManager] Error getting pull request: {e}")
            return None


    def get_files(self, repo_name: str, pr_number: int, 
                  base_sha: str = None, head_sha: str = None):
        """
        Get files changed in a PR or between specific commits.
        
        Args:
            repo_name: Repository name (e.g., "owner/repo")
            pr_number: Pull request number
            base_sha: Optional starting commit SHA. If None, uses PR base branch.
            head_sha: Optional ending commit SHA. If None, uses PR head (latest commit).
        
        Returns:
            List of changed files
        
        Behavior:
            - get_files(repo, 123) 
              → All files in PR (base branch → latest commit)
            
            - get_files(repo, 123, base_sha="abc123") 
              → Files changed from abc123 → latest commit
            
            - get_files(repo, 123, base_sha="abc123", head_sha="def456")
              → Files changed ONLY between abc123 → def456 (incremental!)
        """
        try:
            pr = self.get_pull_request(repo_name, pr_number)
            
            if pr is None:
                logger.error(f"[GithubManager] Could not get pull request")
                return None
            
            if base_sha is None and head_sha is None:
                return list(pr.get_files())
            
            # Incremental: compare specific commits
            repo = self.get_repo(repo_name)
            
            # Use PR base/head as defaults if only one SHA provided
            actual_base = base_sha or pr.base.sha
            actual_head = head_sha or pr.head.sha
            
            logger.debug(
                f"[GithubManager] compare {actual_base[:7]}...{actual_head[:7]} PR {pr_number}"
            )
            comparison = repo.compare(actual_base, actual_head)
            
            return list(comparison.files)

        except Exception as e:
            logger.error(f"[GithubManager] Error getting files: {e}")
            return None


    def get_filtered_files(self, repo_name: str, pr_number: int,
                          base_sha: str = None, head_sha: str = None):
        """
        Get filtered files (only added/modified) from PR or specific commit range.
        
        Args:
            repo_name: Repository name
            pr_number: Pull request number
            base_sha: Optional starting commit SHA
            head_sha: Optional ending commit SHA
        
        Returns:
            List of added or modified files (excludes deleted/renamed)
        
        Examples:
            # Full PR analysis
            files = get_filtered_files("org/repo", 123)
            
            # Incremental: only new commits since last analysis
            files = get_filtered_files("org/repo", 123, base_sha="abc123")
            
            # Specific commit range
            files = get_filtered_files("org/repo", 123, 
                                      base_sha="abc123", 
                                      head_sha="def456")
        """
        try:
            files = self.get_files(repo_name, pr_number, base_sha, head_sha)
            if files is None:
                return []
            filtered_files = [f for f in files if f.status in ("added", "modified")]
            logger.debug(
                f"[GithubManager] filtered files PR {pr_number}: {len(filtered_files)} added/modified"
            )
            return filtered_files

        except Exception as e:
            logger.error(f"[GithubManager] Error getting filtered files: {e}")
            return None
    
        
    def get_pr_commits(self, repo_name: str, pr_number: int) -> List[Dict]:
        """
        Get all commits in a PR with metadata. Result is cached per (repo_name, pr_number).
        
        Returns:
            List of dicts with commit info: sha, message, author, date
        """
        try:
            key = (repo_name, pr_number)
            if key in self._commits_cache:
                return self._commits_cache[key]
            pr = self.get_pull_request(repo_name, pr_number)
            if pr is None:
                return []
            commits = list(pr.get_commits())
            result = [{
                'sha': c.sha,
                'message': c.commit.message.split('\n')[0],
                'author': c.commit.author.name,
                'date': c.commit.author.date.isoformat(),
                'additions': c.stats.additions,
                'deletions': c.stats.deletions,
            } for c in commits]
            self._commits_cache[key] = result
            return result
        except Exception as e:
            logger.error(f"[GithubManager] Error getting commits: {e}")
            return []
    
    
    def get_latest_commit_sha(self, repo_name: str, pr_number: int) -> str:
        """Get the latest commit SHA in a PR."""
        try:
            pr = self.get_pull_request(repo_name, pr_number)
            return pr.head.sha
        except Exception as e:
            logger.error(f"[GithubManager] Error getting latest commit: {e}")
            return None
    
    
    def commit_exists_in_pr(self, repo_name: str, pr_number: int, commit_sha: str) -> bool:
        """Check if a commit SHA exists in the PR (to detect force pushes)."""
        try:
            commits = self.get_pr_commits(repo_name, pr_number)
            return any(c['sha'] == commit_sha for c in commits)
        except Exception as e:
            logger.error(f"[GithubManager] Error checking commit existence: {e}")
            return False
    
    def get_file_contents(self, repo_name: str, filepath: str, 
                         ref: str = "HEAD") -> str:
        """
        Get full contents of a file at a specific commit.
        
        Args:
            repo_name: Repository name (e.g., "owner/repo")
            filepath: Path to file in repo (e.g., "src/agent/agent.py")
            ref: Git ref (commit SHA, branch name, or "HEAD")
        
        Returns:
            File contents as string, or None if not found
        """
        try:
            repo = self.get_repo(repo_name)
            if repo is None:
                return None
            file = repo.get_contents(filepath, ref=ref)
            if isinstance(file, list):
                logger.error(f"[GithubManager] {filepath} is a directory, not a file")
                return None
            return file.decoded_content.decode("utf-8")
            
        except Exception as e:
            logger.error(f"[GithubManager] Error getting file contents: {e}")
            return None
    
    
    def get_file_lines(self, repo_name: str, filepath: str,
                      start_line: int = None, end_line: int = None,
                      ref: str = "HEAD") -> str:
        """
        Get specific lines from a file.
        
        Args:
            repo_name: Repository name
            filepath: Path to file
            start_line: Starting line number (1-indexed), None = from beginning
            end_line: Ending line number (1-indexed, inclusive), None = to end
            ref: Git ref (commit SHA, branch name, or "HEAD")
        
        Returns:
            Selected lines as string with line numbers
            
        Examples:
            # Get lines 10-20
            lines = get_file_lines("org/repo", "src/file.py", 10, 20)
            
            # Get first 50 lines
            lines = get_file_lines("org/repo", "src/file.py", 1, 50)
            
            # Get from line 100 to end
            lines = get_file_lines("org/repo", "src/file.py", 100)
        """
        try:
            content = self.get_file_contents(repo_name, filepath, ref)
            
            if content is None:
                return None
            
            lines = content.splitlines()
            total_lines = len(lines)
            
            # Handle line number bounds
            start_idx = (start_line - 1) if start_line else 0
            end_idx = end_line if end_line else total_lines
            
            # Validate bounds
            start_idx = max(0, min(start_idx, total_lines))
            end_idx = max(0, min(end_idx, total_lines))
            
            if start_idx >= end_idx:
                logger.warning(f"[GithubManager] Invalid line range: {start_line}-{end_line}")
                return ""
            
            # Extract lines with line numbers
            selected_lines = lines[start_idx:end_idx]
            
            # Format with line numbers
            result = []
            for i, line in enumerate(selected_lines, start=start_idx + 1):
                result.append(f"{i:4d} | {line}")
            
            return "\n".join(result)
            
        except Exception as e:
            logger.error(f"[GithubManager] Error getting file lines: {e}")
            return None
    
      
    
    # Async versions for parallel fetching
    
    async def get_file_contents_async(self, repo_name: str, filepath: str,
                                      ref: str = "HEAD") -> str:
        """Async wrapper for get_file_contents."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self._executor,
            self.get_file_contents,
            repo_name,
            filepath,
            ref
        )
    
    async def get_file_lines_async(self, repo_name: str, filepath: str,
                                   start_line: int = None, end_line: int = None,
                                   ref: str = "HEAD") -> str:
        """Async wrapper for get_file_lines."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            self._executor,
            self.get_file_lines,
            repo_name,
            filepath,
            start_line,
            end_line,
            ref
        )

    def get_incremental_batches(self, repo_name: str, pr_number: int,
                            token_threshold: int = 5000) -> List[Dict]:
        """
        Group commits into batches from PR base to head, each under token_threshold.
        """
        pr = self.get_pull_request(repo_name, pr_number)
        if pr is None:
            logger.error("[get_incremental_batches] Could not get PR")
            return []
        
        base_sha = pr.base.sha
        head_sha = pr.head.sha
        
        if base_sha == head_sha:
            logger.info("[get_incremental_batches] base == head, no changes")
            return []

        commits = self.get_pr_commits(repo_name, pr_number)
        if not commits:
            logger.warning("[get_incremental_batches] No commits found")
            return []

        batches = []
        batch_number = 0
        current_base = base_sha
        commit_index = 0

        while commit_index < len(commits):
            batch_head_sha = None
            batch_files = []
            batch_commits = []
            batch_tokens = 0
            batch_emitted_in_loop = False  # ← Track if we emitted in for loop
            
            # Try to accumulate commits until threshold
            for k in range(commit_index, len(commits)):
                candidate_head = commits[k]["sha"]
                
                # Get ALL files changed from current_base to this candidate
                files = self.get_filtered_files(
                    repo_name, pr_number, 
                    base_sha=current_base, 
                    head_sha=candidate_head
                )
                
                if files is None:
                    files = []
                
                # Calculate TOTAL tokens for current_base → candidate_head
                total_tokens = 0
                file_infos = []
                
                for f in files:
                    patch = getattr(f, "patch", None) or ""
                    fine_grained = remove_unchanged_code(patch) if patch else ""
                    if fine_grained is None:
                        fine_grained = ""
                    tokens = get_max_token_count(fine_grained)
                    total_tokens += tokens
                    file_infos.append({
                        "filename": f.filename,
                        "fine_grained_content": fine_grained,
                        "estimated_tokens": tokens,
                    })
                
                logger.debug(
                    f"[TokenBatch] {current_base[:7]}→{candidate_head[:7]}: "
                    f"{total_tokens} tokens"
                )
                
                # Check if this candidate would exceed threshold
                if total_tokens > token_threshold:
                    if k == commit_index:
                        # First commit alone exceeds threshold - emit it anyway
                        logger.warning(
                            f"[TokenBatch] Single commit {candidate_head[:7]} "
                            f"exceeds threshold ({total_tokens} > {token_threshold})"
                        )
                        batches.append({
                            "batch_number": batch_number + 1,
                            "base_sha": current_base,
                            "head_sha": candidate_head,
                            "commits": [commits[k]],
                            "files": file_infos,
                            "estimated_tokens": total_tokens,
                            "file_count": len(file_infos),
                        })
                        batch_number += 1
                        current_base = candidate_head
                        commit_index = k + 1
                        batch_emitted_in_loop = True
                    else:
                        # Accumulated commits exceed - emit batch up to previous commit
                        logger.info(
                            f"[TokenBatch] Batch {batch_number + 1}: "
                            f"{current_base[:7]}→{batch_head_sha[:7]} "
                            f"({len(batch_commits)} commits, {batch_tokens} tokens)"
                        )
                        batches.append({
                            "batch_number": batch_number + 1,
                            "base_sha": current_base,
                            "head_sha": batch_head_sha,
                            "commits": batch_commits,
                            "files": batch_files,
                            "estimated_tokens": batch_tokens,
                            "file_count": len(batch_files),
                        })
                        batch_number += 1
                        current_base = batch_head_sha
                        commit_index = k
                        batch_emitted_in_loop = True
                    
                    break  # Start new batch
                
                # Still under threshold - accumulate this commit
                batch_head_sha = candidate_head
                batch_files = file_infos
                batch_tokens = total_tokens
                batch_commits = commits[commit_index:k+1]
                
                # If this is the last commit, emit and return
                if candidate_head == head_sha:
                    logger.info(
                        f"[TokenBatch] Final batch {batch_number + 1}: "
                        f"{current_base[:7]}→{batch_head_sha[:7]} "
                        f"({len(batch_commits)} commits, {batch_tokens} tokens)"
                    )
                    batches.append({
                        "batch_number": batch_number + 1,
                        "base_sha": current_base,
                        "head_sha": batch_head_sha,
                        "commits": batch_commits,
                        "files": batch_files,
                        "estimated_tokens": batch_tokens,
                        "file_count": len(batch_files),
                    })
                    return batches
            
            # After for loop, emit batch if we have one and didn't already emit
            if not batch_emitted_in_loop and batch_head_sha:
                logger.info(
                    f"[TokenBatch] Batch {batch_number + 1}: "
                    f"{current_base[:7]}→{batch_head_sha[:7]} "
                    f"({len(batch_commits)} commits, {batch_tokens} tokens)"
                )
                batches.append({
                    "batch_number": batch_number + 1,
                    "base_sha": current_base,
                    "head_sha": batch_head_sha,
                    "commits": batch_commits,
                    "files": batch_files,
                    "estimated_tokens": batch_tokens,
                    "file_count": len(batch_files),
                })
                batch_number += 1
                current_base = batch_head_sha
                commit_index += len(batch_commits)
            elif not batch_emitted_in_loop:
                # No progress made - safety break
                logger.warning("[TokenBatch] No progress, stopping")
                break
        
        logger.info(
            f"[TokenBatch] Created {len(batches)} batches from {len(commits)} commits"
        )
        return batches




if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.DEBUG)
    
    github_manager = GithubManager()
    
    repo_name = "your-org/your-repo"  # Replace with your test repository
    pr_number = 3
    
    print("\n" + "="*60)
    print("DEBUGGING PR BATCHING")
    print("="*60)
    
    # Step 1: Get PR details
    pr = github_manager.get_pull_request(repo_name, pr_number)
    print(f"\nPR #{pr.number}: {pr.title}")
    print(f"Author: {pr.user.login}")
    print(f"State: {pr.state}")
    print(f"Base: {pr.base.ref} ({pr.base.sha[:7]})")
    print(f"Head: {pr.head.ref} ({pr.head.sha[:7]})")
    print(f"GitHub reports {pr.commits} commit(s)")
    
    # Step 2: Get commits
    commits = github_manager.get_pr_commits(repo_name, pr_number)
    print(f"\nFetched {len(commits)} commit(s):")
    for i, c in enumerate(commits, 1):
        print(f"  {i}. {c['sha'][:7]} - {c['message'][:60]}")
        print(f"     +{c['additions']} -{c['deletions']} by {c['author']}")
    
    # Step 3: Get batches
    print(f"\n" + "-"*60)
    print("Creating token-budget batches (threshold: 5000)")
    print("-"*60)
    
    batches = github_manager.get_incremental_batches(
        repo_name=repo_name,
        pr_number=pr_number,
        token_threshold=5000,
    )
    
    print(f"\nCreated {len(batches)} batch(es):")
    
    for batch in batches:
        for key, value in batch.items():
            print(f"{key}: {value}")
            print("--------------------------------")
        print("--------------------------------")
        print("--------------------------------")