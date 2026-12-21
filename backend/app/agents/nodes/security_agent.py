import logging
from pathlib import Path
from typing import Optional
from app.agents.state import ReviewWorkflowState
from app.services.llm.interface import LLMProvider
from app.services.review_agents.security_reviewer import SecurityReviewerService
from app.schemas.agent_findings import Finding
from app.agents.nodes.planner import build_context_summary
from app.services.repository_paths import UnsafeRepositoryPath, repository_relative_path, resolve_repository_path

logger = logging.getLogger(__name__)

def validate_finding(finding: Finding, state: ReviewWorkflowState) -> bool:
    """
    Validates finding evidence. Ensure the LLM didn't hallucinate arbitrary file paths.
    """
    try:
        file_path = repository_relative_path(finding.file_path)
        start, end = finding.start_line, finding.end_line
        if (start is None) != (end is None) or (start is not None and not 1 <= start <= end):
            return False
        if "prepared_anchors" in state:
            source = state["prepared_anchors"].get(file_path)
            if source is None or start is None or end - start >= 20:
                return False
            lines = source["lines"]
            if end > len(lines) or not any(start <= line <= end for line in source["changed"]):
                return False
            finding.evidence = [line[:240] for line in lines[start - 1:end]]
            return True
        repo_path = state.get("repository_path")
        if not repo_path:
            return True
        target = resolve_repository_path(Path(repo_path), file_path)
        if end is None:
            return True
        with target.open(encoding="utf-8") as stream:
            return any(line_number == end for line_number, _ in enumerate(stream, 1))
    except (OSError, RuntimeError, UnicodeError, UnsafeRepositoryPath):
        return False

def security_agent_node(state: ReviewWorkflowState, provider: Optional[LLMProvider] = None) -> ReviewWorkflowState:
    """
    LangGraph node — orchestrates the Security Reviewer.
    Appends validated findings to the state.
    """
    logger.info("security_agent: started")
    
    review_plan = state.get("review_plan")
    if review_plan and "security" not in [s.lower() for s in review_plan.get("scope", [])]:
        logger.info("security_agent: skipping, security not in scope")
        return {"findings": [], "errors": []}
        
    try:
        service = SecurityReviewerService(provider=provider)
        
        diff_summary = build_context_summary(state) or {}
        context = state.get("context", {})
        
        agent_findings = service.generate_findings(
            review_request=state.get("review_request", ""),
            diff_summary=diff_summary,
            context=context
        )
        
        valid_findings = []
        for finding in agent_findings.findings:
            if validate_finding(finding, state):
                finding.source_agent = "security"
                valid_findings.append(finding.model_dump())
                
        logger.info(f"security_agent: completed, found {len(valid_findings)} findings")
        return {"findings": valid_findings, "errors": []}
        
    except Exception as exc:
        msg = f"security_agent failed: {exc}"
        logger.error(msg)
        return {"findings": [], "errors": [msg]}
