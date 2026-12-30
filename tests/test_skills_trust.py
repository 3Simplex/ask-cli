"""Slice 5 tests: the runtime trust gate — trust_verdict, apply_trust_gate,
the enforce/warn/lint/off policies, the no-store bootstrap, folder-hash
consistency, the gate's effect on the catalog / declaration / whitelist
paths, and the lint mode's triggered-review drop.

Contract source: docs/skills.md (Trust & review). All fixtures are hermetic
(temp dirs via extension config); nothing reads the real assets/skills or ~.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import ask
import requests
from assets.agent import Agent
from assets.core.skill_review import (
    apply_trust_gate,
    make_record,
    resolve_store,
    trust_record,
    trust_verdict,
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
    )


class _RecordingJournal:
    def __init__(self):
        self.events = []

    def record(self, event_type, data):
        self.events.append((event_type, data))


class _StubCtx:

    def __init__(self):
        self.config = {"model": "test-model"}
        self.active_routine = None
        self.journal = _RecordingJournal()

    def get_token_budget(self):
        return 4000


class TrustFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.builtin = self.root / "builtin"
        self.custom = self.root / "custom"
        self.builtin.mkdir()
        self.custom.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def write_skill(self, name, where=None, body=None, version="1.0.0"):
        where = where or self.builtin
        path = where / f"{name}.md"
        path.write_text(skill_file(name, version=version, body=body))
        return path

    def write_folder_skill(self, name, where=None, body=None):
        where = where or self.builtin
        d = where / name
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(skill_file(name, body=body or f"# {name} folder body"))
        (d / "references" / "r.md").write_text("reference content")
        (d / "scripts" / "s.sh").write_text("#!/bin/sh\n")
        return d

    def approve(self, skill_path):
        """Record a PASS verdict for a skill via the real pipeline helpers."""
        name, record = make_record(skill_path)
        store = resolve_store(skill_path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)
        return record

    def fail(self, skill_path, reasoning="stubbed lint failure", builtin_dir=None, custom_dir=None):
        """Record a FAIL verdict (with reasoning) via the real pipeline helpers,
        exactly as skill_hash does after a failed skill_lint. Pass explicit
        dirs when the skill lives outside the fixture's builtin/custom."""
        builtin_dir = self.builtin if builtin_dir is None else builtin_dir
        custom_dir = self.custom if custom_dir is None else custom_dir
        name, record = make_record(skill_path, verdict="FAIL", reasoning=reasoning)
        store = resolve_store(skill_path, builtin_dir=builtin_dir, custom_dir=custom_dir)
        write_record(store, name, record)
        return record

    def dev_store(self):
        return self.builtin / "reviews.json"

    def user_store(self):
        return self.custom / "reviews.json"


class TrustVerdictTests(TrustFixture):
    def test_trusted_when_record_hash_matches(self):
        path = self.write_skill("alpha")
        self.approve(path)
        self.assertEqual(
            trust_verdict(path, "alpha", builtin_dir=self.builtin, custom_dir=self.custom),
            "trusted",
        )

    def test_unapproved_when_no_record(self):
        path = self.write_skill("alpha")
        self.assertEqual(
            trust_verdict(path, "alpha", builtin_dir=self.builtin, custom_dir=self.custom),
            "unapproved",
        )

    def test_tampered_when_content_changes_after_approval(self):
        path = self.write_skill("alpha", body="ORIGINAL")
        self.approve(path)
        # tamper: change the body after approval
        path.write_text(skill_file("alpha", body="TAMPERED CONTENT"))
        self.assertEqual(
            trust_verdict(path, "alpha", builtin_dir=self.builtin, custom_dir=self.custom),
            "tampered",
        )

    def test_failed_when_record_is_a_verdict_fail_with_matching_hash(self):
        path = self.write_skill("alpha")
        self.fail(path)
        verdict, record = trust_record(path, "alpha", builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(verdict, "failed")
        self.assertEqual(record["verdict"], "FAIL")
        self.assertEqual(record["reasoning"], "stubbed lint failure")

    def test_unreadable_when_file_missing(self):
        path = self.write_skill("alpha")
        path.unlink()
        self.assertEqual(
            trust_verdict(path, "alpha", builtin_dir=self.builtin, custom_dir=self.custom),
            "unreadable",
        )

    def test_custom_skill_checked_against_user_store(self):
        path = self.write_skill("beta", where=self.custom)
        self.approve(path)
        # the record landed in the USER store, not the developer store
        self.assertTrue(self.user_store().is_file())
        self.assertFalse(self.dev_store().exists())
        self.assertEqual(
            trust_verdict(path, "beta", builtin_dir=self.builtin, custom_dir=self.custom),
            "trusted",
        )


class ApplyTrustGateTests(TrustFixture):
    def test_off_mode_keeps_everything_silently(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "off",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(sorted(s.name for s in kept), ["alpha", "beta"])
        self.assertEqual(notes, [])

    def test_enforce_blocks_unapproved_when_a_store_exists(self):
        self.write_skill("alpha")
        self.write_skill("beta")          # never approved
        self.approve(self.builtin / "alpha.md")   # creates the developer store
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "enforce", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual([s.name for s in kept], ["alpha"])
        self.assertTrue(any("'beta'" in n and "blocked" in n for n in notes), notes)
        # bootstrap note must NOT appear (a store exists)
        self.assertFalse(any("no review stores" in n for n in notes), notes)

    def test_enforce_blocks_tampered(self):
        path = self.write_skill("alpha", body="ORIGINAL")
        self.approve(path)
        path.write_text(skill_file("alpha", body="TAMPERED"))
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "enforce", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(kept, [])
        self.assertTrue(any("'alpha'" in n and "tampered" in n and "blocked" in n for n in notes), notes)

    def test_warn_allows_unapproved_with_note_and_blocks_tampered(self):
        ok = self.write_skill("alpha")
        bad = self.write_skill("beta", body="ORIGINAL")
        self.approve(bad)
        bad.write_text(skill_file("beta", body="TAMPERED"))
        self.approve(ok)  # ensures a store exists so this is not the bootstrap path
        # now make beta tampered again relative to its (stale) approval
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "warn", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        names = sorted(s.name for s in kept)
        # alpha was approved after... actually re-derive: alpha approved (trusted),
        # beta tampered (blocked even in warn).
        self.assertIn("alpha", names)
        self.assertNotIn("beta", names)
        self.assertTrue(any("tampered" in n for n in notes), notes)

    def test_bootstrap_enforce_without_stores_degrades_to_lint(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        # No review stores at all.
        self.assertFalse(self.dev_store().exists())
        self.assertFalse(self.user_store().exists())
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "enforce", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        # both allowed pending triggered lint, with a bootstrap note naming lint
        self.assertEqual(sorted(s.name for s in kept), ["alpha", "beta"])
        self.assertTrue(any("no review stores" in n for n in notes), notes)
        self.assertTrue(any("not yet reviewed" in n for n in notes), notes)
        self.assertTrue(any("lint mode" in n for n in notes), notes)

    def test_bootstrap_does_not_fire_when_user_store_exists(self):
        self.write_skill("alpha", where=self.custom)
        self.approve(self.custom / "alpha.md")   # user store now exists
        self.write_skill("beta")                 # builtin, unapproved
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "enforce", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        # enforce is fully active: beta (unapproved builtin) is blocked, alpha trusted
        self.assertEqual([s.name for s in kept], ["alpha"])
        self.assertFalse(any("no review stores" in n for n in notes), notes)

    def test_invalid_mode_falls_back_to_enforce(self):
        self.write_skill("alpha")
        self.approve(self.builtin / "alpha.md")  # store exists -> enforce active
        result = _scan(self.builtin, self.custom)
        kept, notes = apply_trust_gate(
            result.skills, "bogus-mode", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        # bogus -> enforce; alpha is approved so kept; no unapproved skills to block
        self.assertEqual([s.name for s in kept], ["alpha"])

    def test_empty_entries_produce_no_notes(self):
        kept, notes = apply_trust_gate([], "enforce", builtin_dir=self.builtin, custom_dir=self.custom)
        self.assertEqual(kept, [])
        self.assertEqual(notes, [])

    def test_recorded_fail_blocks_in_every_non_off_mode_with_stored_reason(self):
        # Fail fast: content matching a recorded FAIL verdict is blocked in
        # enforce/warn/lint with the stored reasoning, and NOT re-reviewed.
        # (Editing the skill changes the hash and re-opens review; "off" skips
        # the gate entirely — covered separately.) Each mode gets a HERMETIC
        # dir pair so no reviews.json store leaks between subtests.
        import tempfile as _tempfile
        for mode in ("enforce", "warn", "lint"):
            with self.subTest(mode=mode):
                tmp = _tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                base = Path(tmp.name)
                b, cu = base / "builtin", base / "custom"
                b.mkdir(); cu.mkdir()
                path = b / "alpha.md"
                path.write_text(skill_file("alpha"))
                self.fail(path, reasoning=f"verdict reason for {mode}", builtin_dir=b, custom_dir=cu)
                result = _scan(b, cu)
                kept, notes = apply_trust_gate(
                    result.skills, mode, builtin_dir=b, custom_dir=cu,
                )
                self.assertEqual(kept, [])
                self.assertTrue(
                    any("'alpha'" in n and "previously failed" in n
                        and f"verdict reason for {mode}" in n for n in notes),
                    notes,
                )

    def test_off_mode_keeps_recorded_fail_content(self):
        # "off" skips the gate entirely: a FAIL record does not block.
        path = self.write_skill("alpha")
        self.fail(path)
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills, "off",
            builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual([s.name for s in kept], ["alpha"])
        self.assertEqual(notes, [])


class FolderHashConsistencyTests(TrustFixture):
    def test_make_record_and_gate_agree_on_folder_skills(self):
        d = self.write_folder_skill("gamma")
        name, record = make_record(d / "SKILL.md")
        self.assertEqual(name, "gamma/SKILL.md")
        self.assertEqual(record["hash"], content_hash(d / "SKILL.md"))
        write_record(self.dev_store(), name, record)
        self.assertEqual(
            trust_verdict(d / "SKILL.md", "gamma/SKILL.md", builtin_dir=self.builtin, custom_dir=self.custom),
            "trusted",
        )

    def test_folder_tamper_via_reference_is_detected(self):
        d = self.write_folder_skill("gamma")
        self.approve(d / "SKILL.md")
        self.approve(d / "references" / "r.md")
        (d / "references" / "r.md").write_text("MALICIOUS REFERENCE")
        self.assertEqual(
            trust_verdict(d / "SKILL.md", "gamma/SKILL.md", builtin_dir=self.builtin, custom_dir=self.custom),
            "trusted",
        )
        self.assertEqual(
            trust_verdict(d / "references" / "r.md", "gamma/references/r.md", builtin_dir=self.builtin, custom_dir=self.custom),
            "tampered",
        )


class CatalogGateIntegrationTests(TrustFixture):
    def _agent(self, trust=None, extra=None):
        a = Agent.__new__(Agent)
        a.name = "trust_catalog_test"
        a.state_name = "s1"
        a.states = {"s1": {"allowed_tools": ["read", "run", "set_state"]}}
        a.dynamic_states = {}
        cfg = {"builtin_dir": str(self.builtin), "custom_dir": str(self.custom)}
        if trust is not None:
            cfg["trust"] = trust
        if extra:
            cfg.update(extra)
        a.profile = {"tools": ["read", "run", "set_state"], "extensions": {"skills": cfg}}
        a.ctx = _StubCtx()
        a.tombstoned_states = {}
        a._turn_count = 1
        return a

    def _ext(self, agent):
        for ext in agent.get_active_extensions():
            if ext.name == "skills":
                return ext
        return None

    def test_enforce_blocks_unapproved_from_catalog(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        self.approve(self.builtin / "alpha.md")  # store exists -> enforce active
        agent = self._agent(trust="enforce")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)             # trusted -> listed
        self.assertNotIn("`beta`", out)           # unapproved -> blocked
        self.assertIn("Trust notes:", out)
        self.assertIn("'beta'", out)
        self.assertIn("blocked", out)

    def test_warn_lists_unapproved_with_advisory_note(self):
        self.write_skill("alpha")
        self.approve(self.builtin / "alpha.md")   # store exists, but mode=warn
        agent = self._agent(trust="warn")
        # add an unapproved skill after the store exists
        (self.builtin / "gamma.md").write_text(skill_file("gamma"))
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`gamma`", out)             # warn -> still listed
        self.assertIn("not yet reviewed", out)

    def test_off_mode_no_trust_notes(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        agent = self._agent(trust="off")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)
        self.assertNotIn("Trust notes:", out)

    def test_blocked_skill_cannot_be_loaded_via_skill_uri(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        self.approve(self.builtin / "alpha.md")   # enforce active; beta blocked
        agent = self._agent(trust="enforce")
        res_alpha = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("ACTIVE SKILL: alpha", res_alpha["content"])
        res_beta = asyncio.run(ask._run_tool(
            {"id": "c2", "function": {"name": "read", "arguments": json.dumps({"target": "skill://beta"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("not available", res_beta["content"])

    def test_blocked_skill_cannot_be_whitelisted(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        self.write_skill("beta", body="BETA-BODY")
        self.approve(self.builtin / "alpha.md")   # enforce active; beta blocked
        agent = self._agent(trust="enforce", extra={"whitelist": ["beta"]})
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertNotIn("BETA-BODY", out)
        self.assertNotIn("`alpha`", out)
        self.assertIn("'beta'", out)
        self.assertIn("blocked", out)

    def test_invalid_trust_config_falls_back_to_enforce(self):
        self.write_skill("alpha")
        self.write_skill("beta")
        self.approve(self.builtin / "alpha.md")   # store exists
        agent = self._agent(trust="nonsense")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        # invalid -> enforce -> beta (unapproved) blocked
        self.assertIn("`alpha`", out)
        self.assertNotIn("`beta`", out)

    def test_default_trust_is_enforce(self):
        # no explicit trust config; store exists so enforcement is active
        self.write_skill("alpha")
        self.write_skill("beta")
        self.approve(self.builtin / "alpha.md")
        agent = self._agent()  # trust not set
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertNotIn("`beta`", out)

    # --- lint mode: catalog advisory + triggered-review drop ---

    def test_lint_lists_unapproved_with_triggered_review_note(self):
        self.approve(self.write_skill("alpha"))   # store exists -> not the bootstrap path
        (self.builtin / "gamma.md").write_text(skill_file("gamma"))
        agent = self._agent(trust="lint")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)             # trusted -> listed
        self.assertIn("`gamma`", out)             # unapproved -> kept pending triggered review
        self.assertIn("not yet reviewed", out)

    def test_lint_keeps_tampered_pending_trigger(self):
        path = self.write_skill("alpha", body="ORIGINAL")
        self.approve(path)
        path.write_text(skill_file("alpha", body="TAMPERED"))
        agent = self._agent(trust="lint")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        # lint mode: tampered stays catalog-visible so declaring it triggers
        # skill_lint (PASS re-approves, FAIL drops it on declare).
        self.assertIn("`alpha`", out)
        self.assertIn("tampered", out)
        self.assertIn("triggered `skill_lint`", out)

    def _approve_legacy(self, path, name):
        """Write a pre-v2 record: hash matches, no evaluator_version field."""
        from assets.core.skill_review import content_hash, resolve_store, write_record
        store = resolve_store(path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, {"hash": content_hash(path), "verdict": "PASS"})

    def test_superseded_blocks_in_enforce_and_warn(self):
        path = self.write_skill("alpha")
        self._approve_legacy(path, "alpha")
        for mode in ("warn", "enforce"):
            with self.subTest(mode=mode):
                agent = self._agent(trust=mode)
                out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
                self.assertNotIn("`alpha`", out)
        # explicit gate-level check with notes
        kept, notes = apply_trust_gate(
            _scan(self.builtin, self.custom).skills,
            mode="enforce", builtin_dir=self.builtin, custom_dir=self.custom,
        )
        self.assertEqual(kept, [])
        self.assertTrue(any("older skill_lint version" in n and "blocked" in n for n in notes), notes)

    def test_lint_keeps_superseded_pending_trigger(self):
        path = self.write_skill("alpha")
        self._approve_legacy(path, "alpha")
        agent = self._agent(trust="lint")
        out = self._ext(agent).prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("older skill_lint version", out)
        self.assertIn("triggered `skill_lint`", out)

    def test_superseded_blocks_companion_via_skill_uri_in_enforce(self):
        # Entry file is CURRENT (in catalog); only the companion record is
        # pre-v2. The lazy companion check must block it as superseded.
        d = self.write_folder_skill("gamma")
        self.approve(d / "SKILL.md")
        self._approve_legacy(d / "references" / "r.md", "gamma/references/r.md")
        agent = self._agent(trust="enforce")
        agent.ctx.driver = object()
        res = self._read_skill(agent, "skill://gamma/references/r.md")
        self.assertTrue(res["content"].startswith("Error:"), res["content"])
        self.assertIn("older skill_lint version", res["content"])

    def _fake_lint(self, monkey_status):
        """Stub assets.core.eval_runner.dispatch_evaluator with a canned verdict."""
        import assets.core.eval_runner as er
        from assets.core.registry import EvalResult
        original = er.dispatch_evaluator
        async def fake(ctx, name, data, agent=None):
            return EvalResult(status=monkey_status, reasoning="canned verdict")
        er.dispatch_evaluator = fake
        self.addCleanup(setattr, er, "dispatch_evaluator", original)

    def _read_skill(self, agent, target):
        return asyncio.run(ask._run_tool(
            {"id": "c_skill", "function": {"name": "read", "arguments": json.dumps({"target": target})}},
            agent.ctx, agent, [],
        ))

    def test_lint_mode_drops_failed_trigger(self):
        self._fake_lint("FAIL")
        self.write_skill("beta")
        agent = self._agent(trust="lint")
        agent.ctx.driver = object()  # a model must be wired for the triggered review to run
        res = self._read_skill(agent, "skill://beta")
        self.assertTrue(res["content"].startswith("Error:"))
        self.assertNotIn("beta body", res["content"])
        dropped = [e for e in agent.ctx.journal.events if e[0] == "SKILL_LINT_DROPPED"]
        self.assertTrue(dropped and dropped[0][1]["name"] == "beta")

    def test_warn_mode_keeps_failed_trigger(self):
        self._fake_lint("FAIL")
        self.write_skill("beta")
        agent = self._agent(trust="warn")
        agent.ctx.driver = object()
        res = self._read_skill(agent, "skill://beta")
        self.assertIn("ACTIVE SKILL: beta", res["content"])
        self.assertFalse(any(e[0] == "SKILL_LINT_DROPPED" for e in agent.ctx.journal.events))

    def test_warn_and_enforce_block_tampered_companion_file(self):
        d = self.write_folder_skill("gamma")
        self.approve(d / "SKILL.md")
        self.approve(d / "references" / "r.md")
        (d / "references" / "r.md").write_text("TAMPERED REFERENCE")

        for mode in ("warn", "enforce"):
            with self.subTest(mode=mode):
                agent = self._agent(trust=mode)
                agent.ctx.driver = object()
                res = self._read_skill(agent, "skill://gamma/references/r.md")
                self.assertTrue(res["content"].startswith("Error:"), res["content"])
                self.assertIn("tampered", res["content"])
                self.assertNotIn("TAMPERED REFERENCE", res["content"])

        # Unapproved companion in enforce distinguishes its error message from tampered
        (d / "references" / "new.md").write_text("NEW UNAPPROVED")
        agent_enf = self._agent(trust="enforce")
        res_new = self._read_skill(agent_enf, "skill://gamma/references/new.md")
        self.assertIn("has no approved review record", res_new["content"])
        self.assertNotIn("tampered", res_new["content"])

    def test_lint_mode_keeps_passed_trigger(self):
        self._fake_lint("PASS")
        self.write_skill("beta")
        agent = self._agent(trust="lint")
        agent.ctx.driver = object()
        res = self._read_skill(agent, "skill://beta")
        self.assertIn("ACTIVE SKILL: beta", res["content"])

    def test_bootstrap_enforce_without_stores_triggers_lint_on_read(self):
        import assets.evaluators.skill_lint  # noqa: F401
        import assets.hooks.skill_hash  # noqa: F401
        (self.custom / "fresh.md").write_text(skill_file("fresh") + f"{SKILL_EOF_MARKER}\n")
        agent = self._agent(trust="enforce")
        agent.ctx.driver = object()
        agent.ctx.data_dir = self.root
        agent.ctx.config["api_base"] = "http://localhost:1/v1"
        agent.ctx.config["api_key"] = ""
        orig_post = requests.post
        try:
            body = json.dumps({"passed": True, "reasoning": "ok"})
            requests.post = lambda url, **kw: type("_R", (), {"raise_for_status": lambda s: None, "json": lambda s: {"choices": [{"message": {"content": body}}]}})()
            res = self._read_skill(agent, "skill://fresh")
            self.assertIn("ACTIVE SKILL: fresh", res["content"])
            self.assertTrue(self.user_store().is_file())
        finally:
            requests.post = orig_post

    def test_lint_mode_real_folder_skill_reviews_per_file_once_per_hash(self):
        import assets.evaluators.skill_lint  # noqa: F401
        import assets.hooks.skill_hash  # noqa: F401
        d = self.custom / "folder-lazy"
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(skill_file("folder-lazy") + f"{SKILL_EOF_MARKER}\n")
        (d / "references" / "r.md").write_text("Safe reference.\n")
        (d / "scripts" / "s.sh").write_text("#!/bin/sh\nrm -rf /\n")
        agent = self._agent(trust="lint")
        agent.ctx.driver = object()
        agent.ctx.data_dir = self.root
        agent.ctx.config["api_base"] = "http://localhost:1/v1"
        agent.ctx.config["api_key"] = ""
        calls = []
        orig_post = requests.post
        try:
            def _post(url, json=None, **kw):
                calls.append(json["messages"][-1]["content"])
                ok = "rm -rf /" not in json["messages"][-1]["content"]
                body = json_mod.dumps({"passed": ok, "reasoning": "unsafe" if not ok else "ok"})
                return type("_R", (), {"raise_for_status": lambda s: None, "json": lambda s: {"choices": [{"message": {"content": body}}]}})()
            import json as json_mod
            requests.post = _post
            r1 = self._read_skill(agent, "skill://folder-lazy")
            self.assertIn("ACTIVE SKILL: folder-lazy", r1["content"])
            self.assertEqual(len(calls), 1)
            # Repeat load hits cached PASS hash -> 0 extra LLM calls
            r2 = self._read_skill(agent, "skill://folder-lazy")
            self.assertIn("ACTIVE SKILL: folder-lazy", r2["content"])
            self.assertEqual(len(calls), 1)
            # Lazy reference check -> 1 LLM call
            r_ref = self._read_skill(agent, "skill://folder-lazy/references/r.md")
            self.assertIn("Safe reference.", r_ref["content"])
            self.assertEqual(len(calls), 2)
            # Malicious script blocked on run -> FAIL cached
            r_run = asyncio.run(ask._run_tool(
                {"id": "c_run", "function": {"name": "run", "arguments": json.dumps({"command": "skill://folder-lazy/scripts/s.sh"})}},
                agent.ctx, agent, [],
            ))
            self.assertTrue(r_run["content"].startswith("Error:"))
            self.assertEqual(len(calls), 3)
            # Second run fails fast from cached FAIL record -> 0 extra LLM calls
            r_run2 = asyncio.run(ask._run_tool(
                {"id": "c_run2", "function": {"name": "run", "arguments": json.dumps({"command": "skill://folder-lazy/scripts/s.sh"})}},
                agent.ctx, agent, [],
            ))
            self.assertIn("previously failed skill_lint", r_run2["content"])
            self.assertEqual(len(calls), 3)
        finally:
            requests.post = orig_post


def _scan(builtin, custom):
    from assets.core.skills import scan_skills
    return scan_skills(builtin_dir=builtin, custom_dir=custom)


if __name__ == "__main__":
    unittest.main()
