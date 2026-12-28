"""Independent resolver: snapshot, verify, and replay without mutating the input repo."""

from resolver.contracts import (
    Budget,
    CheckResult,
    FrozenRepro,
    Patch,
    RepoProfile,
    ReproSpec,
    ResolveRequest,
    ResolveResult,
    Verification,
)

__all__ = [
    "Budget",
    "CheckResult",
    "FrozenRepro",
    "Patch",
    "RepoProfile",
    "ReproSpec",
    "ResolveRequest",
    "ResolveResult",
    "Verification",
]
