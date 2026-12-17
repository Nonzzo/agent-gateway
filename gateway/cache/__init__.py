"""Answer cache: partitioned by tenant, tool scope and context; skipped for actions and time-sensitive
questions; similar prompts reused only when the guard finds no differing specifics."""
from .embeddings import Embedder, similarity
from .guard import mismatch
from .shadow import SHADOW_TENANT, ShadowChecker, Verdict, compare_answers
from .store import AnswerCache, Lookup, bypass_reason, normalise, partition_key, stricter

__all__ = ["SHADOW_TENANT", "AnswerCache", "Embedder", "Lookup", "ShadowChecker", "Verdict", "bypass_reason",
           "compare_answers", "mismatch", "normalise", "partition_key", "similarity", "stricter"]
