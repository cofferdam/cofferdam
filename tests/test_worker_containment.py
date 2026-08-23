"""What a development worker can reach, and what it provably cannot.

The rule for every test in this file: **prove the thing exists first, then prove
it is excluded.** A test that only asserts an absence passes just as happily when
the fixture was never built, and an isolation suite that can pass vacuously is
worse than none — it converts an untested property into a documented one.

So each isolation test writes a real marker into a real second project, checks it
is there, and only then checks that the worker's authorized view does not contain
it.
"""

from __future__ import annotations

import inspect
import os
import subprocess
import unittest
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory

from cofferdam.workstation.tasks.adapters import build_registry
from cofferdam.workstation.tasks.adapters.claude_code_worker import (
    ADAPTER_ID,
    PROMPT_SEPARATOR,
    ClaudeCodeWorkerAdapter,
    build_worker_payload,
    cli,
    delivered_prompt,
)
from cofferdam.workstation.tasks.identity import new_task_id
from cofferdam.workstation.worker import sandbox, session, worktree


def git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *arguments],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _no_worker(original):
    """A ``Popen`` that allows Cofferdam's own Git and forbids a worker launch.

    Patching ``Popen`` outright would also break the worktree module's ``git``
    calls, and a test that cannot tell those apart proves nothing about the
    worker. This one refuses only a contained launch — the ``bwrap`` vector —
    which is the thing that must not happen.
    """

    def guarded(argv, *args, **kwargs):
        first = str(argv[0]) if argv else ""
        if "bwrap" in first:
            raise AssertionError("a worker was launched when it should not have been")
        return original(argv, *args, **kwargs)

    return guarded


def make_repo(path: Path, marker: str) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / f"{marker}.txt").write_text(f"belongs to {marker}\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return path


class ContainmentHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.state = self.dir / "state"
        self.state.mkdir()
        self.repo_a = make_repo(self.dir / "alpha", "PROJECT_A")
        self.repo_b = make_repo(self.dir / "beta", "PROJECT_B")

    def cut(self, repo: Path, project_id: str) -> worktree.DevelopmentWorktree:
        return worktree.prepare(
            project_id=project_id, project_root=repo.resolve(),
            task_id=new_task_id(), state_dir=self.state,
        )


# -- the worktree --------------------------------------------------------------


class WorktreeIsCodeOwned(ContainmentHarness):
    def test_a_worktree_is_created_on_a_code_owned_branch(self):
        tree = self.cut(self.repo_a, "alpha")
        self.assertTrue(tree.path.is_dir())
        self.assertTrue(tree.branch.startswith("cofferdam/worker/task_"))
        self.assertEqual(git(tree.path, "rev-parse", "--abbrev-ref", "HEAD"), tree.branch)

    def test_it_lives_outside_the_project_checkout(self):
        tree = self.cut(self.repo_a, "alpha")
        self.assertNotIn(str(self.repo_a.resolve()), str(tree.path))
        self.assertIn("worker-worktrees", str(tree.path))

    def test_the_canonical_checkout_is_untouched(self):
        """Untouched means: same branch, same commit, same clean status."""
        before = worktree.canonical_state(self.repo_a.resolve())
        self.cut(self.repo_a, "alpha")
        self.assertEqual(worktree.canonical_state(self.repo_a.resolve()), before)
        self.assertEqual(before["branch"], "main")
        self.assertEqual(before["status"], "")

    def test_main_is_never_the_worker_branch(self):
        tree = self.cut(self.repo_a, "alpha")
        self.assertNotEqual(tree.branch, "main")
        self.assertNotIn(tree.branch, worktree.FORBIDDEN_BRANCHES)

    def test_no_function_here_takes_a_path_or_a_branch(self):
        parameters = set(inspect.signature(worktree.prepare).parameters)
        self.assertEqual(
            parameters, {"project_id", "project_root", "task_id", "state_dir"}
        )
        for forbidden in ("branch", "base_ref", "worktree_path", "destination", "ref"):
            self.assertNotIn(forbidden, parameters)

    def test_model_text_cannot_become_a_ref(self):
        for hostile in ("main", "../../etc", "feature; rm -rf /", "", "HEAD"):
            with self.assertRaises(worktree.WorktreeError):
                worktree.branch_name(hostile)

    def test_a_bad_project_id_cannot_escape_the_worktree_root(self):
        for hostile in ("../beta", "/etc", "a/../../b"):
            with self.assertRaises(worktree.WorktreeError):
                worktree.worktree_path(self.state, hostile, new_task_id())

    def test_preparing_twice_returns_the_same_worktree(self):
        task_id = new_task_id()
        first = worktree.prepare(
            project_id="alpha", project_root=self.repo_a.resolve(),
            task_id=task_id, state_dir=self.state,
        )
        second = worktree.prepare(
            project_id="alpha", project_root=self.repo_a.resolve(),
            task_id=task_id, state_dir=self.state,
        )
        self.assertEqual(first.path, second.path)
        self.assertEqual(first.branch, second.branch)

    def test_a_non_repository_project_is_refused(self):
        plain = self.dir / "not-a-repo"
        plain.mkdir()
        with self.assertRaises(worktree.WorktreeError):
            worktree.prepare(
                project_id="alpha", project_root=plain, task_id=new_task_id(),
                state_dir=self.state,
            )

    def test_the_worktree_read_model_carries_no_path(self):
        tree = self.cut(self.repo_a, "alpha")
        rendered = repr(tree.to_dict())
        self.assertNotIn(str(tree.path), rendered)
        self.assertNotIn(str(self.repo_a), rendered)


class WorktreesAreProjectScoped(ContainmentHarness):
    """Project B exists and holds a marker — then A's worktree does not have it."""

    def test_project_b_holds_its_own_marker(self):
        self.assertTrue((self.repo_b / "PROJECT_B.txt").is_file())

    def test_a_worktree_contains_only_as_files(self):
        tree = self.cut(self.repo_a, "alpha")
        self.assertTrue((tree.path / "PROJECT_A.txt").is_file())
        self.assertFalse((tree.path / "PROJECT_B.txt").exists())

    def test_two_projects_get_separate_worktree_roots(self):
        a = self.cut(self.repo_a, "alpha")
        b = self.cut(self.repo_b, "beta")
        self.assertNotEqual(a.path, b.path)
        self.assertNotEqual(a.path.parent, b.path.parent)

    def test_project_b_is_unchanged_by_work_in_a(self):
        before = worktree.canonical_state(self.repo_b.resolve())
        tree = self.cut(self.repo_a, "alpha")
        (tree.path / "new.txt").write_text("work happened\n")
        git(tree.path, "add", "-A")
        git(tree.path, "commit", "-qm", "worker change")
        self.assertEqual(worktree.canonical_state(self.repo_b.resolve()), before)
        self.assertFalse((self.repo_b / "new.txt").exists())

    def test_a_commit_lands_on_the_worker_branch_and_not_on_main(self):
        tree = self.cut(self.repo_a, "alpha")
        main_before = git(self.repo_a, "rev-parse", "main")
        (tree.path / "new.txt").write_text("work happened\n")
        git(tree.path, "add", "-A")
        git(tree.path, "commit", "-qm", "worker change")
        self.assertEqual(git(self.repo_a, "rev-parse", "main"), main_before)
        self.assertNotEqual(git(tree.path, "rev-parse", "HEAD"), main_before)


# -- the sandbox ---------------------------------------------------------------


class SandboxPlanIsBounded(ContainmentHarness):
    """What the built argument vector exposes — asserted on every host.

    Deliberately *not* skipped where ``bwrap`` is missing, unlike
    :class:`SandboxActuallyContains` below which has to execute one. These are
    the ``NEVER_BIND`` assertions — the security invariants — and a CI runner
    with no bubblewrap is exactly where they most need to hold.

    ``build_plan`` refuses to build anything at all when it cannot find the
    executable, which is the right fail-closed behaviour and the reason these
    six tests errored on every runner before this. So the *lookup* is stubbed to
    a fixed path rather than the guarantee being waived: the vector under test is
    then identical everywhere, including on a host where ``bwrap`` happens to
    live somewhere unusual.
    """

    STUB_BWRAP = Path("/usr/bin/bwrap")

    def plan(self, tree=None):
        tree = tree or self.cut(self.repo_a, "alpha")
        config = session.prepare(self.dir / "state")
        with unittest.mock.patch.object(
            sandbox, "find_bwrap", return_value=self.STUB_BWRAP
        ):
            return tree, sandbox.build_plan(
                worktree=tree.path, cli_directory=Path("/usr"),
                command=("/bin/echo", "hello"), session_config=config,
                # The identity of the dispatch this worktree was cut for.
                project_id=tree.project_id, task_id=tree.task_id,
                state_dir=self.state,
            )

    def test_only_the_worktree_and_the_claude_session_are_writable(self):
        """PR1g changed *what* the second writable path is, not how many.

        It used to be a per-dispatch synthetic home holding a credential copy.
        It is now the one durable Claude config root — see `worker.session` for
        why the copy had to go.
        """
        tree, plan = self.plan()
        writable = {
            plan.argv[i + 1] for i, token in enumerate(plan.argv) if token == "--bind"
        }
        self.assertEqual(
            writable, {str(tree.path.resolve()), str(plan.session_config)}
        )

    def test_the_interior_home_is_a_tmpfs_not_a_host_directory(self):
        """Nothing persists beside the config root, and nothing host-side backs it."""
        _, plan = self.plan()
        argv = list(plan.argv)
        tmpfs = {argv[i + 1] for i, token in enumerate(argv) if token == "--tmpfs"}
        self.assertIn(sandbox.INTERIOR_HOME, tmpfs)

    def test_the_operator_credential_is_never_bound(self):
        """The whole point of PR1g, asserted on the vector that actually runs."""
        _, plan = self.plan()
        operator = os.path.expanduser("~/.claude")
        for bound in plan.bound_host_paths():
            self.assertFalse(
                bound == operator or bound.startswith(operator + "/"),
                f"{bound} exposes the operator's Claude session",
            )

    def test_the_session_is_bound_writable_so_a_refresh_survives(self):
        """Read-only here would fail a long run when the token refreshed."""
        _, plan = self.plan()
        argv = list(plan.argv)
        index = argv.index(str(plan.session_config))
        self.assertEqual(argv[index - 1], "--bind")
        self.assertEqual(argv[index + 1], session.INTERIOR_CONFIG)

    def test_project_b_is_not_bound_at_all(self):
        self.assertTrue((self.repo_b / "PROJECT_B.txt").is_file())
        _, plan = self.plan()
        for bound in plan.bound_host_paths():
            self.assertNotIn(str(self.repo_b.resolve()), bound)

    def test_the_operators_home_is_not_bound(self):
        _, plan = self.plan()
        for bound in plan.bound_host_paths():
            self.assertNotEqual(bound, os.path.expanduser("~"))
            self.assertFalse(bound.startswith(os.path.expanduser("~") + "/cofferdam"))

    def test_the_never_bind_list_is_honoured(self):
        _, plan = self.plan()
        for forbidden in sandbox.NEVER_BIND:
            for bound in plan.bound_host_paths():
                self.assertFalse(
                    bound == forbidden or bound.startswith(forbidden.rstrip("/") + "/"),
                    f"{bound} exposes {forbidden}",
                )

    def test_a_plan_that_would_expose_a_forbidden_path_is_refused(self):
        """The check runs on every launch, not only in this test.

        Two rules stop this now and both are asserted, because they fail at
        different layers and a test that only reached the first would stop
        proving the second. `build_plan` refuses because the path is not what
        the dispatch identity derives to; `_assert_contained` refuses because
        the path is under a never-bind root, and that is proved against a plan
        built by hand so the derivation cannot be what rejected it.
        """
        forbidden = Path(sandbox.NEVER_BIND[0])
        if not forbidden.exists():  # pragma: no cover - host dependent
            self.skipTest("that path does not exist on this host")
        config = session.prepare(self.dir / "state")
        tree = self.cut(self.repo_a, "alpha")

        with self.assertRaises(sandbox.SandboxUnavailable):
            sandbox.build_plan(
                worktree=forbidden, cli_directory=Path("/usr"),
                command=("/bin/true",), session_config=config,
                project_id=tree.project_id, task_id=tree.task_id,
                state_dir=self.state,
            )

        smuggled = sandbox.SandboxPlan(
            worktree=forbidden,
            cli_directory=Path("/usr"),
            argv=("bwrap", "--bind", str(forbidden), "/work", "/bin/true"),
            environment={},
            session_config=config,
        )
        with self.assertRaises(sandbox.SandboxUnavailable):
            sandbox._assert_contained(smuggled)

    def test_the_environment_is_built_by_selection(self):
        _, plan = self.plan()
        self.assertEqual(plan.environment["HOME"], sandbox.INTERIOR_HOME)
        for leaked in ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(leaked, plan.environment)

    def test_the_interior_path_hides_the_host_layout(self):
        _, plan = self.plan()
        self.assertEqual(plan.interior_worktree, "/work")

    def test_the_plan_takes_no_caller_supplied_bind(self):
        """The parameter list is the guard, and it moved once — deliberately.

        `project_id`, `task_id` and `state_dir` were added so containment can
        **re-derive** the worktree instead of trusting the one it was handed;
        see `_is_worker_worktree`. They are identity, not location: none of them
        is a path that becomes a bind, and the only path that does — `worktree`
        — is now checked *against* them rather than accepted. So the list is
        longer and the caller's authority over the vector is strictly smaller.

        `state_dir` is the one to look at twice, because it is a path. It never
        becomes a bind: it is an input to `worktree_path`, whose output must
        equal the worktree already being bound, so supplying a different one
        makes the plan fail rather than mount anything new.
        """
        parameters = set(inspect.signature(sandbox.build_plan).parameters)
        self.assertEqual(
            parameters,
            {
                "worktree", "cli_directory", "command", "session_config",
                "project_id", "task_id", "state_dir",
            },
        )
        for forbidden in ("binds", "extra_binds", "ro_binds", "policy", "profile"):
            self.assertNotIn(forbidden, parameters)

    def test_the_state_directory_never_becomes_a_bind(self):
        """It is an input to a derivation, not a location to mount."""
        tree, plan = self.plan()
        for bound in plan.bound_host_paths():
            self.assertNotEqual(bound, str(self.state))
            self.assertNotEqual(bound, str(self.state.resolve()))


@unittest.skipUnless(sandbox.available()[0], "bubblewrap is not installed")
class SandboxActuallyContains(ContainmentHarness):
    """Runs a real contained process. Asserts absence *after* asserting presence."""

    def run_contained(self, script: str) -> str:
        tree = self.cut(self.repo_a, "alpha")
        config = session.prepare(self.dir / "state")
        plan = sandbox.build_plan(
            worktree=tree.path, cli_directory=Path("/usr"),
            command=("/bin/sh", "-c", script), session_config=config,
            project_id=tree.project_id, task_id=tree.task_id,
            state_dir=self.state,
        )
        result = subprocess.run(
            list(plan.argv), capture_output=True, text=True, timeout=60,
            env={"PATH": "/usr/bin:/bin"},
        )
        return (result.stdout or "") + (result.stderr or "")

    def test_the_authorized_worktree_is_readable(self):
        self.assertIn("PROJECT_A.txt", self.run_contained("ls /work"))

    def test_the_worktree_is_writable(self):
        output = self.run_contained("echo written > /work/proof.txt && cat /work/proof.txt")
        self.assertIn("written", output)

    def test_project_b_exists_on_the_host_but_not_inside(self):
        marker = self.repo_b / "PROJECT_B.txt"
        self.assertTrue(marker.is_file(), "the fixture must exist for this to mean anything")
        output = self.run_contained(f"cat {marker} 2>&1 || echo ABSENT")
        self.assertNotIn("belongs to PROJECT_B", output)
        self.assertIn("ABSENT", output)

    def test_the_host_home_directory_does_not_exist_inside(self):
        self.assertTrue(Path(os.path.expanduser("~")).is_dir())
        output = self.run_contained("ls /home 2>&1 || echo NO_HOME")
        self.assertNotIn("nrgis", output)

    def test_the_operators_cli_state_is_not_reachable(self):
        real = Path(os.path.expanduser("~/.claude.json"))
        if not real.is_file():  # pragma: no cover - host dependent
            self.skipTest("no CLI state on this host")
        output = self.run_contained(f"cat {real} 2>&1 || echo ABSENT")
        self.assertIn("ABSENT", output)

    def test_the_canonical_cofferdam_state_is_not_reachable(self):
        output = self.run_contained("ls /home/nrgis/cofferdam 2>&1 || echo ABSENT")
        self.assertIn("ABSENT", output)


# -- the adapter's declared boundary -------------------------------------------


class WorkerAdapterBoundary(ContainmentHarness):
    def adapter(self) -> ClaudeCodeWorkerAdapter:
        return ClaudeCodeWorkerAdapter(state_dir=self.state)

    def test_it_is_a_separate_adapter_from_claude_code(self):
        from cofferdam.workstation.tasks.adapters import CLAUDE_CODE_ADAPTER_ID

        self.assertEqual(ADAPTER_ID, "claude-code-worker")
        self.assertNotEqual(ADAPTER_ID, CLAUDE_CODE_ADAPTER_ID)

    def test_the_existing_claude_code_profile_still_has_no_bash(self):
        """The boundary this PR must not widen."""
        from cofferdam.workstation.tasks.adapters.claude_code import cli as plain

        self.assertNotIn("Bash", plain.PROFILE_TOOLS)
        self.assertEqual(plain.PROFILE_TOOLS, ("Read", "Write", "Edit", "Glob", "Grep"))

    def test_it_is_off_by_default(self):
        self.assertEqual(build_registry().ids(), ())
        self.assertNotIn(
            ADAPTER_ID,
            build_registry(enable_claude_code_adapter=True).ids(),
        )

    def test_the_registry_still_takes_booleans_and_no_location(self):
        """Adding a worker did not put a path on the code-owned adapter table.

        The obvious shape was ``build_registry(..., worker_state_dir=...)``, and
        it would have been the first *location* any adapter switch carried. The
        adapter resolves its own directory from host configuration instead.
        """
        parameters = inspect.signature(build_registry).parameters
        self.assertIn("enable_claude_code_worker_adapter", parameters)
        for parameter in parameters.values():
            self.assertIsInstance(parameter.default, bool)
        for forbidden in ("worker_state_dir", "state_dir", "path", "root", "config"):
            self.assertNotIn(forbidden, parameters)

    def test_it_registers_under_its_own_id(self):
        registry = build_registry(enable_claude_code_worker_adapter=True)
        self.assertEqual(registry.ids(), (ADAPTER_ID,))

    def test_the_default_state_directory_is_host_owned(self):
        """Resolved from COFFERDAM_HOME / ~/cofferdam, never from a request."""
        resolved = worktree.default_state_dir()
        self.assertTrue(resolved.is_absolute())
        self.assertEqual(resolved.name, "state")

    def test_it_declares_no_followup_and_no_approvals(self):
        capabilities = self.adapter().capabilities()
        self.assertTrue(capabilities.start)
        self.assertTrue(capabilities.cancel)
        self.assertFalse(capabilities.followup)
        self.assertFalse(capabilities.approvals)
        self.assertFalse(capabilities.clarifications)

    def test_the_interior_argv_carries_no_forbidden_flag(self):
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        for forbidden in cli.FORBIDDEN_FLAGS:
            self.assertNotIn(forbidden, argv, f"the worker profile uses {forbidden}")

    def test_mcp_is_disabled_and_no_settings_file_is_read(self):
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("--mcp-config", argv)
        # `--setting-sources ""` means the profile in source is the profile that
        # runs: a `.claude/settings.json` in the worktree cannot widen it.
        index = argv.index("--setting-sources")
        self.assertEqual(argv[index + 1], "")

    def test_the_prompt_is_never_an_argument(self):
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        parameters = set(inspect.signature(cli.build_interior_argv).parameters)
        self.assertEqual(parameters, {"interior_cli", "interior_worktree"})
        self.assertIn("-p", argv)
        self.assertNotIn("--prompt", argv)

    def test_no_command_tool_is_granted_at_all(self):
        """Replaces an earlier denylist test. There are no commands to deny."""
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        granted = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]
        self.assertNotIn("Bash", granted)
        self.assertFalse(any(tool.startswith("Bash") for tool in granted))

    def test_the_worker_cannot_merge_or_deploy_because_it_cannot_run_anything(self):
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        granted = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]
        self.assertEqual(
            set(granted),
            {
                "Read(/work/**)",
                "Write(/work/**)",
                "Edit(/work/**)",
                "Glob(/work/**)",
                "Grep(/work/**)",
            },
        )

    def test_every_granted_tool_is_scoped_to_the_worktree(self):
        """A grant that names no path is a grant over everything mounted."""
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/work"
        )
        granted = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]
        self.assertTrue(granted)
        for tool in granted:
            self.assertTrue(
                tool.endswith("(/work/**)"),
                f"{tool} is granted without a path scope",
            )

    def test_the_scope_follows_the_interior_worktree_constant(self):
        """The scope is derived, so it cannot point at a path that moved."""
        argv = cli.build_interior_argv(
            interior_cli="/opt/claude-cli", interior_worktree="/elsewhere"
        )
        granted = argv[argv.index("--allowedTools") + 1 : argv.index("--disallowedTools")]
        self.assertIn("Read(/elsewhere/**)", granted)
        self.assertNotIn("Read(/work/**)", granted)

    def test_the_worker_commits_under_its_own_identity(self):
        self.assertEqual(cli.GIT_ENVIRONMENT["GIT_AUTHOR_NAME"], "Cofferdam Worker")
        self.assertNotIn("nrgis", repr(cli.GIT_ENVIRONMENT))

    def test_the_execution_contract_is_separable_from_the_prompt(self):
        tree = self.cut(self.repo_a, "alpha")
        approved = "Do the approved thing.\nExactly this.\n"
        payload = build_worker_payload(approved, tree)
        self.assertEqual(delivered_prompt(payload), approved)
        self.assertIn(PROMPT_SEPARATOR, payload)

    def test_the_contract_names_the_interior_path_not_the_host_one(self):
        tree = self.cut(self.repo_a, "alpha")
        payload = build_worker_payload("do it", tree)
        self.assertIn("/work", payload)
        self.assertNotIn(str(tree.path), payload)

    def test_it_refuses_rather_than_running_uncontained(self):
        """No fallback. A host without containment starts no process at all.

        Behavioural, not a source scan: containment is made to report itself
        unavailable, ``subprocess.Popen`` is made to explode, and the refusal has
        to arrive without the explosion — which is only possible if nothing was
        launched.
        """
        import cofferdam.workstation.tasks.adapters.claude_code_worker.adapter as module
        from cofferdam.workstation.tasks.adapters.protocol import AdapterRefusal

        original_available = sandbox.available
        original_popen = subprocess.Popen

        sandbox.available = lambda: (False, "bubblewrap is not installed")
        module.subprocess.Popen = _no_worker(original_popen)
        self.addCleanup(setattr, module.subprocess, "Popen", original_popen)
        self.addCleanup(setattr, sandbox, "available", original_available)

        adapter = self.adapter()
        self.assertFalse(adapter.available())
        with self.assertRaises(AdapterRefusal):
            adapter.start(self.context())

    def test_a_worktree_that_cannot_be_cut_starts_nothing(self):
        import cofferdam.workstation.tasks.adapters.claude_code_worker.adapter as module
        from cofferdam.workstation.tasks.adapters.protocol import AdapterRefusal

        original_popen = module.subprocess.Popen
        module.subprocess.Popen = _no_worker(original_popen)
        self.addCleanup(setattr, module.subprocess, "Popen", original_popen)

        plain = self.dir / "not-a-repo"
        plain.mkdir()
        with self.assertRaises(AdapterRefusal):
            self.adapter().start(self.context(project_root=plain))

    def context(self, *, project_root=None):
        from cofferdam.workstation.tasks.adapters.protocol import TaskContext

        return TaskContext(
            task_id=new_task_id(),
            correlation_id="tcor-0000000000000000",
            project_id="alpha",
            project_root=Path(project_root or self.repo_a.resolve()),
            adapter_id=ADAPTER_ID,
            prompt="do the approved thing",
            state="created",
            lifecycle_revision=0,
        )

    def test_it_exposes_no_dispatch_or_replan_operation(self):
        for forbidden in ("dispatch", "replan", "plan", "merge", "deploy", "push_to_main"):
            self.assertFalse(hasattr(ClaudeCodeWorkerAdapter, forbidden))


# -- the worktree lives under a never-bind root, and that is the real layout ---


class TheWorkerWorktreeIsUnderANeverBindRoot(unittest.TestCase):
    """The defect the first real production worker died on.

    Cofferdam creates the worker's isolated worktree at
    ``<state>/worker-worktrees/<project>/<task>``. ``state`` is on
    :data:`~sandbox.NEVER_BIND` because it holds the planner and task databases,
    the phase journals and every other project's worktree — so the containment
    validator refused the one directory the system had just built for this
    dispatch, and the worker was refused before ``bwrap`` was invoked:

        task_adapter_refused / the worker containment could not be built
        detail: /home/nrgis/cofferdam/state

    **Why every existing test passed while production failed.** ``NEVER_BIND``
    is a tuple of absolute paths for this host. Every containment test builds
    its state directory inside a ``TemporaryDirectory`` — ``/tmp/...`` — which is
    under none of them, so the whole ``_assert_contained`` loop is a no-op and
    the exception it needs is never reached. The session-config half of this
    same bug was found the same way, by a live run rather than a test, and its
    fix note says so; that regression started using a state directory *under* a
    forbidden root, and this class does the same for the worktree half.

    So these tests are deliberately rooted at ``NEVER_BIND`` rather than at a
    temporary directory. Nothing is created on disk under it: ``Path.is_dir`` is
    stubbed, exactly as the session regression does, because what is under test
    is the *plan*, not the filesystem.
    """

    STUB_BWRAP = Path("/usr/bin/bwrap")
    #: .../cofferdam/state — the same entry the production failure named.
    FORBIDDEN_STATE = Path(sandbox.NEVER_BIND[2])

    PROJECT = "cofferdam"
    TASK = "task_01m0p23wpqs1km93zhy6g5st9k"

    def build(self, *, worktree_path, state_dir=None, project=None, task=None):
        """A plan over production-shaped paths. Touches no filesystem.

        Identity is always supplied, because `build_plan` requires it. There is
        no mode of this helper — or of the product — that builds a worker plan
        without one.
        """
        state = Path(state_dir) if state_dir is not None else self.FORBIDDEN_STATE
        with unittest.mock.patch.object(
            sandbox, "find_bwrap", return_value=self.STUB_BWRAP
        ):
            with unittest.mock.patch.object(Path, "is_dir", return_value=True):
                return sandbox.build_plan(
                    worktree=worktree_path,
                    cli_directory=Path("/usr"),
                    command=("/bin/true",),
                    session_config=session.config_directory(state),
                    project_id=project or self.PROJECT,
                    task_id=task or self.TASK,
                    state_dir=state,
                )

    def smuggled_plan(self, worktree_path):
        """A plan built by hand, bypassing `build_plan`'s derivation entirely.

        This is how the never-bind rule is proved on its own. Going through
        `build_plan` would be refused by the identity check first, which would
        leave `_assert_contained` — the rule that actually protects `state` —
        untested for every neighbour below.
        """
        return sandbox.SandboxPlan(
            worktree=Path(worktree_path),
            cli_directory=Path("/usr"),
            argv=("bwrap", "--bind", str(worktree_path), "/work", "/bin/true"),
            environment={},
            session_config=session.config_directory(self.FORBIDDEN_STATE),
        )

    def production_worktree(self, project=None, task=None, state_dir=None):
        """Derived by the same function the adapter uses. Never hand-written."""
        return worktree.worktree_path(
            Path(state_dir) if state_dir is not None else self.FORBIDDEN_STATE,
            project or self.PROJECT,
            task or self.TASK,
        )

    # -- A: the real production shape is accepted -------------------------

    def test_the_system_derived_worktree_under_state_is_accepted(self):
        """The regression. Refused outright before the fix."""
        tree = self.production_worktree()
        self.assertTrue(str(tree).startswith(str(self.FORBIDDEN_STATE) + "/"))
        plan = self.build(worktree_path=tree)
        self.assertIn(str(tree), plan.bound_host_paths())

    def test_it_is_the_exact_path_the_failed_production_dispatch_used(self):
        """Pinned against the real incident, not a lookalike."""
        self.assertEqual(
            str(self.production_worktree()),
            "/home/nrgis/cofferdam/state/worker-worktrees/cofferdam/"
            "task_01m0p23wpqs1km93zhy6g5st9k",
        )

    def test_the_worktree_and_the_session_are_still_the_only_writable_paths(self):
        tree = self.production_worktree()
        plan = self.build(worktree_path=tree)
        writable = {
            plan.argv[i + 1] for i, t in enumerate(plan.argv) if t == "--bind"
        }
        self.assertEqual(
            writable,
            {str(tree), str(session.config_directory(self.FORBIDDEN_STATE))},
        )

    def test_the_session_exception_still_behaves_as_before(self):
        plan = self.build(worktree_path=self.production_worktree())
        self.assertIn(
            str(session.config_directory(self.FORBIDDEN_STATE)),
            plan.bound_host_paths(),
        )

    # -- B: every neighbour under state stays refused ---------------------

    def test_neighbours_under_state_are_still_refused(self):
        for attempt in (
            self.FORBIDDEN_STATE,
            self.FORBIDDEN_STATE / "planner",
            self.FORBIDDEN_STATE / "planner" / "planner.sqlite3",
            self.FORBIDDEN_STATE / "tasks",
            self.FORBIDDEN_STATE / "tasks" / "tasks.sqlite3",
            self.FORBIDDEN_STATE / "workspace" / "workspace.sqlite3",
            self.FORBIDDEN_STATE / "service-backups",
            self.FORBIDDEN_STATE / "claude-worker",
            # The worktrees root itself, and a project with no task under it.
            self.FORBIDDEN_STATE / worktree.WORKTREES_DIRNAME,
            self.FORBIDDEN_STATE / worktree.WORKTREES_DIRNAME / self.PROJECT,
            # Deeper than a task directory is not a worktree either.
            self.production_worktree() / "nested",
            Path(sandbox.NEVER_BIND[3]),                      # .../secrets
            Path(sandbox.NEVER_BIND[3]) / "token",
            Path(sandbox.NEVER_BIND[0]),                      # the canonical repo
            Path(sandbox.NEVER_BIND[1]) / "a",                # a live A/B slot
        ):
            with self.subTest(path=str(attempt)):
                # The never-bind rule itself, with no derivation in the way.
                with self.assertRaises(sandbox.SandboxUnavailable):
                    sandbox._assert_contained(self.smuggled_plan(attempt))
                # And the front door refuses it too.
                with self.assertRaises(sandbox.SandboxUnavailable):
                    self.build(worktree_path=attempt)

    def test_a_traversal_form_is_refused(self):
        for attempt in (
            self.FORBIDDEN_STATE / worktree.WORKTREES_DIRNAME / ".." / ".." / "secrets",
            self.FORBIDDEN_STATE / worktree.WORKTREES_DIRNAME / self.PROJECT / "..",
        ):
            with self.subTest(path=str(attempt)):
                self.assertFalse(sandbox._is_worker_worktree(attempt))

    def test_the_recogniser_is_structural_not_the_argument(self):
        """A caller-nominated directory cannot borrow the exception."""
        self.assertTrue(
            sandbox._is_worker_worktree(
                f"/anywhere/{worktree.WORKTREES_DIRNAME}/alpha/task_01m0p36ca3wegn9jv9eb668v38"
            )
        )
        for rejected in (
            "/anywhere/alpha/task_01m0p36ca3wegn9jv9eb668v38",   # wrong dirname
            f"/anywhere/{worktree.WORKTREES_DIRNAME}/alpha",     # no task
            f"/anywhere/{worktree.WORKTREES_DIRNAME}/alpha/not-a-task-id",
            f"/anywhere/{worktree.WORKTREES_DIRNAME}/UPPER/task_01m0p36ca3wegn9jv9eb668v38",
        ):
            self.assertFalse(sandbox._is_worker_worktree(rejected), rejected)

    # -- C: identity. One dispatch cannot mount another's worktree --------

    def test_another_projects_worktree_cannot_be_substituted(self):
        other = self.production_worktree(project="other-project")
        # Structurally a worktree — which is exactly why the identity check has
        # to be the thing that stops it.
        self.assertTrue(sandbox._is_worker_worktree(other))
        with self.assertRaises(sandbox.SandboxUnavailable) as refused:
            self.build(worktree_path=other)
        self.assertIn("identity derives to", str(refused.exception))

    def test_identity_is_required_and_has_no_default(self):
        """No caller can build a worker plan without one."""
        parameters = inspect.signature(sandbox.build_plan).parameters
        for required in ("project_id", "task_id", "state_dir"):
            self.assertIs(
                parameters[required].default,
                inspect.Parameter.empty,
                f"{required} must not be optional",
            )
        with self.assertRaises(TypeError):
            sandbox.build_plan(
                worktree=self.production_worktree(),
                cli_directory=Path("/usr"),
                command=("/bin/true",),
                session_config=session.config_directory(self.FORBIDDEN_STATE),
            )

    def test_a_structural_lookalike_is_not_enough_on_its_own(self):
        """Recognition and authorisation are two questions with two answers."""
        other = self.production_worktree(task="task_01m0p36ca3wegn9jv9eb668v38")
        self.assertTrue(sandbox._is_worker_worktree(other))
        with self.assertRaises(sandbox.SandboxUnavailable):
            self.build(worktree_path=other)

    def test_another_tasks_worktree_cannot_be_substituted(self):
        other = self.production_worktree(task="task_01m0p36ca3wegn9jv9eb668v38")
        self.assertTrue(sandbox._is_worker_worktree(other))
        with self.assertRaises(sandbox.SandboxUnavailable):
            self.build(worktree_path=other)

    def test_a_worktree_from_another_state_root_cannot_be_substituted(self):
        elsewhere = self.production_worktree(state_dir=Path("/tmp/other-state"))
        with self.assertRaises(sandbox.SandboxUnavailable):
            self.build(worktree_path=elsewhere)

    def test_a_malformed_identity_is_refused_rather_than_derived(self):
        with self.assertRaises(sandbox.SandboxUnavailable):
            with unittest.mock.patch.object(
                sandbox, "find_bwrap", return_value=self.STUB_BWRAP
            ):
                with unittest.mock.patch.object(Path, "is_dir", return_value=True):
                    sandbox.build_plan(
                        worktree=self.production_worktree(),
                        cli_directory=Path("/usr"),
                        command=("/bin/true",),
                        session_config=session.config_directory(self.FORBIDDEN_STATE),
                        project_id="../escape",
                        task_id=self.TASK,
                        state_dir=self.FORBIDDEN_STATE,
                    )

    def test_the_adapter_supplies_the_identity_it_could_have_omitted(self):
        """The optional parameters are optional to tests, not to production."""
        import inspect as _inspect

        from cofferdam.workstation.tasks.adapters.claude_code_worker import adapter

        source = _inspect.getsource(adapter.ClaudeCodeWorkerAdapter.start)
        for required in ("project_id=context.project_id", "task_id=context.task_id",
                         "state_dir=self._state_dir"):
            self.assertIn(required, source, required)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
