"""Base classes for optional, declarative agent and tool extensions."""
from typing import Any, Awaitable, Callable, Dict, List, Optional


class BaseExtension:
    """Base class for optional turn-lifecycle and context extensions."""

    def __init__(self, name: str, config: Optional[Dict[str, Any]] = None):
        self.name = name
        self.config = config if isinstance(config, dict) else {}

    def prompt_instructions(
        self,
        agent,
        state_cfg: Dict[str, Any],
        tools_whitelist: List[str],
        interactive: bool = False,
    ) -> str:
        """Optional instructions appended to the system prompt when active."""
        return ""

    def transform_tool_schema(
        self,
        tool_name: str,
        schema: Dict[str, Any],
        agent,
        state_cfg: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Optionally augment a deep-copied tool schema before sending to the LLM."""
        return schema

    async def wrap_tool_call(
        self,
        tool_name: str,
        args: Dict[str, Any],
        ctx,
        agent,
        internal_msgs: list,
        call_next: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
    ) -> Dict[str, Any]:
        """Async middleware wrapping permitted tool invocations."""
        return await call_next(args)

    def on_assistant_message(self, msg: Dict[str, Any], agent) -> None:
        """Optionally parse/annotate an assistant message right after completion."""
        pass

    async def on_assistant_message_async(self, msg: Dict[str, Any], agent) -> None:
        """Optional async post-processor (awaitable seam for LLM calls etc.)."""
        pass

    def format_display(self, text: str, msg: Dict[str, Any], agent) -> str:
        """Optionally filter/transform assistant text before console rendering."""
        return text

    def granted_tools(self, agent, state_cfg: Dict[str, Any]) -> List[str]:
        """Optional list of tool names exposed/mutated by this extension in state_cfg."""
        return []

    def sync_history(self, internal_msgs: list, agent) -> None:
        """Optional: reconcile harness-managed history with agent state.

        Called once per turn, right after the context-snapshot sync and before
        the payload is built. Implementations may append, replace, or expire
        synthetic tail messages; keep mutations in the tail zone so the KV
        prefix cache survives. Default: no-op.
        """
        pass


class BaseToolExtension(BaseExtension):
    """Convenience base for extensions targeting a declared subset of tools."""

    default_exclude = {"set_state"}

    def applies_to_tool(
        self,
        tool_name: str,
        agent,
        state_cfg: Optional[Dict[str, Any]] = None,
    ) -> bool:
        targets = self.config.get("tools", "*")
        if "exclude" in self.config:
            exclude = set(self.config["exclude"])
        elif targets == "*":
            exclude = set(self.default_exclude)
        else:
            exclude = set()
        if tool_name in exclude:
            return False
        if targets == "*":
            return True
        if isinstance(targets, list):
            return tool_name in targets
        return False
