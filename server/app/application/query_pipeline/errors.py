from __future__ import annotations


class NonRetryablePipelineError(Exception):
    """Raised for conditions that cannot succeed on retry (e.g. the target
    message no longer exists). The worker should not re-enqueue these."""


class AnswerGenerationError(NonRetryablePipelineError):
    """Raised when the model cannot produce a usable structured answer."""


class NoRelevantEvidenceError(NonRetryablePipelineError):
    """Raised when retrieval found no eligible evidence for the query."""
