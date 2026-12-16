"""Immutable Agent creation facts, independent from task ownership."""
from dataclasses import dataclass, asdict

@dataclass(frozen=True)
class AgentIdentity:
    origin: str = "unknown"
    created_by: str | None = None
    participation: str = "workflow"

    def __post_init__(self):
        if self.origin not in {"blueprint", "runtime", "unknown"}:
            raise ValueError("unsupported Agent origin")
        if self.participation not in {"workflow", "task"}:
            raise ValueError("unsupported Agent participation")
        if self.created_by is not None and not isinstance(self.created_by, str):
            raise ValueError("created_by must be a string or null")

    def to_json(self):
        return asdict(self)
