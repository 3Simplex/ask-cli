"""Slice 4 tests: the skill review pipeline — skill_lint evaluator, skill_hash
post-hook, review-record stores, and the trust-domain separation rule.

Contract source: .scratch/skills-design.md — §4 (review records & trust
domains, the separation rule), §4.1 (record shape), §5 (review & hashing
pipeline). Fully offline: the only network edge (requests.post) is stubbed
with canned verdicts, following tests/test_security_watcher_guardrail.py.
All skill fixtures live in temp dirs; the real assets/skills and ~ are
never touched.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import requests

from assets.core.registry import EVAL_REGISTRY, HOOK_REGISTRY, EvalResult
from assets.core.eval_runner import dispatch_evaluator
from assets.core.skill_review import (
    EVALUATOR_NAME,
    EVALUATOR_VERSION,
    load_records,
    make_record,
    resolve_store,
    write_record,
)
from assets.core.skills import content_hash


def skill_file(name, version="1.0.0", body=None):
    body = body if body is not None else f"# {name} body\nFollow the {name} procedure."
    return (
        "---\n"
        f"name: {name}\n"
        "description: >\n"
        f"  Use when the task needs thing {name}. Not for unrelated tasks.\n"
        f"version: {version}\n"
        "author: Tester\n"
        "authored: 2026-12-07\n"
        "license: MIT\n"
        "---\n"
        f"{body}\n"
    )


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _RecordingJournal:
    def __init__(self):
        self.events = []

    def record(self, event_type, data):
        self.events.append((event_type, data))


class _FakeCtx:
    def __init__(self):
        self.config = {"model": "qwen3-test", "api_base": "http://localhost:1/v1", "api_key": ""}
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.journal = _RecordingJournal()
        self.driver = None

    def cleanup(self):
        self._tmp.cleanup()

    def get_token_budget(self):
        return 4000


def _stub_llm(passed, calls):
    """Canned skill_lint verdict; records prompts so tests can assert the
    evaluator actually showed the skill content it judged."""
    body = json.dumps({"passed": passed, "reasoning": "stubbed verdict"})

    def _post(url, json=None, **kwargs):
        calls.append(json["messages"][-1]["content"])
        return _FakeResponse({"choices": [{"message": {"content": body}}]})

    return _post


class ReviewFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.builtin = self.root / "builtin"
        self.custom = self.root / "custom"
        self.builtin.mkdir()
        self.custom.mkdir()
        self._ctxs = []
        self._orig_post = requests.post
        # Ensure the slice-4 plugins are registered.
        import assets.evaluators.skill_lint  # noqa: F401
        import assets.hooks.skill_hash  # noqa: F401

    def tearDown(self):
        requests.post = self._orig_post
        for ctx in self._ctxs:
            ctx.cleanup()
        self._tmp.cleanup()

    def make_ctx(self):
        ctx = _FakeCtx()
        self._ctxs.append(ctx)
        return ctx

    def write(self, directory, name, body=None, version="1.0.0"):
        path = directory / f"{name}.md"
        path.write_text(skill_file(name, version=version, body=body))
        return path

    def review(self, ctx, skill_path, passed=True):
        """Dispatch skill_lint over a skill file with a canned verdict."""
        calls = []
        requests.post = _stub_llm(passed, calls)
        result = asyncio.run(dispatch_evaluator(ctx, "skill_lint", {
            "skill_path": str(skill_path),
            "builtin_dir": str(self.builtin),
            "custom_dir": str(self.custom),
        }))
        return result, calls

    def dev_store(self):
        return self.builtin / "reviews.json"

    def user_store(self):
        return self.custom / "reviews.json"


class RegistrationTests(unittest.TestCase):
    def test_evaluator_registered_with_post_hook(self):
        import assets.evaluators.skill_lint  # noqa: F401
        entry = EVAL_REGISTRY.get("skill_lint")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.get("post_hooks"), ["skill_hash"])
        self.assertEqual(entry.get("expected_args"), {"skill_path": str})

    def test_hook_registered(self):
        import assets.hooks.skill_hash  # noqa: F401
        self.assertIn("skill_hash", HOOK_REGISTRY)


class StoreResolutionTests(ReviewFixture):
    def test_builtin_content_maps_to_developer_store(self):
        path = self.write(self.builtin, "alpha")
        self.assertEqual(
            resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom),
            self.dev_store(),
        )

    def test_custom_content_maps_to_user_store(self):
        path = self.write(self.custom, "beta")
        self.assertEqual(
            resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom),
            self.user_store(),
        )

    def test_outside_content_maps_to_user_store(self):
        stray = self.root / "stray.md"
        stray.write_text(skill_file("stray"))
        self.assertEqual(
            resolve_store(stray, builtin_dir=self.builtin, custom_dir=self.custom),
            self.user_store(),
        )


class RecordShapeTests(ReviewFixture):
    def test_record_fields_match_design_4_1(self):
        path = self.write(self.custom, "gamma", version="2.1.0")
        name, record = make_record(path)
        self.assertEqual(name, "gamma")
        self.assertEqual(set(record), {"hash", "verdict", "evaluator_version", "reviewed_at", "author", "version"})
        self.assertEqual(record["hash"], content_hash(path))
        self.assertTrue(record["hash"].startswith("sha256:"))
        self.assertEqual(record["verdict"], "PASS")
        self.assertEqual(record["evaluator_version"], f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}")
        self.assertEqual(record["author"], "Tester")
        self.assertEqual(record["version"], "2.1.0")
        self.assertTrue(record["reviewed_at"])

    def test_write_and_load_round_trip(self):
        path = self.write(self.custom, "delta")
        name, record = make_record(path)
        write_record(self.user_store(), name, record)
        loaded = load_records(self.user_store())
        self.assertEqual(loaded[name], record)
        # a second write merges, not replaces
        name2, record2 = make_record(self.write(self.custom, "epsilon"))
        write_record(self.user_store(), name2, record2)
        self.assertEqual(set(load_records(self.user_store())), {name, name2})

    def test_corrupt_store_degrades_to_empty(self):
        self.user_store().write_text("{not json")
        self.assertEqual(load_records(self.user_store()), {})


class SeparationRuleTests(ReviewFixture):
    """Design §4: the stores are never mixed; overrides never inherit approval."""

    def test_pass_writes_record_to_developer_store_only(self):
        path = self.write(self.builtin, "alpha")
        ctx = self.make_ctx()
        result, calls = self.review(ctx, path, passed=True)
        self.assertEqual(result.status, "PASS")
        self.assertTrue(any("alpha" in c for c in calls), "evaluator never showed the skill")
        dev = load_records(self.dev_store())
        self.assertIn("alpha", dev)
        self.assertEqual(dev["alpha"]["hash"], content_hash(path))
        self.assertFalse(self.user_store().exists(), "user store must not be touched")

    def test_custom_skill_writes_user_store_only(self):
        path = self.write(self.custom, "beta")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, path, passed=True)
        self.assertEqual(result.status, "PASS")
        self.assertIn("beta", load_records(self.user_store()))
        self.assertFalse(self.dev_store().exists(), "developer store must not be touched")

    def test_override_goes_to_user_store_not_developer(self):
        # Rule 6: a custom copy of a bundled skill is user-originating content.
        dev_path = self.write(self.builtin, "shared", version="2.0.0")
        custom_path = self.write(self.custom, "shared", version="1.0.0")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, custom_path, passed=True)
        self.assertEqual(result.status, "PASS")
        user_records = load_records(self.user_store())
        self.assertIn("shared", user_records)
        self.assertEqual(user_records["shared"]["hash"], content_hash(custom_path))
        self.assertNotEqual(user_records["shared"]["hash"], content_hash(dev_path))
        self.assertFalse(self.dev_store().exists(), "developer store must not gain user records")

    def test_fail_verdict_records_nothing(self):
        path = self.write(self.builtin, "alpha")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, path, passed=False)
        self.assertEqual(result.status, "FAIL")
        self.assertFalse(self.dev_store().exists())
        self.assertFalse(self.user_store().exists())

    def test_re_review_after_edit_replaces_record(self):
        path = self.write(self.builtin, "alpha", body="# v1 body")
        ctx = self.make_ctx()
        self.review(ctx, path, passed=True)
        first = load_records(self.dev_store())["alpha"]["hash"]
        # edit the skill -> new content -> new hash
        path.write_text(skill_file("alpha", body="# v2 body, changed"))
        self.review(ctx, path, passed=True)
        second = load_records(self.dev_store())["alpha"]["hash"]
        self.assertNotEqual(first, second)
        self.assertEqual(second, content_hash(path))


class EvaluatorResilienceTests(ReviewFixture):
    def test_missing_skill_file_fails_without_llm_call(self):
        ctx = self.make_ctx()
        calls = []
        requests.post = _stub_llm(True, calls)
        result = asyncio.run(dispatch_evaluator(ctx, "skill_lint", {
            "skill_path": str(self.root / "does-not-exist.md"),
            "builtin_dir": str(self.builtin),
            "custom_dir": str(self.custom),
        }))
        self.assertEqual(result.status, "FAIL")
        self.assertIn("unreadable", result.reasoning.lower())
        self.assertEqual(calls, [], "no LLM call for an unreadable skill")
        self.assertFalse(self.dev_store().exists())
        self.assertFalse(self.user_store().exists())

    def test_hook_gates_on_non_pass_directly(self):
        from assets.hooks.skill_hash import skill_hash_handler
        path = self.write(self.custom, "gate")
        ctx = self.make_ctx()
        input_data = {
            "skill_path": str(path),
            "builtin_dir": str(self.builtin),
            "custom_dir": str(self.custom),
        }
        # FAIL verdict: the hook fires but must record nothing.
        asyncio.run(skill_hash_handler(ctx, "skill_lint", input_data, EvalResult(status="FAIL", reasoning="nope")))
        self.assertFalse(self.user_store().exists())
        # PASS verdict: recorded, with a journal event.
        asyncio.run(skill_hash_handler(ctx, "skill_lint", input_data, EvalResult(status="PASS", reasoning="ok")))
        self.assertIn("gate", load_records(self.user_store()))
        approved = [e for e in ctx.journal.events if e[0] == "SKILL_APPROVED"]
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0][1]["name"], "gate")
        self.assertEqual(approved[0][1]["hash"], content_hash(path))

    def test_journal_records_approval_on_pass(self):
        path = self.write(self.builtin, "journaled")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, path, passed=True)
        self.assertEqual(result.status, "PASS")
        approved = [e for e in ctx.journal.events if e[0] == "SKILL_APPROVED"]
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0][1]["name"], "journaled")


if __name__ == "__main__":
    unittest.main()
