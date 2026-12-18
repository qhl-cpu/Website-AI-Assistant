"""Azure DocumentDB storage for aggregate treatment counts only."""

from datetime import datetime
from threading import Lock
from time import monotonic

import certifi
from pymongo import IndexModel, MongoClient
from pymongo.errors import ConfigurationError, ConnectionFailure, DuplicateKeyError


class DocumentDBAnalytics:
    def __init__(self, uri: str, database_name: str = "chat_analytics"):
        self._uri = uri
        self._database_name = database_name
        self._lock = Lock()
        self._client = None
        self._retry_after = 0.0

    def _connect(self):
        if not self._uri.startswith(("mongodb+srv://", "mongodb://")):
            raise ConfigurationError("Missing or invalid CHAT_ANALYTICS_DOCUMENTDB_URI")
        try:
            return MongoClient(
                self._uri, tls=True, tlsCAFile=certifi.where(),
                tlsAllowInvalidCertificates=False, tlsAllowInvalidHostnames=False,
                retryWrites=False, maxIdleTimeMS=120_000, maxPoolSize=10,
                connectTimeoutMS=3000, serverSelectionTimeoutMS=3000, timeoutMS=10_000,
            )
        except (TypeError, ValueError):
            raise ConfigurationError("Invalid DocumentDB configuration") from None

    def collection(self):
        # Reuse a pool per process. Do not initialize it on the chat request path.
        with self._lock:
            if self._client is None:
                # Avoid serial connection timeouts for every queued write during
                # a startup outage. The next attempt can recover without a restart.
                if monotonic() < self._retry_after:
                    raise ConnectionFailure("DocumentDB connection temporarily unavailable")
                client = None
                try:
                    client = self._connect()
                    client[self._database_name].treatment_questions.create_indexes([
                        IndexModel("day"),
                        IndexModel("expires_at", expireAfterSeconds=0),
                    ])
                except Exception:
                    self._retry_after = monotonic() + 5
                    if client is not None:
                        client.close()
                    raise
                self._client = client
            return self._client[self._database_name].treatment_questions

    def close(self):
        with self._lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    def purge(self, first_day: str):
        self.collection().delete_many({"day": {"$lt": first_day}})

    def record(self, rows, expires_at: datetime):
        collection = self.collection()
        for day, treatment_key, name, topic, conversation in rows:
            # The slug and topic set never contain a colon. The built-in unique
            # _id makes concurrent increments target the same daily counter.
            key = {"_id": f"{day}:{treatment_key}:{topic}:{conversation}"}
            update = {
                "$setOnInsert": {
                    "day": day, "treatment_key": treatment_key, "topic": topic,
                    "conversation_key": conversation, "expires_at": expires_at,
                },
                "$set": {"treatment_name": name},
                "$inc": {"question_count": 1},
            }
            try:
                collection.update_one(key, update, upsert=True)
            except DuplicateKeyError:
                # Another writer inserted this key during our first upsert.
                collection.update_one(key, update)

    def report(self, start: str, end: str, treatment_key: str | None) -> list[dict]:
        match = {"day": {"$gte": start, "$lte": end}}
        field = "treatment_key"
        topic_stages = []
        if treatment_key is not None:
            match["treatment_key"] = treatment_key
            field = "topic"
            # Only the detail report expands a question into its individual topics.
            topic_stages = [
                {"$addFields": {"topic": {"$split": ["$topic", ","]}}},
                {"$unwind": "$topic"},
            ]

        # Deduplicate conversations across the whole range before counting.
        # No arrays of identifiers need to be materialized or returned.
        rows = list(self.collection().aggregate([
            {"$match": match},
            *topic_stages,
            {"$group": {
                "_id": {"bucket": "$" + field, "conversation": "$conversation_key"},
                "treatment_name": {"$max": "$treatment_name"},
                "questions": {"$sum": "$question_count"},
            }},
            {"$group": {
                "_id": "$_id.bucket",
                "treatment_name": {"$max": "$treatment_name"},
                "questions": {"$sum": "$questions"},
                "conversations": {"$sum": 1},
            }},
            {"$project": {"_id": 0, field: "$_id", "treatment_name": 1, "questions": 1, "conversations": 1}},
        ]))
        if treatment_key is None:
            rows.sort(key=lambda r: (-r["questions"], -r["conversations"], r["treatment_name"].lower()))
        else:
            rows.sort(key=lambda r: (-r["questions"], r["topic"]))
        return rows
