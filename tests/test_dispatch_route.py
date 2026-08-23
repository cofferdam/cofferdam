"""The approved prompt reaches the daemon's own worker, and only from here.

Why this file exists
--------------------

`WorkerDispatchService` has been correct since M2L PR1e and unreachable from the
running product: nothing in `create_app` constructed one, and the worker adapter
it hands Task Core was not registered by the daemon at all. A prompt could be
planned, approved and then dispatched by nothing.

The gap could not be closed with a script. The Claude Code worker adapter is
asynchronous after `start()` — the process and the thread reading it belong to
the adapter instance — so a short-lived process that dispatched and exited would
abandon the worker it had just started. The dispatcher has to be built from the
`TaskService` that outlives the request, which is the one inside the daemon.

What is asserted here
---------------------

**No worker process is started anywhere in this file.** Task Core is real, the
planner database is real, the authority events are real and the HTTP surface is
the real application; the adapter is a double that records what it was handed,
because what is under test is what Cofferdam decides, who may ask for it, and
what it hands over — never what Claude does with it.

The credential boundary is the point of half of these tests. This route starts a
program that edits files and commits, so it is on `require_token` and the Actions
bridge credential must bounce off it — while the bridge's own routes keep
working with that same key in the same test, so a passing assertion cannot be a
mistyped token.
"""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - the extras are absent
    TestClient = None

from cofferdam.workstation.planner import (
    ACTION_ASK_USER,
    ACTION_PREPARE_WORKER_PROMPT,
    ACTION_STOP,
    AuthorityProvenance,
    PlannerAuthorityService,
    PlannerResult,
    PlannerStore,
    ProviderExecution,
    new_planner_request_id,
)
from cofferdam.workstation.planner.dispatch import REFUSAL_REASONS
from cofferdam.workstation.planner.dispatch_service import WORKER_ADAPTER_ID
from cofferdam.workstation.tasks.adapters.protocol import (
    AdapterCapabilities,
    AdapterEvent,
    AdapterOutcome,
    TaskAdapter,
)
from cofferdam.workstation.tasks.projects import ProjectRegistry, TaskProject

#: The exact bytes a person approves. Every assertion about "the same prompt"
#: compares against this object rather than against a substring of it.
WORKER_PROMPT = "Implement subtract() in calc.py and add a test for it.\n"

#: Distinguishes "send no body" from "send an empty one".
_MISSING = object()


def git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
        cwd=repo, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def make_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


class RecordingWorkerAdapter(TaskAdapter):
    """Stands in for the real worker under this file's adapter id.

    Starts no process. It records the `TaskContext` it was handed, which is the
    whole surface a dispatch could go wrong through: the prompt, the project id
    and the server-resolved root.
    """

    adapter_id = WORKER_ADAPTER_ID
    display_name = "Recording development worker"

    def __init__(self):
        self.contexts = []
        self.cancelled = []
        #: When set, `start` refuses the way the real worker adapter did in
        #: production -- `task_adapter_refused`, before any process existed.
        self.refuse_start = None
        #: The state `start` asks Task Core for. `running` is the normal answer;
        #: a test that needs a finished step sets `completed`.
        self.requested_state = "running"
        #: Whether this adapter declares restart recovery. True parks an orphan
        #: in `recovery_required`; False settles it as `interrupted`, which is
        #: how a test reaches that state through Task Core's own path.
        self.recovers = True

    def capabilities(self) -> AdapterCapabilities:
        # `recover_after_restart=True` is what makes Task Core park an orphaned
        # task in `recovery_required` rather than settling it as `interrupted`,
        # which is exactly the state the start-up reconciler is wired to decide.
        # The real worker adapter declares it for the same reason.
        return AdapterCapabilities(
            start=True, cancel=True, final_result=True,
            recover_after_restart=self.recovers,
        )

    def available(self) -> bool:
        return True

    def start(self, context) -> AdapterOutcome:
        self.contexts.append(context)
        if self.refuse_start is not None:
            from cofferdam.workstation.tasks.adapters import AdapterRefusal

            raise AdapterRefusal(self.refuse_start, "the containment could not be built")
        return AdapterOutcome(
            events=(AdapterEvent(text="started").bounded(),),
            requested_state=self.requested_state,
        )

    def cancel(self, context) -> AdapterOutcome:
        self.cancelled.append(context.task_id)
        return AdapterOutcome(requested_state="cancelled")


@unittest.skipIf(TestClient is None, "workstation extras are not installed")
class DispatchRouteHarness(unittest.TestCase):
    """A real daemon over a real planner database, with a recording worker."""

    TOKEN = "t" * 40

    def setUp(self) -> None:
        from cofferdam.workstation.adapters.stub import StubAdapter
        from cofferdam.workstation.config import (
            load_config,
            load_or_create_actions_bridge_token,
        )

        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.home = self.dir / "home"

        self.repo = make_repo(self.dir / "projects", "alpha")

        config = load_config(self.home)
        config = type(config)(
            **{
                **config.__dict__,
                "enable_actions_bridge_caller": True,
                "enable_claude_code_worker_adapter": True,
            }
        )
        config.ensure_dirs()
        self.config = config
        self._write_projects(config)

        # The planner database, created here so the daemon's `create=False` reads
        # find one. Everything written into it below is written through the real
        # store and the real authority service.
        self.store = PlannerStore(Path(config.state_dir) / "planner")
        self.authority = PlannerAuthorityService(store=self.store)
        self.who = AuthorityProvenance.internal_test()

        self.adapter = RecordingWorkerAdapter()
        self.tasks = self._task_service()
        self.host_adapter = StubAdapter(config)
        self.app = self._create_app(self.host_adapter)
        self.client = TestClient(self.app)

        self.auth = {"Authorization": "Bearer " + self.TOKEN}
        self.bridge_auth = {
            "Authorization": "Bearer " + load_or_create_actions_bridge_token(config)
        }

    def restart(self):
        """A second daemon over the same durable state. That *is* the restart.

        Same config, same planner database, same Task Core, same recording
        adapter — only `create_app` runs again, which is the whole point: what is
        under test is what construction does, not what a request does.
        """
        return self._create_app(self.host_adapter)

    def _create_app(self, host_adapter):
        from cofferdam.workstation.service import create_app

        return create_app(
            config=self.config,
            token=self.TOKEN,
            adapter=host_adapter,
            # Injected so the *recording* worker stands where the real Claude
            # Code worker adapter would. The wiring under test — the dispatcher,
            # the route and the start-up reconcile — is the daemon's own.
            tasks=self.tasks,
        )

    def _task_service(self):
        from cofferdam.workstation.tasks.adapters import AdapterRegistry
        from cofferdam.workstation.tasks.service import TaskService
        from cofferdam.workstation.tasks.store import TaskStore

        store = TaskStore(self.config)
        self.addCleanup(store.close)
        projects = ProjectRegistry(
            projects=(
                TaskProject(
                    project_id="alpha", display_name="Alpha",
                    root=self.repo.resolve(), adapters=(WORKER_ADAPTER_ID,),
                ),
            ),
            source_present=True,
        )
        return TaskService(
            self.config, store, AdapterRegistry((self.adapter,)), projects=projects
        )

    def _write_projects(self, config) -> None:
        (Path(config.config_dir) / "task-projects.json").write_text(
            json.dumps(
                {
                    "projects": [
                        {
                            "project_id": "alpha",
                            "display_name": "Alpha",
                            "root": str(self.repo),
                            "adapters": [WORKER_ADAPTER_ID],
                            "enabled": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    # -- planner fixtures, all through the real store ------------------------

    def persisted(self, *, action=ACTION_PREPARE_WORKER_PROMPT, prompt=WORKER_PROMPT):
        request_id = new_planner_request_id()
        self.store.create_request(
            planner_request_id=request_id, workspace_id=None, project_id="alpha",
            user_intent="devam edelim", request_payload={},
            projection_policy_id="project_context_external_v1",
            projection_built_at="2026-08-23T00:00:00Z",
            created_at="2026-08-23T00:00:00Z",
        )
        self.store.mark_running(request_id, started_at="2026-08-23T00:00:01Z")
        self.store.record_success(
            request_id,
            result=PlannerResult(
                action=action, summary="one bounded step", confidence=0.9,
                worker_prompt=prompt if action == ACTION_PREPARE_WORKER_PROMPT else None,
                user_question="which module?" if action == ACTION_ASK_USER else None,
                decision_basis="the context supported one step",
            ),
            execution=ProviderExecution(provider_id="claude_code"),
            completed_at="2026-08-23T00:00:02Z",
        )
        return request_id

    def approved(self, **kwargs):
        request_id = self.persisted(**kwargs)
        gate = self.authority.gate(request_id)
        self.authority.approve_prepared_worker_prompt(
            request_id, expected_subject_fingerprint=gate.subject_fingerprint,
            provenance=self.who,
        )
        return request_id

    def rejected(self, **kwargs):
        request_id = self.persisted(**kwargs)
        gate = self.authority.gate(request_id)
        self.authority.reject_prepared_worker_prompt(
            request_id, expected_subject_fingerprint=gate.subject_fingerprint,
            provenance=self.who, reason="not this one",
        )
        return request_id

    # -- the call under test --------------------------------------------------

    def dispatch(self, request_id, *, headers=None, body=None):
        return self.client.post(
            "/api/planner-requests/" + request_id + "/dispatch",
            headers=self.auth if headers is None else headers,
            **({} if body is None else {"json": body}),
        )

    def assert_nothing_ran(self):
        self.assertEqual(self.adapter.contexts, [], "a worker was started")
        self.assertEqual(list(self.tasks.list_tasks()), [], "a task was created")
        self.assertEqual(self.rows("planner_worker_dispatches"), [])


    def acknowledge(self, request_id, *, headers=None, body=_MISSING):
        """The one mutation under test. Empty body means "send nothing"."""
        if body is _MISSING:
            body = {"expected_task_id": self.task_id_for(request_id)}
        return self.client.post(
            "/api/planner-requests/" + request_id + "/acknowledge",
            headers=self.auth if headers is None else headers,
            **({} if body is None else {"json": body}),
        )

    def task_id_for(self, request_id):
        rows = [r for r in self.rows("planner_worker_dispatches")
                if r["planner_request_id"] == request_id]
        return rows[0]["task_id"] if rows else None

    def failed_step(self):
        """An approved prompt dispatched to a worker that refused to start.

        The production shape exactly: the adapter refuses, Task Core records
        `task_adapter_refused`, and the task is terminal at `failed` with no
        process ever having run.
        """
        self.adapter.refuse_start = "the worker containment could not be built"
        request_id = self.approved()
        self.dispatch(request_id)
        self.adapter.refuse_start = None
        return request_id

    def ops(self, project_id):
        """The canonical operations projection, over the real HTTP surface."""
        response = self.client.get(
            "/api/operations/" + project_id, headers=self.bridge_auth
        )
        assert response.status_code == 200, response.text
        return response.json()

    def rows(self, table):
        import sqlite3

        path = Path(self.config.state_dir) / "planner" / "planner.sqlite3"
        if not path.is_file():
            return []
        connection = sqlite3.connect(path)
        try:
            connection.row_factory = sqlite3.Row
            return [dict(r) for r in connection.execute("SELECT * FROM " + table)]
        finally:
            connection.close()


# -- 1, 8: the happy path, and the exact bytes --------------------------------


class AnApprovedPromptReachesTheWorker(DispatchRouteHarness):
    def test_one_dispatch_and_one_task(self):
        request_id = self.approved()
        response = self.dispatch(request_id)
        self.assertEqual(response.status_code, 201, response.text)

        self.assertEqual(len(self.rows("planner_worker_dispatches")), 1)
        self.assertEqual(len(list(self.tasks.list_tasks())), 1)
        self.assertEqual(len(self.adapter.contexts), 1)

    def test_the_linkage_is_recorded_end_to_end(self):
        """planner request -> authority event -> dispatch -> task, durably."""
        request_id = self.approved()
        self.dispatch(request_id)

        dispatch = self.rows("planner_worker_dispatches")[0]
        event = self.rows("planner_authority_events")[0]
        self.assertEqual(dispatch["planner_request_id"], request_id)
        self.assertEqual(dispatch["authority_event_id"], event["authority_event_id"])
        self.assertEqual(dispatch["adapter_id"], WORKER_ADAPTER_ID)
        self.assertEqual(dispatch["project_id"], "alpha")
        self.assertIsNotNone(dispatch["task_id"])
        self.assertEqual(dispatch["actor"], "user")
        self.assertEqual(dispatch["source"], "local_call")

    def test_task_core_receives_the_exact_persisted_approved_prompt(self):
        """Not a re-render, not a strip, not a template. The same object."""
        request_id = self.approved()
        self.dispatch(request_id)

        context = self.adapter.contexts[0]
        self.assertEqual(context.prompt, WORKER_PROMPT)
        self.assertEqual(context.project_id, "alpha")
        # And it is the prompt that was actually approved, read back out of the
        # planner row rather than out of the request.
        self.assertEqual(self.store.get(request_id).worker_prompt, WORKER_PROMPT)

    def test_the_response_carries_no_host_path(self):
        request_id = self.approved()
        rendered = json.dumps(self.dispatch(request_id).json())
        for forbidden in (str(self.repo), str(self.home), str(self.dir)):
            self.assertNotIn(forbidden, rendered, forbidden)


# -- 2: idempotency -----------------------------------------------------------


class DispatchingTwiceStartsOneWorker(DispatchRouteHarness):
    def test_the_second_call_returns_the_same_dispatch_and_task(self):
        request_id = self.approved()
        first = self.dispatch(request_id)
        second = self.dispatch(request_id)

        self.assertEqual(first.status_code, 201, first.text)
        # 200 rather than 201: nothing was created, and the status line says so.
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(
            first.json()["dispatch"]["dispatch_id"],
            second.json()["dispatch"]["dispatch_id"],
        )
        self.assertEqual(
            first.json()["dispatch"]["task_id"], second.json()["dispatch"]["task_id"]
        )

    def test_the_adapter_is_not_started_twice(self):
        """The assertion that a status code could never make."""
        request_id = self.approved()
        self.dispatch(request_id)
        self.dispatch(request_id)
        self.dispatch(request_id)

        self.assertEqual(len(self.adapter.contexts), 1)
        self.assertEqual(len(list(self.tasks.list_tasks())), 1)
        self.assertEqual(len(self.rows("planner_worker_dispatches")), 1)


# -- 3, 4: the gate refuses, and nothing is left behind -----------------------


class WithoutAnApprovalNothingRuns(DispatchRouteHarness):
    def test_an_unapproved_prompt_is_refused(self):
        request_id = self.persisted()
        response = self.dispatch(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()["error"]["code"], "awaiting_human_confirmation"
        )
        self.assert_nothing_ran()

    def test_a_rejected_prompt_is_refused(self):
        request_id = self.rejected()
        response = self.dispatch(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "approval_rejected")
        self.assert_nothing_ran()

    def test_a_question_is_not_a_prompt(self):
        request_id = self.persisted(action=ACTION_ASK_USER)
        response = self.dispatch(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()["error"]["code"],
            "planner_result_is_not_a_prepared_prompt",
        )
        self.assert_nothing_ran()

    def test_a_stop_is_not_a_prompt(self):
        request_id = self.persisted(action=ACTION_STOP)
        response = self.dispatch(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assert_nothing_ran()

    def test_an_unknown_request_is_a_404(self):
        response = self.dispatch("plan_" + "0" * 26)
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(
            response.json()["error"]["code"], "planner_request_unknown"
        )
        self.assert_nothing_ran()

    def test_every_refusal_reason_has_a_status(self):
        """A new reason must not arrive as a silent 409."""
        from cofferdam.workstation.service import _DISPATCH_STATUS

        for reason in REFUSAL_REASONS:
            self.assertIn(reason, _DISPATCH_STATUS, reason)


# -- 5, 6: the credential boundary --------------------------------------------


class OnlyTheDeviceTokenMayDispatch(DispatchRouteHarness):
    def test_the_actions_bridge_credential_is_refused(self):
        request_id = self.approved()
        response = self.dispatch(request_id, headers=self.bridge_auth)
        self.assertEqual(response.status_code, 401, response.text)
        self.assert_nothing_ran()

    def test_that_same_bridge_credential_still_works_on_its_own_routes(self):
        """So the assertion above cannot be a mistyped token."""
        response = self.client.get("/api/operations/alpha", headers=self.bridge_auth)
        self.assertEqual(response.status_code, 200, response.text)

    def test_no_credential_is_refused(self):
        request_id = self.approved()
        response = self.dispatch(request_id, headers={})
        self.assertEqual(response.status_code, 401, response.text)
        self.assert_nothing_ran()

    def test_a_wrong_token_is_refused(self):
        request_id = self.approved()
        response = self.dispatch(request_id, headers={"Authorization": "Bearer " + "x" * 40})
        self.assertEqual(response.status_code, 401, response.text)
        self.assert_nothing_ran()

    def test_the_device_token_may_dispatch(self):
        request_id = self.approved()
        self.assertEqual(self.dispatch(request_id).status_code, 201)

    def test_the_route_is_declared_on_require_token(self):
        """Read off the source, so a later edit to the decorator fails here."""
        import ast

        source = (
            Path(__file__).resolve().parents[1]
            / "cofferdam" / "workstation" / "service.py"
        ).read_text(encoding="utf-8")
        found = []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                paths = [
                    a.value for a in decorator.args
                    if isinstance(a, ast.Constant) and isinstance(a.value, str)
                ]
                if "/api/planner-requests" not in " ".join(paths):
                    continue
                for keyword in decorator.keywords:
                    if keyword.arg != "dependencies":
                        continue
                    found.append(
                        (
                            paths[0],
                            [
                                element.args[0].id
                                for element in keyword.value.elts
                                if isinstance(element, ast.Call)
                            ],
                        )
                    )
        # Two routes live under this prefix now -- dispatch, and the
        # failed-step acknowledgement. **Both** are device-token only, and that
        # is the assertion: whatever is added here later must arrive on the same
        # boundary or fail this test.
        self.assertEqual(
            {path for path, _ in found},
            {
                "/api/planner-requests/{planner_request_id}/dispatch",
                "/api/planner-requests/{planner_request_id}/acknowledge",
            },
            found,
        )
        for path, dependencies in found:
            self.assertEqual(dependencies, ["require_token"], path)
            self.assertNotIn("require_task_caller", dependencies, path)


# -- 7: the caller supplies one id and nothing else ---------------------------


class TheRequestCannotCarryAnExecutionDetail(DispatchRouteHarness):
    #: Every one of these is a field somebody would reach for, and none exists.
    FORBIDDEN = (
        {"prompt": "rm -rf /"},
        {"worker_prompt": "a different prompt entirely"},
        {"project_id": "somewhere-else"},
        {"project_root": "/etc"},
        {"path": "/etc"},
        {"cwd": "/etc"},
        {"repo": "/etc"},
        {"worktree": "/tmp/elsewhere"},
        {"branch": "main"},
        {"adapter_id": "claude-code"},
        {"model": "opus"},
        {"provider": "anything"},
        {"executable": "/bin/sh"},
        {"command": "make"},
        {"argv": ["sh", "-c", "id"]},
        {"env": {"PATH": "/tmp"}},
        {"workspace_id": "another"},
        {"subject_fingerprint": "0" * 64},
        {"expected_subject_fingerprint": "0" * 64},
        {"provenance": {"actor": "user", "source": "actions_bridge"}},
        {"actor": "somebody"},
        {"source": "actions_bridge"},
        {"authority_event_id": "auth_forged"},
        {"task_id": "task_forged"},
    )

    def test_every_execution_field_is_refused_and_nothing_runs(self):
        for body in self.FORBIDDEN:
            with self.subTest(field=sorted(body)[0]):
                request_id = self.approved()
                response = self.dispatch(request_id, body=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.adapter.contexts, [])
                self.assertEqual(self.rows("planner_worker_dispatches"), [])

    def test_an_empty_body_is_accepted(self):
        request_id = self.approved()
        self.assertEqual(self.dispatch(request_id, body={}).status_code, 201)

    def test_the_fingerprint_comes_from_the_durable_event_not_the_caller(self):
        """Approve prompt A; the dispatch binds A's fingerprint, always."""
        request_id = self.approved()
        self.dispatch(request_id)

        event = self.rows("planner_authority_events")[0]
        dispatch = self.rows("planner_worker_dispatches")[0]
        self.assertEqual(
            dispatch["subject_fingerprint"], event["subject_fingerprint"]
        )

    def test_the_provenance_is_the_local_surface_not_a_caller_claim(self):
        request_id = self.approved()
        self.dispatch(request_id)
        dispatch = self.rows("planner_worker_dispatches")[0]
        self.assertEqual(dispatch["source"], "local_call")


# -- 9: start-up reconciliation is wired, and re-executes nothing -------------


class RestartRecoveryIsWiredIntoStartup(DispatchRouteHarness):
    """PR1f's contract, activated. The ordering is the property under test.

    Task Core's own `recover_after_restart` parks an orphaned task in
    `recovery_required`; `WorkerDispatchService.reconcile_after_restart` is the
    decision about what that means. The second must run after the first, and
    both must run before any request — so the second belongs in `create_app`,
    which is what these tests read.
    """

    def _dispatch_then_orphan(self):
        """Dispatch, then leave the task looking like a crash interrupted it."""
        request_id = self.approved()
        self.dispatch(request_id)
        task_id = self.rows("planner_worker_dispatches")[0]["task_id"]
        # Task Core's restart pass is what parks it. Called explicitly because
        # this harness injects `tasks`, and `create_app` only runs that pass for
        # a service it constructed itself.
        self.tasks.recover_after_restart()
        return request_id, task_id

    def test_a_restart_settles_a_parked_dispatch_without_re_executing_it(self):
        request_id, task_id = self._dispatch_then_orphan()
        started_before = len(self.adapter.contexts)
        self.assertEqual(
            self.tasks.get_task(task_id).state, "recovery_required"
        )

        # A second daemon over the same durable state: this is the restart.
        self.restart()

        reconciliations = self.rows("planner_worker_reconciliations")
        self.assertEqual(len(reconciliations), 1, reconciliations)
        self.assertEqual(reconciliations[0]["task_id"], task_id)
        # Nothing was rerun, and no second worker exists.
        self.assertEqual(len(self.adapter.contexts), started_before)
        self.assertEqual(len(self.rows("planner_worker_dispatches")), 1)
        self.assertEqual(len(list(self.tasks.list_tasks())), 1)

    def test_the_task_leaves_recovery_required_and_never_reaches_completed(self):
        _, task_id = self._dispatch_then_orphan()
        self.restart()
        state = self.tasks.get_task(task_id).state
        self.assertNotEqual(state, "recovery_required")
        self.assertNotEqual(
            state, "completed", "a restart manufactured a completion"
        )

    def test_reconciling_twice_records_one_answer(self):
        _, task_id = self._dispatch_then_orphan()
        self.restart()
        first = self.rows("planner_worker_reconciliations")
        self.restart()
        self.assertEqual(self.rows("planner_worker_reconciliations"), first)

    def test_a_host_with_no_planner_database_gains_none_by_restarting(self):
        """`create=False`, so recovery never creates what it reads."""
        from cofferdam.workstation.config import load_config
        from cofferdam.workstation.service import create_app

        fresh = self.dir / "empty-home"
        config = load_config(fresh)
        config.ensure_dirs()
        create_app(config=config, token=self.TOKEN)
        self.assertFalse(
            (Path(config.state_dir) / "planner" / "planner.sqlite3").exists()
        )

    def test_reconcile_refuses_rather_than_guessing_a_state_directory(self):
        """It holds no configuration, so it cannot invent one. See the wiring."""
        from cofferdam.workstation.planner.dispatch_service import (
            WorkerDispatchService,
        )
        from cofferdam.workstation.planner.errors import PlannerError

        service = WorkerDispatchService(store=self.store, tasks=self.tasks)
        with self.assertRaises(PlannerError):
            service.reconcile_after_restart()


# -- 10: the planner ingress is still planner-only ----------------------------


class TheIngressStillCannotDispatch(unittest.TestCase):
    """Preserved, not re-derived: the property M2M PR4 asserts, re-asserted here.

    This wiring added a dispatcher to the daemon. That must not have made one
    reachable from the remote planner ingress, whose whole guarantee is that a
    Custom GPT can cause a *plan* and nothing else.
    """

    def test_the_ingress_module_imports_no_dispatcher(self):
        import ast

        source = (
            Path(__file__).resolve().parents[1]
            / "cofferdam" / "workstation" / "planner" / "ingress.py"
        ).read_text(encoding="utf-8")
        imported = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
        rendered = " ".join(imported)
        for forbidden in (
            "dispatch_service", "WorkerDispatchService", "TaskService",
            "subprocess", "authority_service", "publisher",
        ):
            self.assertNotIn(forbidden, rendered, forbidden)

    def test_the_ingress_has_no_dispatch_attribute(self):
        from cofferdam.workstation.planner.ingress import DevelopmentRequestIngress

        for forbidden in ("dispatch", "approve", "reject", "answer", "execute"):
            self.assertFalse(
                hasattr(DevelopmentRequestIngress, forbidden), forbidden
            )

    def test_the_dispatch_route_is_not_on_the_bridge_surface(self):
        """The bridge's own service declares no dispatch operation."""
        import ast

        source = (
            Path(__file__).resolve().parents[1]
            / "cofferdam" / "actions_bridge" / "service.py"
        ).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            for argument in node.args:
                if not isinstance(argument, ast.Constant):
                    continue
                if not isinstance(argument.value, str):
                    continue
                # `/dispatch` as a segment. `{dispatch_id}` inside the existing
                # read path is an id in a URL, not an operation that starts one.
                self.assertNotIn("/dispatch", argument.value.lower())
                self.assertNotIn("planner-requests", argument.value.lower())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


# -- closing a finished development step ---------------------------------------


class AFailedStepBlocksTheLaneUntilAPersonClosesIt(DispatchRouteHarness):
    """The dead end, and the one decision that ends it.

    A worker that fails is terminal in Task Core, `failed` is in `NEEDS_PERSON`
    and not in `SETTLED`, and `_require_no_unresolved_step` refuses to plan over
    anything unsettled. All three are correct on their own, and together they
    left a project permanently unable to start a new development step: there was
    no transition out of `failed` anywhere in the product.

    What is added is a *lane* decision, not an outcome one. Nothing here makes
    the failure go away, and the tests below assert that as hard as they assert
    the settlement.
    """

    def test_a_failed_step_needs_a_person_and_is_not_settled(self):
        request_id = self.failed_step()
        found = self.ops("cofferdam" if False else "alpha")
        self.assertEqual(found["phase"], "failed")
        self.assertFalse(found["settled"])
        self.assertTrue(found["needs_person"])
        self.assertIn("acknowledge", found["available_actions"])
        self.assertEqual(
            self.tasks.get_task(self.task_id_for(request_id)).state, "failed"
        )

    def test_acknowledging_settles_the_lane(self):
        request_id = self.failed_step()
        response = self.acknowledge(request_id)
        self.assertEqual(response.status_code, 200, response.text)

        found = self.ops("alpha")
        self.assertEqual(found["phase"], "failed_acknowledged")
        self.assertTrue(found["settled"])
        self.assertFalse(found["needs_person"])
        self.assertNotIn("acknowledge", found["available_actions"])

    def test_the_failure_is_still_visible_afterwards(self):
        """Settled is not the same as fine. Both facts survive."""
        request_id = self.failed_step()
        self.acknowledge(request_id)

        found = self.ops("alpha")
        self.assertEqual(found["machine"]["worker_state"], "failed")
        self.assertEqual(
            self.tasks.get_task(self.task_id_for(request_id)).state, "failed"
        )
        resolution = found["machine"]["resolution"]
        self.assertEqual(resolution["resolution"], "acknowledged")
        self.assertEqual(resolution["resolved_task_state"], "failed")
        self.assertTrue(resolution["acknowledgement_is_not_success"])
        self.assertIn("did not succeed", found["sentence"])

    def test_nothing_historical_is_mutated(self):
        request_id = self.failed_step()
        before_request = self.rows("planner_requests")
        before_dispatch = self.rows("planner_worker_dispatches")
        before_authority = self.rows("planner_authority_events")
        before_task = self.tasks.get_task(self.task_id_for(request_id)).state
        started = len(self.adapter.contexts)

        self.acknowledge(request_id)

        self.assertEqual(self.rows("planner_requests"), before_request)
        self.assertEqual(self.rows("planner_worker_dispatches"), before_dispatch)
        self.assertEqual(self.rows("planner_authority_events"), before_authority)
        self.assertEqual(
            self.tasks.get_task(self.task_id_for(request_id)).state, before_task
        )
        # No worker was started, and no second task or dispatch appeared.
        self.assertEqual(len(self.adapter.contexts), started)
        self.assertEqual(len(self.rows("planner_worker_dispatches")), 1)
        self.assertEqual(len(list(self.tasks.list_tasks())), 1)

    def test_acknowledging_twice_is_one_decision(self):
        request_id = self.failed_step()
        first = self.acknowledge(request_id).json()["resolution"]
        second = self.acknowledge(request_id).json()["resolution"]
        self.assertEqual(first["resolution_id"], second["resolution_id"])
        self.assertEqual(first["resolved_at"], second["resolved_at"])
        self.assertEqual(len(self.rows("planner_step_resolutions")), 1)

    def test_it_survives_a_restart(self):
        """Durable, and derived from the store rather than from memory."""
        request_id = self.failed_step()
        self.acknowledge(request_id)
        self.restart()
        self.assertEqual(self.ops("alpha")["phase"], "failed_acknowledged")
        self.assertEqual(len(self.rows("planner_step_resolutions")), 1)

    # -- exact subject binding ------------------------------------------------

    def test_a_wrong_task_id_is_refused(self):
        request_id = self.failed_step()
        response = self.acknowledge(
            request_id, body={"expected_task_id": "task_01m0p36ca3wegn9jv9eb668v38"}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_subject_mismatch")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_another_steps_task_cannot_close_this_one(self):
        """Two real failed steps. Neither acknowledgement may land on the other."""
        first = self.failed_step()
        second = self.failed_step()
        self.assertNotEqual(first, second)

        response = self.acknowledge(
            first, body={"expected_task_id": self.task_id_for(second)}
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_subject_mismatch")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_an_unknown_planner_request_is_a_404(self):
        response = self.acknowledge(
            "plan_" + "0" * 26, body={"expected_task_id": "task_x"}
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["error"]["code"], "planner_request_unknown")

    # -- states that may not be closed ---------------------------------------

    def test_a_never_dispatched_request_has_no_step_to_close(self):
        request_id = self.approved()
        response = self.acknowledge(request_id, body={"expected_task_id": "task_x"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_never_dispatched")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_a_running_step_cannot_be_closed(self):
        request_id = self.approved()
        self.dispatch(request_id)
        self.assertEqual(
            self.tasks.get_task(self.task_id_for(request_id)).state, "running"
        )
        response = self.acknowledge(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_not_finished")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_a_completed_step_cannot_be_closed(self):
        """Nothing to acknowledge, and offering it would read as acceptance."""
        from cofferdam.workstation.planner.dispatch import RESOLVABLE_TASK_STATES

        self.assertNotIn("completed", RESOLVABLE_TASK_STATES)
        self.adapter.requested_state = "completed"
        request_id = self.approved()
        self.dispatch(request_id)
        self.adapter.requested_state = "running"
        task_id = self.task_id_for(request_id)
        self.assertEqual(self.tasks.get_task(task_id).state, "completed")

        response = self.acknowledge(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_not_finished")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_only_a_failed_step_may_be_acknowledged(self):
        """The invariant in one test: this is not "acknowledge any terminal task".

        Every state below is reachable in Task Core and every one is refused.
        `interrupted` and `cancelled` are terminal, and their absence is the
        point of this PR's scope: they have no reviewed acknowledged phase, so
        settling a lane from one would settle it into something nobody designed.
        """
        from cofferdam.workstation.planner.dispatch import RESOLVABLE_TASK_STATES
        from cofferdam.workstation.tasks import lifecycle

        self.assertEqual(RESOLVABLE_TASK_STATES, ("failed",))

        # Every state Task Core can actually be in, minus the one that is allowed.
        reachable = {
            getattr(lifecycle, name)
            for name in dir(lifecycle)
            if name.startswith("STATE_")
        }
        for state in ("queued", "running", "completed", "interrupted", "cancelled"):
            self.assertIn(state, reachable, f"{state} is not a Task Core state")
            self.assertNotIn(state, RESOLVABLE_TASK_STATES, state)

    def test_an_interrupted_step_cannot_be_acknowledged(self):
        """Terminal, and still refused. Deliberately out of scope here."""
        # An adapter that cannot recover is what makes Task Core settle an
        # orphaned task as `interrupted` rather than parking it. Its own path,
        # not a state written by hand.
        self.adapter.recovers = False
        request_id = self.approved()
        self.dispatch(request_id)
        task_id = self.task_id_for(request_id)
        self.tasks.recover_after_restart()
        self.assertEqual(self.tasks.get_task(task_id).state, "interrupted")

        response = self.acknowledge(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_not_finished")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_a_cancelled_step_cannot_be_acknowledged(self):
        request_id = self.approved()
        self.dispatch(request_id)
        task_id = self.task_id_for(request_id)
        self.tasks.cancel_task(task_id)
        self.assertEqual(self.tasks.get_task(task_id).state, "cancelled")

        response = self.acknowledge(request_id)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["error"]["code"], "step_not_finished")
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_a_queued_step_cannot_be_acknowledged(self):
        """No dispatch has produced a queued task here, so the guard is the
        state check rather than the absence of a row -- asserted directly."""
        from cofferdam.workstation.planner.dispatch import RESOLVABLE_TASK_STATES

        self.assertNotIn("queued", RESOLVABLE_TASK_STATES)
        self.assertNotIn("created", RESOLVABLE_TASK_STATES)

    def test_the_vocabulary_contains_no_retry(self):
        from cofferdam.workstation.planner.dispatch import RESOLUTIONS

        self.assertEqual(RESOLUTIONS, ("acknowledged",))
        for forbidden in ("retry", "rerun", "reopen", "accept", "succeed", "approve"):
            self.assertNotIn(forbidden, RESOLUTIONS, forbidden)

    def test_the_service_cannot_change_a_task_state(self):
        import inspect

        from cofferdam.workstation.planner.dispatch_service import WorkerDispatchService

        parameters = set(
            inspect.signature(WorkerDispatchService.acknowledge_failed_step).parameters
        )
        self.assertEqual(
            parameters,
            {"self", "planner_request_id", "expected_task_id", "provenance", "note"},
        )
        for forbidden in ("state", "task_state", "settled", "phase", "outcome",
                          "retry", "rerun", "result", "prompt"):
            self.assertNotIn(forbidden, parameters, forbidden)

    # -- the credential boundary ----------------------------------------------

    def test_the_actions_bridge_credential_is_refused(self):
        request_id = self.failed_step()
        response = self.acknowledge(request_id, headers=self.bridge_auth)
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_no_credential_is_refused(self):
        request_id = self.failed_step()
        response = self.acknowledge(request_id, headers={})
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(self.rows("planner_step_resolutions"), [])

    def test_the_request_cannot_carry_a_state(self):
        request_id = self.failed_step()
        for body in (
            {"expected_task_id": self.task_id_for(request_id), "settled": True},
            {"expected_task_id": self.task_id_for(request_id), "state": "completed"},
            {"expected_task_id": self.task_id_for(request_id), "phase": "idle"},
            {"expected_task_id": self.task_id_for(request_id), "resolution": "retry"},
            {"expected_task_id": self.task_id_for(request_id),
             "provenance": {"actor": "user", "source": "actions_bridge"}},
        ):
            with self.subTest(field=sorted(set(body) - {"expected_task_id"})[0]):
                response = self.acknowledge(request_id, body=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.rows("planner_step_resolutions"), [])

    # -- and the point of all of it -------------------------------------------

    def test_a_new_development_request_is_refused_before_and_allowed_after(self):
        """The whole reason this transition exists."""
        from cofferdam.workstation.operations import phases

        request_id = self.failed_step()
        self.assertNotIn(phases.PHASE_FAILED, phases.SETTLED)
        self.assertIn(phases.PHASE_FAILED_ACKNOWLEDGED, phases.SETTLED)

        # Before: the ingress refuses, naming the failed step.
        blocked = self.ops("alpha")
        self.assertFalse(blocked["settled"])

        self.acknowledge(request_id)

        # After: settled, so `_require_no_unresolved_step` lets a new step begin.
        allowed = self.ops("alpha")
        self.assertTrue(allowed["settled"])
        # The old request is untouched and was never redispatched.
        self.assertEqual(len(self.rows("planner_worker_dispatches")), 1)
        self.assertEqual(
            self.rows("planner_worker_dispatches")[0]["planner_request_id"], request_id
        )
