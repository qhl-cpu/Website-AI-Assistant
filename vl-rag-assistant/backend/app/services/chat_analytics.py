"""Aggregate public chat questions without storing conversational text."""

import asyncio
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
import hashlib
import logging
import re
import sqlite3
from time import monotonic
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict
from pymongo.errors import PyMongoError

from app.core.config import CHAT_ANALYTICS_DB_PATH, CHAT_ANALYTICS_DOCUMENTDB_URI, IS_PRODUCTION
from app.services.documentdb_analytics import DocumentDBAnalytics
from app.services.site_links import PAGE_INDEX_CACHE_SECONDS, PAGE_NAME, is_site_url
from app.services.vector_store import iter_published_page_chunks


logger = logging.getLogger(__name__)
VANCOUVER = ZoneInfo("America/Vancouver")
RETENTION_DAYS = 365
STORAGE_ERRORS = (OSError, sqlite3.Error, PyMongoError)
document_store = (
    DocumentDBAnalytics(CHAT_ANALYTICS_DOCUMENTDB_URI)
    if IS_PRODUCTION or CHAT_ANALYTICS_DOCUMENTDB_URI else None
)
TOPIC_QUESTIONS = {
    "overview": "What is {name} and how does it work?",
    "pricing": "How much does {name} cost?",
    "results": "What results can I expect from {name}?",
    "suitability": "Who is {name} suitable for?",
    "procedure": "What happens during a {name} appointment?",
    "preparation": "How should I prepare for {name}?",
    "recovery": "What is recovery like after {name}?",
    "risks": "What are the risks or side effects of {name}?",
    "sessions": "How many {name} sessions are usually needed?",
    "timing": "How long does {name} take and when should I plan it?",
    "booking": "How do I book a consultation for {name}?",
    "comparison": "How does {name} compare with other treatments?",
    "other": "Other questions about {name}",
}
TreatmentTopic = Literal[
    "overview", "pricing", "results", "suitability", "procedure", "preparation",
    "recovery", "risks", "sessions", "timing", "booking", "comparison", "other",
]


class TreatmentSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    treatment_number: int
    topic: TreatmentTopic


@dataclass(frozen=True)
class Treatment:
    key: str
    name: str
    aliases: tuple[str, ...] = ()


def build_treatment_catalog(chunks) -> tuple[Treatment, ...]:
    """Use canonical treatment pages supplied by the clinic, never names produced by the model."""
    names: dict[str, str] = {}
    aliases: dict[str, set[str]] = {}
    for chunk in chunks:
        url = chunk.get("url") or ""
        if chunk.get("status") != "publish" or not is_site_url(url):
            continue
        if chunk.get("post_type") != "treatment" and chunk.get("page_type") != "treatment":
            continue
        path = urlsplit(url).path.lower().rstrip("/")
        if not re.fullmatch(r"/treatments/(?:[a-z0-9-]+/)*[a-z0-9-]+", path):
            continue
        key = path.rsplit("/", 1)[-1]
        name = (chunk.get("title") or "").strip()
        if not name or len(name) > 120:
            continue
        names.setdefault(key, name)
        if chunk.get("section_type") == "overview":
            for alias in PAGE_NAME.findall(chunk.get("text") or ""):
                alias = alias.strip()
                if 0 < len(alias) <= 120 and alias.casefold() != name.casefold():
                    aliases.setdefault(key, set()).add(alias)
    return tuple(Treatment(key, names[key], tuple(sorted(aliases.get(key, ()))[:3])) for key in sorted(names))


@lru_cache(maxsize=2)
def load_treatment_catalog(_window: int) -> tuple[Treatment, ...]:
    try:
        return build_treatment_catalog(iter_published_page_chunks())
    except Exception:
        logger.warning("Chat analytics treatment catalog unavailable")
        return ()


def treatment_catalog(retrieved_chunks) -> tuple[Treatment, ...]:
    return load_treatment_catalog(int(monotonic() // PAGE_INDEX_CACHE_SECONDS)) or build_treatment_catalog(retrieved_chunks)


def resolve_selections(
    selections: list[TreatmentSelection], catalog: tuple[Treatment, ...],
) -> tuple[tuple[Treatment, TreatmentTopic], ...]:
    """Keep each valid treatment/topic pair once per visitor turn."""
    topics = {}
    for selection in selections:
        if 1 <= selection.treatment_number <= len(catalog):
            treatment = catalog[selection.treatment_number - 1]
            topics.setdefault((treatment.key, selection.topic), (treatment, selection.topic))
    return tuple(topics.values())


def today() -> date:
    return datetime.now(VANCOUVER).date()


def first_retained_day(end: date) -> date:
    return end - timedelta(days=RETENTION_DAYS - 1)


@contextmanager
def database():
    CHAT_ANALYTICS_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(CHAT_ANALYTICS_DB_PATH, timeout=2)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA secure_delete = ON")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS treatment_questions (
                day TEXT NOT NULL,
                treatment_key TEXT NOT NULL,
                treatment_name TEXT NOT NULL,
                topic TEXT NOT NULL,
                conversation_key TEXT NOT NULL,
                question_count INTEGER NOT NULL,
                PRIMARY KEY (day, treatment_key, topic, conversation_key)
            ) WITHOUT ROWID
        """)
        yield connection


def purge_expired(connection: sqlite3.Connection, end: date) -> None:
    connection.execute("DELETE FROM treatment_questions WHERE day < ?", (first_retained_day(end).isoformat(),))


async def retention_worker() -> None:
    """Purge at startup and at Vancouver midnight, even without chat traffic."""
    while True:
        now = datetime.now(VANCOUVER)
        next_day = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), VANCOUVER)
        delay = next_day.timestamp() - now.timestamp()
        try:
            await asyncio.to_thread(purge_existing_database, now.date())
        except STORAGE_ERRORS:
            logger.warning("Chat analytics retention cleanup unavailable")
            delay = min(delay, 60)
        await asyncio.sleep(max(1, delay))


def purge_existing_database(end: date) -> None:
    if document_store is not None:
        document_store.purge(first_retained_day(end).isoformat())
    elif CHAT_ANALYTICS_DB_PATH.exists():
        with database() as connection:
            purge_expired(connection, end)


def record_turn(analytics_id: UUID, day: date, topics: tuple[tuple[Treatment, TreatmentTopic], ...]) -> None:
    if not topics:
        return
    end = today()
    if not first_retained_day(end) <= day <= end:
        return
    conversation_key = hashlib.sha256(analytics_id.bytes).hexdigest()
    # One atomic increment per treatment. Fixed topic codes contain no commas,
    # so a sorted set keeps legacy single-topic keys and ignores model ordering.
    grouped: dict[Treatment, set[TreatmentTopic]] = {}
    for treatment, topic in topics:
        grouped.setdefault(treatment, set()).add(topic)
    rows = [
        (day.isoformat(), treatment.key, treatment.name, ",".join(sorted(codes)), conversation_key)
        for treatment, codes in grouped.items()
    ]
    try:
        if document_store is not None:
            expires = datetime.combine(day + timedelta(days=RETENTION_DAYS), datetime.min.time(), VANCOUVER)
            document_store.record(rows, expires)
            return
        with database() as connection:
            purge_expired(connection, end)
            connection.executemany("""
                INSERT INTO treatment_questions VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT (day, treatment_key, topic, conversation_key)
                DO UPDATE SET question_count = question_count + 1, treatment_name = excluded.treatment_name
            """, rows)
    except STORAGE_ERRORS:
        logger.warning("Chat analytics write unavailable")


def sqlite_report(start: str, end: str, treatment_key: str | None) -> list[dict]:
    with database() as connection:
        purge_expired(connection, today())
        if treatment_key is None:
            return [dict(row) for row in connection.execute("""
                SELECT treatment_key, MAX(treatment_name) AS treatment_name,
                       SUM(question_count) AS questions, COUNT(DISTINCT conversation_key) AS conversations
                FROM treatment_questions WHERE day BETWEEN ? AND ?
                GROUP BY treatment_key ORDER BY questions DESC, conversations DESC, treatment_name COLLATE NOCASE
            """, (start, end))]
        return [dict(row) for row in connection.execute("""
            SELECT codes.value AS topic, MAX(treatment_name) AS treatment_name, SUM(question_count) AS questions,
                   COUNT(DISTINCT conversation_key) AS conversations
            FROM treatment_questions AS q, json_each('["' || replace(q.topic, ',', '","') || '"]') AS codes
            WHERE day BETWEEN ? AND ? AND treatment_key = ?
            GROUP BY codes.value ORDER BY questions DESC, codes.value
        """, (start, end, treatment_key))]


def report(start: date, end: date, treatment_key: str | None = None) -> list[dict]:
    query = document_store.report if document_store is not None else sqlite_report
    rows = query(start.isoformat(), end.isoformat(), treatment_key)
    if treatment_key is None:
        return rows
    return [
        {"question": TOPIC_QUESTIONS[row["topic"]].format(name=row["treatment_name"]),
         "questions": row["questions"], "conversations": row["conversations"]}
        for row in rows
    ]
