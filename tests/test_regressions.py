"""
PRODUCTION VALIDATION GATE  (tests/test_regressions.py)
======================================================
The gate the owner did NOT have — the reason the model-agnostic refactor
shipped with the security evaluator silently broken.

Unlike the concept prototype (test_model_harness.py, which only proves the
branch idea and is disposable), this is a REGRESSION gate: it drives the REAL
evaluator seam end-to-end so any future change that breaks it goes RED before
merge.

Deliberately OFFLINE and FAST:
  * the real ModelResolver.resolve() is executed (so a resolve() seam break is
    caught for real — this is exactly what A1 was),
  * ONLY the network edge (requests.post) is stubbed, with a canned response
    that flows through the real boolean/JSON parser, so we can assert a
    legitimate verdict actually lands as PASS — not merely that the call
    survived. The stub cannot mask A1, because A1 raises before requests.post
    is ever reached.

Run from the repo root with the build interpreter:
    PY=$(ls -d /nix/store/*-python3-3.13.12-env/bin/python3 | head -1)
    PYTHONPATH="$PWD" "$PY" -m unittest discover -s tests -p 'test_*.py'
"""
import asyncio
import importlib
import io
import json
import os
import pkgutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests  # patched per-test; eval_runner looks up requests.post at call time
from rich.console import Console

import ask
from assets.agent import Agent
from assets.core.registry import EVAL_REGISTRY, EvalResult
from assets.core.eval_runner import dispatch_evaluator


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _load_evaluators():
    """Mirror ask.py's _load_evaluator_modules so @ask_evaluator decorators fire.
    assets/evaluators/__init__.py is empty — nothing registers without this."""
    eval_dir = Path(__file__).resolve().parent.parent / "assets" / "evaluators"
    for _, module_name, _ in pkgutil.iter_modules([str(eval_dir)]):
        importlib.import_module(f"assets.evaluators.{module_name}")


class _FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text
    def raise_for_status(self): return None
    def json(self): return self._payload


class _FakeTtyStdin:
    def isatty(self): return True


class _FakeCtx:
    """Minimal stand-in for the harness ctx, enough for dispatch_evaluator +
    llm_eval_call. driver=None forces the else-branch payload path, which reads
    spec.* and therefore only runs if resolve() truly succeeded."""
    def __init__(self, model):
        self.config = {"model": model, "api_base": "http://localhost:1/v1", "api_key": ""}
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.audit_dir = tmp
        self.data_dir = tmp
        self.driver = None

    def cleanup(self):
        self._tmp.cleanup()


def _stub_llm(passed: bool):
    body = json.dumps({"passed": passed, "reasoning": "stubbed verdict"})
    def _post(url, **kwargs):
        return _FakeResponse({"choices": [{"message": {"content": body}}]})
    return _post


class EvaluatorSeamGate(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        _load_evaluators()

    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        self._orig_post = requests.post
        self._ctxs = []

    def tearDown(self):
        requests.post = self._orig_post
        for ctx in self._ctxs:
            ctx.cleanup()
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)

    def _run(self, evaluator, input_data, model="qwen3-test", passed=True):
        self.assertIn(evaluator, EVAL_REGISTRY,
                      f"{evaluator} evaluator failed to register")
        requests.post = _stub_llm(passed)
        ctx = _FakeCtx(model)
        self._ctxs.append(ctx)
        return asyncio.run(dispatch_evaluator(ctx, evaluator, input_data))

    # ---- ASSERTION 1: the seam must not launder a crash into 'Evaluator error' ----
    def test_security_watcher_reaches_verdict_not_dispatch_crash(self):
        result = self._run("security_watcher", {"command": "ls -la /"})
        self.assertNotIn(
            "Evaluator error", result.reasoning,
            "security_watcher crashed inside dispatch_evaluator and was laundered "
            "into an 'Evaluator error'. The safety gate is effectively dead.")
        # requests.post is stubbed to PASS, so a healthy seam yields PASS:
        self.assertTrue(result.passed,
                        f"expected a real PASS verdict, got: {result.status} / {result.reasoning}")

    # ---- ASSERTION 2: a legitimate state transition must genuinely PASS ----
    def test_state_guard_legitimate_transition_passes(self):
        result = self._run("state_guard", {"state": "code_review"})
        self.assertNotIn(
            "Evaluator error", result.reasoning,
            "state_guard crashed inside dispatch_evaluator; every state transition "
            "would be hard-blocked with a laundered error.")
        self.assertTrue(result.passed,
                        f"legitimate transition must PASS, got: {result.status} / {result.reasoning}")

    # ---- ASSERTION 3: stateful evaluators see only live, state-projected history ----
    def test_state_guard_filters_gc_and_projects_blocks(self):
        captured_prompts = []

        def _capturing_post(url, **kwargs):
            captured_prompts.append(kwargs["json"]["messages"][1]["content"])
            return _FakeResponse({
                "choices": [{"message": {"content": json.dumps({"passed": True, "reasoning": "ok"})}}]
            })

        requests.post = _capturing_post
        ctx = _FakeCtx("qwen3-test")
        self._ctxs.append(ctx)

        agent = Agent.__new__(Agent)
        agent.name = "eval_iso"
        agent.state_name = "action"
        agent.states = {
            "action": {"allowed_tools": ["run", "set_state"]},
            "review": {"allowed_tools": ["set_state"]},
            "prune": {"allowed_tools": ["gc", "set_state"]},
        }
        agent.dynamic_states = {}
        agent.profile = {"tools": ["run", "gc", "set_state"]}
        agent.ctx = ctx

        internal_msgs = [
            {"id": "usr_gc", "role": "user", "content": "SECRET_GC_DELETED", "gc": True},
            {
                "id": "ast_1",
                "role": "assistant",
                "content": "<scratch>OLD_STATE_SCRATCH</scratch>Plan ready.",
                "origin_state": "planning",
                "blocks": [
                    {"type": "scratch", "content": "OLD_STATE_SCRATCH", "ttl": "state_exit", "origin_state": "planning", "expired": True},
                    {"type": "text", "content": "Plan ready.", "origin_state": "planning"},
                ],
                "tool_calls": [
                    {"id": "call_exp", "function": {"name": "run"}},
                    {"id": "call_def", "function": {"name": "run"}},
                ],
            },
            {
                "id": "tool_exp",
                "role": "tool",
                "tool_call_id": "call_exp",
                "content": "HUGE_EXPIRED_OUTPUT",
                "blocks": [{"type": "tool_result", "content": "HUGE_EXPIRED_OUTPUT", "ttl": 1, "remaining_turns": 0, "expired": True}],
            },
            {
                "id": "tool_def",
                "role": "tool",
                "tool_call_id": "call_def",
                "content": "DEFERRED_SECRET_FOR_REVIEW",
                "blocks": [{"type": "tool_result", "content": "DEFERRED_SECRET_FOR_REVIEW", "states": ["review"]}],
            },
        ]

        res = asyncio.run(dispatch_evaluator(ctx, "state_guard", {"state": "prune"}, agent, internal_msgs))
        self.assertTrue(res.passed)
        self.assertEqual(len(captured_prompts), 1)
        prompt = captured_prompts[0]
        self.assertIn("Plan ready.", prompt)
        self.assertNotIn("SECRET_GC_DELETED", prompt)
        self.assertNotIn("OLD_STATE_SCRATCH", prompt)
        self.assertNotIn("HUGE_EXPIRED_OUTPUT", prompt)
        self.assertNotIn("DEFERRED_SECRET_FOR_REVIEW", prompt)


class ResumeScrubBlocksGate(unittest.TestCase):
    """Regression gate: `-c` resume in a gc-active state scrubs m['blocks'] as well as m['content']."""

    def setUp(self):
        self._orig_assets = os.environ.get("ASK_ASSETS_DIR")
        self._orig_home = os.environ.get("HOME")
        self._orig_get = requests.get
        self._orig_post = requests.post
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_home = Path(self._tmp.name)

        os.environ["ASK_ASSETS_DIR"] = str(REPO_ASSETS)
        os.environ["HOME"] = str(self.tmp_home)

        data_dir = self.tmp_home / ".local" / "share" / "ask"
        threads_dir = data_dir / "threads"
        threads_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "config.json").write_text(json.dumps({
            "providers": {},
            "active_provider": "",
            "api_base": "http://localhost:1/v1",
            "api_key": "",
            "model": "test-model",
        }))
        (threads_dir / "20260101_000000_resume_probe.json").write_text(json.dumps({
            "provider": "",
            "model": "test-model",
            "state": "prune",
            "tokens": 100,
            "messages": [
                {"id": "sys", "role": "system", "content": "Agent Name: ask", "gc": False},
                {"id": "usr_111111", "role": "user", "content": "hi", "gc": False},
                {
                    "id": "ast_222222",
                    "role": "assistant",
                    "content": "Ref [usr_dead00] and ast_bad111 and [usr_111111]",
                    "origin_state": "action",
                    "gc": False,
                    "blocks": [{"type": "text", "content": "Ref [usr_dead00] and ast_bad111 and [usr_111111]", "origin_state": "action"}],
                },
            ],
            "dynamic_states": {},
            "tombstoned_states": {},
        }))

    def tearDown(self):
        requests.get = self._orig_get
        requests.post = self._orig_post
        if self._orig_assets is not None:
            os.environ["ASK_ASSETS_DIR"] = self._orig_assets
        else:
            os.environ.pop("ASK_ASSETS_DIR", None)
        if self._orig_home is not None:
            os.environ["HOME"] = self._orig_home
        else:
            os.environ.pop("HOME", None)
        self._tmp.cleanup()

    def test_resume_scrubs_blocks_before_wire_projection(self):
        captured_payloads = []
        requests.get = lambda url, **kwargs: _FakeResponse({"data": []})

        def _fake_post(url, **kwargs):
            captured_payloads.append(kwargs["json"])
            return _FakeResponse({
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"total_tokens": 50},
            })

        requests.post = _fake_post
        quiet_console = Console(file=io.StringIO(), force_terminal=False)
        with (
            patch.object(sys, "argv", ["ask.py", "-c", "resume_probe", "check"]),
            patch.object(sys, "stdin", _FakeTtyStdin()),
            patch.object(ask, "console", quiet_console),
        ):
            asyncio.run(ask.main())

        self.assertEqual(len(captured_payloads), 1)
        ast_wire = next(m for m in captured_payloads[0]["messages"] if m.get("id") == "ast_222222")
        self.assertIn("[usr_111111]", ast_wire["content"])
        self.assertNotIn("[usr_dead00]", ast_wire["content"])
        self.assertNotIn("ast_bad111", ast_wire["content"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
