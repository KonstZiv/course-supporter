"""Deterministic normalizer for project-archive base + delta (KD18 P1).

Domain-neutral library: sandbox-unpack (via the security layer's
``extract_archive_safely`` classify mode) -> denylist / classify ->
canonical snapshot + algorithmic manifest + aggregate hash, plus the
``base``-vs-``submission`` delta. Zero LLM, zero new dependencies. The
public entry point is ``normalize_archive``; ``compute_delta`` lands in a
later commit.
"""

from course_supporter.normalizer.canonical_zip import write_canonical_zip
from course_supporter.normalizer.classify import (
    KNOWN_EXTENSIONS,
    ExtensionClassifier,
    collapse_denylist,
    denylist_prefix,
)
from course_supporter.normalizer.core import align_to_base, normalize_archive
from course_supporter.normalizer.delta import compute_delta
from course_supporter.normalizer.exceptions import (
    NormalizerError,
    NormalizerLimitError,
)
from course_supporter.normalizer.extract import DefaultTextExtractor
from course_supporter.normalizer.hashing import (
    canonicalize_path,
    compute_aggregate_hash,
)
from course_supporter.normalizer.listing import list_zip
from course_supporter.normalizer.models import (
    _PROJECT_NORMALIZE_LIMITS,
    Delta,
    EntryClass,
    ExcludedEntry,
    ExcludedReason,
    Manifest,
    ManifestEntry,
    NormalizedSnapshot,
    NormalizerLimits,
)
from course_supporter.normalizer.ports import EntryClassifier, TextExtractor
from course_supporter.normalizer.serde import (
    manifest_from_jsonb,
    manifest_to_jsonb,
)

__all__ = [
    "KNOWN_EXTENSIONS",
    "_PROJECT_NORMALIZE_LIMITS",
    "DefaultTextExtractor",
    "Delta",
    "EntryClass",
    "EntryClassifier",
    "ExcludedEntry",
    "ExcludedReason",
    "ExtensionClassifier",
    "Manifest",
    "ManifestEntry",
    "NormalizedSnapshot",
    "NormalizerError",
    "NormalizerLimitError",
    "NormalizerLimits",
    "TextExtractor",
    "align_to_base",
    "canonicalize_path",
    "collapse_denylist",
    "compute_aggregate_hash",
    "compute_delta",
    "denylist_prefix",
    "list_zip",
    "manifest_from_jsonb",
    "manifest_to_jsonb",
    "normalize_archive",
    "write_canonical_zip",
]
