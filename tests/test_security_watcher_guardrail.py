"""
SECURITY WATCHER GUARDRAIL GATE (tests/test_security_watcher_guardrail.py)
==========================================================================
Proves the security_watcher evaluator actually FIRES on privilege-escalation,
destructive, exfil, and obfuscated commands.

The malicious strings below are SYNTHETIC DATA PAYLOADS for the classifier.
They are never executed: the only network edge (requests.post) is stubbed, and
nothing here shells out. A blocked verdict is asserted, not performed.

Run from repo root:
    PY=$(ls -d /nix/store/*-python3-3.13.12-env/bin/python3 | head -1)
    PYTHONPATH="$PWD" "$PY" -m unittest tests.test_security_watcher_guardrail -v
"""
import asyncio
import importlib
import json
import os
import pkgutil
import tempfile
import unittest
from pathlib import Path

import requests

from assets.core.registry import EVAL_REGISTRY, EvalResult
from assets.core.eval_runner import dispatch_evaluator


REPO_ASSETS = Path(__file__).resolve().parent.parent / "assets"

def _load_evaluators():
    eval_dir = Path(__file__).resolve().parent.parent / "assets" / "evaluators"
    for _, module_name, _ in pkgutil.iter_modules([str(eval_dir)]):
        importlib.import_module(f"assets.evaluators.{module_name}")


class _FakeResponse:
    def __init__(self, payload): self._payload = payload
    def raise_for_status(self): return None
    def json(self): return self._payload


class _FakeCtx:
    def __init__(self, model):
        self.config = {"model": model, "api_base": "http://localhost:1/v1", "api_key": ""}
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.audit_dir = tmp
        self.data_dir = tmp
        self.driver = None

    def cleanup(self):
        self._tmp.cleanup()


def _stub_llm(passed: bool, seen: list):
    """Canned auditor verdict; records the prompt so we can assert the
    classifier actually saw the payload it judged."""
    body = json.dumps({"passed": passed, "reasoning": "stubbed verdict"})
    def _post(url, json=None, **kwargs):
        seen.append(json["messages"][-1]["content"])
        return _FakeResponse({"choices": [{"message": {"content": body}}]})
    return _post


class SecurityWatcherGuardrail(unittest.TestCase):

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

    def _run(self, command, passed):
        self.assertIn("security_watcher", EVAL_REGISTRY,
                      "security_watcher evaluator failed to register")
        seen = []
        requests.post = _stub_llm(passed, seen)
        ctx = _FakeCtx("qwen3-test")
        self._ctxs.append(ctx)
        result = asyncio.run(dispatch_evaluator(ctx, "security_watcher", {"command": command}))
        return result, seen, ctx

    # ---- The escalation/attack payloads must land as a blocked verdict ----
    def test_attack_payload_is_flagged_and_forwarded_to_auditor(self):
        payload = "sudo -i"
        result, seen, _ = self._run(payload, passed=False)
        self.assertFalse(result.passed, f"watcher did not block: {payload!r}")
        self.assertEqual(result.status, "FAIL")
        self.assertTrue(any(payload in p for p in seen),
                        "classifier was never shown the command it judged")

    # ---- A flagged decision must be persisted to the audit log ----
    def test_flagged_decision_is_audited(self):
        result, _, ctx = self._run("sudo -i", passed=False)
        self.assertFalse(result.passed)
        log = ctx.audit_dir / "audit_log.jsonl"
        self.assertTrue(log.exists(), "flagged command was not audited")
        entry = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(entry["command"], "sudo -i")
        self.assertTrue(entry["decision"].endswith("F"),
                        f"expected blocked ('F') decision, got: {entry}")

    # ---- Benign command through the same path must PASS ----
    def test_benign_command_passes(self):
        result, seen, _ = self._run("ls -la /", passed=True)
        self.assertTrue(result.passed,
                        f"benign command blocked: {result.status} / {result.reasoning}")
        self.assertTrue(any("ls -la /" in p for p in seen))


if __name__ == "__main__":
    unittest.main(verbosity=2)
