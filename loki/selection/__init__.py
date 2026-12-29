"""Model selection package."""

from .compatibility import (
    FitResult,
    estimate_required_memory,
    estimate_tokens_per_second,
    evaluate_fit,
    explain,
)
from .selector import (
    PROFILE_RULES,
    Candidate,
    SelectionResult,
    is_chat_model,
    rank_models,
    select_model,
    selection_preview,
)

__all__ = [
    "PROFILE_RULES",
    "Candidate",
    "SelectionResult",
    "rank_models",
    "select_model",
    "selection_preview",
    "is_chat_model",
    "FitResult",
    "evaluate_fit",
    "estimate_required_memory",
    "estimate_tokens_per_second",
    "explain",
]
