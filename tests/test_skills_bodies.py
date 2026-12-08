"""Slice 3 tests: skill body injection — whitelist tiers (agent/state) and the
task tier (<skillset> declarations), silent projection, and cache properties.

Contract source: .scratch/skills-design.md — §7 (body loading), §8 (lifecycle,
tier table, silent projection), §10 (cache table). All fixtures are hermetic
(temp skill dirs via extension config); nothing here reads the real
assets/skills or the user's home directory.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path

from assets.agent import Agent
from assets.core.blocks import tick_turn_blocks
from assets.extensions.skills import _ACTIVE_HEADING, _LOADED_HEADING


def skill_file(name, version="1.0.0", body=None):
    body = body if body is not None else f"# {name} body\nFollow the {name} procedure carefully."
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

    def names(self):
        return [e[0] for e in self.events]


class _StubCtx:
    def __init__(self):
        self.config = {"model": "test-model"}
        self.active_routine = None
        self.journal = _RecordingJournal()

    def get_token_budget(self):
        return 4000


class BodyFixtureMixin(unittest.TestCase):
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

    def write_folder_skill(self, name, body=None, ref_content="SECRET REFERENCE CONTENT"):
        d = self.builtin / name
        (d / "references").mkdir(parents=True)
        (d / "scripts").mkdir()
        (d / "SKILL.md").write_text(skill_file(name, body=body or f"# {name} folder body\nDo the folder thing."))
        (d / "references" / "secret.md").write_text(ref_content)
        (d / "scripts" / "helper.sh").write_text("#!/bin/sh\n")
        return d

    def make_agent(self, state_name="s1", skills_config=None, profile_ext=None):
        a = Agent.__new__(Agent)
        a.name = "skills_bodies_test"
        a.state_name = state_name
        a.states = {
            "s1": {"allowed_tools": ["read", "set_state"]},
            "s2": {"allowed_tools": ["read", "set_state"]},
        }
        a.dynamic_states = {}
        a.profile = {"tools": ["read", "set_state"]}
        if profile_ext is not None:
            a.profile["extensions"] = profile_ext
        else:
            cfg = {"builtin_dir": str(self.builtin), "custom_dir": str(self.custom)}
            if skills_config:
                cfg.update(skills_config)
            a.profile["extensions"] = {"skills": cfg}
        a.ctx = _StubCtx()
        a.tombstoned_states = {}
        a._turn_count = 1
        return a

    def active_exts(self, agent):
        return agent.get_active_extensions()

    def sync(self, agent, msgs):
        """The ask.py call-site pattern: every active extension reconciles history."""
        for ext in self.active_exts(agent):
            ext.sync_history(msgs, agent)

    def declare(self, agent, msgs, content):
        msg = {"id": f"ast_{len(msgs)}", "role": "assistant", "content": content,
               "origin_state": agent.state_name, "gc": False}
        for ext in self.active_exts(agent):
            ext.on_assistant_message(msg, agent)
        msgs.append(msg)
        return msg

    def payload(self, agent, msgs):
        base = {"role": "system", "content": "Base"}
        return asyncio.run(agent.get_api_payload([base] + msgs, {}, interactive=True))

    def wire_texts(self, payload):
        out = []
        for m in payload["messages"]:
            c = m.get("content")
            if isinstance(c, str):
                out.append(c)
            elif isinstance(c, list):
                out.append(str(c))
        return "\n".join(out)


class WhitelistTierTests(BodyFixtureMixin):
    def test_whitelist_body_in_system_prompt(self):
        self.write_skill("alpha", body="# Alpha body\nALPHA-BODY-MARKER-9f3a")
        agent = self.make_agent(skills_config={"whitelist": ["alpha"]})
        payload = self.payload(agent, [{"role": "user", "content": "hi"}])
        system = payload["messages"][0]["content"]
        self.assertIn(_LOADED_HEADING, system)
        self.assertIn("ALPHA-BODY-MARKER-9f3a", system)
        self.assertIn("#### alpha", system)

    def test_state_whitelist_replaces_agent_whitelist(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        self.write_skill("beta", body="BETA-BODY")
        agent = self.make_agent()
        # agent-level whitelist
        agent.profile["extensions"]["skills"]["whitelist"] = ["alpha"]
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertIn("ALPHA-BODY", system)
        self.assertNotIn("BETA-BODY", system)
        # state-level whitelist REPLACES the agent list (allowed_tools semantics)
        agent.state_name = "s2"
        agent.states["s2"]["extensions"] = {"skills": {"whitelist": ["beta"]}}
        system2 = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertIn("BETA-BODY", system2)
        self.assertNotIn("ALPHA-BODY", system2)

    def test_unknown_and_invalid_whitelist_names_note_no_crash(self):
        self.write_skill("alpha")
        # "ghost" is unknown; "broken" fails structural validation (bad semver ->
        # excluded from the catalog by the scanner), so both degrade to notes.
        (self.builtin / "broken.md").write_text(skill_file("broken", version="1.0"))
        agent = self.make_agent(skills_config={"whitelist": ["alpha", "ghost", "broken"]})
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertIn("alpha", system)
        self.assertIn("Whitelist notes:", system)
        self.assertIn("'ghost' is not in the skill catalog", system)
        self.assertIn("'broken' is not in the skill catalog", system)

    def test_frontmatter_stripped_from_injected_body(self):
        self.write_skill("alpha")
        agent = self.make_agent(skills_config={"whitelist": ["alpha"]})
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        # isolate the LOADED section: the catalog section above it legitimately
        # renders the description (that is the routing signal), so the
        # frontmatter-stripping contract applies to the injected BODY only.
        loaded = system.split(_LOADED_HEADING, 1)[1].split("### TOOL GLOSSARY")[0]
        self.assertIn("Follow the alpha procedure carefully.", loaded)
        self.assertNotIn("Use when the task needs thing alpha", loaded)
        self.assertNotIn("version:", loaded)
        self.assertNotIn("author:", loaded)
        self.assertNotIn("authored:", loaded)
        self.assertNotIn("license:", loaded)
        # and the catalog still carries the description for routing
        self.assertIn("Use when the task needs thing alpha", system)

    def test_folder_form_body_used_and_references_never_injected(self):
        self.write_folder_skill("gamma", body="GAMMA-FOLDER-BODY", ref_content="GAMMA-SECRET-REF")
        agent = self.make_agent(skills_config={"whitelist": ["gamma"]})
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertIn("GAMMA-FOLDER-BODY", system)
        self.assertIn("#### gamma", system)
        # level-3 disclosure: references are read on demand, never injected
        self.assertNotIn("GAMMA-SECRET-REF", system)

    def test_deleted_skill_leaves_catalog_on_next_turn(self):
        # Fresh scan each turn: a skill removed from disk leaves the catalog
        # immediately — no stale entry survives until a state transition.
        path = self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent(skills_config={"whitelist": ["alpha"]})
        system1 = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertIn("ALPHA-BODY", system1)
        path.unlink()
        system2 = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertNotIn("ALPHA-BODY", system2)
        self.assertIn("Whitelist notes:", system2)
        self.assertIn("'alpha' is not in the skill catalog", system2)

    def test_no_whitelist_no_loaded_section(self):
        self.write_skill("alpha")
        agent = self.make_agent()
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertNotIn(_LOADED_HEADING, system)
        self.assertIn("`alpha`", system)  # catalog entry still rendered

    def test_invalid_whitelist_config_ignored(self):
        self.write_skill("alpha")
        agent = self.make_agent(skills_config={"whitelist": "not-a-list"})
        system = self.payload(agent, [{"role": "user", "content": "hi"}])["messages"][0]["content"]
        self.assertNotIn(_LOADED_HEADING, system)
        self.assertIn("`alpha`", system)


class TaskTierBodyTests(BodyFixtureMixin):
    def test_declaration_body_on_wire_next_payload(self):
        self.write_skill("alpha", body="ALPHA-DECLARED-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "Planning. <skillset>alpha</skillset>")
        self.sync(agent, msgs)
        payload = self.payload(agent, msgs)
        texts = self.wire_texts(payload)
        self.assertIn(_ACTIVE_HEADING, texts)
        self.assertIn("ALPHA-DECLARED-BODY", texts)
        # rides the context_snapshot wire shape (driver-agnostic)
        roles = [m.get("role") for m in payload["messages"]]
        self.assertIn("tool", roles)
        snap_tool = next(m for m in payload["messages"]
                         if m.get("role") == "tool" and m.get("name") == "context_snapshot")
        self.assertIn("ALPHA-DECLARED-BODY", snap_tool["content"])

    def test_only_latest_declaration_injects(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        self.write_skill("beta", body="BETA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.declare(agent, msgs, "<skillset>beta</skillset>")
        self.sync(agent, msgs)
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertIn("BETA-BODY", texts)
        self.assertNotIn("ALPHA-BODY", texts)

    def test_same_set_supersession_wire_unchanged(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        snapshot = next(m for m in msgs if m.get("extension") == "skills")
        snap_id = snapshot["id"]
        length_after_first = len(msgs)
        # supersede with the SAME set
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        # no new snapshot appended, none expired — wire untouched (prefix stable)
        self.assertEqual(len(msgs), length_after_first + 1)  # only the new declaration msg
        snapshots = [m for m in msgs if m.get("extension") == "skills"]
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["id"], snap_id)
        self.assertFalse(snapshots[0]["blocks"][0]["expired"])

    def test_different_set_supersession_mutation_confined(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        self.write_skill("beta", body="BETA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        old_snapshot = next(m for m in msgs if m.get("extension") == "skills")
        before = [(m["id"], m.get("content")) for m in msgs]
        # supersede with a DIFFERENT set
        self.declare(agent, msgs, "<skillset>beta</skillset>")
        self.sync(agent, msgs)
        # older messages' content unchanged (mutation confined to the tail)
        after = [(m["id"], m.get("content")) for m in msgs[:len(before)]]
        self.assertEqual(before, after)
        # old snapshot expired, new one appended
        self.assertTrue(old_snapshot["blocks"][0]["expired"])
        live = [m for m in msgs if m.get("extension") == "skills" and not m["blocks"][0]["expired"]]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["skill_names"], ["beta"])
        # wire: new set only, no markers anywhere
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertIn("BETA-BODY", texts)
        self.assertNotIn("ALPHA-BODY", texts)
        self.assertNotIn("[Output expired]", texts)

    def test_expiry_silent_removal_no_markers(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        decl = self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        # tick the declaration past its TTL (default 3)
        for _ in range(3):
            tick_turn_blocks(msgs, agent.state_name)
        self.sync(agent, msgs)
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertNotIn("ALPHA-BODY", texts)
        self.assertNotIn("ACTIVE SKILLS", texts)
        # silent: no tombstone of any kind
        self.assertNotIn("[Output expired]", texts)
        self.assertNotIn("[Output deferred", texts)
        # the expired snapshot block is marked expired in history (projection drops it)
        snapshot = next(m for m in msgs if m.get("extension") == "skills")
        self.assertTrue(snapshot["blocks"][0]["expired"])
        # journaled as a removal, not an error
        self.assertIn("SKILL_BODIES_REMOVED", agent.ctx.journal.names())

    def test_empty_declaration_no_body(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset></skillset>")
        self.sync(agent, msgs)
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertNotIn("ALPHA-BODY", texts)
        self.assertNotIn("ACTIVE SKILLS", texts)
        self.assertFalse(any(m.get("extension") == "skills" for m in msgs))

    def test_gc_declaration_removes_bodies(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        decl = self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        decl["gc"] = True  # user gc's the declaring message
        self.sync(agent, msgs)
        snapshot = next(m for m in msgs if m.get("extension") == "skills")
        self.assertTrue(snapshot["blocks"][0]["expired"])
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertNotIn("ALPHA-BODY", texts)

    def test_missing_body_file_note_no_crash(self):
        # Fresh-scan semantics: a body deleted after declaration leaves the
        # catalog on the next sync, so the skill degrades to a catalog-miss
        # note — graceful, no crash, and the body is never injected.
        path = self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")  # scanned while present
        path.unlink()
        self.sync(agent, msgs)
        snapshot = next(m for m in msgs if m.get("extension") == "skills")
        self.assertIn("'alpha' is not in the skill catalog", snapshot["content"])
        texts = self.wire_texts(self.payload(agent, msgs))
        self.assertNotIn("ALPHA-BODY", texts)

    def test_cache_property_identical_payloads(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        p1 = self.payload(agent, msgs)
        # another sync cycle with an unchanged set: must be a no-op
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        # rebuild from the same base history (minus the second declaration's
        # effect on the snapshot): consecutive builds with an unchanged set are identical
        p2 = self.payload(agent, msgs)
        msgs.pop()  # the second declaration changes history only by its presence
        p3 = self.payload(agent, msgs)
        contents = lambda p: [m.get("content") for m in p["messages"]]
        self.assertEqual(contents(p1), contents(p3))
        # and the snapshot itself was never duplicated or expired
        snapshots = [m for m in msgs if m.get("extension") == "skills"]
        self.assertEqual(len(snapshots), 1)
        self.assertFalse(snapshots[0]["blocks"][0]["expired"])
        self.assertIsNotNone(p2)  # build remained valid throughout

    def test_journal_events(self):
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)
        activated = [e for e in agent.ctx.journal.events if e[0] == "SKILL_ACTIVATED"]
        self.assertEqual(len(activated), 1)
        self.assertEqual(activated[0][1]["names"], ["alpha"])
        self.assertFalse(activated[0][1]["replacement"])
        # removal path
        for _ in range(3):
            tick_turn_blocks(msgs, agent.state_name)
        self.sync(agent, msgs)
        removed = [e for e in agent.ctx.journal.events if e[0] == "SKILL_BODIES_REMOVED"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0][1]["names"], ["alpha"])


class ResilienceTests(BodyFixtureMixin):
    def test_missing_dirs_declaration_and_whitelist_no_crash(self):
        missing = str(self.root / "does-not-exist")
        agent = self.make_agent(skills_config={
            "builtin_dir": missing, "custom_dir": missing, "whitelist": ["alpha"],
        })
        msgs = []
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        self.sync(agent, msgs)  # declaration name unknown -> empty set -> no body
        system = self.payload(agent, msgs)["messages"][0]["content"]
        self.assertIn("Whitelist notes:", system)
        self.assertIn("'alpha' is not in the skill catalog", system)
        self.assertNotIn("ACTIVE SKILLS", self.wire_texts(self.payload(agent, msgs)))

    def test_sync_on_empty_history_no_op(self):
        self.write_skill("alpha")
        agent = self.make_agent()
        msgs = []
        self.sync(agent, msgs)
        self.assertEqual(msgs, [])
        self.sync(agent, msgs)  # twice: still inert

    def test_snapshot_inserted_before_trailing_user(self):
        # mirrors sync_context_snapshots' rule: an unanswered user query stays final
        self.write_skill("alpha", body="ALPHA-BODY")
        agent = self.make_agent()
        msgs = [{"role": "user", "content": "do the thing"}]
        self.declare(agent, msgs, "<skillset>alpha</skillset>")
        # simulate: declaration, then a new user turn arrives before sync
        msgs.append({"role": "user", "content": "next question"})
        self.sync(agent, msgs)
        self.assertEqual(msgs[-1]["role"], "user")
        self.assertTrue(any(m.get("extension") == "skills" for m in msgs[:-1]))


class HookPlumbingTests(BodyFixtureMixin):
    def test_base_extension_sync_history_is_noop(self):
        self.write_skill("alpha")
        agent = self.make_agent(profile_ext={"scratch": {}})
        msgs = [{"role": "user", "content": "hi"}]
        # the ask.py call-site pattern with an agent that has no skills extension
        for ext in agent.get_active_extensions():
            ext.sync_history(msgs, agent)
        self.assertEqual(len(msgs), 1)  # nothing appended, nothing mutated
        self.assertFalse(hasattr(agent, "_skills_catalog_cache") and
                         agent._skills_catalog_cache)  # no skills scan ran


if __name__ == "__main__":
    unittest.main()
