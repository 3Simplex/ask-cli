"""Tests for skill:// body loading, reference reading, script execution,
TTL expiry, and custom_skills_dir runtime resolution.

All fixtures are hermetic temp directories; nothing reads real assets/skills or ~.
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import ask
from assets.agent import Agent
from assets.context import AskContext
from assets.core.blocks import tick_turn_blocks, tick_user_turn_blocks
from assets.core.skill_review import make_record, resolve_store, write_record
from assets.core.skills import SKILL_EOF_MARKER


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
        f"{SKILL_EOF_MARKER}\n"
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
            "s2": {"allowed_tools": ["read", "run", "set_state"]},
        }
        a.dynamic_states = {}
        a.profile = {"tools": ["read", "run", "set_state"]}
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

    def approve(self, file_path):
        name, record = make_record(file_path)
        store = resolve_store(file_path, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)

    def run_tool(self, agent, name, args):
        return asyncio.run(ask._run_tool(
            {"id": f"call_{name}", "function": {"name": name, "arguments": json.dumps(args)}},
            agent.ctx, agent, [],
        ))


class SkillToolExecutionTests(BodyFixtureMixin):
    def test_read_skill_entry_strips_frontmatter_and_expires_after_user_turns(self):
        p = self.write_skill("alpha", body="ALPHA-LOADED-BODY")
        self.approve(p)
        agent = self.make_agent()
        tool_msg = self.run_tool(agent, "read", {"target": "skill://alpha"})
        self.assertIn("=== ACTIVE SKILL: alpha (ttl: 3 user turn(s)) ===", tool_msg["content"])
        self.assertIn("ALPHA-LOADED-BODY", tool_msg["content"])
        self.assertNotIn("version: 1.0.0", tool_msg["content"])
        self.assertNotIn(SKILL_EOF_MARKER, tool_msg["content"])
        self.assertEqual(tool_msg["blocks"][0]["ttl"], 3)
        self.assertEqual(tool_msg["blocks"][0]["ttl_unit"], "user_turn")
        self.assertIn("SKILL_ACTIVATED", agent.ctx.journal.names())

        history = [
            {"id": "sys", "role": "system", "content": "Base"},
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "call_read", "function": {"name": "read"}}]},
            tool_msg,
        ]
        # Per-assistant-message ticking must NOT touch a user-turn block.
        for _ in range(5):
            tick_turn_blocks(history, agent.state_name)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 3)
        self.assertFalse(tool_msg["blocks"][0]["expired"])
        payload = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(payload["messages"][2]["content"], "=== ACTIVE SKILL: alpha (ttl: 3 user turn(s)) ===\nALPHA-LOADED-BODY")

        # Three user turns expire it.
        for _ in range(3):
            tick_user_turn_blocks(history, agent.state_name)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 0)
        self.assertTrue(tool_msg["blocks"][0]["expired"])
        payload = asyncio.run(agent.get_api_payload(history, {}, interactive=True))
        self.assertEqual(payload["messages"][2]["content"], "[Output expired]")

    def test_skill_survives_tool_heavy_turn(self):
        """Proposal #3: a ttl=3 skill stays visible across a whole tool-heavy turn."""
        p = self.write_skill("alpha", body="ALPHA-STAYS")
        self.approve(p)
        agent = self.make_agent()
        tool_msg = self.run_tool(agent, "read", {"target": "skill://alpha"})
        history = [
            {"id": "sys", "role": "system", "content": "Base"},
            {"id": "usr", "role": "user", "content": "do the thing"},
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "read"}}]},
            tool_msg,
            {"id": "ast_2", "role": "assistant", "content": "more steps"},
            {"id": "tool_2", "role": "tool", "tool_call_id": "c2", "name": "read", "content": "reference body"},
            {"id": "ast_3", "role": "assistant", "content": "final reply"},
        ]
        history[-1]["blocks"] = [{"type": "text", "content": "final reply", "ttl": 1, "remaining_turns": 1, "expired": False}]
        # The whole turn is many assistant messages; the skill must survive.
        for _ in range(4):
            tick_turn_blocks(history, agent.state_name)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 3)
        # The unrelated ttl=1 assistant-message block DOES expire.
        self.assertTrue(history[-1]["blocks"][0]["expired"])
        # Next user message decrements the skill by exactly one.
        tick_user_turn_blocks(history, agent.state_name)
        self.assertEqual(tool_msg["blocks"][0]["remaining_turns"], 2)

    def test_reread_active_skill_resets_ttl_without_duplicate_copy(self):
        p = self.write_skill("alpha", body="ALPHA-UNIQUE-BODY")
        self.approve(p)
        agent = self.make_agent()
        history = [{"id": "sys", "role": "system", "content": "Base"}]
        first = asyncio.run(ask._run_tool(
            {"id": "c1", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, history,
        ))
        history.extend([
            {"id": "ast_1", "role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "read"}}]},
            first,
        ])
        tick_user_turn_blocks(history, agent.state_name)
        self.assertEqual(first["blocks"][0]["remaining_turns"], 2)
        second = asyncio.run(ask._run_tool(
            {"id": "c2", "function": {"name": "read", "arguments": json.dumps({"target": "skill://alpha"})}},
            agent.ctx, agent, history,
        ))
        self.assertEqual(first["blocks"][0]["remaining_turns"], 3)
        self.assertEqual(first["blocks"][0]["ttl_unit"], "user_turn")
        self.assertIn("already in context", second["content"])
        self.assertNotIn("ALPHA-UNIQUE-BODY", second["content"])

    def test_plain_filesystem_read_unaffected_for_unapproved_skill(self):
        self.approve(self.write_skill("alpha"))
        bad = self.write_skill("broken", body="UNREVIEWED-SECRET")
        agent = self.make_agent()
        res_plain = self.run_tool(agent, "read", {"target": str(bad)})
        self.assertIn("UNREVIEWED-SECRET", res_plain["content"])
        res_skill = self.run_tool(agent, "read", {"target": "skill://broken"})
        self.assertIn("not available", res_skill["content"])

    def test_folder_reference_and_script_execution_and_traversal_blocked(self):
        d = self.write_folder_skill("gamma", ref_content="REF-CONTENT")
        (d / "scripts" / "helper.sh").write_text("#!/bin/sh\necho SCRIPT:$1\n")
        self.approve(d / "SKILL.md")
        self.approve(d / "references" / "secret.md")
        self.approve(d / "scripts" / "helper.sh")
        agent = self.make_agent(state_name="s2")

        ref_msg = self.run_tool(agent, "read", {"target": "skill://gamma/references/secret.md"})
        self.assertEqual(ref_msg["content"], "REF-CONTENT")
        self.assertIn("SKILL_REFERENCE_READ", agent.ctx.journal.names())

        bad_ref = self.run_tool(agent, "read", {"target": "skill://gamma/../../etc/passwd"})
        self.assertIn("Invalid skill companion path", bad_ref["content"])

        bad_chain = self.run_tool(agent, "run", {"command": "skill://gamma/scripts/helper.sh hi && echo PWN"})
        self.assertIn("not allowed", bad_chain["content"])

        # Stub evaluator & user confirmation for run_handler
        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        run_mod.dispatch_evaluator = _pass_eval
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()

        run_msg = self.run_tool(agent, "run", {"command": "skill://gamma/scripts/helper.sh ok"})
        self.assertIn("SCRIPT:ok", run_msg["content"])
        self.assertIn("SKILL_SCRIPT_RUN", agent.ctx.journal.names())

    def test_python_skill_script_uses_no_bytecode_flags(self):
        d = self.write_folder_skill("pygamma")
        (d / "scripts" / "helper.py").write_text("import sys\nprint('PY:' + sys.argv[1])\n")
        self.approve(d / "SKILL.md")
        self.approve(d / "scripts" / "helper.py")
        agent = self.make_agent(state_name="s2")

        seen_cmds = []
        import assets.extensions as _ext_pkg
        orig_wrap = None
        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        async def _pass_eval(ctx, name, data, *a, **kw):
            seen_cmds.append(data.get("command", ""))
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        run_mod.dispatch_evaluator = _pass_eval
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()

        run_msg = self.run_tool(agent, "run", {"command": "skill://pygamma/scripts/helper.py ok"})
        self.assertIn("PY:ok", run_msg["content"])
        self.assertEqual(len(seen_cmds), 1)
        self.assertTrue(seen_cmds[0].startswith("PYTHONDONTWRITEBYTECODE=1 "))
        self.assertIn(" -B ", seen_cmds[0])
        self.assertFalse((d / "scripts" / "__pycache__").exists())

    def test_sandbox_custom_skill_prompts_once_and_binds_or_honors_option(self):
        # Force masked-root detection: the bind flow must be exercised regardless
        # of where tempfile places the fixture (/tmp locally, /build/... in the
        # nix sandbox, which is not a masked root).
        from assets.extensions.skills import SkillsExtension
        orig_masked = SkillsExtension._is_masked_by_sandbox
        SkillsExtension._is_masked_by_sandbox = staticmethod(lambda path: True)
        self.addCleanup(setattr, SkillsExtension, "_is_masked_by_sandbox", orig_masked)
        d = self.custom / "mysandboxskill"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file("mysandboxskill"))
        (d / "scripts" / "helper.sh").write_text("#!/bin/sh\necho ok\n")
        self.approve(d / "SKILL.md")
        self.approve(d / "scripts" / "helper.sh")

        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        orig_subproc = asyncio.create_subprocess_shell
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        launched = []
        class _FakeProc:
            async def communicate(self):
                return b"SANDBOX_OK\n", b""
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            return _FakeProc()
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        # 1. Prompt once per session when sandbox_bind is not pre-configured
        agent = self.make_agent(state_name="s2")
        agent.ctx.config["use_sandbox_default"] = True
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        prompts = []
        async def _prompt_yes(msg):
            prompts.append(msg)
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        res1 = self.run_tool(agent, "run", {"command": "skill://mysandboxskill/scripts/helper.sh"})
        res2 = self.run_tool(agent, "run", {"command": "skill://mysandboxskill/scripts/helper.sh"})
        self.assertIn("SANDBOX_OK", res1["content"])
        self.assertIn("SANDBOX_OK", res2["content"])
        self.assertEqual(len(prompts), 1)
        self.assertIn(f"--ro-bind {d.resolve()} {d.resolve()}", launched[0])

        # 2. Denying prompt aborts cleanly without invoking shell
        agent_deny = self.make_agent(state_name="s2")
        agent_deny.ctx.config["use_sandbox_default"] = True
        agent_deny.ctx.config["auto_approve_default"] = True
        agent_deny.ctx.ui_lock = asyncio.Lock()
        async def _prompt_no(msg):
            return "n"
        agent_deny.ctx.async_prompt_user = _prompt_no
        res_deny = self.run_tool(agent_deny, "run", {"command": "skill://mysandboxskill/scripts/helper.sh"})
        self.assertIn("Sandbox bind mount denied", res_deny["content"])
        self.assertEqual(len(launched), 2)

        # 3. Pre-configured sandbox_bind=True skips prompting
        agent_pre = self.make_agent(state_name="s2", skills_config={"sandbox_bind": True})
        agent_pre.ctx.config["use_sandbox_default"] = True
        agent_pre.ctx.config["auto_approve_default"] = True
        agent_pre.ctx.ui_lock = asyncio.Lock()
        res_pre = self.run_tool(agent_pre, "run", {"command": "skill://mysandboxskill/scripts/helper.sh"})
        self.assertIn("SANDBOX_OK", res_pre["content"])
        self.assertEqual(len(launched), 3)
        self.assertIn(f"--ro-bind {d.resolve()} {d.resolve()}", launched[2])

    def test_custom_skills_dir_from_context_is_honored(self):
        alt_custom = self.root / "alt_custom"
        alt_custom.mkdir()
        p = self.write_skill("alt", where=alt_custom, body="ALT-CUSTOM-BODY")
        name, record = make_record(p)
        write_record(alt_custom / "reviews.json", name, record)

        agent = self.make_agent()
        agent.profile["extensions"]["skills"] = {"builtin_dir": str(self.builtin)}
        agent.ctx.custom_skills_dir = alt_custom
        res = self.run_tool(agent, "read", {"target": "skill://alt"})
        self.assertIn("ALT-CUSTOM-BODY", res["content"])

        # AskContext picks up custom_skills_dir from config.json
        orig_home = os.environ.get("HOME")
        try:
            os.environ["HOME"] = str(self.root)
            data_dir = self.root / ".local" / "share" / "ask"
            data_dir.mkdir(parents=True)
            (data_dir / "config.json").write_text(json.dumps({"providers": {}, "custom_skills_dir": str(alt_custom)}))
            ctx = AskContext()
            self.assertEqual(ctx.custom_skills_dir, alt_custom)
        finally:
            if orig_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = orig_home


if __name__ == "__main__":
    unittest.main()
