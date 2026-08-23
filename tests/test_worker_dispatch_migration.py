"""planner.sqlite3 v2 → v3: one more additive table, nothing else disturbed.

Same discipline as the v1 → v2 test: the old schema below is a **copy**, so this
migrates a database from the version it is testing against rather than from
itself. What is asserted is that a v2 database written by the shipped PR1d build
opens here with every planner row and every authority event intact.
"""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cofferdam.workstation.planner.store import (
    DATABASE_FILENAME,
    PLANNER_SCHEMA_VERSION,
    PlannerStore,
    PlannerStoreUnavailable,
)

from .test_planner_authority_migration import V1_SCHEMA, V1_ROWS

#: The authority table exactly as PR1d shipped it. Not imported from the live
#: schema, for the reason the v1 copy is not.
V2_ADDITION = """
CREATE TABLE IF NOT EXISTS planner_authority_events (
    authority_event_id    TEXT PRIMARY KEY,
    planner_request_id    TEXT NOT NULL,
    gate_kind             TEXT NOT NULL,
    authority_action      TEXT NOT NULL,
    subject_fingerprint   TEXT NOT NULL,
    result_schema_version INTEGER NOT NULL,
    answer_text           TEXT,
    rejection_reason      TEXT,
    actor                 TEXT NOT NULL,
    source                TEXT NOT NULL,
    recorded_at           TEXT NOT NULL,

    FOREIGN KEY (planner_request_id)
        REFERENCES planner_requests (planner_request_id),

    CHECK (gate_kind IN ('answer', 'confirmation')),
    CHECK (authority_action IN ('answer', 'approve', 'reject')),
    CHECK (actor = 'user'),
    CHECK ((authority_action = 'answer') = (answer_text IS NOT NULL)),
    CHECK (rejection_reason IS NULL OR authority_action = 'reject')
);

CREATE UNIQUE INDEX IF NOT EXISTS planner_authority_one_per_request
    ON planner_authority_events (planner_request_id);
"""

APPROVAL = {
    "authority_event_id": "auth_11111111111111111111111111",
    "planner_request_id": "plan_aaaaaaaaaaaaaaaaaaaaaaaaaa",
    "gate_kind": "confirmation",
    "authority_action": "approve",
    "subject_fingerprint": "b" * 64,
    "result_schema_version": 1,
    "actor": "user",
    "source": "local_call",
    "recorded_at": "2026-08-20T12:00:00Z",
}


def write_v2(directory: Path, *, version: int = 2) -> Path:
    path = directory / DATABASE_FILENAME
    connection = sqlite3.connect(path)
    try:
        connection.executescript(V1_SCHEMA)
        connection.executescript(V2_ADDITION)
        connection.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (str(version),),
        )
        for row in V1_ROWS:
            connection.execute(
                "INSERT INTO planner_requests (planner_request_id, workspace_id, "
                "project_id, status, created_at, started_at, completed_at, "
                "user_intent, request_payload_json, projection_policy_id, "
                "projection_built_at, result_schema_version, action, summary, "
                "confidence, worker_prompt, user_question, decision_basis, "
                "provider_id, requested_model, actual_model, models_used_json, "
                "session_id, duration_ms, input_tokens, output_tokens, "
                "provider_reported_cost_estimate_usd, failure_code, failure_message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["planner_request_id"], "ws_1", "alpha", row["status"],
                    "2026-08-20T00:00:00Z", "2026-08-20T00:00:01Z",
                    "2026-08-20T00:00:02Z", "bir seyler yapalim",
                    json.dumps({"project_context": {"parts": []}}),
                    "policy_1", "2026-08-20T00:00:00Z",
                    1 if row["action"] else None, row["action"],
                    "a summary" if row["action"] else None,
                    0.8 if row["action"] else None,
                    row["worker_prompt"], row["user_question"], "because",
                    "claude_code", "opus", "claude-opus-5",
                    json.dumps(["claude-opus-5"]), "sess_1", 1234, 10, 20, 0.01,
                    row["failure_code"],
                    "provider did not answer" if row["failure_code"] else None,
                ),
            )
        connection.execute(
            "INSERT INTO planner_authority_events (authority_event_id, "
            "planner_request_id, gate_kind, authority_action, subject_fingerprint, "
            "result_schema_version, answer_text, rejection_reason, actor, source, "
            "recorded_at) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
            (
                APPROVAL["authority_event_id"], APPROVAL["planner_request_id"],
                APPROVAL["gate_kind"], APPROVAL["authority_action"],
                APPROVAL["subject_fingerprint"], APPROVAL["result_schema_version"],
                APPROVAL["actor"], APPROVAL["source"], APPROVAL["recorded_at"],
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return path


def snapshot(path: Path, table: str) -> list:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
    finally:
        connection.close()


class MigrationHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)


class ForwardMigration(MigrationHarness):
    def test_a_v2_database_becomes_current(self):
        write_v2(self.dir)
        self.assertEqual(PlannerStore(self.dir).schema_version(), PLANNER_SCHEMA_VERSION)

    def test_the_current_planner_schema_version(self):
        """**The one place a planner schema bump has to be typed.**

        Every other assertion in this file compares against the constant, so a
        bump lands here and nowhere else. That is deliberate: a literal repeated
        across a suite turns one intentional change into a scavenger hunt, and
        the version this build writes is exactly the kind of fact that deserves a
        single test whose failure means *somebody changed the schema*.

        v4 is PR1f's ``planner_worker_reconciliations``; v5 is PR1h's
        ``planner_publications``; v6 is M2M PR4's ``planner_ingress_receipts``;
        v7 is the failed-step acknowledgement's ``planner_step_resolutions``.

        v7 is additive in shape — one new table, no existing column touched, no
        CHECK widened — but the store's guard is forward-only, so a v6 runtime
        refuses a v7 file. Rolling back past this release is a slot flip **plus**
        a restored pre-v7 backup, not a flip alone.
        """
        self.assertEqual(PLANNER_SCHEMA_VERSION, 7)

    def test_every_planner_row_survives(self):
        path = write_v2(self.dir)
        before = snapshot(path, "planner_requests")
        PlannerStore(self.dir)
        self.assertEqual(snapshot(path, "planner_requests"), before)

    def test_every_authority_event_survives(self):
        """The decision a person made in the previous build is still theirs."""
        path = write_v2(self.dir)
        before = snapshot(path, "planner_authority_events")
        self.assertEqual(len(before), 1)
        PlannerStore(self.dir)
        after = snapshot(path, "planner_authority_events")
        self.assertEqual(after, before)
        self.assertEqual(after[0]["authority_action"], "approve")

    def test_the_authority_read_model_still_works(self):
        write_v2(self.dir)
        store = PlannerStore(self.dir)
        event = store.authority_event("plan_aaaaaaaaaaaaaaaaaaaaaaaaaa")
        self.assertIsNotNone(event)
        self.assertEqual(event.subject_fingerprint, APPROVAL["subject_fingerprint"])

    def test_the_dispatch_table_appears_empty(self):
        path = write_v2(self.dir)
        PlannerStore(self.dir)
        connection = sqlite3.connect(path)
        try:
            total = connection.execute(
                "SELECT COUNT(*) FROM planner_worker_dispatches"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(total, 0, "a migration invented a dispatch")

    def test_migrating_is_idempotent(self):
        path = write_v2(self.dir)
        PlannerStore(self.dir)
        after_first = snapshot(path, "planner_requests")
        for _ in range(3):
            PlannerStore(self.dir)
        self.assertEqual(snapshot(path, "planner_requests"), after_first)
        self.assertEqual(
            PlannerStore(self.dir).schema_version(), PLANNER_SCHEMA_VERSION
        )

    def test_a_v1_database_migrates_straight_to_current(self):
        """Every version in one open. No hop invents anything."""
        from .test_planner_authority_migration import write_v1

        path = write_v1(self.dir)
        before = snapshot(path, "planner_requests")
        store = PlannerStore(self.dir)
        self.assertEqual(store.schema_version(), PLANNER_SCHEMA_VERSION)
        self.assertEqual(snapshot(path, "planner_requests"), before)
        self.assertEqual(snapshot(path, "planner_authority_events"), [])
        self.assertEqual(snapshot(path, "planner_worker_dispatches"), [])


class ForwardRefusal(MigrationHarness):
    def test_a_newer_database_is_refused(self):
        write_v2(self.dir, version=PLANNER_SCHEMA_VERSION + 1)
        with self.assertRaises(PlannerStoreUnavailable):
            PlannerStore(self.dir)

    def test_refusing_creates_no_dispatch_table(self):
        path = write_v2(self.dir, version=PLANNER_SCHEMA_VERSION + 1)
        with self.assertRaises(PlannerStoreUnavailable):
            PlannerStore(self.dir)
        connection = sqlite3.connect(path)
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        finally:
            connection.close()
        self.assertNotIn("planner_worker_dispatches", tables)

    def test_task_core_schema_was_not_bumped(self):
        """Task Core needed no schema change: its idempotency already existed."""
        from cofferdam.workstation.tasks.store import SCHEMA_VERSION

        self.assertEqual(SCHEMA_VERSION, 11)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class TheV7BumpDecidesTheRollback(MigrationHarness):
    """Additive DDL is not the same as a reversible deployment.

    Written because the first draft of the v7 note claimed a rollback would stay
    a pure slot flip. It will not: the store refuses a database from a newer
    build, so once v7 is written a v6 runtime cannot open it. The deployment
    consequence is a *pair* — flip the slot and restore the pre-v7 backup — and
    it is pinned here rather than left in a comment somebody may not read.
    """

    def test_a_v6_database_migrates_forward_and_gains_the_table(self):
        import sqlite3

        PlannerStore(self.dir)
        database = self.dir / "planner.sqlite3"
        connection = sqlite3.connect(database)
        connection.execute("DROP TABLE planner_step_resolutions")
        connection.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
        connection.commit()
        connection.close()

        self.assertEqual(PlannerStore(self.dir).schema_version(), PLANNER_SCHEMA_VERSION)
        present = sqlite3.connect(database).execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'planner_step_resolutions'"
        ).fetchone()
        self.assertIsNotNone(present)

    def test_a_database_from_a_newer_build_is_refused(self):
        """Which is what makes the rollback a pair rather than a flip."""
        import sqlite3

        PlannerStore(self.dir)
        connection = sqlite3.connect(self.dir / "planner.sqlite3")
        connection.execute(
            "UPDATE schema_meta SET value = ? WHERE key = 'schema_version'",
            (str(PLANNER_SCHEMA_VERSION + 1),),
        )
        connection.commit()
        connection.close()

        with self.assertRaises(PlannerStoreUnavailable):
            PlannerStore(self.dir)


class TheResolutionTableHoldsOnlyAFailedStep(MigrationHarness):
    """Storage is the backstop, not a second opinion.

    The service refuses every non-`failed` task before it writes, and
    `RESOLVABLE_TASK_STATES` is the one-word list it checks against. This class
    asserts the *column* refuses too, so the promise does not depend on the
    service being the only writer. An earlier draft listed all three terminal
    states here, which would have let storage advertise an acknowledged
    `interrupted` or `cancelled` step months before any phase existed for one.
    """

    def _row(self, state):
        return (
            "res_0000000000000000000000000", "plan_x", "disp_x", "task_x",
            "alpha", "acknowledged", state, None, "user", "local_call",
            "2026-08-23T00:00:00Z",
        )

    def setUp(self):
        import sqlite3

        super().setUp()
        # Build the schema once and let the store go, then hold one raw
        # connection. Re-opening `PlannerStore` per subTest deadlocked against
        # its own lock and surfaced as "database is locked", which would have
        # passed an `assertRaises(sqlite3.Error)` for entirely the wrong reason.
        PlannerStore(self.dir)
        self.connection = sqlite3.connect(self.dir / "planner.sqlite3")
        self.addCleanup(self.connection.close)
        # The foreign keys point at rows this unit test has no reason to build;
        # what is under test is the CHECK, so they are left off deliberately.
        self.connection.execute("PRAGMA foreign_keys = OFF")

    def _connection(self):
        return self.connection

    _INSERT = (
        "INSERT INTO planner_step_resolutions (resolution_id, planner_request_id, "
        "dispatch_id, task_id, project_id, resolution, resolved_task_state, note, "
        "actor, source, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    def test_a_failed_resolution_is_accepted(self):
        self.connection.execute(self._INSERT, self._row("failed"))
        self.connection.commit()
        self.assertEqual(
            self.connection.execute(
                "SELECT COUNT(*) FROM planner_step_resolutions"
            ).fetchone()[0],
            1,
        )

    def test_every_other_terminal_state_is_refused_by_the_column(self):
        import sqlite3

        for state in ("interrupted", "cancelled", "completed", "running", "queued", ""):
            with self.subTest(state=state):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(self._INSERT, self._row(state))

    def test_the_resolution_word_is_also_a_closed_column(self):
        import sqlite3

        for word in ("retry", "reopen", "accepted", "succeeded", "approve"):
            with self.subTest(resolution=word):
                row = list(self._row("failed"))
                row[5] = word
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(self._INSERT, tuple(row))

    def test_storage_and_the_service_admit_the_same_one_state(self):
        """Neither layer may drift ahead of the other."""
        from cofferdam.workstation.planner.dispatch import RESOLVABLE_TASK_STATES

        self.assertEqual(RESOLVABLE_TASK_STATES, ("failed",))
        schema = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'planner_step_resolutions'"
        ).fetchone()[0]
        # Comment lines dropped: the prose legitimately names the states the
        # column excludes, and searching it would assert about the explanation
        # rather than about the constraint.
        clauses = [
            line.strip() for line in schema.splitlines()
            if not line.strip().startswith("--")
        ]
        rendered = " ".join(clauses)
        self.assertIn("CHECK (resolved_task_state = 'failed')", rendered)
        for forbidden in ("interrupted", "cancelled", "completed"):
            self.assertNotIn(forbidden, rendered, forbidden)
