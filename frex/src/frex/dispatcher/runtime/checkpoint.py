"""Serializable checkpoint for the agent loop (Phase 4e).

A long engagement can outlive the process (restart, deploy, operator
pause). The checkpoint captures exactly what is needed to continue:
the message list, the step counter, token/cost/tool-call usage, and
the engagement ledger cursor. Everything is plain JSON.

Safety: the checkpoint is written atomically (tmp + rename) and a
malformed file raises a clear error instead of silently starting over.
Resume never re-adds the system prompt or task prompt — they are already
in the saved messages.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CHECKPOINT_VERSION = 1


class CheckpointError(Exception):
    """Raised for a malformed/unreadable checkpoint — a clean error the
    caller can report, not a crash mid-loop."""


@dataclass(slots=True)
class AgentCheckpoint:
    version: int = CHECKPOINT_VERSION
    messages: list[dict[str, Any]] = field(default_factory=list)
    step: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    engagement: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "messages": self.messages,
            "step": self.step,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": round(self.cost_usd, 8),
            "tool_calls": self.tool_calls,
            "engagement": self.engagement,
        }

    def save(self, path: str | Path) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(json.dumps(self.as_dict(), ensure_ascii=False, indent=2))
        tmp.replace(target)

    @classmethod
    def load(cls, path: str | Path) -> "AgentCheckpoint":
        try:
            data = json.loads(Path(path).read_text())
        except FileNotFoundError as exc:
            raise CheckpointError(f"checkpoint not found: {path}") from exc
        except ValueError as exc:
            raise CheckpointError(f"checkpoint is not valid JSON: {path}") from exc
        if not isinstance(data, dict):
            raise CheckpointError("checkpoint must be a JSON object")
        if data.get("version") != CHECKPOINT_VERSION:
            raise CheckpointError(
                f"unsupported checkpoint version {data.get('version')!r}"
            )
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise CheckpointError("checkpoint messages must be a list")
        return cls(
            messages=messages,
            step=int(data.get("step", 0)),
            tokens_in=int(data.get("tokens_in", 0)),
            tokens_out=int(data.get("tokens_out", 0)),
            cost_usd=float(data.get("cost_usd", 0.0)),
            tool_calls=int(data.get("tool_calls", 0)),
            engagement=data.get("engagement"),
        )
