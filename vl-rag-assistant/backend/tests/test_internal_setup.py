import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from qdrant_client import models

from scripts import setup_internal_knowledge as setup


class InternalSetupTests(unittest.TestCase):
    def test_missing_collection_check_does_not_write(self):
        client = MagicMock()
        client.collection_exists.return_value = False
        with patch.object(setup, "INTERNAL_QDRANT_COLLECTION_NAME", "staff"), patch.object(setup, "QDRANT_COLLECTION_NAME", "public"), patch.object(setup, "get_qdrant_client", return_value=client), patch("sys.argv", ["setup"]), redirect_stdout(StringIO()):
            self.assertEqual(setup.main(), 1)
        client.create_collection.assert_not_called()
        client.create_payload_index.assert_not_called()

    def test_apply_creates_and_indexes_only_internal_collection(self):
        client = MagicMock()
        client.collection_exists.return_value = False
        info = SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(
            vectors=models.VectorParams(size=1536, distance=models.Distance.COSINE),
        )))
        client.get_collection.return_value = info
        with patch.object(setup, "INTERNAL_QDRANT_COLLECTION_NAME", "staff"), patch.object(setup, "QDRANT_COLLECTION_NAME", "public"), patch.object(setup, "get_qdrant_client", return_value=client), patch.object(setup, "payload_index_gaps", side_effect=[({"status": models.PayloadSchemaType.KEYWORD}, {}), ({}, {})]), patch("sys.argv", ["setup", "--apply"]), redirect_stdout(StringIO()):
            self.assertEqual(setup.main(), 0)
        self.assertEqual(client.create_collection.call_args.kwargs["collection_name"], "staff")
        self.assertEqual(client.create_payload_index.call_args.kwargs["collection_name"], "staff")
        client.upsert.assert_not_called()
        client.delete.assert_not_called()

    def test_public_target_is_rejected_before_connecting(self):
        with patch.object(setup, "INTERNAL_QDRANT_COLLECTION_NAME", "public"), patch.object(setup, "QDRANT_COLLECTION_NAME", "public"), patch.object(setup, "get_qdrant_client") as client, patch("sys.argv", ["setup", "--apply"]), patch("sys.stderr", StringIO()):
            self.assertEqual(setup.main(), 2)
        client.assert_not_called()

    def test_empty_name_vector_layout_initializes_only_internal_collection(self):
        client = MagicMock()
        client.collection_exists.return_value = False
        vector = models.VectorParams(size=1536, distance=models.Distance.COSINE)
        client.get_collection.return_value = SimpleNamespace(
            config=SimpleNamespace(params=SimpleNamespace(vectors={"": vector})),
        )
        with (
            patch.object(setup, "INTERNAL_QDRANT_COLLECTION_NAME", "staff"),
            patch.object(setup, "QDRANT_COLLECTION_NAME", "public"),
            patch.object(setup, "get_qdrant_client", return_value=client),
            patch.object(setup, "payload_index_gaps", return_value=({}, {})),
            patch("sys.argv", ["setup", "--apply"]),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(setup.main(), 0)
        client.create_collection.assert_called_once_with(collection_name="staff", vectors_config=vector)
        client.upsert.assert_not_called()
        client.delete.assert_not_called()

    def test_named_and_incompatible_vectors_are_still_rejected(self):
        vector = models.VectorParams(size=1536, distance=models.Distance.COSINE)
        for layout in (
            {"embedding": vector},
            {"": vector, "other": vector},
            models.VectorParams(size=3072, distance=models.Distance.COSINE),
        ):
            with self.subTest(layout=layout):
                self.assertIsNone(setup.default_vector_params(layout))
