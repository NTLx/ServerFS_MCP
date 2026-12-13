"""Provider-neutral Agent Bridge errors."""

from __future__ import annotations


class BridgeError(Exception):
    """Expected error that can safely cross the Bridge RPC boundary."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class ManagedTaskStateBlocked(ValueError):
    """A verified durable-task refusal, not an authorization or lease failure."""

    def __init__(self, blockers: frozenset[str], message: str):
        super().__init__(message)
        self.preview_exit_code = 6 if blockers & {"nonterminal-task", "pending-interaction"} else 7


def require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise BridgeError(code, message)
