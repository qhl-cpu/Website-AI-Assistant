"""Check or initialize only the separate employee knowledge collection."""

import argparse
import sys

from qdrant_client import models

from app.core.config import INTERNAL_QDRANT_COLLECTION_NAME, QDRANT_COLLECTION_NAME
from app.knowledge.index import payload_index_gaps
from app.services.knowledge_service import DIMENSIONS
from app.services.vector_store import get_qdrant_client


def default_vector_params(vectors) -> models.VectorParams | None:
    # Qdrant may serialize its unnamed vector as {"": VectorParams(...)}.
    # Accept that equivalent form, while rejecting genuinely named vectors.
    if isinstance(vectors, dict) and set(vectors) == {""}:
        vectors = vectors[""]
    if isinstance(vectors, models.VectorParams) and vectors.size == DIMENSIONS:
        return vectors
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Create the internal collection and missing indexes.")
    args = parser.parse_args()
    target = INTERNAL_QDRANT_COLLECTION_NAME
    if not target or target == QDRANT_COLLECTION_NAME:
        print("Set INTERNAL_QDRANT_COLLECTION_NAME to a separate, non-public collection.", file=sys.stderr)
        return 2
    client = get_qdrant_client()
    if not client.collection_exists(target):
        if not args.apply:
            print("Internal collection is missing. Run again with --apply to create it.")
            return 1
        # Match the public embedding layout. The public collection is read-only here.
        vectors = default_vector_params(client.get_collection(QDRANT_COLLECTION_NAME).config.params.vectors)
        if vectors is None:
            print("Public collection has an unsupported embedding layout.", file=sys.stderr)
            return 2
        client.create_collection(collection_name=target, vectors_config=vectors)
    info = client.get_collection(target)
    vectors = default_vector_params(info.config.params.vectors)
    if vectors is None:
        print("Internal collection must use an unnamed 1536-dimensional vector.", file=sys.stderr)
        return 2
    missing, mismatched = payload_index_gaps(info)
    if mismatched:
        print("Internal collection has incompatible indexes: " + ", ".join(sorted(mismatched)), file=sys.stderr)
        return 2
    if missing and not args.apply:
        print("Internal indexes missing: " + ", ".join(sorted(missing)))
        print("Run again with --apply to create them.")
        return 1
    for name, kind in missing.items():
        client.create_payload_index(collection_name=target, field_name=name, field_schema=kind, wait=True)
    missing, mismatched = payload_index_gaps(client.get_collection(target))
    if missing or mismatched:
        print("Could not verify internal payload indexes.", file=sys.stderr)
        return 2
    print("Internal knowledge collection and indexes are ready. Public knowledge was not modified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
