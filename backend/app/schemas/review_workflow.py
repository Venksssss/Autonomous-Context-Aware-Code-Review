from typing import List, Literal, Optional, Dict, Any
from pydantic import BaseModel, model_serializer
from app.schemas.review_planner import ReviewPlan
from app.schemas.agent_findings import Finding
from app.schemas.final_review import FinalReviewReport
from app.schemas.prepared_review import PreparedCoverage


class ReviewWorkflowRequest(BaseModel):
    """
    Request schema for POST /api/ai/review.
    repository_path / base_revision / head_revision are optional to allow
    planner-only mode (useful when callers supply diff context externally).
    """
    review_request: str
    repository_path: Optional[str] = None
    base_revision: Optional[str] = None
    head_revision: Optional[str] = None

from app.schemas.test_run import TestExecutionResult
from app.schemas.verification import VerificationResult

class ReviewWorkflowResult(BaseModel):
    """
    Workflow execution result.

    Distinct from ReviewPlan:
      ReviewPlan          = the planner's AI output (scope, priority, reason, …)
      ReviewWorkflowResult = envelope describing the overall workflow run

    Both raw specialist findings and the synthesized final_review are preserved
    for transparency (developers can compare specialist vs. synthesized output).
    """
    status: Literal["planned", "completed", "completed_with_errors", "failed"]
    review_plan: Optional[ReviewPlan] = None
    findings: List[Finding] = []
    runtime_test_result: Optional[TestExecutionResult] = None
    verification_results: List[VerificationResult] = []
    final_review: Optional[FinalReviewReport] = None
    errors: List[str] = []
    prepared_coverage: PreparedCoverage | None = None

    @model_serializer(mode="wrap")
    def omit_unused_prepared_coverage(self, serialize):
        result = serialize(self)
        if self.prepared_coverage is None:
            result.pop("prepared_coverage", None)
        return result
