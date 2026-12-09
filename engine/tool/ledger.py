"""Persistent idempotency ledger for side-effecting tool calls."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from common.paths import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE
from engine.tool.interface import ToolResult


def _ledger_redacted_content(content: str, *, limit: int = 4096) -> str:
    """Persist tool output without round-tripping embedded credentials.

    The ledger is a disk sink that may later be replayed into the model's
    context, so it must carry the same embedded-secret redaction as the audit
    trail.  ``_redact_secret_text`` hides whole-string credentials entirely and
    replaces embedded high-confidence tokens in place, keeping the rest of the
    output readable.

    The stored copy is capped well below the ~50 KB a tool result may carry, and
    a replay hands that copy back as the tool's result.  Silently returning a cut
    string would make a resumed run reason over output that *looks* complete, so
    the truncation is marked the same way ``engine.tool.truncation`` marks its
    own — a resumed model can then tell that the tail is missing.
    """
    from engine.safety.approval import _redact_secret_text

    redacted = _redact_secret_text(content)
    if len(redacted) <= limit:
        return redacted
    marker = f"\n\n...({len(redacted) - limit} chars truncated in the tool ledger)"
    return redacted[:limit] + marker


@dataclass(frozen=True)
class ToolLedgerDecision:
    claimed: bool
    idempotency_key: str
    result: ToolResult | None = None


class ToolExecutionLedger:
    """Cross-process-safe ledger keyed by one run and one tool idempotency key.

    A completed side effect is replayed from its recorded result. A call left
    running or failing is treated as uncertain, so a retry cannot silently
    duplicate an external write.
    """

    def __init__(
        self,
        profile_dir: Path,
        run_id: str,
        *,
        replay_existing: bool = False,
    ) -> None:
        self.run_id = run_id
        self.replay_existing = replay_existing
        self._claim_lock = Lock()
        self._call_keys: dict[str, str] = {}
        self._semantic_occurrences: dict[str, int] = {}
        self.path = Path(profile_dir) / "runs" / "tool_executions.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
        self.path.parent.chmod(PRIVATE_DIR_MODE)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=5.0)
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS tool_executions (
                    run_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    is_error INTEGER NOT NULL DEFAULT 0,
                    error_kind TEXT,
                    side_effect_status TEXT NOT NULL DEFAULT 'unknown',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, idempotency_key)
                )"""
            )
            connection.commit()
        finally:
            connection.close()
        self.path.chmod(PRIVATE_FILE_MODE)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _semantic_key(tool_name: str, arguments: dict) -> str:
        payload = json.dumps(
            {"tool": tool_name, "arguments": arguments},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _next_key(
        self,
        connection: sqlite3.Connection,
        call_id: str,
        semantic: str,
    ) -> str:
        prefix = f"semantic:{semantic}:"
        if self.replay_existing:
            return prefix + str(self._semantic_occurrences.get(semantic, 0) + 1)

        # BEGIN IMMEDIATE covers this lookup, allocation and the running claim.
        existing, highest = connection.execute(
            "SELECT MAX(CASE WHEN call_id=? THEN idempotency_key END), "
            "MAX(CAST(substr(idempotency_key, ?) AS INTEGER)) FROM tool_executions "
            "WHERE run_id=? AND idempotency_key LIKE ?",
            (call_id, len(prefix) + 1, self.run_id, prefix + "%"),
        ).fetchone()
        return existing or prefix + str((highest or 0) + 1)

    def begin(
        self,
        *,
        call_id: str,
        tool_name: str,
        idempotency_key: str | None = None,
        arguments: dict | None = None,
        idempotent: bool = False,
    ) -> ToolLedgerDecision:
        """Claim one logical side effect, or replay/refuse a prior attempt.

        An *idempotent* tool declares that repeating the operation reaches the
        same end state, so an uncertain prior attempt may be retried instead of
        being refused for the rest of the run.  A completed attempt is still
        replayed from its recorded result rather than executed again.
        """
        now = self._now()
        # Publish local call mappings and replay cursors only after commit.
        with self._claim_lock, closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            semantic = None
            if not idempotency_key:
                idempotency_key = self._call_keys.get(call_id)
                if idempotency_key is None:
                    semantic = self._semantic_key(tool_name, arguments or {})
                    idempotency_key = self._next_key(connection, call_id, semantic)
            row = connection.execute(
                "SELECT status, content, is_error, error_kind, side_effect_status, call_id "
                "FROM tool_executions WHERE run_id=? AND idempotency_key=?",
                (self.run_id, idempotency_key),
            ).fetchone()
            claimed = row is None
            if claimed:
                connection.execute(
                    "INSERT INTO tool_executions "
                    "(run_id, idempotency_key, tool_name, call_id, status, "
                    "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, idempotency_key, tool_name, call_id, "running", now, now),
                )
            elif row[0] == "uncertain" and idempotent:
                # Only a settled uncertain attempt may be reclaimed.  A
                # ``running`` row still has an owner, even for an idempotent
                # tool, and stealing it would let two executions overlap.
                claimed = connection.execute(
                    "UPDATE tool_executions SET status=?, call_id=?, content='', "
                    "is_error=0, error_kind=NULL, side_effect_status='unknown', updated_at=? "
                    "WHERE run_id=? AND idempotency_key=? AND status='uncertain' AND call_id=?",
                    (
                        "running",
                        call_id,
                        now,
                        self.run_id,
                        idempotency_key,
                        row[5],
                    ),
                ).rowcount == 1
            connection.commit()
            if semantic is not None:
                self._call_keys[call_id] = idempotency_key
                if self.replay_existing:
                    self._semantic_occurrences[semantic] = self._semantic_occurrences.get(semantic, 0) + 1
            if claimed:
                return ToolLedgerDecision(claimed=True, idempotency_key=idempotency_key)
            status, content, is_error, error_kind, _, _ = row
            if status == "completed":
                return ToolLedgerDecision(
                    claimed=False,
                    idempotency_key=idempotency_key,
                    result=ToolResult(
                        call_id=call_id,
                        content=str(content),
                        is_error=bool(is_error),
                        error_kind=error_kind,
                        side_effect_status="completed",
                        metadata={"replayed": True},
                    ),
                )
            return ToolLedgerDecision(
                claimed=False,
                idempotency_key=idempotency_key,
                result=ToolResult(
                    call_id=call_id,
                    content=(
                        "Side effect status is uncertain; refusing to execute the "
                        f"tool again: {tool_name}"
                    ),
                    is_error=True,
                    error_kind="side_effect_uncertain",
                    retryable=False,
                    side_effect_status="unknown",
                    metadata={"ledger_status": status, "previous_error_kind": error_kind},
                ),
            )

    def finish(
        self,
        *,
        call_id: str,
        idempotency_key: str,
        result: ToolResult,
    ) -> None:
        successful = not result.is_error
        now = self._now()
        connection = self._connect()
        try:
            connection.execute(
                "UPDATE tool_executions SET status=?, call_id=?, content=?, is_error=?, "
                "error_kind=?, side_effect_status=?, updated_at=? "
                "WHERE run_id=? AND idempotency_key=? AND status='running' AND call_id=?",
                (
                    "completed" if successful else "uncertain",
                    call_id,
                    _ledger_redacted_content(result.content),
                    int(result.is_error),
                    result.error_kind,
                    "completed" if successful else "unknown",
                    now,
                    self.run_id,
                    idempotency_key,
                    call_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    @classmethod
    def prune_run(cls, profile_dir: Path, run_id: str) -> int:
        """Delete persisted idempotency rows for one pruned run_id.

        Returns the number of deleted rows (0 when the database does not exist
        yet or the run never recorded side-effecting tool calls).
        """
        db_path = Path(profile_dir) / "runs" / "tool_executions.sqlite"
        if not db_path.is_file():
            return 0
        connection = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            cursor = connection.execute(
                "DELETE FROM tool_executions WHERE run_id=?",
                (run_id,),
            )
            deleted = int(cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0)
            connection.commit()
            return deleted
        except sqlite3.OperationalError:
            # Table may not exist yet on an empty database file.
            return 0
        finally:
            connection.close()

