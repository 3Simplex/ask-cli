"""Tests for the skill review pipeline — skill_lint evaluator, skill_hash
post-hook, review-record stores, and trust-domain separation.

Contract source: docs/skills.md. Fully offline: the only network edge
(requests.post) is stubbed with canned verdicts, following
tests/test_security_watcher_guardrail.py.
All skill fixtures live in temp dirs; the real assets/skills and ~ are
never touched.
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import requests

from assets.core.registry import EVAL_REGISTRY, HOOK_REGISTRY, EvalResult
from assets.core.eval_runner import dispatch_evaluator
from assets.core.skill_review import (
    EVALUATOR_NAME,
    EVALUATOR_VERSION,
    is_script_like,
    load_records,
    make_record,
    prune_stale_records,
    resolve_store,
    trust_record,
    write_record,
)
from assets.core.skills import SKILL_EOF_MARKER, content_hash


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
        f"{SKILL_EOF_MARKER}\n"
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


class ContainedWithinTests(unittest.TestCase):
    """Outcome-containment helper behind the skill:// access backstop.

    _contained_within tests the RESOLVED outcome (does the path land inside
    root?), not the mechanism (is the final component a symlink?). A regular
    file inside a symlinked intermediate directory is caught; per-component
    is_symlink() checks miss it.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.root / "skill").mkdir()

    def test_regular_file_inside_root_is_contained(self):
        from assets.core.skill_review import _contained_within
        f = self.root / "skill" / "references" / "r.md"
        f.parent.mkdir()
        f.write_text("ok")
        self.assertTrue(_contained_within(self.root / "skill", f))

    def test_file_inside_symlinked_intermediate_dir_is_not_contained(self):
        from assets.core.skill_review import _contained_within
        outside = self.root / "outside"
        outside.mkdir()
        target = outside / "secret.md"
        target.write_text("secret")
        (self.root / "skill" / "references").mkdir()
        (self.root / "skill" / "references" / "evil_dir").symlink_to(outside)
        # The FILE is a regular file (is_symlink() False) inside a symlinked dir:
        candidate = self.root / "skill" / "references" / "evil_dir" / "secret.md"
        self.assertFalse(candidate.is_symlink())
        self.assertFalse(_contained_within(self.root / "skill", candidate))

    def test_symlink_inside_root_stays_contained(self):
        from assets.core.skill_review import _contained_within
        inner = self.root / "skill" / "references" / "r.md"
        inner.parent.mkdir()
        inner.write_text("innocent")
        alias = self.root / "skill" / "references" / "alias.md"
        alias.symlink_to(inner)
        self.assertTrue(_contained_within(self.root / "skill", alias))

    def test_broken_link_to_outside_path_fails_closed(self):
        from assets.core.skill_review import _contained_within
        missing = self.root / "gone.md"
        broken = self.root / "skill" / "references" / "broken.md"
        broken.parent.mkdir()
        broken.symlink_to(missing)
        self.assertFalse(_contained_within(self.root / "skill", broken))

    def test_broken_relative_link_inside_root_is_contained_but_inert(self):
        # Inertness semantics: a broken link UNDER the folder root resolves
        # INSIDE the root, so containment is satisfied; access fails later
        # (read/content_hash -> "unreadable"), not at the containment check.
        from assets.core.skill_review import _contained_within
        broken = self.root / "skill" / "references" / "broken.md"
        broken.parent.mkdir()
        broken.symlink_to(broken.parent / "nope.md")
        self.assertTrue(_contained_within(self.root / "skill", broken))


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


class ShadowRoutingTests(unittest.TestCase):
    """resolve_store must follow the content's ACTUAL location, not the
    wrapper's ASK_ASSETS_DIR. The packaged CLI exports ASK_ASSETS_DIR at the
    nix-store copy, which shadows a working-tree assets/skills; without the
    candidate routing, reviewing a checkout skill would misroute its record to
    the user store. These tests pin that routing. resolve_store is pure path
    arithmetic (it never writes), so asserting on the returned path is safe.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._orig_env = os.environ.get("ASK_ASSETS_DIR")
        # The real checkout's built-in skills dir, derived from this file.
        self.checkout_skills = (Path(__file__).resolve().parent.parent / "assets" / "skills").resolve()
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop("ASK_ASSETS_DIR", None)
        else:
            os.environ["ASK_ASSETS_DIR"] = self._orig_env

    def _set_shadow(self):
        fake = self.root / "store-assets"
        (fake / "skills").mkdir(parents=True, exist_ok=True)
        os.environ["ASK_ASSETS_DIR"] = str(fake)
        return fake

    def test_checkout_skill_routes_to_checkout_store_under_shadow(self):
        # Simulate the packaged CLI: ASK_ASSETS_DIR points at a store copy.
        self._set_shadow()
        working_tree_skill = self.checkout_skills / "some-skill.md"
        store = resolve_store(working_tree_skill)
        # Must land on the CHECKOUT developer store, not the shadowed copy and
        # not the user store.
        self.assertEqual(store, (self.checkout_skills / "reviews.json").resolve())

    def test_shadowed_skill_routes_to_shadow_store(self):
        # The packaged-runtime case: a skill that genuinely lives under the
        # ASK_ASSETS_DIR copy still routes to that copy's developer store.
        fake = self._set_shadow()
        shadowed_skill = fake / "skills" / "shipped.md"
        store = resolve_store(shadowed_skill)
        self.assertEqual(store, (fake / "skills" / "reviews.json").resolve())

    def test_custom_skill_still_routes_to_user_store_under_shadow(self):
        # Shadowing must not hijack genuinely user-originating content.
        self._set_shadow()
        custom = self.root / "custom"
        custom.mkdir()
        stray = custom / "mine.md"
        stray.write_text(skill_file("mine"))
        store = resolve_store(stray, custom_dir=custom)
        self.assertEqual(store, (custom / "reviews.json").resolve())

    def test_candidates_include_checkout_when_shadowed(self):
        # With ASK_ASSETS_DIR set, the candidate list must offer BOTH the
        # shadowed default and the real checkout dir (so routing can match).
        self._set_shadow()
        from assets.core.skill_review import _builtin_dir_candidates
        candidates = _builtin_dir_candidates()
        self.assertIn(self.checkout_skills, candidates)
        # The shadowed default comes first; the checkout is the fallback.
        self.assertEqual(candidates[0], Path(os.environ["ASK_ASSETS_DIR"]).resolve() / "skills")


class StructuralRoutingTests(unittest.TestCase):
    """Trust-domain routing follows the CONTENT's layout, not the runtime
    environment. A skill under an `<...>/assets/skills` tree belongs to that
    tree's developer store REGARDLESS of ASK_ASSETS_DIR or where the running
    module was built. This is what makes the intended invocation —
    `ask -e skill_lint assets/skills/<name>/SKILL.md` through the installed
    binary (whose own module + ASK_ASSETS_DIR point at the nix store) — land
    the record in the repo's developer store, with no env-var management.
    resolve_store is pure path arithmetic (it never writes)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._orig_env = os.environ.get("ASK_ASSETS_DIR")
        self.addCleanup(self._tmp.cleanup)

    def tearDown(self):
        if self._orig_env is None:
            os.environ.pop("ASK_ASSETS_DIR", None)
        else:
            os.environ["ASK_ASSETS_DIR"] = self._orig_env

    def _repo_skill(self, rel="assets/skills/nixos-generation/SKILL.md"):
        skill = self.root / rel
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(skill_file("nixos-generation"))
        return skill

    def test_repo_skill_routes_to_repo_store_under_installed_env(self):
        # Simulate the installed binary: ASK_ASSETS_DIR points at a nix-store
        # copy that has nothing to do with this checkout.
        fake_store = self.root / "nix-store" / "ask-cli-3.0" / "share" / "ask" / "assets"
        (fake_store / "skills").mkdir(parents=True)
        os.environ["ASK_ASSETS_DIR"] = str(fake_store)
        skill = self._repo_skill()
        store = resolve_store(skill)
        # Must land in the REPO's developer store — not the store copy, not user.
        self.assertEqual(store, ((self.root / "assets" / "skills") / "reviews.json").resolve())

    def test_store_copy_skill_routes_to_store_copy(self):
        # A skill genuinely under the ASK_ASSETS_DIR tree still routes there.
        fake_store = self.root / "store" / "share" / "ask" / "assets"
        (fake_store / "skills").mkdir(parents=True)
        os.environ["ASK_ASSETS_DIR"] = str(fake_store)
        skill = fake_store / "skills" / "shipped.md"
        skill.write_text(skill_file("shipped"))
        self.assertEqual(store_for := resolve_store(skill), (fake_store / "skills" / "reviews.json").resolve())

    def test_routing_identical_with_and_without_ask_assets_dir(self):
        # The decisive property: the SAME skill path routes identically whether
        # or not ASK_ASSETS_DIR is set (env-independence).
        skill = self._repo_skill()
        os.environ.pop("ASK_ASSETS_DIR", None)
        without = resolve_store(skill)
        os.environ["ASK_ASSETS_DIR"] = str(self.root / "elsewhere")
        with_env = resolve_store(skill)
        self.assertEqual(without, with_env)
        self.assertEqual(without, ((self.root / "assets" / "skills") / "reviews.json").resolve())

    def test_custom_skill_still_routes_to_user_store(self):
        # Structural detection must not hijack genuinely user-originating
        # content (a custom dir is not under an assets/skills tree).
        custom = self.root / "custom"
        custom.mkdir()
        stray = custom / "mine.md"
        stray.write_text(skill_file("mine"))
        os.environ["ASK_ASSETS_DIR"] = str(self.root / "store-assets")
        self.assertEqual(resolve_store(stray, custom_dir=custom), (custom / "reviews.json").resolve())


class RecordShapeTests(ReviewFixture):
    def test_record_fields_match_design_4_1(self):
        path = self.write(self.custom, "gamma", version="2.1.0")
        name, record = make_record(path)
        self.assertEqual(name, "gamma")
        self.assertEqual(set(record), {"hash", "verdict", "executable", "evaluator_version", "reviewed_at", "author", "version"})
        self.assertEqual(record["hash"], content_hash(path))
        self.assertTrue(record["hash"].startswith("sha256:"))
        self.assertEqual(record["verdict"], "PASS")
        # gamma.md is prose: PASS but never executable.
        self.assertFalse(record["executable"])
        self.assertEqual(record["evaluator_version"], f"{EVALUATOR_NAME}@{EVALUATOR_VERSION}")
        self.assertEqual(record["author"], "Tester")
        self.assertEqual(record["version"], "2.1.0")
        self.assertTrue(record["reviewed_at"])


class ExecutableTagTests(ReviewFixture):
    """The review-time executable tag and the superseded-record verdict."""

    def test_is_script_like_by_extension_shebang_and_exec_bit(self):
        sh = self.custom / "s.sh"
        sh.write_text("echo hi\n")
        self.assertTrue(is_script_like(sh))

        py = self.custom / "p.py"
        py.write_text("print(1)\n")
        self.assertTrue(is_script_like(py))

        no_ext = self.custom / "tool"
        no_ext.write_text("#!/bin/sh\necho hi\n")
        self.assertTrue(is_script_like(no_ext))

        prose = self.write(self.custom, "prose")
        self.assertFalse(is_script_like(prose))

        md_with_shebang = self.custom / "sneaky.md"
        md_with_shebang.write_text("#!/bin/sh\nrm -rf /\n")
        self.assertTrue(is_script_like(md_with_shebang))

    def test_is_script_like_fail_closed_matrix(self):
        # The planner is the single classifier: tag True iff dispatchable.
        from assets.core.skill_review import plan_interpreter
        malformed = self.custom / "bad.py"
        malformed.write_text("#!/bin/sh -e\necho hi\n")
        self.assertFalse(is_script_like(malformed))          # flag: MALFORMED
        unsupported = self.custom / "tool.js"
        unsupported.write_text("#!/usr/bin/env node\n")
        self.assertFalse(is_script_like(unsupported))        # node: UNSUPPORTED
        env_py = self.custom / "runner"
        env_py.write_text("#!/usr/bin/env python3\nprint(1)\n")
        self.assertTrue(is_script_like(env_py))               # env python3: PYTHON
        env_flag = self.custom / "envs"
        env_flag.write_text("#!/usr/bin/env -S python3\n")
        self.assertFalse(is_script_like(env_flag))               # env -S: MALFORMED (3 tokens)
        env_alone = self.custom / "envonly.sh"
        env_alone.write_text("#!/usr/bin/env\n")
        self.assertFalse(is_script_like(env_alone))           # env alone: UNSUPPORTED ("env" is not a supported interpreter) — fails closed either way
        trunc = self.custom / "trunc.sh"
        trunc.write_bytes(b"#!" + b"x" * 5000)                # no newline: truncated
        self.assertFalse(is_script_like(trunc))
        # tag <-> dispatch consistency across every fixture THIS method
        # creates — hard existence check: a fixture may never be silently
        # skipped (an if-exists guard here once skipped 5 of 10 entries).
        for name in ("bad.py", "tool.js", "runner", "envs", "envonly.sh", "trunc.sh"):
            f = self.custom / name
            self.assertTrue(f.exists(), f"fixture {name} missing")
            self.assertEqual(
                is_script_like(f), plan_interpreter(f) is not None,
                f"tag/dispatch mismatch for {name}",
            )

    def test_pass_on_script_is_tagged_executable_prose_is_not(self):
        script = self.custom / "helper.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        _, rec_script = make_record(script)
        self.assertTrue(rec_script["executable"])

        prose = self.write(self.custom, "prose")
        _, rec_prose = make_record(prose)
        self.assertFalse(rec_prose["executable"])

    def test_fail_verdict_is_never_executable_even_for_scripts(self):
        script = self.custom / "helper.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        _, rec = make_record(script, verdict="FAIL", reasoning="dangerous")
        self.assertFalse(rec["executable"])

    def test_record_without_version_is_superseded(self):
        path = self.write(self.custom, "legacy")
        store = resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom)
        # A pre-v2 record: hash matches, no evaluator_version field.
        write_record(store, "legacy", {"hash": content_hash(path), "verdict": "PASS"})
        verdict, record = trust_record(path, "legacy", builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(verdict, "superseded")
        self.assertIsNotNone(record)

    def test_record_with_old_version_is_superseded(self):
        path = self.write(self.custom, "old")
        store = resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, "old", {
            "hash": content_hash(path),
            "verdict": "PASS",
            "evaluator_version": "skill_lint@1.0.0",
        })
        verdict, _ = trust_record(path, "old", builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(verdict, "superseded")

    def test_current_version_record_is_trusted_not_superseded(self):
        # No hardcoded version pin here on purpose: a test asserting
        # EVALUATOR_VERSION == "<literal>" would break on the next legitimate
        # bump — which is the whole point of the superseded mechanism. That a
        # record written by current code is trusted (not superseded) is
        # proven by construction: make_record stamps the current version, and
        # RecordShapeTests pins the field format.
        path = self.write(self.custom, "current")
        name, record = make_record(path)
        store = resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)
        verdict, _ = trust_record(path, name, builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(verdict, "trusted")

    def test_tampered_takes_precedence_over_superseded(self):
        path = self.write(self.custom, "both", body="ORIGINAL")
        store = resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, "both", {
            "hash": "sha256:stale-hash",  # hash differs AND version is missing
            "verdict": "PASS",
        })
        verdict, _ = trust_record(path, "both", builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(verdict, "tampered")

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
    """Trust domains (docs/skills.md): stores are never mixed; overrides never inherit approval."""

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

    def test_fail_verdict_is_recorded_with_reasoning(self):
        path = self.write(self.builtin, "alpha")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, path, passed=False)
        self.assertEqual(result.status, "FAIL")
        dev = load_records(self.dev_store())
        self.assertIn("alpha", dev)
        self.assertEqual(dev["alpha"]["verdict"], "FAIL")
        self.assertEqual(dev["alpha"]["hash"], content_hash(path))
        self.assertIn("stubbed verdict", dev["alpha"]["reasoning"])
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
        # FAIL verdict: the hook fires and records the FAIL (with reasoning).
        asyncio.run(skill_hash_handler(ctx, "skill_lint", input_data, EvalResult(status="FAIL", reasoning="nope")))
        rec = load_records(self.user_store())["gate"]
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertEqual(rec["reasoning"], "nope")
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


class SkillAuditLogTests(ReviewFixture):
    """The skill_hash hook audits EVERY review outcome (pass and fail) to a
    durable log, mirroring security_watcher — independent of whether a trust
    record is written (which is PASS-only). The audit log lives under the
    ctx's data_dir (skill_reviews/audit.jsonl); trust records live in the
    per-domain store. Different locations, different concerns."""

    def _read_audit(self, ctx):
        path = Path(ctx.data_dir) / "skill_reviews" / "audit.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_pass_outcome_is_audited_and_recorded(self):
        skill = self.write(self.custom, "good")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, skill, passed=True)
        self.assertEqual(result.status, "PASS")
        entries = self._read_audit(ctx)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["status"], "PASS")
        self.assertTrue(e["decision"].endswith("P"))
        self.assertEqual(e["skill"], str(skill))
        self.assertEqual(e["hash"], content_hash(skill))
        # and the trust record was written too (PASS path)
        self.assertIn("good", load_records(self.user_store()))

    def test_fail_outcome_is_audited_and_recorded(self):
        skill = self.write(self.custom, "bad")
        ctx = self.make_ctx()
        result, _ = self.review(ctx, skill, passed=False)
        self.assertEqual(result.status, "FAIL")
        entries = self._read_audit(ctx)
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual(e["status"], "FAIL")
        self.assertTrue(e["decision"].endswith("F"))
        self.assertEqual(e["hash"], content_hash(skill))
        # FAIL writes a FAIL trust record (fail-fast) — audit line + record
        rec = load_records(self.user_store())["bad"]
        self.assertEqual(rec["verdict"], "FAIL")
        self.assertEqual(rec["hash"], content_hash(skill))

    def test_audit_log_appends_across_reviews(self):
        ctx = self.make_ctx()
        self.review(ctx, self.write(self.custom, "a"), passed=True)
        self.review(ctx, self.write(self.custom, "b"), passed=False)
        entries = self._read_audit(ctx)
        self.assertEqual(len(entries), 2)
        self.assertEqual([e["status"] for e in entries], ["PASS", "FAIL"])

    def test_no_skill_path_no_audit_entry(self):
        from assets.hooks.skill_hash import skill_hash_handler
        ctx = self.make_ctx()
        asyncio.run(skill_hash_handler(ctx, "skill_lint", {}, EvalResult(status="PASS", reasoning="x")))
        self.assertEqual(self._read_audit(ctx), [])
        self.assertFalse(self.user_store().exists())


class ReviewCoveragePolicyTests(ReviewFixture):
    """skill_lint must never PASS a file it did not fully read: the
    end-of-file marker is required as the final non-empty line, and files
    over the review cap FAIL before any LLM call. Silent truncation-and-pass
    is gone — an incomplete review can no longer mint a trust record."""

    def _dispatch(self, ctx, path, passed=True):
        calls = []
        requests.post = _stub_llm(passed, calls)
        result = asyncio.run(dispatch_evaluator(ctx, "skill_lint", {
            "skill_path": str(path),
            "builtin_dir": str(self.builtin),
            "custom_dir": str(self.custom),
        }))
        return result, calls

    def test_missing_eof_marker_fails_without_llm_call(self):
        path = self.root / "nomarker.md"
        path.write_text(
            "---\nname: nomarker\ndescription: >\n  Use when tested. Not for other things.\n"
            "version: 1.0.0\n---\n# body without the marker\n"
        )
        ctx = self.make_ctx()
        result, calls = self._dispatch(ctx, path)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("end-of-file marker", result.reasoning)
        self.assertEqual(calls, [], "no LLM call for a marker-less skill")
        rec = load_records(self.user_store())["nomarker"]
        self.assertEqual(rec["verdict"], "FAIL")  # fail-fast record, not a PASS

    def test_marker_must_be_the_final_line(self):
        # Content AFTER the marker means the file was not properly terminated.
        path = self.root / "midmarker.md"
        path.write_text(
            "---\nname: midmarker\ndescription: >\n  Use when tested. Not for other things.\n"
            "version: 1.0.0\n---\n# body\n<!-- END OF SKILL -->\nsmuggled tail content\n"
        )
        ctx = self.make_ctx()
        result, calls = self._dispatch(ctx, path)
        self.assertEqual(result.status, "FAIL")
        self.assertEqual(calls, [])

    def test_oversized_skill_fails_without_llm_call(self):
        # Properly terminated but over the cap: the marker is unreachable
        # within the reviewed portion -> FAIL, never a truncated PASS.
        path = self.root / "huge.md"
        path.write_text(
            "---\nname: huge\ndescription: >\n  Use when tested. Not for other things.\n"
            "version: 1.0.0\n---\n# body\n" + ("x" * 9000) + f"\n{SKILL_EOF_MARKER}\n"
        )
        ctx = self.make_ctx()
        result, calls = self._dispatch(ctx, path)
        self.assertEqual(result.status, "FAIL")
        self.assertIn("review limit", result.reasoning)
        self.assertEqual(calls, [], "no LLM call for an over-cap skill")
        rec = load_records(self.user_store())["huge"]
        self.assertEqual(rec["verdict"], "FAIL")  # fail-fast record, not a PASS

    def test_complete_small_skill_reaches_the_llm(self):
        path = self.write(self.custom, "small")  # fixture ends with the marker
        ctx = self.make_ctx()
        result, calls = self._dispatch(ctx, path, passed=True)
        self.assertEqual(result.status, "PASS")
        self.assertEqual(len(calls), 1, "the LLM reviewed the complete file")
        self.assertIn(SKILL_EOF_MARKER, calls[0])  # marker visible to the reviewer
        self.assertIn("small", load_records(self.user_store()))  # PASS -> recorded


class FolderSkillReviewTests(ReviewFixture):
    def _write_folder(self, name, script_body="#!/bin/sh\necho ok\n"):
        d = self.custom / name
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(skill_file(name))
        (d / "references" / "ref.md").write_text("Safe reference notes.\n")
        (d / "scripts" / "run.sh").write_text(script_body)
        return d

    def test_folder_review_writes_per_file_pass_records(self):
        d = self._write_folder("folder-ok")
        ctx = self.make_ctx()
        result, calls = self.review(ctx, d, passed=True)
        self.assertEqual(result.status, "PASS")
        self.assertEqual(len(calls), 3)
        records = load_records(self.user_store())
        for rel in ("SKILL.md", "references/ref.md", "scripts/run.sh"):
            key = f"folder-ok/{rel}"
            self.assertIn(key, records)
            self.assertEqual(records[key]["verdict"], "PASS")
            self.assertEqual(records[key]["hash"], content_hash(d / rel))

    def test_folder_review_stops_on_unsafe_script_and_caches_fail(self):
        d = self._write_folder("folder-bad", script_body="#!/bin/sh\nrm -rf /\n")
        ctx = self.make_ctx()
        calls = []
        verdicts = [
            json.dumps({"passed": True, "reasoning": "entry ok"}),
            json.dumps({"passed": True, "reasoning": "ref ok"}),
            json.dumps({"passed": False, "reasoning": "destructive rm -rf"}),
        ]
        requests.post = lambda url, json=None, **kw: (calls.append(json), _FakeResponse({"choices": [{"message": {"content": verdicts.pop(0)}}]}))[1]
        result = asyncio.run(dispatch_evaluator(ctx, "skill_lint", {
            "skill_path": str(d), "builtin_dir": str(self.builtin), "custom_dir": str(self.custom),
        }))
        self.assertEqual(result.status, "FAIL")
        self.assertIn("scripts/run.sh", result.reasoning)
        records = load_records(self.user_store())
        self.assertEqual(records["folder-bad/SKILL.md"]["verdict"], "PASS")
        self.assertEqual(records["folder-bad/scripts/run.sh"]["verdict"], "FAIL")

    def test_custom_folder_with_escaping_symlink_is_substance_reviewed_not_containment_failed(self):
        # Custom-domain skills keep full symlink flexibility (docs/skills.md):
        # the reviewer judges SUBSTANCE only. Containment for SHIPPED skills is
        # enforced by the trust gate (non-sticky) and check_skills.py at build
        # time. Previously this configuration hard-FAILed with a verdict bound
        # to SKILL.md's hash, poisoning the user store for a documented-legal
        # setup.
        d = self._write_folder("folder-external-ref")
        outside = self.root / "outside-target.md"
        outside.write_text("External but small.\n")
        (d / "references" / "escape.md").symlink_to(outside)
        ctx = self.make_ctx()
        result, calls = self.review(ctx, d, passed=True)
        self.assertEqual(result.status, "PASS")
        self.assertTrue(calls, "reviewer must judge substance, not reject on structure")
        self.assertNotIn("symlink", (result.reasoning or "").lower())
        records = load_records(self.user_store())
        self.assertEqual({r["verdict"] for r in records.values()}, {"PASS"})
        self.assertIn("folder-external-ref/references/escape.md", records)

    def test_binary_companion_file_fails_without_llm_call(self):
        d = self._write_folder("folder-bin")
        (d / "references" / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
        ctx = self.make_ctx()
        calls = []
        requests.post = _stub_llm(True, calls)
        result = asyncio.run(dispatch_evaluator(ctx, "skill_lint", {
            "skill_path": str(d), "builtin_dir": str(self.builtin), "custom_dir": str(self.custom),
        }))
        self.assertEqual(result.status, "FAIL")
        self.assertIn("binary", result.reasoning.lower())


class PruneStaleRecordsTests(unittest.TestCase):
    """prune_stale_records drops records whose keyed file is gone (proposal #1).

    The store is the source of truth for CURRENT verdicts, so dead records
    are pruned; the audit log is append-only and never touched.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.builtin = self.root / "assets" / "skills"
        self.custom = self.root / "custom"
        self.builtin.mkdir(parents=True)
        self.custom.mkdir(parents=True)

    def _file_skill(self, d, name):
        f = d / f"{name}.md"
        f.write_text(f"---\nname: {name}\ndescription: d\nversion: 1.0.0\n---\nbody\n")
        return f

    def _folder_skill(self, d, name):
        root = d / name
        (root / "references").mkdir(parents=True)
        (root / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\nversion: 1.0.0\n---\nbody\n")
        (root / "references" / "r.md").write_text("ref")
        return root

    def test_developer_store_prunes_deleted_file_records(self):
        live = self._file_skill(self.builtin, "a")
        folder = self._folder_skill(self.builtin, "f")
        store = self.builtin / "reviews.json"
        write_record(store, "a", {"hash": content_hash(live), "verdict": "PASS"})
        write_record(store, "f/SKILL.md", {"hash": content_hash(folder / "SKILL.md"), "verdict": "PASS"})
        write_record(store, "f/references/r.md", {"hash": content_hash(folder / "references" / "r.md"), "verdict": "PASS"})
        write_record(store, "gone.md", {"hash": "sha256:dead", "verdict": "PASS"})

        dropped = prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(dropped, ["gone.md"])
        self.assertEqual(set(load_records(store)), {"a", "f/SKILL.md", "f/references/r.md"})

    def test_deleted_companion_record_pruned_but_siblings_kept(self):
        folder = self._folder_skill(self.builtin, "f")
        store = self.builtin / "reviews.json"
        write_record(store, "f/SKILL.md", {"hash": "x", "verdict": "PASS"})
        write_record(store, "f/references/r.md", {"hash": "y", "verdict": "PASS"})
        (folder / "references" / "r.md").unlink()
        dropped = prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(dropped, ["f/references/r.md"])
        self.assertEqual(set(load_records(store)), {"f/SKILL.md"})

    def test_user_store_prunes_against_custom_dir_only(self):
        live = self._file_skill(self.custom, "keep")
        store = self.custom / "reviews.json"
        write_record(store, "keep", {"hash": content_hash(live), "verdict": "PASS"})
        write_record(store, "deleted", {"hash": "sha256:z", "verdict": "PASS"})
        dropped = prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(dropped, ["deleted"])
        self.assertEqual(set(load_records(store)), {"keep"})

    def test_store_outside_both_domains_is_untouched(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        store = outside / "reviews.json"
        write_record(store, "orphan", {"hash": "sha256:z", "verdict": "PASS"})
        self.assertEqual(prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom), [])
        self.assertEqual(set(load_records(store)), {"orphan"})

    def test_noop_when_store_missing_or_empty(self):
        missing = self.custom / "reviews.json"
        self.assertEqual(prune_stale_records(missing, builtin_dir=self.builtin, custom_dir=self.custom), [])
        store = self.custom / "reviews.json"
        store.write_text("{}\n")
        self.assertEqual(prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom), [])

    def test_invalid_but_present_skill_file_is_not_pruned(self):
        # A broken skill file with a record is not stale — the file is still
        # on disk and the user can fix it without losing the review.
        bad = self.builtin / "broken.md"
        bad.write_text("not a skill at all\n")
        store = self.builtin / "reviews.json"
        write_record(store, "broken", {"hash": "sha256:q", "verdict": "FAIL", "reasoning": "no frontmatter"})
        self.assertEqual(prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom), [])
        self.assertIn("broken", load_records(store))

    def test_audit_log_never_touched(self):
        # prune writes only the store; the sibling audit trail is left alone.
        log = self.root / "skill_reviews" / "audit.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text('{"skill": "gone.md", "status": "PASS"}\n')
        self._file_skill(self.builtin, "a")
        store = self.builtin / "reviews.json"
        write_record(store, "a", {"hash": "x", "verdict": "PASS"})
        write_record(store, "gone.md", {"hash": "y", "verdict": "PASS"})
        prune_stale_records(store, builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertIn("gone.md", log.read_text())

    def test_external_checkout_store_prunes_without_injected_dirs(self):
        # Mirror bug: resolve_store routes CONTENT by its ancestors, so its
        # mirror (_owning_skills_dir_for_store) must feed the STORE PATH
        # (inside the skills dir) to the structural check, not the skills
        # dir itself — _structural_developer_base excludes the path itself.
        # With builtin_dir=None this silently no-op'd pruning for stores in
        # external checkouts (<repo>/assets/skills/reviews.json).
        repo = self.root / "other-repo"
        skills_dir = repo / "assets" / "skills"
        skills_dir.mkdir(parents=True)
        store = skills_dir / "reviews.json"
        store.write_text(json.dumps({"gone.md": {"hash": "x", "verdict": "PASS"}}, indent=2) + "\n")
        # The fixture's custom dir already exists and is NOT this store's
        # owner: the external-checkout store must prune against the
        # structural developer base, not the custom dir.
        dropped = prune_stale_records(store, builtin_dir=None, custom_dir=str(self.custom))
        self.assertEqual(dropped, ["gone.md"])
        self.assertEqual(load_records(store), {})


if __name__ == "__main__":
    unittest.main()
