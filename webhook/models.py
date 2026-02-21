"""
Webhook models for parsing the code review agent response. One layer only.
Must match agent/models.py (PRAnalysisInput → CodeDiffAnalysisInput, PRAnalysisOutput → RootReviewOutput, Finding).
"""
from pydantic import BaseModel, Field
from typing import List, Optional


class Finding(BaseModel):
    """Single finding; all fields flat for minimal schema state."""
    title: str = Field(..., description="Title")
    body: str = Field(..., description="Body")
    confidence_score: float = Field(..., description="Confidence")
    file_path: str = Field(..., description="Repo-relative file path")
    line_start: int = Field(..., description="Start line")
    line_end: int = Field(..., description="End line")
    code: str = Field(default="", description="Code snippet")
    suggestion: Optional[str] = Field(None, description="Suggestion text")


class RootReviewOutput(BaseModel):
    """Root agent output; single layer. Mirrors agent PRAnalysisOutput."""
    pr_summary: str = Field(..., description="Summary of the PR")
    findings_summary: str = Field(..., description="Summary of findings")
    findings: List[Finding] = Field(default_factory=list, description="Per file analysis")


class CodeDiffAnalysisInput(BaseModel):
    """Webhook input for triggering a PR review."""
    repo_name: str = Field(..., description="Repository name")
    pr_number: int = Field(..., description="Pull request number")
