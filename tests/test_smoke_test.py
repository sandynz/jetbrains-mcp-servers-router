"""Exercise the release smoke test without running uvx or waiting for PyPI."""

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

from scripts import smoke_test


MISSING = "Because there is no version of router==0.1.3 and you require router==0.1.3"


def response(version="0.1.3", tools=True):
    return json.dumps({"id": 1, "result": {
        "serverInfo": {"name": "router", "version": version},
        "capabilities": {"tools": {}} if tools else {},
    }}).encode()


class SmokeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Mock()
        root.__truediv__ = Mock(return_value=root)
        root.read_text.return_value = '[project]\nname="router"\nversion="0.1.3"'
        root.glob.return_value = [Path("router.whl")]
        self.enterContext(patch.object(smoke_test, "ROOT", root))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.sleep = self.enterContext(patch("asyncio.sleep"))
        self.start = self.enterContext(patch("asyncio.create_subprocess_exec", side_effect=self.spawn))
        self.results = []

    def spawn(self, *args, stderr, **kwargs):
        code, line, diagnostics = self.results.pop(0)
        stderr.write(diagnostics.encode())
        return Mock(returncode=code, wait=AsyncMock(), stdout=Mock(readline=AsyncMock(return_value=line)))

    async def test_first_attempt_succeeds(self):
        self.results = [(0, response(), "")]
        await smoke_test.main(True)
        self.sleep.assert_not_awaited()

    async def test_index_catches_up(self):
        self.results = [(1, b"", MISSING), (1, b"", MISSING.replace("of ", "of\n  ")), (0, response(), "")]
        await smoke_test.main(True)
        self.assertEqual(self.sleep.await_args_list, [call(10), call(20)])
        for attempt in self.start.await_args_list:
            self.assertIn("--refresh-package", attempt.args)
            self.assertIn("router@0.1.3", attempt.args)

    async def test_retry_limit_preserves_diagnostics(self):
        self.results = [(1, b"", f"{MISSING} (attempt {n})") for n in range(1, 6)]
        with self.assertRaisesRegex(RuntimeError, "code 1.*router==0.1.3"):
            await smoke_test.main(True)
        self.assertEqual(self.sleep.await_args_list, [call(10), call(20), call(30), call(60)])
        self.assertIn(f"{MISSING} (attempt 5)", self.errors.getvalue())

    async def test_unrelated_exit_never_retries(self):
        for error in ("dependency conflict", "there is no version of router==0.1.30",
                      "there is no version of dependency==0.1.3", ""):
            with self.subTest(error=error):
                self.results = [(2, b"", error)]
                with self.assertRaisesRegex(RuntimeError, "code 2"):
                    await smoke_test.main(True)
                self.sleep.assert_not_awaited()

    async def test_bad_handshake_never_retries(self):
        for line, exception in [(b"invalid", json.JSONDecodeError), (response("0.1.2"), RuntimeError),
                                (response(tools=False), RuntimeError)]:
            with self.subTest(line=line):
                self.results = [(1, line, MISSING)]
                with self.assertRaises(exception):
                    await smoke_test.main(True)
                self.sleep.assert_not_awaited()

    async def test_local_wheel_never_retries(self):
        self.results = [(1, b"", MISSING)]
        with self.assertRaisesRegex(RuntimeError, "code 1"):
            await smoke_test.main(False)
        self.sleep.assert_not_awaited()
