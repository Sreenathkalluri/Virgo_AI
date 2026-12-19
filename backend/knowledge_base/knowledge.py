"""Property-scoped semantic retrieval over operator-approved documents."""
import hashlib
import json
import logging
import os
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from time import monotonic

import psycopg

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from accounts.api_dependencies import connect
from knowledge_base.embeddings import BATCH_SIZE, MODEL, OpenAIEmbeddings
from pms.pms_privacy import redact
from knowledge_base.text_splitting import split_record_text

TOOL_NAME = "search_hotel_knowledge"
BOOKING_TOOL_NAME = "search_similar_bookings"
TOP_K = 5
logger = logging.getLogger(__name__)
QUERY_VECTOR_TTL = 300
QUERY_VECTOR_LIMIT = 128
query_vectors = OrderedDict()
query_vectors_lock = Lock()


class KnowledgeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1000)


TOOL = {"type": "function", "function": {
    "name": TOOL_NAME,
    "description": "Search the selected hotel's policies, SOPs and reference documents. "
                   "Do not use for operational counts, exact reservations or live availability.",
    "parameters": KnowledgeQuery.model_json_schema(),
}}
BOOKING_TOOL = {"type": "function", "function": {
    "name": BOOKING_TOOL_NAME,
    "description": "Find similar anonymized booking profiles by stay dates, duration, status or party size. "
                   "Use exact reservation lookup first if the user supplies a reservation reference.",
    "parameters": KnowledgeQuery.model_json_schema(),
}}


def property_prefix(prop, corpus="knowledge"):
    identity_parts = [prop.id, prop.provider, prop.source_id]
    if MODEL != "text-embedding-3-small":
        identity_parts.append(MODEL)
    identity = json.dumps(identity_parts)
    return f"hotel-{corpus}-v1-" + hashlib.sha256(identity.encode()).hexdigest()


def knowledge_connection():
    return connect(os.getenv("PMS_DATABASE_URL"))


def publish_knowledge(prop, documents, *, corpus="knowledge"):
    """Replace a scoped corpus atomically after all embeddings are ready."""
    chunks = [
        (redact(source), chunk.strip())
        for source, text in documents
        for chunk in split_record_text(redact(text))
        if chunk.strip()
    ]
    if not chunks and corpus == "knowledge":
        raise ValueError("No searchable document text was found.")
    ttl = int(os.getenv("PMS_CACHE_TTL_SECONDS", "21600") if corpus == "bookings"
              else os.getenv("PMS_KNOWLEDGE_TTL_SECONDS", "604800"))
    if ttl <= 0:
        raise ValueError("Knowledge retention must be positive.")
    scope = property_prefix(prop, corpus)
    embeddings = OpenAIEmbeddings()
    rows = []
    for start in range(0, len(chunks), BATCH_SIZE):
        batch = chunks[start:start + BATCH_SIZE]
        vectors = embeddings.encode([text for _, text in batch]).tolist()
        rows.extend((scope, start + offset, source, text, json.dumps(vector))
                    for offset, ((source, text), vector) in enumerate(zip(batch, vectors, strict=True)))
    with knowledge_connection() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('hotel_knowledge_embedding_idx') AS index_name")
        if cursor.fetchone()["index_name"] is None:
            cursor.execute("SELECT pg_advisory_xact_lock(67513914680343)")
            cursor.execute("SELECT to_regclass('hotel_knowledge_embedding_idx') AS index_name")
            if cursor.fetchone()["index_name"] is None:
                schema = Path(__file__).resolve().parents[1] / "postgres_knowledge.sql"
                cursor.execute(schema.read_text(encoding="utf-8"))
        cursor.execute("""
            INSERT INTO hotel_knowledge_corpora(scope, expires_at)
            VALUES (%s, clock_timestamp() + %s * interval '1 second')
            ON CONFLICT(scope) DO UPDATE SET expires_at = excluded.expires_at
        """, (scope, ttl))
        cursor.execute("DELETE FROM hotel_knowledge_chunks WHERE scope = %s", (scope,))
        if rows:
            cursor.executemany("""
                INSERT INTO hotel_knowledge_chunks(scope, position, source, content, embedding)
                VALUES (%s, %s, %s, %s, %s::vector)
            """, rows)
    return len(chunks)


def query_vector(scope, query, timeout):
    clean_query = redact(query)
    if timeout is None:
        return json.dumps(OpenAIEmbeddings().encode(clean_query).tolist())
    identity = json.dumps([scope, MODEL, os.getenv("EMBEDDING_BASE_URL"), clean_query])
    key = hashlib.sha256(identity.encode()).digest()
    with query_vectors_lock:
        cached = query_vectors.pop(key, None)
        if cached and cached[0] > monotonic():
            query_vectors[key] = cached
            return cached[1]
    vector = json.dumps(OpenAIEmbeddings().encode(clean_query, timeout=timeout).tolist())
    with query_vectors_lock:
        query_vectors[key] = (monotonic() + QUERY_VECTOR_TTL, vector)
        while len(query_vectors) > QUERY_VECTOR_LIMIT:
            query_vectors.popitem(last=False)
    return vector


def text_search_knowledge(scope, query):
    """Search indexed text within the same property and corpus when vectors are unavailable."""
    with knowledge_connection() as connection:
        rows = connection.execute("""
            WITH terms AS (
                SELECT to_tsquery('simple', string_agg(quote_literal(term), ' | ')) AS needle
                FROM unnest(tsvector_to_array(to_tsvector('english', %s))) AS term
                WHERE term NOT IN ('hotel', 'properti', 'polici', 'show', 'find')
            )
            SELECT d.source AS document, d.content AS text
            FROM hotel_knowledge_chunks d JOIN hotel_knowledge_corpora c USING (scope)
            CROSS JOIN terms
            WHERE d.scope = %s AND c.expires_at > statement_timestamp()
              AND to_tsvector('english', d.content) @@ terms.needle
            ORDER BY ts_rank(to_tsvector('english', d.content), terms.needle) DESC, d.position
            LIMIT %s
        """, (redact(query), scope, TOP_K)).fetchall()
    return {"data": {"available": True, "matches": len(rows), "retrieval": "indexed_text"}, "excerpts": rows}


def search_knowledge(prop, arguments, *, corpus="knowledge", embedding_timeout=None):
    try:
        query = KnowledgeQuery.model_validate(arguments).query
    except ValidationError:
        return {"error": "invalid_knowledge_query"}
    scope = property_prefix(prop, corpus)
    try:
        with knowledge_connection() as connection:
            exists = connection.execute("""
                SELECT 1 FROM hotel_knowledge_corpora WHERE scope = %s AND expires_at > statement_timestamp()
            """, (scope,)).fetchone()
        if not exists:
            return {"error": "knowledge_not_indexed"}
        vector = query_vector(scope, query, embedding_timeout)
        with knowledge_connection() as connection:
            connection.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            rows = connection.execute("""
                SELECT d.source AS document, d.content AS text
                FROM hotel_knowledge_chunks d
                WHERE d.scope = %s AND EXISTS (
                    SELECT 1 FROM hotel_knowledge_corpora c
                    WHERE c.scope = d.scope AND c.expires_at > statement_timestamp()
                )
                ORDER BY d.embedding <=> %s::vector
                LIMIT %s
            """, (scope, vector, TOP_K)).fetchall()
            if len(rows) < TOP_K:
                # A filtered approximate scan can exhaust its budget before finding all matches.
                rows = connection.execute("""
                    SELECT d.source AS document, d.content AS text
                    FROM hotel_knowledge_chunks d JOIN hotel_knowledge_corpora c USING (scope)
                    WHERE d.scope = %s AND c.expires_at > statement_timestamp()
                    ORDER BY (d.embedding <=> %s::vector) + 0, d.position
                    LIMIT %s
                """, (scope, vector, TOP_K)).fetchall()
    except (HTTPException, psycopg.errors.UndefinedFunction, psycopg.errors.UndefinedFile,
            psycopg.errors.FeatureNotSupported):
        try:
            return text_search_knowledge(scope, query)
        except psycopg.Error as exc:
            logger.warning("Hotel text retrieval failed (%s)", type(exc).__name__)
            return {"error": "knowledge_unavailable"}
    except psycopg.errors.UndefinedTable:
        return {"error": "knowledge_not_indexed"}
    except psycopg.Error as exc:
        logger.warning("Hotel knowledge retrieval failed (%s)", type(exc).__name__)
        return {"error": "knowledge_unavailable"}
    return {"data": {"available": True, "matches": len(rows)}, "excerpts": rows}
