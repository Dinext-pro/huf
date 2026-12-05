# Copyright (c) 2026, Tridz Technologies Pvt Ltd
# For license information, please see license.txt

"""
Layer A (mocked-frappe, no bench) unit tests for ST-R5.9: `RunProvider.run`
was a sync `@staticmethod` that returned `_await_tagged(litellm.run(...), ...)`
WITHOUT awaiting it. Since `litellm.run()` is `async def`, calling it only
constructs a coroutine and never executes its body -- so `RunProvider.run()`'s
own `except Exception` block could only ever catch a synchronous failure to
*construct* that coroutine, never a real failure from inside the LLM call
itself (network error, bad provider, etc). That made the fallback-to-custom-
provider branch dead code in the case that matters.

The fix (option (a) from WP-R5's ST-R5.9): `RunProvider.run` is now
`async def` and directly `await`s `litellm.run(...)`, so a real exception
raised from inside the coroutine body propagates synchronously into
`RunProvider.run()`'s own `try/except`, which is exactly what these tests
prove:

1. `RunProvider.run` is genuinely `async def` (a plain call returns a
   coroutine, not a result).
2. Mocking `huf.ai.providers.litellm.run` with an `async def` that raises
   inside its body -- the only realistic way a real Agent Run's litellm call
   fails -- results in that exception being caught by `RunProvider.run()`'s
   `except Exception` block and the fallback branch (`frappe.get_module`)
   being reached. Before the fix, `_await_tagged(coro, ...)` was returned
   unawaited, the `except` block never ran for this case, and the caller
   would instead see the coroutine's exception surface only when it awaited
   the returned object itself -- never routing through the fallback.
3. A missing fallback preserves the primary provider's public error. An exhausted
   deadline stops dispatch before any fallback.
4. `RunProvider.run_stream` is unchanged (still a plain `def`) and its
   in-repo docstring documents why that is safe (async-generator function,
   not a coroutine function) rather than the same bug.

Run standalone (no bench) from the repo root:
    PYTHONPATH=. python3 huf/ai/tests/test_run_provider_dead_code_fix.py -v
"""

import inspect
import pathlib
import sys
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import _stub_env  # noqa: E402

_stub_env.install()

import huf.ai.providers as providers  # noqa: E402
import huf.ai.run as run_module  # noqa: E402
from huf.ai.run import RunProvider  # noqa: E402
from huf.ai.run_budget import RunBudget, RunBudgetExceeded  # noqa: E402


class _BoomFromInsideLLMCall(Exception):
    """Stand-in for a real litellm execution failure (network error, bad
    provider response, etc) raised from *inside* an awaited coroutine body --
    as opposed to a synchronous failure to construct the coroutine."""


class TestRunProviderRunIsAsync(unittest.TestCase):
    def test_run_is_a_coroutine_function(self):
        self.assertTrue(
            inspect.iscoroutinefunction(RunProvider.run),
            "RunProvider.run must be `async def` so its own except block can "
            "catch real failures from inside the awaited litellm coroutine.",
        )

    def test_await_tagged_docstring_no_longer_claims_run_is_sync(self):
        doc = run_module._await_tagged.__doc__ or ""
        self.assertNotIn(
            "RunProvider.run() is a *sync* method",
            doc,
            "The docstring must be updated once RunProvider.run() becomes async.",
        )


class TestRunProviderCatchesRealLLMFailures(unittest.IsolatedAsyncioTestCase):
    async def test_exception_inside_litellm_coroutine_reaches_fallback(self):
        provider_error = _BoomFromInsideLLMCall("simulated real LLM call failure")
        primary = SimpleNamespace(run=AsyncMock(side_effect=provider_error))
        fallback = SimpleNamespace(run=AsyncMock(side_effect=RuntimeError("fallback failed")))

        with (
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module.frappe, "get_module", return_value=fallback) as get_module,
            patch.object(run_module.frappe, "log_error"),
        ):
            with self.assertRaises(_BoomFromInsideLLMCall) as result:
                await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        self.assertIs(result.exception, provider_error)
        get_module.assert_called_once_with("huf.ai.providers.myprovider")
        fallback.run.assert_awaited_once()

    async def test_missing_fallback_surfaces_the_original_public_provider_error(self):
        from huf.ai.providers.litellm import ProviderUnavailableError

        provider_error = ProviderUnavailableError(
            "The AI provider is temporarily unavailable.", log_message="private provider detail",
        )
        primary = SimpleNamespace(
            run=AsyncMock(side_effect=provider_error), ProviderUnavailableError=ProviderUnavailableError,
        )

        with (
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module, "_", side_effect=lambda text: text),
            patch.object(run_module.frappe, "get_module", side_effect=ImportError("no fallback")),
            patch.object(run_module.frappe, "log_error"),
            patch.object(run_module.frappe, "throw", side_effect=run_module.frappe.ValidationError),
        ):
            with self.assertRaises(ProviderUnavailableError) as result:
                await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        self.assertIs(result.exception, provider_error)
        self.assertNotIn("private provider detail", str(result.exception))

    async def test_exhausted_budget_prevents_fallback(self):
        deadline_error = RunBudgetExceeded("Run budget deadline exceeded")
        primary = SimpleNamespace(run=AsyncMock(side_effect=deadline_error))
        fallback = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(final_output="late")))

        with (
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module.frappe, "get_module", return_value=fallback) as get_module,
            patch.object(run_module.frappe, "log_error"),
        ):
            with self.assertRaises(RunBudgetExceeded) as result:
                await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        self.assertIs(result.exception, deadline_error)
        get_module.assert_not_called()

    async def test_expired_primary_failure_does_not_start_fallback(self):
        start = datetime(2026, 1, 1)
        deadline = start + timedelta(seconds=1)
        budget = RunBudget(deadline, 10, 0, [], 0)

        async def fail_after_deadline(*args, **kwargs):
            clock.now.return_value = deadline + timedelta(seconds=1)
            raise _BoomFromInsideLLMCall("primary unavailable")

        def raise_frappe_error(message, exception_type):
            raise exception_type(message)

        primary = SimpleNamespace(run=fail_after_deadline)
        with (
            patch("huf.ai.run_budget.datetime", wraps=datetime) as clock,
            patch.object(run_module, "get_current_budget", return_value=budget),
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module.frappe, "get_module") as get_module,
            patch.object(run_module.frappe, "log_error"),
            patch.object(run_module.frappe, "throw", side_effect=raise_frappe_error),
        ):
            clock.now.return_value = start
            with self.assertRaises(RunBudgetExceeded):
                await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        get_module.assert_not_called()

    async def test_fallback_budget_failure_takes_precedence(self):
        primary_error = _BoomFromInsideLLMCall("primary unavailable")
        deadline_error = RunBudgetExceeded("Run budget deadline exceeded")
        primary = SimpleNamespace(run=AsyncMock(side_effect=primary_error))
        fallback = SimpleNamespace(run=AsyncMock(side_effect=deadline_error))

        with (
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module.frappe, "get_module", return_value=fallback),
            patch.object(run_module.frappe, "log_error"),
        ):
            with self.assertRaises(RunBudgetExceeded) as result:
                await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        self.assertIs(result.exception, deadline_error)

    async def test_successful_litellm_call_never_touches_fallback(self):
        primary = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(final_output="ok")))

        with (
            patch.object(providers, "litellm", primary, create=True),
            patch.object(run_module.frappe, "get_module") as get_module,
        ):
            result = await RunProvider.run(MagicMock(), "prompt", "MyProvider", "some-model")

        self.assertEqual(result.final_output, "ok")
        self.assertEqual(result.provider_path, "litellm")
        get_module.assert_not_called()


class TestRunStreamPatternDocumented(unittest.TestCase):
    """run_stream() is intentionally left as a plain `def` -- confirm it
    is NOT a coroutine function (i.e. it is not subject to the same
    unawaited-coroutine bug run() had) and that the in-repo comment
    explaining why is present."""

    def test_run_stream_is_not_a_coroutine_function(self):
        self.assertFalse(inspect.iscoroutinefunction(RunProvider.run_stream))

    def test_run_stream_has_documented_rationale(self):
        src = pathlib.Path(run_module.__file__).read_text(encoding="utf-8")
        self.assertIn("async-generator function", src)


if __name__ == "__main__":
    unittest.main()
