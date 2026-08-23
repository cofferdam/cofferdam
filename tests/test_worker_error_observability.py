"""What survives when a development worker fails. Written from a real outage.

On 2026-08-23 a real dispatch (`task_01m0qsfjekzfw2k33za85pr09c`) ran the Claude
CLI for 321 seconds, got back a syntactically valid envelope carrying
``is_error`` and no result text, and left this in the durable record::

    failure_code    = worker_reported_error
    failure_message = "the worker reported an error"
    detail          = null

Nothing in that says *why*, and the information had existed: the adapter parsed
the whole envelope and read two fields out of it, discarded stderr whenever
stdout parsed, never looked at the exit status, and returned from the
``is_error`` branch before recording the host-owned check that had already run
for another three and a half minutes.

These tests are all synthetic. Not one of them starts a process, touches the
planner, or needs production state — the regression that matters is a pure
function of an envelope dict, which is exactly why it should have been caught
before it reached a real worker.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from cofferdam.workstation.tasks.adapters.claude_code_worker import adapter
from cofferdam.workstation.worker import checks, worktree


def _tree() -> worktree.DevelopmentWorktree:
    """A worktree record that is not on disk.

    ``_observe`` runs Git against ``path`` and returns a "no commit" shape when
    that fails, which is the answer this suite wants anyway: none of these cases
    is about what the worktree contains.
    """
    return worktree.DevelopmentWorktree(
        project_id="alpha",
        task_id="task_synthetic",
        path=Path("/nonexistent/worker/worktree"),
        branch="cofferdam/worker/task_synthetic",
        base_commit="1824fe384028ab3bb25b52c4fd9202e7a0acbff3",
        canonical_root=Path("/nonexistent/project"),
    )


def _check(exit_zero: bool = True) -> checks.CheckResult:
    return checks.CheckResult(
        check="python-unittest-quiet",
        ran=True,
        exit_code=0 if exit_zero else 1,
        output="ran the suite",
        failure=None if exit_zero else "did not exit 0",
    )


class OutcomeHarness(unittest.TestCase):
    """Drives `_outcome` directly. No subprocess, no Task Core, no planner."""

    def outcome(self, *, result=None, failure=None, check=None, commit=None, run=None):
        instance = adapter.ClaudeCodeWorkerAdapter.__new__(
            adapter.ClaudeCodeWorkerAdapter
        )
        return adapter.ClaudeCodeWorkerAdapter._outcome(
            instance,
            context=None,
            tree=_tree(),
            result=result,
            failure=failure,
            elapsed_ms=321149,
            check=check,
            commit=commit,
            run=run,
        )

    def evidence(self, outcome) -> dict:
        """Every evidence row across every event, as ``{operation: result}``."""
        found = {}
        for event in outcome.events:
            for reference in event.evidence or ():
                found[reference.operation] = reference.result
        return found

    def texts(self, outcome) -> str:
        return "\n".join(event.text or "" for event in outcome.events)


class TheProductionRegression(OutcomeHarness):
    """The exact shape that reached production and could not be diagnosed."""

    #: What the real CLI returned, minus the fields this adapter must not store.
    PRODUCTION_ENVELOPE = {
        "type": "result",
        "subtype": "error_max_turns",
        "is_error": True,
        "result": None,
        "num_turns": 60,
        "duration_ms": 321149,
        "total_cost_usd": 4.87,
        "session_id": "01m0qsf-synthetic",
        "usage": {"input_tokens": 1, "output_tokens": 2},
    }

    def test_the_failure_message_names_the_subtype(self):
        """**The regression.** An empty result must not erase the error word."""
        outcome = self.outcome(
            result=dict(self.PRODUCTION_ENVELOPE),
            run=adapter.WorkerRun(parsed=dict(self.PRODUCTION_ENVELOPE), returncode=1),
        )
        self.assertEqual(outcome.failure_code, "worker_reported_error")
        self.assertIn("error_max_turns", outcome.failure_message)
        self.assertNotEqual(
            outcome.failure_message,
            "the worker reported an error",
            "the generic sentence is exactly what this fix exists to remove",
        )

    def test_the_subtype_is_durable_evidence_not_only_prose(self):
        outcome = self.outcome(
            result=dict(self.PRODUCTION_ENVELOPE),
            run=adapter.WorkerRun(parsed=dict(self.PRODUCTION_ENVELOPE), returncode=1),
        )
        self.assertEqual(
            self.evidence(outcome).get("cli error subtype"), "error_max_turns"
        )

    def test_the_bounded_run_metadata_survives(self):
        outcome = self.outcome(
            result=dict(self.PRODUCTION_ENVELOPE),
            run=adapter.WorkerRun(parsed=dict(self.PRODUCTION_ENVELOPE), returncode=1),
        )
        found = self.evidence(outcome)
        self.assertEqual(found.get("cli turns used"), "60")
        self.assertEqual(found.get("cli duration"), "321149ms")
        self.assertEqual(found.get("cli cost"), "4.87 usd")
        self.assertEqual(found.get("cli is_error"), "true")

    def test_the_raw_envelope_is_not_persisted(self):
        """Bounded observability, not a copy of the provider's product."""
        outcome = self.outcome(
            result=dict(self.PRODUCTION_ENVELOPE),
            run=adapter.WorkerRun(parsed=dict(self.PRODUCTION_ENVELOPE), returncode=1),
        )
        blob = repr(outcome)
        self.assertNotIn("input_tokens", blob, "the usage blob must not be stored")
        self.assertNotIn("01m0qsf-synthetic", blob, "no session id is persisted")

    def test_still_a_failure(self):
        """Better diagnostics must never turn an error into a success."""
        outcome = self.outcome(
            result=dict(self.PRODUCTION_ENVELOPE),
            run=adapter.WorkerRun(parsed=dict(self.PRODUCTION_ENVELOPE), returncode=1),
        )
        self.assertEqual(outcome.requested_state, "failed")
        self.assertIsNone(outcome.final_result)


class ErrorEnvelopes(OutcomeHarness):
    def test_a_non_empty_result_is_still_preferred(self):
        """The worker's own words are more specific than any subtype sentence."""
        envelope = {
            "is_error": True,
            "subtype": "error_during_execution",
            "result": "I could not find the module",
        }
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertEqual(outcome.failure_message, "I could not find the module")
        self.assertEqual(
            self.evidence(outcome).get("cli error subtype"), "error_during_execution"
        )

    def test_an_unknown_subtype_is_named_verbatim(self):
        """A word this build does not recognise is still worth keeping."""
        envelope = {"is_error": True, "subtype": "error_brand_new", "result": None}
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertIn("error_brand_new", outcome.failure_message)

    def test_an_envelope_with_nothing_at_all_keeps_the_old_sentence(self):
        """Honest: there really was nothing to say."""
        envelope = {"is_error": True, "result": None}
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertEqual(outcome.failure_message, "the worker reported an error")

    def test_a_non_string_subtype_is_refused(self):
        envelope = {"is_error": True, "subtype": {"not": "a word"}, "result": None}
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertEqual(outcome.failure_message, "the worker reported an error")
        self.assertIsNone(self.evidence(outcome).get("cli error subtype"))

    def test_a_structured_metric_is_refused_rather_than_stringified(self):
        """A dict where a number belongs is a shape this record has no room for."""
        envelope = {
            "is_error": True,
            "result": None,
            "num_turns": {"weird": True},
            "duration_ms": ["also weird"],
        }
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        found = self.evidence(outcome)
        self.assertIsNone(found.get("cli turns used"))
        self.assertIsNone(found.get("cli duration"))

    def test_auth_classification_still_wins(self):
        """The specific, actionable failure is never displaced by the generic one.

        The marker text is the classifier's own vocabulary rather than a
        plausible-sounding phrase — see `claudeauth.session._LOGIN_MARKERS`.
        """
        envelope = {
            "is_error": True,
            "subtype": "error_during_execution",
            "result": "Not logged in. Please run /login",
        }
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertEqual(outcome.failure_code, "worker_auth_required")

    def test_an_expired_session_is_still_classified_before_the_subtype(self):
        envelope = {
            "is_error": True,
            "subtype": "error_max_turns",
            "result": "OAuth session expired",
        }
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=1)
        )
        self.assertEqual(outcome.failure_code, "worker_auth_required")
        self.assertNotIn("error_max_turns", outcome.failure_message or "")


class SuccessIsUnchanged(OutcomeHarness):
    def test_a_successful_envelope_still_completes(self):
        envelope = {"is_error": False, "result": "done"}
        outcome = self.outcome(
            result=envelope,
            check=_check(True),
            commit="abc123",
            run=adapter.WorkerRun(parsed=envelope, returncode=0),
        )
        self.assertEqual(outcome.requested_state, "completed")
        self.assertIsNone(outcome.failure_code)
        self.assertIn("done", outcome.final_result)

    def test_a_successful_run_also_records_its_exit_status(self):
        """Success is not inferred from parseable JSON; the status is kept too."""
        envelope = {"is_error": False, "result": "done"}
        outcome = self.outcome(
            result=envelope,
            check=_check(True),
            run=adapter.WorkerRun(parsed=envelope, returncode=0),
        )
        self.assertEqual(self.evidence(outcome).get("worker exit status"), "0")


class ProcessAndStderr(OutcomeHarness):
    def test_the_return_code_survives(self):
        envelope = {"is_error": True, "subtype": "error_max_turns", "result": None}
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=137)
        )
        self.assertEqual(self.evidence(outcome).get("worker exit status"), "137")

    def test_stderr_survives_a_parseable_stdout(self):
        """The discard this fixes: stderr used to exist only if JSON failed."""
        envelope = {"is_error": True, "subtype": "error_max_turns", "result": None}
        excerpt, size = adapter._stderr_excerpt("something went wrong on stderr")
        outcome = self.outcome(
            result=envelope,
            run=adapter.WorkerRun(
                parsed=envelope,
                returncode=1,
                stderr_excerpt=excerpt,
                stderr_chars=size,
            ),
        )
        details = "\n".join(event.detail or "" for event in outcome.events)
        self.assertIn("something went wrong on stderr", details)
        self.assertEqual(self.evidence(outcome).get("worker stderr"), "30 chars")

    def test_absent_stderr_says_so(self):
        envelope = {"is_error": False, "result": "fine"}
        outcome = self.outcome(
            result=envelope, run=adapter.WorkerRun(parsed=envelope, returncode=0)
        )
        self.assertEqual(self.evidence(outcome).get("worker stderr"), "none")

    def test_oversized_stderr_is_hard_bounded(self):
        excerpt, size = adapter._stderr_excerpt("x" * 40000)
        self.assertEqual(size, 40000)
        self.assertLessEqual(len(excerpt), adapter.MAX_STDERR_CHARS)

    def test_the_kept_excerpt_is_the_tail(self):
        """A process explains itself on the way out."""
        excerpt, _ = adapter._stderr_excerpt("HEAD" + ("x" * 40000) + "TAIL")
        self.assertIn("TAIL", excerpt)
        self.assertNotIn("HEAD", excerpt)

    def test_a_credential_shaped_string_is_scrubbed(self):
        excerpt, _ = adapter._stderr_excerpt(
            "authorization failed for sk-ant-abcdefghijklmnopqrstuvwxyz012345"
        )
        self.assertNotIn("sk-ant-", excerpt)
        self.assertIn("[redacted]", excerpt)

    def test_scrubbing_happens_before_truncation(self):
        """So a secret cannot survive as a fragment the pattern stops matching."""
        secret = "sk-ant-" + ("a" * 60)
        excerpt, _ = adapter._stderr_excerpt(("y" * 400) + secret)
        self.assertNotIn("sk-ant-", excerpt)

    def test_evidence_stays_within_the_core_bound(self):
        """Task Core keeps 8 rows per event; the trim must be ours, not a drop."""
        envelope = {
            "is_error": True,
            "subtype": "error_max_turns",
            "result": None,
            "num_turns": 60,
            "duration_ms": 1,
            "total_cost_usd": 1.0,
        }
        event = adapter._diagnostic_event(
            adapter.WorkerRun(parsed=envelope, returncode=1, stderr_chars=5)
        )
        self.assertLessEqual(len(event.evidence), 8)


class FailurePathsBeforeAnEnvelope(OutcomeHarness):
    def test_an_invalid_envelope_still_reports_itself(self):
        outcome = self.outcome(
            failure=("worker_envelope_invalid", "nothing readable"),
            run=adapter.WorkerRun(
                failure=("worker_envelope_invalid", "nothing readable"), returncode=2
            ),
        )
        self.assertEqual(outcome.failure_code, "worker_envelope_invalid")
        self.assertEqual(outcome.requested_state, "failed")

    def test_a_pre_envelope_failure_still_records_the_exit_status(self):
        outcome = self.outcome(
            failure=("worker_envelope_invalid", "nothing readable"),
            run=adapter.WorkerRun(
                failure=("worker_envelope_invalid", "nothing readable"), returncode=2
            ),
        )
        self.assertEqual(self.evidence(outcome).get("worker exit status"), "2")

    def test_a_launch_failure_has_no_exit_status_to_invent(self):
        outcome = self.outcome(
            failure=("worker_launch_failed", "no such file"),
            run=adapter.WorkerRun(failure=("worker_launch_failed", "no such file")),
        )
        self.assertIsNone(self.evidence(outcome).get("worker exit status"))

    def test_cancellation_is_still_cancellation(self):
        outcome = self.outcome(
            failure=("worker_cancelled", "the worker was cancelled"),
            run=adapter.WorkerRun(
                failure=("worker_cancelled", "the worker was cancelled"), returncode=-15
            ),
        )
        self.assertEqual(outcome.requested_state, "cancelled")

    def test_an_outcome_without_run_metadata_still_works(self):
        """`run` is optional, so an older caller cannot crash the reporter."""
        envelope = {"is_error": False, "result": "fine"}
        outcome = self.outcome(result=envelope)
        self.assertEqual(outcome.requested_state, "completed")


class CheckEvidenceSurvivesAWorkerError(OutcomeHarness):
    """The second half of the fix, and the more expensive loss of the two.

    In the real run the host-owned check ran for 212 seconds *after* the CLI
    returned its error, and every word of what it observed was dropped because
    the ``is_error`` branch returned first.
    """

    ENVELOPE = {"is_error": True, "subtype": "error_max_turns", "result": None}

    def test_a_passing_check_is_recorded_even_though_the_worker_errored(self):
        outcome = self.outcome(
            result=dict(self.ENVELOPE),
            check=_check(True),
            run=adapter.WorkerRun(parsed=dict(self.ENVELOPE), returncode=1),
        )
        self.assertIn("python-unittest-quiet", self.texts(outcome))
        self.assertIn("exited 0", self.texts(outcome))

    def test_a_failing_check_is_recorded_even_though_the_worker_errored(self):
        outcome = self.outcome(
            result=dict(self.ENVELOPE),
            check=_check(False),
            run=adapter.WorkerRun(parsed=dict(self.ENVELOPE), returncode=1),
        )
        self.assertIn("did not exit 0", self.texts(outcome))

    def test_both_facts_are_visible_and_no_success_is_inferred(self):
        outcome = self.outcome(
            result=dict(self.ENVELOPE),
            check=_check(False),
            run=adapter.WorkerRun(parsed=dict(self.ENVELOPE), returncode=1),
        )
        self.assertEqual(outcome.requested_state, "failed")
        self.assertIn("error_max_turns", outcome.failure_message)
        self.assertIn("did not exit 0", self.texts(outcome))

    def test_the_worktree_observation_survives_too(self):
        outcome = self.outcome(
            result=dict(self.ENVELOPE),
            check=_check(True),
            run=adapter.WorkerRun(parsed=dict(self.ENVELOPE), returncode=1),
        )
        self.assertIn(
            "cofferdam/worker/task_synthetic",
            self.texts(outcome),
            "Cofferdam's own Git observation must not vanish with the worker",
        )


class ContainmentIsUnchanged(unittest.TestCase):
    """This PR is observability only. The profile must be exactly as it was."""

    def test_no_session_persistence_was_added(self):
        from cofferdam.workstation.tasks.adapters.claude_code_worker import cli

        argv = cli.build_interior_argv(
            interior_cli="/opt/cli/claude", interior_worktree="/work"
        )
        self.assertIn("--no-session-persistence", argv)
        for flag in ("--resume", "--continue", "--fork-session"):
            self.assertNotIn(flag, argv)

    def test_the_output_format_is_still_the_single_json_envelope(self):
        from cofferdam.workstation.tasks.adapters.claude_code_worker import cli

        argv = cli.build_interior_argv(
            interior_cli="/opt/cli/claude", interior_worktree="/work"
        )
        self.assertIn("json", argv)
        self.assertNotIn("stream-json", argv)

    def test_no_command_tool_was_granted(self):
        from cofferdam.workstation.tasks.adapters.claude_code_worker import cli

        self.assertNotIn("Bash", cli.PROFILE_TOOLS)
        self.assertIn("Bash", cli.DENIED_TOOLS)

    def test_no_forbidden_flag_appeared(self):
        from cofferdam.workstation.tasks.adapters.claude_code_worker import cli

        argv = cli.build_interior_argv(
            interior_cli="/opt/cli/claude", interior_worktree="/work"
        )
        for flag in cli.FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
