"""Persist completed chat exchanges in the authentication database."""
import asyncio
from contextlib import contextmanager
from datetime import timedelta
import logging
import os
from uuid import uuid4

import psycopg
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from accounts.api_dependencies import connect
from pms.pms_privacy import redact

logger = logging.getLogger(__name__)
CONVERSATION_FIELDS = """
    c.id, c.hotel_id AS hotel, c.snapshot_date AS date, c.title,
    c.updated_at AS "updatedAt", c.version, c.additional_hotels
"""
EXCHANGE_FIELDS = "question, asked_at, answer, answered_at"
PURGE_BATCH_SIZE = 100


def retention_period():
    try:
        retention = timedelta(days=int(os.getenv("CHAT_HISTORY_RETENTION_DAYS", "30")))
        if retention.days > 0:
            return retention
    except (ValueError, OverflowError):
        pass
    raise ValueError("CHAT_HISTORY_RETENTION_DAYS must be a positive whole number of days.")


@contextmanager
def history_connection():
    try:
        with connect() as connection:
            yield connection
    except psycopg.Error as exc:
        logger.error("Chat history database operation failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Chat history is temporarily unavailable.") from exc


def exchange_messages(row):
    return [
        {"role": "user", "text": row["question"], "sentAt": row["asked_at"]},
        {"role": "assistant", "text": row["answer"], "sentAt": row["answered_at"]},
    ]


def recent_conversations(user_id, hotel_ids, *, portfolio=None):
    with history_connection() as connection:
        return connection.execute(f"""
            SELECT {CONVERSATION_FIELDS} FROM chat_history_conversations c
            WHERE c.user_id = %s AND c.hotel_id = ANY(%s) AND c.additional_hotels <@ %s::text[]
              AND (%s::boolean IS NULL OR (cardinality(c.additional_hotels) > 0) = %s::boolean)
              AND c.updated_at > statement_timestamp() - %s
            ORDER BY c.updated_at DESC, c.id DESC LIMIT 50
        """, (user_id, hotel_ids, hotel_ids, portfolio, portfolio, retention_period())).fetchall()


def load_conversation(user_id, hotel_id, conversation_id, allowed_hotels, *, exchange_limit=None):
    with history_connection() as connection:
        rows = connection.execute(f"""
            SELECT {CONVERSATION_FIELDS}, {EXCHANGE_FIELDS}, e.property_answers
            FROM chat_history_conversations c JOIN chat_exchanges e ON e.conversation_id = c.id
            WHERE c.user_id = %s AND c.hotel_id = %s AND c.id = %s
              AND c.additional_hotels <@ %s::text[]
              AND c.updated_at > statement_timestamp() - %s
            ORDER BY e.version DESC LIMIT %s
        """, (user_id, hotel_id, conversation_id, allowed_hotels, retention_period(), exchange_limit)).fetchall()
    if not rows:
        raise HTTPException(404, "Conversation not found.")
    first = rows[0]
    conversation = {key: first[key] for key in ("id", "hotel", "date", "title", "updatedAt", "version",
                                               "additional_hotels")}
    conversation["messages"] = [message for row in reversed(rows) for message in exchange_messages(row)]
    if exchange_limit is not None and first["additional_hotels"]:
        conversation["property_histories"] = {
            scope: [message for row in reversed(rows) for message in exchange_messages({
                **row, "answer": row["property_answers"].get(scope, ""),
            })]
            for scope in (hotel_id, *first["additional_hotels"])
        }
    return conversation


def conversation_conflict():
    return HTTPException(409, "This conversation has changed. Reopen it from history before sending again.")


def save_exchange(user_id, hotel_id, request, answer, asked_at, *, property_answers=None):
    question = redact(request.question)
    answer = redact(answer)
    conversation_id = request.conversation_id or uuid4()
    with history_connection() as connection:
        if request.conversation_id is None:
            saved = connection.execute("""
                INSERT INTO chat_history_conversations (id, user_id, hotel_id, snapshot_date, title, additional_hotels)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING version, updated_at
            """, (conversation_id, user_id, hotel_id, request.snapshot_date, question[:160],
                  request.additional_hotels)).fetchone()
        else:
            saved = connection.execute("""
                UPDATE chat_history_conversations SET version = version + 1, updated_at = clock_timestamp()
                WHERE id = %s AND user_id = %s AND hotel_id = %s AND snapshot_date = %s AND version = %s
                  AND additional_hotels = %s::text[]
                  AND updated_at > clock_timestamp() - %s
                RETURNING version, updated_at
            """, (conversation_id, user_id, hotel_id, request.snapshot_date, request.conversation_version,
                  request.additional_hotels, retention_period())).fetchone()
            if saved is None:
                raise conversation_conflict()
        row = connection.execute(f"""
            INSERT INTO chat_exchanges
                (conversation_id, version, question, asked_at, answer, answered_at, property_answers)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING {EXCHANGE_FIELDS}
        """, (conversation_id, saved["version"], question, asked_at, answer, saved["updated_at"],
              Jsonb({scope: redact(text) for scope, text in (property_answers or {}).items()}))).fetchone()
    return {
        "conversation_id": conversation_id,
        "conversation_version": saved["version"],
        "saved_messages": exchange_messages(row),
    }


def purge_expired_history(retention):
    with history_connection() as connection:
        return connection.execute("""
            WITH expired AS (
                SELECT id FROM chat_history_conversations
                WHERE updated_at <= statement_timestamp() - %s
                ORDER BY updated_at, id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            DELETE FROM chat_history_conversations c
            USING expired e WHERE c.id = e.id
        """, (retention, PURGE_BATCH_SIZE)).rowcount


async def clean_chat_history(retention):
    while True:
        try:
            removed = await asyncio.to_thread(purge_expired_history, retention)
        except HTTPException:
            logger.warning("Chat history cleanup is temporarily unavailable.")
            removed = 0
        await asyncio.sleep(1 if removed >= PURGE_BATCH_SIZE else 300)
