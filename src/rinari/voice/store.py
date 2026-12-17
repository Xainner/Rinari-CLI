"""Durable text only. SDP, authentication and audio never enter this store."""

from __future__ import annotations

import json
from typing import Any

from rinari.shared.clock import iso_utc
from rinari.shared.errors import NotFoundError
from rinari.voice.layers import FAILURES, failure_reason

ENDED = frozenset({"closed", "error", "interrupted"})


class VoiceStore:
    def __init__(self, ctx):
        self.ctx = ctx
        self.db = ctx.db

    def now(self):
        return iso_utc(self.ctx.clock.now())

    def recover(self):
        self.db.execute(
            "UPDATE conversation_calls SET state='interrupted', detail=?, updated_at=? "
            "WHERE state IN ('connecting','active','closing')",
            (FAILURES["restarted"], self.now()),
        )

    def create(
        self,
        *,
        session_id: str,
        request_id: str,
        layer: str,
        model: str,
        voice: Any,
        provider_id: str,
        brain_model_id: str | None = None,
    ) -> dict[str, Any]:
        call_id = self.ctx.ids.new("voice")
        now = self.now()
        self.db.execute(
            "INSERT INTO conversation_calls (id,session_id,request_id,state,layer,model,voice_json,"
            "provider_id,brain_model_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                call_id,
                session_id,
                request_id,
                "connecting",
                layer,
                model,
                json.dumps(voice),
                provider_id,
                brain_model_id,
                now,
                now,
            ),
        )
        return self.get(call_id)

    def get(self, call_id: str) -> dict[str, Any]:
        row = self.db.query_one("SELECT * FROM conversation_calls WHERE id=?", (call_id,))
        if row is None:
            raise NotFoundError("Voice call not found.")
        result = dict(row)
        result["usage"] = json.loads(result.pop("usage_json"))
        result["voice"] = json.loads(result.pop("voice_json"))
        result["reason"] = failure_reason(result["state"], result["detail"])
        return result

    def by_request(self, request_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT id FROM conversation_calls WHERE request_id=?", (request_id,)
        )
        return self.get(row["id"]) if row else None

    def update(
        self,
        call_id: str,
        *,
        state: str | None = None,
        detail: str | None = None,
        remote_id: str | None = None,
        usage: dict[str, Any] | None = None,
        cost_usd: float | None = None,
    ) -> dict[str, Any]:
        previous = self.get(call_id)
        ended = state in ENDED and previous["state"] not in ENDED
        self.db.execute(
            "UPDATE conversation_calls SET state=?,detail=?,remote_id=?,usage_json=?,cost_usd=?,"
            "updated_at=?,ended_at=COALESCE(ended_at,?) WHERE id=?",
            (
                state or previous["state"],
                detail,
                remote_id or previous["remote_id"],
                json.dumps(previous["usage"] if usage is None else usage),
                previous["cost_usd"] if cost_usd is None else cost_usd,
                self.now(),
                self.now() if ended else None,
                call_id,
            ),
        )
        return self.get(call_id)

    def spent_since(self, since_iso: str) -> float:
        """What the voice layer cost from this moment on (the daily cap)."""
        row = self.db.query_one(
            "SELECT COALESCE(SUM(cost_usd),0) AS total FROM conversation_calls WHERE created_at>=?",
            (since_iso,),
        )
        return float(row["total"] or 0) if row else 0.0

    def fragment(self, call_id, remote_event_id, speaker, text, start_ms=None, end_ms=None):
        with self.db.transaction():
            old = self.db.query_one(
                "SELECT seq FROM conversation_fragments WHERE call_id=? AND remote_event_id=?",
                (call_id, remote_event_id),
            )
            if old:
                return None
            cursor = self.db.execute(
                "INSERT INTO conversation_fragments (id,call_id,remote_event_id,speaker,text,"
                "start_ms,end_ms,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    self.ctx.ids.new("vf"),
                    call_id,
                    remote_event_id,
                    speaker,
                    text,
                    start_ms,
                    end_ms,
                    self.now(),
                ),
            )
            return dict(
                self.db.query_one(
                    "SELECT * FROM conversation_fragments WHERE seq=?", (cursor.lastrowid,)
                )
            )

    def transcript(self, session_id, after=0, limit=100, call_id=None):
        rows = self.db.query(
            "SELECT f.* FROM conversation_fragments f JOIN conversation_calls c ON c.id=f.call_id "
            "WHERE c.session_id=? AND f.seq>? AND (? IS NULL OR c.id=?) "
            "ORDER BY f.seq LIMIT ?",
            (session_id, after, call_id, call_id, limit + 1),
        )
        items = [dict(row) for row in rows[:limit]]
        return {"items": items, "next_cursor": items[-1]["seq"] if len(rows) > limit else None}

    def materialize(self, session_id):
        """Called under the ordinary session turn lock, before a new runtime is restored."""
        from itertools import groupby

        from rinari.storage.records import SessionMessageRecord

        with self.db.transaction():
            hidden = self.suppressed_calls(session_id)
            rows = self.db.query(
                "SELECT f.* FROM conversation_fragments f "
                "JOIN conversation_calls c ON c.id=f.call_id "
                "WHERE c.session_id=? AND c.state IN ('closed','error','interrupted') "
                "AND f.operation_id IS NULL AND f.context_message_id IS NULL ORDER BY f.seq",
                (session_id,),
            )
            for (call_id, speaker), group in groupby(rows, lambda r: (r["call_id"], r["speaker"])):
                if call_id in hidden:
                    continue
                fragments = list(group)
                identity = self.ctx.ids.new("msg")
                text = "".join(f["text"] for f in fragments)
                self.ctx.message_repo.append_many(
                    session_id,
                    [
                        SessionMessageRecord(
                            id=identity,
                            session_id=session_id,
                            seq=0,
                            role=speaker,
                            content=text,
                            tool_calls=None,
                            tool_call_id=None,
                            name=None,
                            created_at=fragments[0]["created_at"],
                            turn_id=call_id,
                        )
                    ],
                )
                for fragment in fragments:
                    self.db.execute(
                        "UPDATE conversation_fragments SET context_message_id=? WHERE id=?",
                        (identity, fragment["id"]),
                    )

    def last_ended(self, session_id: str) -> dict[str, Any] | None:
        """The conversation's latest call that ended."""
        row = self.db.query_one(
            "SELECT * FROM conversation_calls WHERE session_id=? AND ended_at IS NOT NULL "
            "ORDER BY ended_at DESC LIMIT 1",
            (session_id,),
        )
        return dict(row) if row else None

    def unhanded(self, session_id: str, since: str) -> list[str]:
        """What the owner said on this conversation's calls since `since` after each
        call's last delegation: words no work was started for, oldest call first."""
        said: list[str] = []
        for call in self.db.query(
            "SELECT id FROM conversation_calls WHERE session_id=? AND created_at>=? "
            "ORDER BY created_at",
            (session_id, since),
        ):
            rows = self.db.query(
                "SELECT text FROM conversation_fragments WHERE call_id=? AND speaker='user' "
                "AND operation_id IS NULL AND seq>COALESCE((SELECT MAX(through_seq) FROM "
                "conversation_delegations WHERE call_id=?),0) ORDER BY seq",
                (call["id"], call["id"]),
            )
            text = "".join(row["text"] for row in rows).strip()
            if text:
                said.append(text)
        return said

    def suppressed_calls(self, session_id):
        """A forgotten source must not return through its parallel audio transcript."""
        return {
            row["call_id"]
            for row in self.db.query(
                "SELECT DISTINCT f.call_id FROM conversation_fragments f "
                "JOIN conversation_calls c ON c.id=f.call_id "
                "LEFT JOIN conversation_delegations d ON d.call_id=c.id "
                "JOIN memory_source_suppressions s ON s.session_id=c.session_id "
                "LEFT JOIN session_messages m ON m.id=s.message_id "
                "WHERE c.session_id=? AND (s.message_id=f.context_message_id "
                "OR m.turn_id=d.turn_id OR m.turn_id=c.id)",
                (session_id,),
            )
        }
