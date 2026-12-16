"""Slice 2 tests: the skills extension — catalog injection, <skillset>
declaration handling, declaration TTL via the shared blocks machinery,
console display, journaling, profile wiring, and inertness.

Contract source: .scratch/skills-design.md (§6 catalog, §7 activation loop,
§9 declaration TTL). All catalog fixtures are injected via the extension
config (builtin_dir/custom_dir) so no test depends on the real assets/skills
or the user's home directory.
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from assets.agent import Agent
from assets.core.blocks import project_blocks_for_state, tick_turn_blocks
from assets.core.registry import EXTENSION_REGISTRY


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
        self.assertIn("<skillset>name, name</skillset>", out)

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


class DeclarationParsingTests(FixtureMixin):
    def _declare(self, agent, content):
        msg = {"id": "ast_1", "role": "assistant", "content": content}
        for ext in agent.get_active_extensions():
            ext.on_assistant_message(msg, agent)
        return msg

    def _skillset_blocks(self, msg):
        return [b for b in msg.get("blocks", []) if b.get("type") == "skillset"]

    def test_trailing_span_declares_multiple_names(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        (self.builtin / "gamma.md").write_text(_skill_file("gamma"))
        agent = self.make_agent()
        msg = self._declare(agent, "Plan ready\n<skillset>alpha, beta, gamma</skillset>")
        spans = self._skillset_blocks(msg)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["skill_names"], ["alpha", "beta", "gamma"])
        # prose preserved as a text block before the span
        texts = [b["content"] for b in msg["blocks"] if b.get("type") == "text"]
        self.assertTrue(any("Plan ready" in t for t in texts))
        # tracked active set = the declaration
        self.assertEqual(agent._active_skillset_block["skill_names"], ["alpha", "beta", "gamma"])

    def test_mid_prose_spans_are_inert(self):
        # A span followed by more prose is the agent EXPLAINING the syntax,
        # not declaring: the message must be left untouched (no blocks, no
        # journal event) and the span must stay fully intact.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "I would write <skillset>alpha</skillset> here to declare.")
        self.assertNotIn("blocks", msg)
        self.assertEqual(agent.ctx.journal.events, [])

    def test_mid_prose_span_before_trailing_prose_is_inert(self):
        # Two spans, neither trailing: both inert.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "<skillset>alpha</skillset> and <skillset>beta</skillset> done")
        self.assertNotIn("blocks", msg)
        self.assertEqual(agent.ctx.journal.events, [])

    def test_trailing_span_with_trailing_whitespace_still_declares(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "<skillset>alpha</skillset>\n\n")
        spans = self._skillset_blocks(msg)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["skill_names"], ["alpha"])

    def test_fenced_example_at_end_is_inert(self):
        # An example inside a code fence is not a declaration: the fence
        # closer follows the closing tag, so the span is not trailing.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "Syntax:\n```html\n<skillset>name, name</skillset>\n```")
        self.assertNotIn("blocks", msg)
        self.assertEqual(agent.ctx.journal.events, [])

    def test_names_deduped_and_split_on_commas_and_whitespace(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent()
        msg = self._declare(agent, "<skillset>alpha, alpha  beta</skillset>")
        self.assertEqual(self._skillset_blocks(msg)[0]["skill_names"], ["alpha", "beta"])

    def test_unknown_names_dropped_journaled_and_noted(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        msg = self._declare(agent, "<skillset>alpha, bogus</skillset>")
        span = self._skillset_blocks(msg)[0]
        self.assertEqual(span["skill_names"], ["alpha"])  # bogus dropped from active set
        events = [e for e in agent.ctx.journal.events if e[0] == "SKILL_DECLARED"]
        self.assertEqual(len(events), 1)
        data = events[0][1]
        self.assertEqual(data["names"], ["alpha"])
        self.assertEqual(data["invalid"], ["bogus"])
        self.assertIn("turn", data)
        self.assertEqual(data["state"], "s1")

    def test_absent_tags_leave_message_inert(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        # No scratch in the profile: isolate the skills extension, so a correct
        # inert result is "no blocks key at all" (scratch always wraps text).
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "Just a normal reply, no declaration here.")
        self.assertNotIn("blocks", msg)
        self.assertEqual(agent.ctx.journal.events, [])

    def test_malformed_unclosed_tag_is_inert(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "Oops <skillset>alpha, beta  # missing closing tag")
        self.assertNotIn("blocks", msg)

    def test_empty_span_declares_nothing_and_does_not_crash(self):
        agent = self.make_agent()
        msg = self._declare(agent, "<skillset></skillset>")
        span = self._skillset_blocks(msg)[0]
        self.assertEqual(span["skill_names"], [])
        events = [e for e in agent.ctx.journal.events if e[0] == "SKILL_DECLARED"]
        self.assertEqual(len(events), 1)
        ext = _skills_ext(agent)
        display = ext.format_display(msg["content"], msg, agent)
        self.assertNotIn("activate skillset", display)


class DeclarationTtlTests(FixtureMixin):
    def _declared_msg(self, agent, content="<skillset>alpha</skillset>"):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        msg = {"id": "ast_1", "role": "assistant", "content": content}
        for ext in agent.get_active_extensions():
            ext.on_assistant_message(msg, agent)
        return msg

    def test_default_ttl_is_three_turns(self):
        agent = self.make_agent()
        msg = self._declared_msg(agent)
        span = [b for b in msg["blocks"] if b["type"] == "skillset"][0]
        self.assertEqual(span["ttl"], 3)
        self.assertEqual(span["remaining_turns"], 3)
        self.assertFalse(span["expired"])

    def test_ttl_is_configurable(self):
        agent = self.make_agent(extra_ext={"declaration_ttl": 5})
        msg = self._declared_msg(agent)
        span = [b for b in msg["blocks"] if b["type"] == "skillset"][0]
        self.assertEqual(span["ttl"], 5)
        self.assertEqual(span["remaining_turns"], 5)

    def test_invalid_ttl_config_falls_back_to_default(self):
        agent = self.make_agent(extra_ext={"declaration_ttl": "soon"})
        msg = self._declared_msg(agent)
        span = [b for b in msg["blocks"] if b["type"] == "skillset"][0]
        self.assertEqual(span["ttl"], 3)

    def test_expiry_drops_declaration_silently_from_wire(self):
        agent = self.make_agent()
        msg = self._declared_msg(agent)
        # live: the raw declaration is on the wire (faithful record)
        visible = project_blocks_for_state(msg["blocks"], "s1", is_tool_msg=False)
        self.assertIn("<skillset>alpha</skillset>", visible)
        # three visible-turn ticks expire it
        for _ in range(3):
            tick_turn_blocks([msg], "s1")
        span = [b for b in msg["blocks"] if b["type"] == "skillset"][0]
        self.assertTrue(span["expired"])
        after = project_blocks_for_state(msg["blocks"], "s1", is_tool_msg=False)
        self.assertNotIn("skillset", after)
        # silent: no tombstone marker of any kind (design §8/§9)
        self.assertNotIn("[Output expired]", after)

    def test_wire_projection_via_get_api_payload(self):
        agent = self.make_agent()
        msg = self._declared_msg(agent, "Working on it. <skillset>alpha</skillset>")
        msgs = [
            {"role": "system", "content": "Base"},
            {"role": "assistant", "content": msg["content"], "blocks": msg["blocks"], "origin_state": "s1"},
        ]
        payload = asyncio.run(agent.get_api_payload(msgs, {}))
        wire_text = " ".join(
            str(m.get("content", "")) for m in payload["messages"] if m.get("role") == "assistant"
        )
        self.assertIn("<skillset>alpha</skillset>", wire_text)
        for _ in range(3):
            tick_turn_blocks(msgs, "s1")
        payload2 = asyncio.run(agent.get_api_payload(msgs, {}))
        wire_text2 = " ".join(
            str(m.get("content", "")) for m in payload2["messages"] if m.get("role") == "assistant"
        )
        self.assertNotIn("skillset", wire_text2)


class FormatDisplayTests(FixtureMixin):
    def test_trailing_declaration_stripped_and_active_set_shown(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        msg = {"id": "ast_1", "role": "assistant", "content": "Prose <skillset>alpha, beta</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        display = ext.format_display(msg["content"], msg, agent)
        self.assertNotIn("<skillset>", display)
        self.assertNotIn("</skillset>", display)
        self.assertIn("Prose", display)
        self.assertIn("activate skillset", display)
        self.assertIn("alpha, beta", display)

    def test_mid_prose_span_stays_visible_in_display(self):
        # A span the agent used to explain the syntax must remain visible;
        # it was never a declaration, so no active-set line either.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        msg = {"id": "ast_1", "role": "assistant", "content": "Prose <skillset>alpha, beta</skillset> tail"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        display = ext.format_display(msg["content"], msg, agent)
        self.assertIn("<skillset>alpha, beta</skillset>", display)
        self.assertIn("tail", display)
        self.assertNotIn("activate skillset", display)

    def test_active_set_line_disappears_when_declaration_expires(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        ext = _skills_ext(agent)
        msg = {"id": "ast_1", "role": "assistant", "content": "Done. <skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        before = ext.format_display(msg["content"], msg, agent)
        self.assertIn("activate skillset", before)
        for _ in range(3):
            tick_turn_blocks([msg], "s1")
        after = ext.format_display(msg["content"], msg, agent)
        self.assertNotIn("activate skillset", after)
        self.assertNotIn("<skillset>", after)

    def test_coexists_with_scratch(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        msg = {"id": "ast_1", "role": "assistant", "content": "<scratch>hidden</scratch>Prose <skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        # both extensions structured the message; skillset span split out of the text block
        types = [b.get("type") for b in msg.get("blocks", [])]
        self.assertIn("scratch", types)
        self.assertIn("skillset", types)
        display = msg["content"]
        for e in agent.get_active_extensions():
            display = e.format_display(display, msg, agent)
        self.assertNotIn("<scratch>", display)
        self.assertNotIn("<skillset>", display)
        self.assertIn("activate skillset: alpha", display)


class InertnessTests(FixtureMixin):
    def test_extension_not_in_profile_is_inert(self):
        agent = _make_agent(state_name="s1", profile_ext={"scratch": {}})
        self.assertIsNone(_skills_ext(agent))
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        # skills is not active: no skillset block, no journal event. (scratch
        # may wrap the text in a block — that is scratch's own contract.)
        self.assertFalse(
            any(b.get("type") == "skillset" for b in msg.get("blocks", [])),
            msg.get("blocks"),
        )
        self.assertEqual(agent.ctx.journal.events, [])

    def test_missing_skills_dirs_do_not_crash(self):
        missing = str(self.root / "does-not-exist")
        agent = _make_agent(state_name="s1", profile_ext={"skills": {"builtin_dir": missing, "custom_dir": missing}})
        ext = _skills_ext(agent)
        self.assertEqual(ext.prompt_instructions(agent, {}, ["read"], interactive=True), "")
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        # empty catalog -> the declared name is unknown and dropped, with a journal note
        span = [b for b in msg.get("blocks", []) if b["type"] == "skillset"][0]
        self.assertEqual(span["skill_names"], [])
        events = [e for e in agent.ctx.journal.events if e[0] == "SKILL_DECLARED"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1]["invalid"], ["alpha"])


class RegistrationTests(unittest.TestCase):
    # The spinner suffix reflects the live skills BODY SNAPSHOT (loaded_names),
    # not the declaration tag: once a skill's body has dropped from the wire
    # (left the catalog, unreadable/empty body), the spinner must stop claiming
    # it is active. Sync bodies first via _sync_bodies in real use; here the
    # snapshot messages are built directly.

    @staticmethod
    def _snapshot(loaded, declared=None, gc=False, expired_block=False):
        """A skills body-snapshot message as _sync_bodies writes it."""
        return {
            "role": "context", "extension": "skills", "gc": gc,
            "skill_names": declared if declared is not None else loaded,
            "loaded_names": loaded,
            "blocks": [{"expired": expired_block}],
        }

    def test_spinner_suffix_lists_loaded_bodies(self):
        from assets.extensions.skills import _skillset_spinner_suffix
        self.assertEqual(
            _skillset_spinner_suffix([self._snapshot(["a", "b"])]),
            " | Skillset \\[a, b]",
        )

    def test_spinner_suffix_omits_declared_but_unloaded_names(self):
        # Regression (reported bug): a skill that left the catalog mid-session
        # keeps its name in the declaration block's skill_names, but its body
        # is no longer loaded — the spinner must not list it.
        from assets.extensions.skills import _skillset_spinner_suffix
        msgs = [self._snapshot(["b"], declared=["a", "b"])]
        self.assertEqual(_skillset_spinner_suffix(msgs), " | Skillset \\[b]")
        # Every declared name failed to load -> nothing on the wire -> silent.
        self.assertEqual(_skillset_spinner_suffix([self._snapshot([], declared=["a"])]), "")

    def test_spinner_suffix_empty_when_no_snapshot(self):
        from assets.extensions.skills import _skillset_spinner_suffix
        self.assertEqual(_skillset_spinner_suffix([]), "")
        self.assertEqual(_skillset_spinner_suffix(None), "")
        self.assertEqual(
            _skillset_spinner_suffix([{"role": "user", "content": "hi"}]), ""
        )
        # A declaration block alone (body never synced) is NOT "active": the
        # grant lives in the body snapshot, not the tag.
        decl_only = [{
            "role": "assistant", "content": "", "gc": False,
            "blocks": [{
                "type": "skillset", "content": "<skillset>a</skillset>",
                "expired": False, "skill_names": ["a"],
            }],
        }]
        self.assertEqual(_skillset_spinner_suffix(decl_only), "")

    def test_spinner_suffix_ignores_expired_and_gc_snapshots(self):
        from assets.extensions.skills import _skillset_spinner_suffix
        expired = self._snapshot(["old"], expired_block=True)
        gced = self._snapshot(["gone"], gc=True)
        self.assertEqual(_skillset_spinner_suffix([expired]), "")
        self.assertEqual(_skillset_spinner_suffix([gced]), "")
        # A gc'd snapshot followed by a live one: the gc'd message is skipped
        # and the live snapshot wins.
        live = self._snapshot(["new"])
        self.assertEqual(_skillset_spinner_suffix([gced, live]), " | Skillset \\[new]")

    def test_spinner_suffix_falls_back_to_declared_names_without_loaded_metadata(self):
        # Snapshots persisted before loaded_names existed (session resume):
        # fall back to the declared set rather than showing nothing.
        from assets.extensions.skills import _skillset_spinner_suffix
        legacy = {"role": "context", "extension": "skills", "gc": False,
                  "skill_names": ["legacy"],
                  "blocks": [{"expired": False}]}
        self.assertEqual(_skillset_spinner_suffix([legacy]), " | Skillset \\[legacy]")

    def test_spinner_suffix_survives_rich_markup_rendering(self):
        # Regression: rich treats "[hf-cli, ...]" as a style tag (lowercase
        # start), swallowing the list from the spinner. The suffix must be
        # escaped so the rendered text keeps its brackets.
        from rich.markup import render
        from assets.extensions.skills import _skillset_spinner_suffix
        msgs = [self._snapshot(["hf-cli"])]
        spinner = f"Thinking [STATE]...{_skillset_spinner_suffix(msgs)}"
        rendered = render(spinner).plain
        self.assertEqual(rendered, "Thinking [STATE]... | Skillset [hf-cli]")

    def test_extension_registered(self):
        self.assertIn("skills", EXTENSION_REGISTRY)

    def test_ask_json_declares_the_extension(self):
        profile_path = Path(__file__).resolve().parent.parent / "assets" / "agents" / "ask.json"
        data = json.loads(profile_path.read_text())
        self.assertIn("skills", data.get("extensions", {}))




class WhitelistTests(FixtureMixin):
    def test_hide_mode_filters_catalog_to_whitelist(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertNotIn("`beta`", out)

    def test_visible_mode_keeps_catalog_but_blocks_declaration(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha"], "whitelist_mode": "visible"})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)
        self.assertIn("`beta`", out)  # still visible in catalog
        self.assertIn("shown but not declarable", out)
        # Declaring beta should be rejected (dropped from active set)
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>beta</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        spans = [b for b in msg.get("blocks", []) if b["type"] == "skillset"]
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["skill_names"], [])  # beta rejected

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

    # --- regression: a NON-EMPTY whitelist that matches nothing must DENY all ---

    def test_nonempty_whitelist_matching_nothing_denies_all_hide(self):
        # Regression (fail-open bug): a whitelist with entries that match no
        # catalog skill must deny EVERY skill, not fall through to the
        # unfiltered catalog. hide mode: catalog becomes empty.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(
            extra_ext={"whitelist": ["nonexistent1", "nonexistent2"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertNotIn("`alpha`", out)
        self.assertNotIn("`beta`", out)
        # the per-entry miss notes are still surfaced
        self.assertIn("'nonexistent1' matched no skills", out)
        # and declaring a real skill is rejected (deny-all, fail CLOSED)
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        span = [b for b in msg.get("blocks", []) if b["type"] == "skillset"][0]
        self.assertEqual(span["skill_names"], [])

    def test_nonempty_whitelist_matching_nothing_blocks_declarations_visible(self):
        # Same fail-closed guarantee in "visible" mode: the catalog still
        # renders, but a non-empty whitelist that matched nothing leaves an
        # EMPTY declarable set, so every <skillset> declaration is rejected.
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(
            extra_ext={"whitelist": ["nonexistent"], "whitelist_mode": "visible"})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)  # visible mode keeps the catalog
        self.assertIn("`beta`", out)
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>alpha, beta</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        span = [b for b in msg.get("blocks", []) if b["type"] == "skillset"][0]
        self.assertEqual(span["skill_names"], [])  # nothing declarable

    def test_partial_whitelist_lists_matched_skills_despite_typo(self):
        # User contract: ONE typo/missing entry must NOT close the catalog.
        # The matched entry still lists; only the miss is skipped (noted).
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent(extra_ext={"whitelist": ["alpha", "typo-name"]})
        ext = _skills_ext(agent)
        out = ext.prompt_instructions(agent, {}, ["read"], interactive=True)
        self.assertIn("`alpha`", out)               # matched entry still listed
        self.assertNotIn("`beta`", out)             # not whitelisted -> hidden
        self.assertIn("'typo-name' matched no skills", out)  # miss noted to model
        # and alpha remains declarable
        msg = {"id": "ast_1", "role": "assistant", "content": "<skillset>alpha</skillset>"}
        for e in agent.get_active_extensions():
            e.on_assistant_message(msg, agent)
        span = [b for b in msg.get("blocks", []) if b["type"] == "skillset"][0]
        self.assertEqual(span["skill_names"], ["alpha"])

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


if __name__ == "__main__":
    unittest.main()


class StrayTagRegressionTests(FixtureMixin):
    """Regression: a <skillset> mention in prose must not pair with a
    distant </skillset> and capture intervening text as skill names."""

    def _declare(self, agent, content):
        msg = {"id": "ast_1", "role": "assistant", "content": content}
        for ext in agent.get_active_extensions():
            ext.on_assistant_message(msg, agent)
        return msg

    def _skillset_blocks(self, msg):
        return [b for b in msg.get("blocks", []) if b.get("type") == "skillset"]

    def test_stray_open_tag_in_prose_does_not_swallow_prose(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        content = (
            "To activate skills, end your reply with `<skillset>` followed by names.\n"
            "Here is my analysis of the situation with all this prose.\n"
            "The parser should only see the real declaration at the end.\n"
            "<skillset>alpha</skillset>"
        )
        msg = self._declare(agent, content)
        spans = self._skillset_blocks(msg)
        self.assertEqual(len(spans), 1)
        # Only 'alpha' should be declared — NOT the prose words
        self.assertEqual(spans[0]["skill_names"], ["alpha"])
        # Prose is preserved intact as a text block
        texts = [b["content"] for b in msg["blocks"] if b.get("type") == "text"]
        self.assertTrue(any("To activate skills" in t for t in texts))
        self.assertTrue(any("Here is my analysis" in t for t in texts))

    def test_stray_open_tag_without_close_is_inert(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = _make_agent(state_name="s1", profile_ext={"skills": dict(self.config)})
        msg = self._declare(agent, "Use `<skillset>` to declare skills. No close tag.")
        self.assertNotIn("blocks", msg)
        self.assertEqual(agent.ctx.journal.events, [])

    def test_only_last_open_tag_matters_when_multiple_exist(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        agent = self.make_agent()
        content = (
            "The syntax is <skillset>name</skillset>.\n"
            "Also see the docs about <skillset>tags.\n"
            "Now declaring for real:\n"
            "<skillset>alpha</skillset>"
        )
        msg = self._declare(agent, content)
        spans = self._skillset_blocks(msg)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0]["skill_names"], ["alpha"])

    def test_bold_wrapped_open_tag_does_not_break_parsing(self):
        (self.builtin / "alpha.md").write_text(_skill_file("alpha"))
        (self.builtin / "beta.md").write_text(_skill_file("beta"))
        agent = self.make_agent()
        content = (
            "I'll declare **<skillset>** at the end.\n"
            "Some prose in between that should not become names.\n"
            "\n"
            "<skillset>alpha, beta</skillset>"
        )
        msg = self._declare(agent, content)
        spans = self._skillset_blocks(msg)
        self.assertEqual(len(spans), 1)
        self.assertEqual(sorted(spans[0]["skill_names"]), ["alpha", "beta"])
