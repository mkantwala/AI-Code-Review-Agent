from pydantic import BaseModel, Field
from typing import List, Optional


class PRAnalysisInput(BaseModel):
    repo_name: str = Field(..., description="Repository name")
    pr_number: int = Field(..., description="Pull request number")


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



class PRAnalysisOutput(BaseModel):
    """Root agent output; single layer."""
    pr_summary: str = Field(..., description="Summary of the PR")
    findings_summary: str = Field(..., description="Summary of findings")
    findings: List[Finding] = Field(default_factory=list, description="Per file analysis")



class FlatIssue(BaseModel):
    """Single issue with actionable fix."""
    file_path: str = Field(..., description="File path")
    category: str = Field(..., description="Issue category (CODE_QUALITY, SECURITY, etc.)")
    severity: str = Field(..., description="Severity: critical, high, medium, low, info")
    line_start: Optional[int] = Field(None, description="Start line number (null for LGTM)")
    line_end: Optional[int] = Field(None, description="End line number (null for LGTM)")
    description: str = Field(..., description="Issue explanation or 'LGTM - No [category] issues'")
    recommendation: Optional[str] = Field(None, description="How to fix (null for LGTM)")
    code_suggestion: Optional[str] = Field(
        None, 
        description="EXACT replacement code - complete, runnable, ready to paste (null for LGTM)"
    )

class GitDiffAnalysisOutput(BaseModel):
    """Git diff analysis output."""
    file_analyses: List[FlatIssue] = Field(..., description="File analyses")
