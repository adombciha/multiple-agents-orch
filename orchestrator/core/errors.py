"""Shared exception classes and Developer error key/signature helpers for the orchestrator, independent of other modules."""

import hashlib
import re


class ModelCallCancelled(BaseException):
    """Unwind provider fallback loops; only the workflow boundary handles cancellation."""


class ResponseContractError(RuntimeError):
    """The provider responded, but not in the format required by this call."""


class DeliveryRepairQueued(RuntimeError):
    """Delivery content needs an approved-scope Developer repair before retrying."""


class DeveloperContractRetryExhausted(ResponseContractError):
    """A Developer response still failed validation after a corrective retry."""


class DeveloperCallLimitReached(RuntimeError):
    """The current task exhausted its persisted Developer request budget."""


class ImplementationApprovalError(RuntimeError):
    """A writable operation lacks matching persisted owner approval evidence."""


class LocalReviewRefused(RuntimeError):
    """Only a local model could answer for a role configured to review in the cloud."""


_QUOTED_TEXT = re.compile(r"\"[^\"\n]*\"|(?<!\w)'[^'\n]*'|`[^`\n]*`")
_PATH_TEXT = re.compile(
    r"(?:[A-Za-z]:)?[\w.~-]*[\\/][\w.~\\/-]*|\b[\w-]+\.[A-Za-z][A-Za-z0-9]{0,4}\b"
)
DEVELOPER_ERROR_KEY_CHARS = 120


def developer_error_key(text: str) -> str:
    """Readable trigger key: first line without quoted content, paths and digits."""
    lines = str(text).splitlines()
    first = lines[0] if lines else ""
    first = _QUOTED_TEXT.sub('""', first)
    first = _PATH_TEXT.sub("", first)
    first = re.sub(r"\d+", "", first)
    return " ".join(first.split())[:DEVELOPER_ERROR_KEY_CHARS]


def developer_error_signature(error: str) -> str:
    return hashlib.sha256(developer_error_key(error).encode("utf-8")).hexdigest()
