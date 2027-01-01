"""Tests for the skills BaseToolExtension: catalog injection, tool schema
augmentation, whitelist filtering, inertness, and registration.

All catalog fixtures are injected via extension config (builtin_dir/custom_dir)
so no test depends on the real assets/skills or ~.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import ask
from assets.agent import Agent
from assets.core.registry import EXTENSION_REGISTRY
from assets.extensions.base import BaseToolExtension


def _skill_file(name, version="1.0.0"):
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
        f"# Body for {name}\n"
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


def _make_agent(state_name="s1", profile_ext=None, skills_config=None):
    a = Agent.__new__(Agent)
    a.name = "skills_ext_test"
    a.state_name = state_name
    a.states = {
        "s1": {"allowed_tools": ["read", "set_state"]},
        "s2": {"allowed_tools": ["read", "set_state"]},
    }
    a.dynamic_states = {}
    a.profile = {"tools": ["read", "set_state"]}
    if profile_ext is not None:
        a.profile["extensions"] = profile_ext
    elif skills_config is not None:
        a.profile["extensions"] = {"skills": skills_config}
    a.ctx = _StubCtx()
    a.tombstoned_states = {}
    a._turn_count = 1
    return a


def _skills_ext(agent):
    for ext in agent.get_active_extensions():
        if ext.name == "skills":
            return ext
    return None


class FixtureMixin(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.builtin = self.root / "builtin"
        self.custom = self.root / "custom"
        self.builtin.mkdir()
        self.custom.mkdir()
        self.addCleanup(self._tmp.cleanup)
        self.config = {"builtin_dir": str(self.builtin), "custom_dir": str(self.custom)}
        # The prune-on-first-scan flag is module-level (once per process);
        # reset it so each test observes its own first scan.
        from assets.extensions import skills as skills_ext
        skills_ext._reset_prune_flag()
        self.addCleanup(skills_ext._reset_prune_flag)

    def approve(self, file_path):
        """Record a PASS review for a file (what skill_lint+skill_hash write)."""
        from assets.core.skill_review import make_record, resolve_store, write_record
        name, record = make_record(file_path)
        store = resolve_store(file_path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)

    def make_agent(self, state_name="s1", extra_ext=None):
        ext_cfg = dict(self.config)
        if extra_ext:
            ext_cfg.update(extra_ext)
        profile_ext = {"scratch": {}}
        if extra_ext is not None or True:
            profile_ext["skills"] = ext_cfg
        return _make_agent(state_name=state_name, profile_ext=profile_ext)


class CatalogInjectionTests(FixtureMixin):
    def test_entry_fields_and_protocol_line_present(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("v1.0.0", out)
        self.assertIn("(builtin)", out)
        self.assertIn("Use when the task needs thing alpha. Not for unrelated tasks.", out)
        self.assertNotIn("Path:", out)  # regression guard: catalog must not render paths
        # activation protocol + declaration syntax
        self.assertIn("not active until loaded", out)
        self.assertIn('skill://<name>', out)
        self.assertNotIn("<skillset>", out)

    def test_empty_catalog_returns_empty_string(self):
        agent = self.make_agent()
        ext = _skills_ext(agent)
        self.assertEqual(ext.prompt_instructions(agent, {}, ["read"], interactive=True), "")

    def test_mid_session_changes_visible_next_turn_and_state_change_rescans(self):
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out1 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("beta", out1)
        self.assertNotIn("alpha", out1)
        # A skill installed mid-state becomes visible on the NEXT TURN — no
        # state transition required (revised cache: fresh scan + fingerprint
        # compare; the old state-keyed cache hid mid-session changes).
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        out2 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("alpha", out2)
        # State change still rescans; unchanged filesystem -> identical render
        agent.state_name = "s2"
        out3 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("alpha", out3)

    def test_identical_catalog_renders_byte_identically_across_turns(self):
        # Prefix-stability contract: an unchanged filesystem must produce
        # byte-identical prompt sections turn after turn (the fingerprint
        # compare serves the CACHED OBJECT so rendering never churns).
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out1 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        out2 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        out3 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertEqual(out1, out2)
        self.assertEqual(out2, out3)

    def test_non_interactive_returns_empty_string(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        self.assertEqual(ext.prompt_instructions(agent, {}, ["read"], interactive=False), "")

    def test_scan_notes_rendered_compactly(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "broken.md").write_text(_skill_file("broken", version="1.0"))  # bad semver
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)          # valid entry still rendered
        self.assertIn("Scan notes:", out)      # invalid skill surfaced
        self.assertIn("broken", out)

    def test_staleness_warning_rendered(self):
        (self.builtin / "dup.md").write_text(_skill_file("dup", version="2.0.0"))
        (self.custom / "dup.md").write_text(_skill_file("dup", version="1.0.0"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("older than", out)


    def test_catalog_visible_without_read_or_run_in_state_or_none(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent(state_name="none")
        ext = _skills_ext(agent)
        out_none = ext.prompt_instructions(agent, {}, ["set_state"], interactive=True)
        self.assertIn("`alpha`", out_none)
        self.assertIn("Transition to or create a state", out_none)

        agent.states["init"] = {"allowed_tools": ["create_state", "set_state"]}
        agent.state_name = "init"
        out_init = ext.prompt_instructions(agent, agent.states["init"], ["create_state", "set_state"], interactive=True)
        self.assertIn("`alpha`", out_init)

    def test_description_edit_invalidates_catalog_fingerprint(self):
        p = self.builtin / "alpha.md"
        p.write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out1 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("Use when the task needs thing alpha.", out1)
        p.write_text(_skill_file("alpha").replace("needs thing alpha", "needs UPDATED thing alpha"))
        out2 = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("needs UPDATED thing alpha", out2)


class ToolSchemaTests(FixtureMixin):
    def test_augments_only_read_and_run_schemas(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(
            state_name="s1",
            profile_ext={"skills": dict(self.config)},
        )
        agent.states["s1"] = {"allowed_tools": ["read", "run", "set_state"]}
        agent.profile["tools"] = ["read", "run", "set_state"]
        payload = asyncio.run(agent.get_api_payload([{"role": "system", "content": "Base"}], {}, interactive=True))
        tools_by_name = {t["function"]["name"]: t["function"] for t in payload["tools"]}
        self.assertIn("skill://<name>", tools_by_name["read"]["parameters"]["properties"]["target"]["description"])
        self.assertIn("skill://<name>/scripts/<script>", tools_by_name["run"]["parameters"]["properties"]["command"]["description"])
        self.assertNotIn("skill://", tools_by_name["set_state"]["description"])

    def test_skills_only_and_grant_mutate_tools_and_block_general_access(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        # Case 1: state lacks general read/run, grants skills-only read
        agent = _make_agent(
            state_name="init",
            profile_ext={"skills": {**self.config, "trust": "off", "grant": ["read"]}},
        )
        agent.states["init"] = {"allowed_tools": ["create_state", "set_state"]}
        agent.profile["tools"] = ["create_state", "set_state"]
        payload = asyncio.run(agent.get_api_payload([{"role": "system", "content": "Base"}], {}, interactive=True))
        tools_by_name = {t["function"]["name"]: t["function"] for t in payload["tools"]}
        self.assertIn("read", tools_by_name)
        self.assertNotIn("run", tools_by_name)
        self.assertIn("General filesystem and URL reads are disabled", tools_by_name["read"]["description"])
        self.assertTrue(agent.is_tool_allowed("read"))
        res_plain = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": str(self.builtin / "alpha.md")})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("restricted to 'skill://' targets", res_plain["content"])
        res_skill = asyncio.run(ask._run_tool(
            {"id": "c2", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("ACTIVE SKILL: alpha", res_skill["content"])

        # Case 2: state has run in allowed_tools, mutated to skills_only
        agent.states["act"] = {"allowed_tools": ["run", "set_state"], "extensions": {"skills": {**self.config, "trust": "off", "skills_only": ["run"]}}}
        agent.profile["tools"] = ["run", "set_state"]
        agent.state_name = "act"
        res_shell = asyncio.run(ask._run_tool(
            {"id": "c3", "function": {"name": "run", "arguments": json.dumps({"command": "ls"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("restricted to 'skill://' script commands", res_shell["content"])


class InertnessTests(FixtureMixin):
    def test_extension_not_in_profile_is_inert(self):
        agent = _make_agent(state_name="s1", profile_ext={"scratch": {}})
        self.assertIsNone(_skills_ext(agent))
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("does not exist", res["content"])
        # generic TOOL_DISPATCH/TOOL_RESULT journaling always happens; the
        # inertness contract is that the skills extension records NOTHING.
        self.assertFalse(
            [e for e in agent.ctx.journal.events if str(e[0]).startswith("SKILL_")],
            agent.ctx.journal.events,
        )

    def test_missing_skills_dirs_do_not_crash(self):
        missing = str(self.root / "does-not-exist")
        agent = _make_agent(state_name="s1", profile_ext={"skills": {"builtin_dir": missing, "custom_dir": missing}})
        ext = _skills_ext(agent)
        self.assertEqual(ext.prompt_instructions(agent, {}, ["read"], interactive=True), "")
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("not available", res["content"])


class RegistrationTests(unittest.TestCase):
    def test_extension_registered(self):
        self.assertIn("skills", EXTENSION_REGISTRY)
        self.assertTrue(issubclass(EXTENSION_REGISTRY["skills"]["extension_class"], BaseToolExtension))

    def test_ask_json_declares_the_extension(self):
        profile_path = Path(__file__).resolve().parent.parent / "assets" / "agents" / "ask.json"
        data = json.loads(profile_path.read_text())
        self.assertIn("skills", data.get("extensions", {}))

    def test_all_builtin_agents_configure_skills_defaults(self):
        agents_dir = Path(__file__).resolve().parent.parent / "assets" / "agents"
        for name in ("ask", "dev", "linux"):
            data = json.loads((agents_dir / f"{name}.json").read_text())
            skills_cfg = data.get("extensions", {}).get("skills")
            self.assertEqual(
                skills_cfg,
                {"trust": "lint", "grant": ["read"], "whitelist": "*"},
                f"{name}.json skills config mismatch",
            )

    def test_tilde_paths_in_extension_config_expand(self):
        # RegistrationTests extends unittest.TestCase (no FixtureMixin), so
        # the old hasattr(self, "make_agent") guard was always False and this
        # test silently asserted nothing. Construct the agent directly, the
        # way ToolSchemaTests does.
        agent = _make_agent(
            profile_ext={"skills": {"builtin_dir": "~/b_skills", "custom_dir": "~/c_skills"}},
        )
        ext = _skills_ext(agent)
        self.assertIsNotNone(ext)
        self.assertNotIn("~", str(ext._builtin_dir()))
        self.assertNotIn("~", str(ext._custom_dir(agent)))




class WhitelistTests(FixtureMixin):
    def test_hide_mode_filters_catalog_to_whitelist(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertNotIn("`beta`", out)

    def test_visible_mode_keeps_catalog_but_blocks_skill_uri(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha"], "whitelist_mode": "visible"})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)  # still visible in catalog
        self.assertIn("shown but not usable", out)
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://beta"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("not available", res["content"])

    def test_directory_entry_expands_to_folder_skills_under_it(self):
        # The scanner only finds top-level and folder-form skills, so a
        # directory whitelist entry matches what it actually scanned there.
        sub = self.builtin / "myfolder"
        sub.mkdir()
        (sub / "SKILL.md").write_text(_skill_file("myfolder"))
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent(extra_ext={"whitelist": [str(sub)]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`myfolder`", out)
        self.assertNotIn("`alpha`", out)

    def test_unknown_whitelist_name_noted_and_skipped(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha", "nonexistent"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("'nonexistent' matched no skills", out)

    def test_empty_whitelist_means_no_filtering(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": []})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)

    def test_absent_whitelist_means_no_filtering(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent()  # no whitelist config
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)

    def test_invalid_whitelist_mode_falls_back_to_hide(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha"], "whitelist_mode": "nonsense"})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertNotIn("`beta`", out)

    def test_nonempty_whitelist_matching_nothing_denies_all_hide(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(
            extra_ext={"whitelist": ["nonexistent1", "nonexistent2"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertNotIn("`alpha`", out)
        self.assertNotIn("`beta`", out)
        self.assertIn("'nonexistent1' matched no skills", out)
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("not available", res["content"])

    def test_nonempty_whitelist_matching_nothing_blocks_declarations_visible(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(
            extra_ext={"whitelist": ["nonexistent"], "whitelist_mode": "visible"})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)  # visible mode keeps the catalog
        self.assertIn("`beta`", out)
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("not available", res["content"])

    def test_partial_whitelist_lists_matched_skills_despite_typo(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha", "typo-name"]})
        ext = _skills_ext(agent)
        self.approve(self.builtin / "alpha.md")     # enforce mode: reads need a PASS record
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)               # matched entry still listed
        self.assertNotIn("`beta`", out)             # not whitelisted -> hidden
        self.assertIn("'typo-name' matched no skills", out)  # miss noted to model
        res = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, [],
        ))
        self.assertIn("ACTIVE SKILL: alpha", res["content"])

    def test_unmatched_whitelist_entry_notifies_console_once(self):
        # User-facing wire: the miss must reach the CONSOLE (not just the
        # model's catalog note), exactly once per process via the shared
        # once-dedupe registry (core.skills._console_emitted).
        from assets.core import skills as core_skills
        original_sink = core_skills._note_sink
        original_emitted = set(core_skills._console_emitted)
        messages = []
        core_skills._note_sink = lambda prefix, message: messages.append((prefix, message))
        core_skills._console_emitted.clear()
        self.addCleanup(setattr, core_skills, "_note_sink", original_sink)
        self.addCleanup(core_skills._console_emitted.clear)
        self.addCleanup(core_skills._console_emitted.update, original_emitted)

        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha", "typo-name"]})
        ext = _skills_ext(agent)
        # Several prompt builds (as happen per turn) must still yield ONE note.
        for _ in range(3):
            ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        wl_console = [m for (_p, m) in messages if "typo-name" in m]
        self.assertEqual(len(wl_console), 1, messages)
        self.assertIn("matched no skills", wl_console[0])
        self.assertIn("matched entries are unaffected", wl_console[0])

    def test_empty_whitelist_still_means_no_filtering_after_fix(self):
        # Guard the documented distinction: an EMPTY list [] is "no filtering"
        # (not deny-all). The fail-closed change must NOT regress this.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": []})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)

    def test_wildcard_whitelist_allows_all_skills_and_expands_tilde_dirs(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        for wl in ("*", ["*"]):
            agent = self.make_agent(extra_ext={"whitelist": wl})
            ext = _skills_ext(agent)
            out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
            self.assertIn("`alpha`", out)
            self.assertIn("`beta`", out)
            self.assertNotIn("Whitelist notes:", out)
        ext_tilde = _skills_ext(self.make_agent(extra_ext={"builtin_dir": "~/b", "custom_dir": "~/c"}))
        self.assertNotIn("~", str(ext_tilde._builtin_dir()))
        self.assertNotIn("~", str(ext_tilde._custom_dir()))


class PruneOnFirstScanTests(FixtureMixin):
    """The catalog scan prunes stale review records once per process.

    Wiring: SkillsExtension._maybe_prune_stores runs on the FIRST successful
    scan (module-level flag), BEFORE the trust gate reads the stores. The
    function itself is unit-covered in test_skills_review.py.
    """

    def _notes(self, agent, ext):
        result, _error = ext._catalog(agent)
        return result.notes if result is not None else []

    def test_deleted_skill_record_pruned_and_never_gates(self):
        from assets.core.skill_review import load_records, resolve_store, write_record
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        store = self.builtin / "reviews.json"
        self.approve(self.builtin / "alpha.md")          # live record for alpha
        write_record(store, "gone", {"hash": "sha256:dead", "verdict": "PASS"})
        agent = self.make_agent(extra_ext={"trust": "enforce"})
        ext = _skills_ext(agent)
        notes = self._notes(agent, ext)
        # the stale record is gone from the store ...
        self.assertEqual(set(load_records(store)), {"alpha"})
        # ... and the trust gate only ever saw the live record: no unreadable/
        # unapproved note for 'gone'.
        self.assertFalse([n for n in notes if "gone" in n], notes)
        self.assertIn("alpha", self._render(agent, ext))

    def test_prune_failure_degrades_and_catalog_still_renders(self):
        # A store that cannot be written makes prune raise; housekeeping must
        # never fail a turn: the exception is contained and noted once.
        from assets.extensions import skills as skills_ext
        original = skills_ext.prune_stale_records
        def _boom(*args, **kwargs):
            raise OSError("store unwritable")
        skills_ext.prune_stale_records = _boom
        self.addCleanup(setattr, skills_ext, "prune_stale_records", original)

        from assets.core import skills as core_skills
        original_sink = core_skills._note_sink
        original_emitted = set(core_skills._console_emitted)
        messages = []
        core_skills._note_sink = lambda prefix, message: messages.append((prefix, message))
        core_skills._console_emitted.clear()
        self.addCleanup(setattr, core_skills, "_note_sink", original_sink)
        self.addCleanup(core_skills._console_emitted.clear)
        self.addCleanup(core_skills._console_emitted.update, original_emitted)

        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)                    # catalog unaffected
        prune_notes = [m for (_p, m) in messages if "prune skipped" in m]
        self.assertEqual(len(prune_notes), 1, messages)  # noted once, not per scan

    def test_second_catalog_call_does_not_prune_again(self):
        # Once per PROCESS, not once per scan: _catalog runs several times per
        # turn, so the flag must stop any later attempt.
        from assets.extensions import skills as skills_ext
        calls = []
        original = skills_ext.prune_stale_records
        def _spy(*args, **kwargs):
            calls.append(args[0])
            return original(*args, **kwargs)
        skills_ext.prune_stale_records = _spy
        self.addCleanup(setattr, skills_ext, "prune_stale_records", original)

        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        self._notes(agent, ext)
        first_round = list(calls)
        self.assertTrue(first_round, "first scan must attempt a prune")
        ext._catalog(agent)
        ext._catalog(agent)
        self.assertEqual(calls, first_round, "prune must run at most once per process")

    def _render(self, agent, ext):
        return ext.prompt_instructions(agent, {}, ["read"], interactive=True)


if __name__ == "__main__":
    unittest.main()
