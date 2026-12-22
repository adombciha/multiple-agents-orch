"""Shared exception classes for the orchestrator, independent of other modules."""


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
