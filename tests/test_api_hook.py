import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import governor


class UniversalHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        governor.DB_PATH = str(Path(self.directory.name) / "hook.db")
        governor.init_db()
        with governor._connect() as db:
            db.execute(
                "INSERT INTO agents(agent_id, balance, created_at) VALUES (?, ?, ?)",
                ("test-agent", 1, 0),
            )

    def tearDown(self) -> None:
        self.directory.cleanup()

    def test_model_output_is_released_through_universal_hook(self) -> None:
        payload = {
            "agent_id": "test-agent",
            "query": "explain the audit trail",
            "source_chunks": [
                "The control plane records every request in a hash chained audit log."
            ],
            "answer": "The control plane records every request in a hash chained audit log.",
        }

        with TestClient(governor.app) as client:
            response = client.post("/govern", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["released"])
        self.assertEqual(response.json()["reason"], "rag")

    def test_invalid_model_output_is_held(self) -> None:
        payload = {
            "agent_id": "test-agent",
            "query": "explain the audit trail",
            "source_chunks": ["The control plane records every request."],
            "answer": "This answer is unrelated to the supplied source.",
        }

        with TestClient(governor.app) as client:
            response = client.post("/govern", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["released"])
        self.assertEqual(response.json()["reason"], "citation_check")
        with governor._connect() as db:
            balance = db.execute(
                "SELECT balance FROM agents WHERE agent_id = ?",
                ("test-agent",),
            ).fetchone()["balance"]
        self.assertEqual(balance, 0)

    def test_document_version_change_invalidates_cached_answer(self) -> None:
        with governor._connect() as db:
            db.execute(
                "UPDATE agents SET balance = 3 WHERE agent_id = ?",
                ("test-agent",),
            )
        sources = ["The archive retention period is seven years."]
        generated_sources = []

        def generate(_, chunks):
            generated_sources.append(chunks)
            return chunks[0]

        def version():
            return hashlib.sha256(
                json.dumps(sources, separators=(",", ":")).encode()
            ).hexdigest()

        first = governor.govern(
            "test-agent",
            "explain archive retention period",
            lambda _: list(sources),
            generate,
            document_version=version,
        )
        sources[:] = ["The archive retention period is eight years."]
        second = governor.govern(
            "test-agent",
            "explain archive retention period",
            lambda _: list(sources),
            generate,
            document_version=version,
        )
        cached = governor.govern(
            "test-agent",
            "explain archive retention period",
            lambda _: list(sources),
            generate,
            document_version=version,
        )

        self.assertEqual(first["answer"], "The archive retention period is seven years.")
        self.assertEqual(second["answer"], "The archive retention period is eight years.")
        self.assertEqual(cached["source"], "exact_cache")
        self.assertEqual(len(generated_sources), 2)

    def test_existing_cache_schema_is_migrated(self) -> None:
        legacy_path = Path(self.directory.name) / "legacy.db"
        with sqlite3.connect(legacy_path) as db:
            db.execute(
                "CREATE TABLE cache (cache_key TEXT PRIMARY KEY, answer TEXT NOT NULL, "
                "created_at REAL NOT NULL)"
            )

        original_path = governor.DB_PATH
        governor.DB_PATH = str(legacy_path)
        try:
            governor.init_db()
            with governor._connect() as db:
                columns = {
                    row["name"] for row in db.execute("PRAGMA table_info(cache)")
                }
        finally:
            governor.DB_PATH = original_path

        self.assertIn("doc_version", columns)

    def test_generation_failure_refunds_prepaid_budget(self) -> None:
        def fail_generation(_, __):
            raise RuntimeError("provider unavailable")

        with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
            governor.govern(
                "test-agent",
                "explain the audit trail",
                lambda _: ["The control plane records every request."],
                fail_generation,
                request_id="failed-generation",
            )

        with governor._connect() as db:
            balance = db.execute(
                "SELECT balance FROM agents WHERE agent_id = ?",
                ("test-agent",),
            ).fetchone()["balance"]
            failure = db.execute(
                "SELECT decision, payload FROM log WHERE request_id = ?",
                ("failed-generation",),
            ).fetchone()

        self.assertEqual(balance, 1)
        self.assertEqual(failure["decision"], "generation_failed")
        self.assertIn('"budget": "refunded"', failure["payload"])

    def test_external_audit_checkpoint_can_be_verified(self) -> None:
        original_key = governor.OPERATOR_KEY
        governor.OPERATOR_KEY = "test-operator-key"
        governor._log("checkpoint-test", "test-agent", "hold", {"reason": "test"})
        try:
            with TestClient(governor.app) as client:
                checkpoint = client.get(
                    "/admin/audit/checkpoint",
                    headers={"x-operator-key": "test-operator-key"},
                )
                verified = client.post(
                    "/admin/audit/checkpoint/verify",
                    headers={"x-operator-key": "test-operator-key"},
                    json=checkpoint.json(),
                )
                mismatched = client.post(
                    "/admin/audit/checkpoint/verify",
                    headers={"x-operator-key": "test-operator-key"},
                    json={**checkpoint.json(), "head_hash": "0" * 64},
                )
        finally:
            governor.OPERATOR_KEY = original_key

        self.assertEqual(checkpoint.status_code, 200)
        self.assertTrue(verified.json()["valid"])
        self.assertFalse(mismatched.json()["valid"])

    def test_liveness_and_readiness_endpoints(self) -> None:
        with TestClient(governor.app) as client:
            live = client.get("/healthz")
            ready = client.get("/readyz")

        self.assertEqual(live.status_code, 200)
        self.assertEqual(live.json(), {"ok": True})
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json(), {"ok": True})

    def test_metrics_endpoint_requires_configured_bearer_token(self) -> None:
        original_token = governor.PROMETHEUS_BEARER_TOKEN
        governor.PROMETHEUS_BEARER_TOKEN = "test-metrics-token"
        try:
            with TestClient(governor.app) as client:
                unauthorized = client.get("/metrics")
                authorized = client.get(
                    "/metrics",
                    headers={"Authorization": "Bearer test-metrics-token"},
                )
        finally:
            governor.PROMETHEUS_BEARER_TOKEN = original_token

        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(authorized.status_code, 200)
        self.assertIn("governor_up 1", authorized.text)


if __name__ == "__main__":
    unittest.main()