import hmac
import re

from pydantic import TypeAdapter

from app.config import Settings
from app.schemas.github import InstallationEvent, InstallationRepositoriesEvent, PullRequestEvent
from app.services.github.job_store import IntakeEvent


_JSON_OBJECT = TypeAdapter(dict)
_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}", re.ASCII)


class EventHeaderMismatch(ValueError):
    pass


def has_signature_format(signature: str) -> bool:
    return _SIGNATURE.fullmatch(signature) is not None


def verify_signature(body: bytes, signature: str, secret: str) -> bool:
    expected = "sha256=" + hmac.digest(secret.encode("utf-8"), body, "sha256").hex()
    return hmac.compare_digest(expected, signature)


def classify_event(event_type: str, body: bytes, settings: Settings) -> IntakeEvent | None:
    # All authenticated requests must contain a JSON object, even if ignored.
    payload = _JSON_OBJECT.validate_json(body)
    if (
        {"number", "pull_request", "repository"} <= payload.keys() and event_type != "pull_request"
    ) or (
        {"repositories_added", "repositories_removed"} <= payload.keys()
        and event_type != "installation_repositories"
    ):
        raise EventHeaderMismatch()
    allowed = settings.github_allowed_repository_ids
    if event_type == "pull_request":
        event = PullRequestEvent.model_validate(payload)
        if event.repository.id not in allowed or event.repository.private:
            return None
        if event.action in {"closed", "converted_to_draft"}:
            kind = "reconcile"
        elif (
            event.action in {"opened", "reopened", "synchronize", "ready_for_review", "edited"}
            and event.pull_request.state == "open"
            and not event.pull_request.draft
            and event.pull_request.head.repo is not None
            and not event.pull_request.head.repo.private
        ):
            kind = "review"
        else:
            return None
        return IntakeEvent(
            event_type, event.action, event.installation.id, kind,
            repository_id=event.repository.id, pull_number=event.number,
            base_sha=event.pull_request.base.sha.lower(), head_sha=event.pull_request.head.sha.lower(),
        )
    if event_type == "installation_repositories":
        change = InstallationRepositoriesEvent.model_validate(payload)
        changed_ids = {repo.id for repo in change.repositories_added + change.repositories_removed}
        scoped_ids = tuple(sorted(allowed & changed_ids))
        if (
            change.installation.app_id == settings.github_app_id
            and change.action in {"added", "removed"}
            and scoped_ids
        ):
            return IntakeEvent(event_type, change.action, change.installation.id, "reconcile", repository_ids=scoped_ids)
        return None
    if event_type == "installation":
        lifecycle = InstallationEvent.model_validate(payload)
        if lifecycle.installation.app_id != settings.github_app_id:
            return None
        if lifecycle.action not in {"created", "deleted", "suspend", "unsuspend", "new_permissions_accepted"}:
            return None
        # Installation-wide events may omit the repository list. Their scope
        # cannot be determined locally until an installation registry exists.
        scoped_ids = tuple(sorted(allowed & {repo.id for repo in lifecycle.repositories or []}))
        if not lifecycle.repositories or scoped_ids:
            return IntakeEvent(
                event_type, lifecycle.action, lifecycle.installation.id, "reconcile", repository_ids=scoped_ids,
            )
    return None
