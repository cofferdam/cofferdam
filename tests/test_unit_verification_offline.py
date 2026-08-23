"""Unit-file verification must be static. Written from a real worker run.

On 2026-08-23 Cofferdam's host-owned acceptance check ran the repository suite
inside the worker's check sandbox — a bwrap namespace with no network, no
``/run``, and a tmpfs ``/tmp`` — and one test failed::

    tests.test_actions_exposure_deploy
      .UnitsExistAndParseTests
      .test_the_verifier_still_catches_a_genuinely_broken_unit

Not because a unit was wrong. ``systemd-analyze --user verify`` never read the
file: ``--user`` mode resolves the *user runtime directory* to work out its unit
search paths, and with no ``XDG_RUNTIME_DIR`` it gave up first::

    Failed to lookup RuntimeDirectory path: No such device or address
    Failed to initialize manager: No such device or address

It emitted no per-unit diagnostics, so the negative control — which asserts that
a deliberately broken unit *is* reported — saw an empty problem list and failed.
The same test passes in CI, where a session runtime directory exists. So the
acceptance check could never pass for this project in that sandbox, and the
reason had nothing to do with the project.

The fix does not widen the sandbox. `systemd-analyze verify` is a *parser*; the
only thing it wanted from a session was a path, and it is given a private empty
directory instead. No ``/run/systemd``, no system bus, no control socket, and
no unit is loaded, started, stopped or reloaded.

These tests hold that line from both ends: the verifier must work with no
session at all, and it must never report "clean" when it could not run.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_actions_exposure_deploy import (
    VerifierUnusable,
    _static_verify_environment,
    _systemd_analyze_available,
    _systemd_verify_problems,
)

#: A unit systemd rejects on its own terms: `ExecStart` must be an absolute path
#: (or a valid executable name), and a relative one is a structural complaint
#: about the file rather than a fact about the machine.
BROKEN_UNIT = (
    "[Unit]\nDescription=deliberately broken\n\n"
    "[Service]\n"
    "ExecStart=not/an/absolute/path\n\n"
    "[Install]\nWantedBy=default.target\n"
)

VALID_UNIT = (
    "[Unit]\nDescription=deliberately fine\n\n"
    "[Service]\nType=simple\nExecStart=/bin/true\n\n"
    "[Install]\nWantedBy=default.target\n"
)

#: The session variables the check sandbox does not have. Removed from the
#: parent environment in these tests so a developer machine cannot pass on
#: borrowed state that CI and the worker sandbox both lack.
SESSION_VARIABLES = (
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "DBUS_SYSTEM_BUS_ADDRESS",
    "XDG_SESSION_ID",
    "XDG_SESSION_TYPE",
    "MANAGERPID",
    "INVOCATION_ID",
)


def _bwrap_usable() -> bool:
    """Whether bwrap can actually build a namespace here, not merely exist.

    A functional probe rather than a `which` check, and the difference is not
    academic: this suite's own acceptance check runs the repository tests
    *inside* a bwrap namespace, and nesting one user namespace inside another is
    refused there. Guarding on the binary's presence would have made the class
    below fail inside the very sandbox this file exists to support — turning a
    fix for one environment-dependent failure into three new ones.
    """
    executable = shutil.which("bwrap")
    if executable is None:
        return False
    try:
        probe = subprocess.run(
            [executable, "--unshare-user", "--unshare-net", "--dev-bind", "/", "/",
             "true"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def _write(directory: str, name: str, text: str) -> Path:
    path = Path(directory) / name
    path.write_text(text, encoding="utf-8")
    return path


class TheVerifierEnvironmentIsBuiltNotInherited(unittest.TestCase):
    """The verdict must depend on the unit file and nothing else."""

    def setUp(self) -> None:
        self.env = _static_verify_environment("/run/scratch", "/home/scratch")

    def test_a_runtime_directory_is_supplied(self):
        """The whole defect, in one assertion."""
        self.assertEqual(self.env["XDG_RUNTIME_DIR"], "/run/scratch")

    def test_no_session_bus_is_offered(self):
        for name in ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"):
            self.assertNotIn(name, self.env)

    def test_nothing_is_inherited_wholesale(self):
        """PATH is the only borrowed value, and the set is small and named."""
        self.assertLessEqual(set(self.env), {
            "PATH", "XDG_RUNTIME_DIR", "HOME", "LANG", "LC_ALL", "SYSTEMD_COLORS",
        })

    def test_the_environment_names_no_systemd_control_path(self):
        """No route to the host service manager is handed to the verifier."""
        for value in self.env.values():
            self.assertNotIn("/run/systemd", value)
            self.assertNotIn("/run/dbus", value)


class AManagerFailureIsNeverAPass(unittest.TestCase):
    """The forbidden shortcut, refused in code.

    Adding "Failed to initialize manager" to the environment-dependent filter
    would have made the negative control green while destroying its meaning.
    The helper raises instead, and these tests are what keep that true.
    """

    def _verify_returning(self, combined: str):
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout=combined, stderr=""
        )
        with tempfile.TemporaryDirectory() as tmp:
            unit = _write(tmp, "cofferdam-probe.service", VALID_UNIT)
            with mock.patch("subprocess.run", return_value=completed):
                return _systemd_verify_problems(unit)

    def test_a_manager_initialisation_failure_raises(self):
        with self.assertRaises(VerifierUnusable):
            self._verify_returning(
                "Failed to initialize manager: No such device or address\n"
            )

    def test_a_runtime_directory_lookup_failure_raises(self):
        with self.assertRaises(VerifierUnusable):
            self._verify_returning(
                "Failed to lookup RuntimeDirectory path: No such device or address\n"
            )

    def test_the_raised_error_names_the_environment_fact(self):
        with self.assertRaises(VerifierUnusable) as caught:
            self._verify_returning("Failed to initialize manager: nope\n")
        self.assertIn("Failed to initialize manager", str(caught.exception))
        self.assertIn("not a clean unit", str(caught.exception))

    def test_an_ordinary_clean_verdict_still_returns_no_problems(self):
        """The guard must not fire on a genuinely clean run."""
        problems, _ = self._verify_returning("")
        self.assertEqual([], problems)


@unittest.skipUnless(_systemd_analyze_available(), "systemd-analyze is unavailable")
class StaticVerificationWithNoSessionAtAll(unittest.TestCase):
    """The production-shaped case: the parent process has no session either.

    `os.environ` is stripped of every session variable for the duration, which
    is the closest a plain unit-test process can get to the worker's namespace
    without requiring bwrap. If the helper had any residual dependency on
    inherited session state, these are the tests that would find it.
    """

    def setUp(self) -> None:
        stripped = {
            key: value
            for key, value in os.environ.items()
            if key not in SESSION_VARIABLES
        }
        patcher = mock.patch.dict(os.environ, stripped, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_session_really_is_absent(self):
        for name in SESSION_VARIABLES:
            self.assertNotIn(name, os.environ)

    def test_a_valid_unit_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit = _write(tmp, "cofferdam-offline-good.service", VALID_UNIT)
            problems, combined = _systemd_verify_problems(unit)
        self.assertEqual([], problems, combined)

    def test_a_broken_unit_is_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            unit = _write(tmp, "cofferdam-offline-broken.service", BROKEN_UNIT)
            problems, combined = _systemd_verify_problems(unit)
        self.assertNotEqual([], problems, combined)

    def test_it_is_caught_for_being_broken_not_for_lacking_a_manager(self):
        """The distinction the whole fix rests on."""
        with tempfile.TemporaryDirectory() as tmp:
            unit = _write(tmp, "cofferdam-offline-broken.service", BROKEN_UNIT)
            problems, combined = _systemd_verify_problems(unit)
        joined = "\n".join(problems)
        self.assertNotIn("Failed to initialize manager", joined)
        self.assertNotIn("Failed to lookup RuntimeDirectory", joined)
        self.assertTrue(
            any("absolute path" in line for line in problems),
            f"expected a complaint about the relative ExecStart, got:\n{combined}",
        )


@unittest.skipUnless(
    _systemd_analyze_available() and _bwrap_usable(),
    "needs systemd-analyze and a usable bwrap namespace",
)
class StaticVerificationInsideTheRealCheckNamespace(unittest.TestCase):
    """The actual sandbox, not an approximation of it.

    Mirrors `worker.checks.build_argv`: every namespace unshared, no network,
    `/usr` and `/etc` read-only, a tmpfs `/tmp`, and — the part that matters —
    **no `/run` at all**, so there is no `/run/user`, no `/run/systemd` and no
    bus socket to fall back on.

    Skipped rather than failed where bwrap is absent, matching how this
    repository already guards `systemd-analyze` itself. The suite above carries
    the same contract without needing either.
    """

    def _in_namespace(self, unit_text: str, name: str):
        with tempfile.TemporaryDirectory() as host:
            _write(host, name, unit_text)
            argv = [
                shutil.which("bwrap"),
                "--unshare-user", "--unshare-pid", "--unshare-ipc",
                "--unshare-uts", "--unshare-cgroup", "--unshare-net",
                "--die-with-parent", "--new-session",
                "--ro-bind", "/usr", "/usr",
                "--ro-bind", "/etc", "/etc",
                "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64",
                "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/sbin", "/sbin",
                "--proc", "/proc",
                "--dev", "/dev",
                "--tmpfs", "/tmp",
                "--bind", host, "/work",
                "--chdir", "/work",
                "--setenv", "HOME", "/tmp",
                "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "XDG_RUNTIME_DIR", "/tmp/xdg",
                "--setenv", "LANG", "C.UTF-8",
                "sh", "-c",
                f"mkdir -p /tmp/xdg && systemd-analyze --user verify /work/{name}",
            ]
            return subprocess.run(argv, capture_output=True, text=True, timeout=120)

    def test_there_is_no_run_directory_in_that_namespace(self):
        """So the test above is not quietly borrowing the host's session."""
        result = self._in_namespace(VALID_UNIT, "cofferdam-ns-probe.service")
        listing = subprocess.run(
            [
                shutil.which("bwrap"),
                "--unshare-all", "--die-with-parent",
                "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "sh", "-c", "ls /run 2>&1 || true",
            ],
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotIn("user", listing.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_valid_unit_passes_inside_the_namespace(self):
        result = self._in_namespace(VALID_UNIT, "cofferdam-ns-good.service")
        combined = result.stdout + result.stderr
        self.assertNotIn("Failed to initialize manager", combined)
        self.assertEqual(result.returncode, 0, combined)

    def test_a_broken_unit_fails_inside_the_namespace(self):
        result = self._in_namespace(BROKEN_UNIT, "cofferdam-ns-broken.service")
        combined = result.stdout + result.stderr
        self.assertNotIn("Failed to initialize manager", combined)
        self.assertNotEqual(result.returncode, 0, combined)
        self.assertIn("absolute path", combined)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
