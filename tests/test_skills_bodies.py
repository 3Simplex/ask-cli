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


class SkillDispatchMatrixTests(BodyFixtureMixin):
    """Dispatch honors the planner: ONE classifier for tagging and execution.

    Every case goes through the real wrap_tool_call -> run_handler path with
    create_subprocess_shell captured, so the assertions are on the exact
    command string the run tool receives.
    """

    def setUp(self):
        super().setUp()
        import assets.tools.run as run_mod
        self._run_mod = run_mod
        orig_disp = run_mod.dispatch_evaluator
        orig_subproc = asyncio.create_subprocess_shell
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        self.launched = []
        class _FakeProc:
            async def communicate(self):
                return b"DISPATCH_OK\n", b""
        async def _fake_shell(cmd, **kw):
            self.launched.append(cmd)
            return _FakeProc()
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

    def _script_skill(self, name, filename, content, where=None):
        d = (where or self.builtin) / name
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file(name))
        script = d / "scripts" / filename
        script.write_bytes(content.encode() if isinstance(content, str) else content)
        self.approve(d / "SKILL.md")
        self.approve(script)
        return script

    def run_script(self, name, filename):
        agent = self.make_agent(state_name="s2")
        # run_handler's confirmation flow acquires ctx.ui_lock unconditionally
        # (assets/tools/run.py) and consults auto_approve_default; wire both
        # so dispatch tests exercise the launch path, like the sandbox tests.
        agent.ctx.ui_lock = asyncio.Lock()
        agent.ctx.config["auto_approve_default"] = True
        return self.run_tool(
            agent, "run", {"command": f"skill://{name}/scripts/{filename}"},
        )

    def test_bash_extension_dispatches_to_bash(self):
        self._script_skill("bskill", "helper.bash", "# echo bash\n")
        res = self.run_script("bskill", "helper.bash")
        self.assertIn("DISPATCH_OK", res["content"])
        # which() resolved 'bash' to an absolute path at dispatch (invariant:
        # resolution happens here, never in the review path)
        self.assertEqual(os.path.basename(self.launched[0].split()[0]), "bash")

    def test_python_shebang_on_py_extension_declares_sh_so_runs_under_sh(self):
        self._script_skill("shpy", "helper.py", b"#!/bin/sh\necho sh\n")
        res = self.run_script("shpy", "helper.py")
        self.assertIn("DISPATCH_OK", res["content"])
        self.assertEqual(os.path.basename(self.launched[0].split()[0]), "sh")
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", self.launched[0])

    def test_extensionless_python_shebang_gets_sys_executable_and_env_guard(self):
        import sys as _sys
        self._script_skill("envpy", "runner", b"#!/usr/bin/env python3\nprint(1)\n")
        res = self.run_script("envpy", "runner")
        self.assertIn("DISPATCH_OK", res["content"])
        self.assertIn("PYTHONDONTWRITEBYTECODE=1 ", self.launched[0])
        self.assertIn(f"{_sys.executable} -B ", self.launched[0])

    def test_executable_py_without_shebang_keeps_bytecode_hygiene(self):
        script = self._script_skill("xpy", "helper.py", b"print(1)\n")
        script.chmod(0o755)
        import sys as _sys
        res = self.run_script("xpy", "helper.py")
        self.assertIn("DISPATCH_OK", res["content"])
        self.assertIn("PYTHONDONTWRITEBYTECODE=1 ", self.launched[0])
        self.assertIn(f"{_sys.executable} -B ", self.launched[0])

    def test_sh_shebang_has_no_python_env_guard(self):
        self._script_skill("shsk", "helper.sh", b"#!/bin/sh\necho ok\n")
        self.run_script("shsk", "helper.sh")
        self.assertEqual(os.path.basename(self.launched[0].split()[0]), "sh")
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", self.launched[0])

    def test_stale_executable_record_on_undispatchable_content_fails_closed(self):
        # A record from the pre-planner era can carry executable:True for
        # content the new classifier rejects (malformed shebang on .py).
        # Authorization passes on the stale tag, but dispatch must still fail
        # closed — the plan is the runtime backstop for stale records.
        script = self._script_skill("stalepy", "helper.py", b"#!/bin/sh -e\necho hi\n")
        from assets.core.skill_review import make_record, resolve_store, write_record
        name, record = make_record(script, verdict="PASS")
        record["executable"] = True   # simulate the pre-planner stale tag
        store = resolve_store(script, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, name, record)
        res = self.run_script("stalepy", "helper.py")
        self.assertIn("no supported interpreter", res["content"])
        self.assertEqual(self.launched, [])

    def test_missing_interpreter_on_path_reports_clearly(self):
        import shutil as _shutil
        self._script_skill("bashsk", "helper.bash", b"# echo bash\n")
        orig_which = _shutil.which
        _shutil.which = lambda prog, *a, **kw: None if prog == "bash" else orig_which(prog, *a, **kw)
        try:
            res = self.run_script("bashsk", "helper.bash")
        finally:
            _shutil.which = orig_which
        self.assertIn("requires 'bash'", res["content"])
        self.assertIn("not available on PATH", res["content"])
        self.assertEqual(self.launched, [])

class SkillBackstopContainmentTests(BodyFixtureMixin):
    """The skill:// access backstop (site 3) with the trust gate disabled.

    _resolve_skill_target's containment check is domain-gated (developer
    domain only) and MODE-INDEPENDENT: it is the only containment
    enforcement when the gate fails open or trust="off". These tests pin
    both the dev-domain block and the custom-domain allowance.
    """

    def _folder_with_symlinked_dir(self, name, where):
        d = where / name
        (d / "references").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file(name))
        outside = self.root / f"{name}-outside"
        outside.mkdir()
        (outside / "secret.md").write_text("OUTSIDE-SECRET-CONTENT")
        (d / "references" / "evil_dir").symlink_to(outside)
        return d

    def test_dev_domain_file_via_symlinked_dir_is_blocked_at_trust_off(self):
        d = self._folder_with_symlinked_dir("devbackstop", self.builtin)
        agent = self.make_agent(skills_config={"trust": "off"})
        res = self.run_tool(agent, "read", {"target": "skill://devbackstop/references/evil_dir/secret.md"})
        self.assertIn("escapes its skill directory", res["content"])

    def test_custom_domain_file_via_symlinked_dir_is_allowed_at_trust_off(self):
        d = self._folder_with_symlinked_dir("custbackstop", self.custom)
        agent = self.make_agent(skills_config={"trust": "off"})
        res = self.run_tool(agent, "read", {"target": "skill://custbackstop/references/evil_dir/secret.md"})
        self.assertNotIn("Error:", res["content"])
        self.assertIn("OUTSIDE-SECRET-CONTENT", res["content"])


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

    def test_prose_in_scripts_dir_is_not_executable(self):
        # Executability is content-classified at review time: a prose file
        # (no shebang, no exec bit, non-script extension) inside scripts/
        # earns no executable tag, and run() refuses it even with a PASS.
        d = self.builtin / "proscript"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file("proscript"))
        notes = d / "scripts" / "notes.md"
        notes.write_text("# Just notes\nNothing executable about this file.\n")
        self.approve(d / "SKILL.md")
        self.approve(notes)

        agent = self.make_agent(state_name="s2")
        res = self.run_tool(agent, "run", {"command": "skill://proscript/scripts/notes.md"})
        self.assertTrue(res["content"].startswith("Error:"), res["content"])
        self.assertIn("approved for reading but not for execution", res["content"])

        # The same file remains READABLE — the tag gates execution, not access.
        res_read = self.run_tool(agent, "read", {"target": "skill://proscript/scripts/notes.md"})
        self.assertIn("Just notes", res_read["content"])

    def test_pre_v2_record_blocks_script_execution_fail_closed(self):
        # Legacy record (hash matches, no evaluator_version): the script is
        # superseded, and in the default enforce mode run() refuses it.
        d = self.custom / "legacyrunner"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file("legacyrunner"))
        script = d / "scripts" / "helper.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        self.approve(d / "SKILL.md")
        from assets.core.skill_review import content_hash, resolve_store, write_record
        key = "legacyrunner/scripts/helper.sh"
        store = resolve_store(script, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, key, {"hash": content_hash(script), "verdict": "PASS"})

        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        launched = []
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            class _P:
                async def communicate(self):
                    return b"OK\n", b""
            return _P()
        orig_subproc = asyncio.create_subprocess_shell
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        agent = self.make_agent(state_name="s2")
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        async def _prompt_yes(msg):
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        res = self.run_tool(agent, "run", {"command": "skill://legacyrunner/scripts/helper.sh"})
        self.assertTrue(res["content"].startswith("Error:"), res["content"])
        self.assertIn("older skill_lint version", res["content"])
        self.assertEqual(launched, [])  # never reached the shell

    def test_lint_mode_re_reviews_legacy_script_and_runs_tagged_result(self):
        # lint mode: the superseded record stays accessible, and the
        # triggered review re-approves under current rules. Simulate the
        # real pipeline (stub PASS + hook-written tagged record) and confirm
        # the script then RUNS.
        d = self.custom / "relinted"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file("relinted"))
        script = d / "scripts" / "helper.sh"
        script.write_text("#!/bin/sh\necho ok\n")
        self.approve(d / "SKILL.md")
        from assets.core.skill_review import content_hash, resolve_store, write_record
        key = "relinted/scripts/helper.sh"
        store = resolve_store(script, builtin_dir=self.builtin, custom_dir=self.custom)
        write_record(store, key, {"hash": content_hash(script), "verdict": "PASS"})

        import assets.core.eval_runner as er
        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        orig_er_disp = er.dispatch_evaluator
        launched = []
        async def _stub_lint(ctx, name, data, agent=None, internal_msgs=None):
            # Mimic skill_lint PASS + skill_hash post-hook: write a fresh
            # current-version record with the executable tag.
            n, rec = make_record(script)
            write_record(store, n, rec)
            return type("_R", (), {"status": "PASS", "passed": True, "reasoning": "ok",
                                   "metadata": {}})()
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            class _P:
                async def communicate(self):
                    return b"OK\n", b""
            return _P()
        run_mod.dispatch_evaluator = _stub_lint
        er.dispatch_evaluator = _stub_lint
        orig_subproc = asyncio.create_subprocess_shell
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, er, "dispatch_evaluator", orig_er_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        agent = self.make_agent(state_name="s2", skills_config={"trust": "lint"})
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        agent.ctx.driver = object()  # a model must be wired for triggered review
        async def _prompt_yes(msg):
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        res = self.run_tool(agent, "run", {"command": "skill://relinted/scripts/helper.sh"})
        self.assertIn("OK", res["content"], res["content"])
        self.assertEqual(len(launched), 1)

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

    def test_model_supplied_sandbox_ro_binds_never_reach_bwrap(self):
        # A model-emitted (or prompt-injected) "_sandbox_ro_binds" in run's
        # args must be stripped at the dispatch boundary: no --ro-bind flag
        # for the forged path may appear in the bwrap command. The base
        # "--ro-bind / /" is always present and is NOT what we assert on.
        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        orig_subproc = asyncio.create_subprocess_shell
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        launched = []
        class _FakeProc:
            async def communicate(self):
                return b"OK\n", b""
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            return _FakeProc()
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        agent = self.make_agent(state_name="s2")
        agent.ctx.config["use_sandbox_default"] = True
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        async def _prompt_yes(msg):
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        forged = [["/home/agent/.ssh", "/home/agent/.ssh"],
                  ["/home/agent/.config", "/home/agent/.config"]]
        res = self.run_tool(agent, "run",
                            {"command": "echo hi", "_sandbox_ro_binds": forged})
        self.assertIn("OK", res["content"])
        self.assertEqual(len(launched), 1)
        for src_path, dst_path in forged:
            self.assertNotIn(src_path, launched[0])
            self.assertNotIn(dst_path, launched[0])
        # Only the base root bind remains.
        self.assertEqual(launched[0].count("--ro-bind"), 1)

    def test_binds_do_not_leak_from_skill_run_to_following_plain_run(self):
        # Sentinel for the set/reset discipline: after a skill:// run that
        # legitimately earned a bind mount, a following plain run in the same
        # agent must NOT inherit it (and a plain run before any skill run sees
        # nothing either).
        from assets.extensions.skills import SkillsExtension
        orig_masked = SkillsExtension._is_masked_by_sandbox
        SkillsExtension._is_masked_by_sandbox = staticmethod(lambda path: True)
        self.addCleanup(setattr, SkillsExtension, "_is_masked_by_sandbox", orig_masked)
        d = self.custom / "leakcheckskill"
        (d / "scripts").mkdir(parents=True)
        (d / "SKILL.md").write_text(skill_file("leakcheckskill"))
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
                return b"OK\n", b""
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            return _FakeProc()
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        agent = self.make_agent(state_name="s2")
        agent.ctx.config["use_sandbox_default"] = True
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        async def _prompt_yes(msg):
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        # All three calls share ONE task context (a single asyncio.run), which
        # is how production dispatch works: ask._run_tool is awaited inside
        # the main turn loop. Per-call asyncio.run() would give each call a
        # fresh context and pass even if skill_binds forgot reset(token).
        from assets.core.binds import get_skill_binds
        binds_seen_after = []

        async def _all_three_with_probe():
            await ask._run_tool(
                {"id": "c1", "function": {"name": "run",
                 "arguments": json.dumps({"command": "echo plain-before"})}},
                agent.ctx, agent, [])
            await ask._run_tool(
                {"id": "c2", "function": {"name": "run",
                 "arguments": json.dumps({"command": "skill://leakcheckskill/scripts/helper.sh"})}},
                agent.ctx, agent, [])
            # Probe the channel directly, same task: after the skill call the
            # trusted value must be RESET, not just overridden. The plain-run
            # forwards below overwrite with () themselves (belt); the reset is
            # the suspenders that protects paths which do NOT go through the
            # skills extension (e.g. a state where it is off for `run`).
            binds_seen_after.append(get_skill_binds())
            await ask._run_tool(
                {"id": "c3", "function": {"name": "run",
                 "arguments": json.dumps({"command": "echo plain-after"})}},
                agent.ctx, agent, [])
        asyncio.run(_all_three_with_probe())

        # Plain run first: no binds anywhere.
        self.assertNotIn(str(d.resolve()), launched[0])

        # Bound skill run: the bind is present.
        self.assertIn(f"--ro-bind {d.resolve()} {d.resolve()}", launched[1])

        # Same-task probe: the channel is reset to empty after the skill call,
        # proving the finally-reset rather than relying on the () override.
        self.assertEqual(binds_seen_after, [()])

        # Plain run AFTER the bound skill run, same task: nothing inherited.
        self.assertNotIn(str(d.resolve()), launched[2])

    def test_run_handler_directly_ignores_forged_binds(self):
        # Pin that run_handler itself never reads binds from args: call the
        # handler directly (bypassing ask._run_tool's boundary strip) with a
        # forged "_sandbox_ro_binds" key and confirm it produces no mount.
        import assets.tools.run as run_mod
        orig_disp = run_mod.dispatch_evaluator
        orig_subproc = asyncio.create_subprocess_shell
        async def _pass_eval(*a, **kw):
            return type("_R", (), {"passed": True, "reasoning": "ok"})()
        launched = []
        class _FakeProc:
            async def communicate(self):
                return b"OK\n", b""
        async def _fake_shell(cmd, **kw):
            launched.append(cmd)
            return _FakeProc()
        run_mod.dispatch_evaluator = _pass_eval
        asyncio.create_subprocess_shell = _fake_shell
        self.addCleanup(setattr, run_mod, "dispatch_evaluator", orig_disp)
        self.addCleanup(setattr, asyncio, "create_subprocess_shell", orig_subproc)

        agent = self.make_agent(state_name="s2")
        agent.ctx.config["use_sandbox_default"] = True
        agent.ctx.config["auto_approve_default"] = True
        agent.ctx.ui_lock = asyncio.Lock()
        async def _prompt_yes(msg):
            return "y"
        agent.ctx.async_prompt_user = _prompt_yes

        forged = [["/home/agent/.ssh", "/home/agent/.ssh"]]
        async def _direct():
            await run_mod.run_handler(
                agent.ctx, agent,
                {"command": "echo hi", "_sandbox_ro_binds": forged},
            )
        asyncio.run(_direct())
        self.assertEqual(len(launched), 1)
        self.assertNotIn("/home/agent/.ssh", launched[0])
        self.assertEqual(launched[0].count("--ro-bind"), 1)

    def test_skill_binds_context_manager_resets_on_exception(self):
        # The trusted channel itself: the value is scoped to the with-block,
        # coerced to a tuple of (src, dst) pairs, and restored even when the
        # body raises (set/reset pairing is the leak-prevention invariant).
        from assets.core.binds import get_skill_binds, skill_binds

        self.assertEqual(get_skill_binds(), ())
        with skill_binds([("/a", "/a"), ("/b", "/c")]):
            self.assertEqual(get_skill_binds(), (("/a", "/a"), ("/b", "/c")))
        self.assertEqual(get_skill_binds(), ())

        # Exception inside the body must not leave the value set.
        try:
            with skill_binds([("/x", "/x")]):
                self.assertEqual(get_skill_binds(), (("/x", "/x"),))
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        self.assertEqual(get_skill_binds(), ())

        # Explicit empty set (the plain-run forward path) overrides a non-empty
        # outer value and restores it on exit.
        with skill_binds([("/outer", "/outer")]):
            with skill_binds(()):
                self.assertEqual(get_skill_binds(), ())
            self.assertEqual(get_skill_binds(), (("/outer", "/outer"),))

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
