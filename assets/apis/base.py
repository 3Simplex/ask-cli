import json
from abc import ABC, abstractmethod
from typing import List, Tuple, Dict, Any, Optional

from assets.core.models import GenerationSpec

class BaseApiDriver(ABC):
    """Abstract base class for all API backends and router daemons."""
    supports_synthetic_tool_context: bool = True

    def __init__(self, name: str, config: Dict[str, Any], ctx=None):
        self.name = name
        self.config = config
        self.ctx = ctx

    def format_model_name(self, model_name: str) -> str:
        """Format or normalize the model identifier for wire requests."""
        return model_name

    @abstractmethod
    async def is_running(self) -> bool:
        """Check if the backend daemon/endpoint is running and reachable."""
        pass

    async def start_daemon(self) -> Tuple[bool, str]:
        """Start the background daemon process if applicable."""
        return False, f"Starting a daemon is not supported by driver '{self.name}'."

    async def stop_daemon(self) -> Tuple[bool, str]:
        """Stop the background daemon process if applicable."""
        return False, f"Stopping a daemon is not supported by driver '{self.name}'."

    async def list_available_models(self) -> List[str]:
        """List all models available on disk or exposed by the service."""
        return []

    async def list_loaded_models(self) -> List[str]:
        """List models currently loaded in memory/router."""
        return []

    async def load_model(self, model_name: str) -> Tuple[bool, str]:
        """Load a specific model into memory/router."""
        return False, f"Dynamic model loading is not supported by driver '{self.name}'."

    async def unload_model(self, model_name: str) -> Tuple[bool, str]:
        """Unload a specific model from memory/router."""
        return False, f"Dynamic model unloading is not supported by driver '{self.name}'."

    async def get_context_limit(self, model_name: str) -> int:
        """Return the context limit (max tokens) for a given model."""
        return self.config.get("max_tokens", 8192)

    async def measure_tokens(self, model_name: str, messages: list) -> int:
        """Proactively count tokens for a list of messages."""
        return 0

    async def get_model_info(self, model_name: str = "") -> Dict[str, Any]:
        """Inspect runtime model parameters, context limits, and preset configurations."""
        return {}

    async def set_model_config(self, model_name: str, settings: Dict[str, str]) -> Tuple[bool, str]:
        """Persist settings to the preset store and hot-reload running model instance."""
        return False, f"Configuring presets is not supported by driver '{self.name}'."

    async def reload_router(self) -> Tuple[bool, str]:
        """Trigger a live reload of model configurations and presets."""
        return False, f"Reloading is not supported by driver '{self.name}'."

    async def list_presets(self) -> Dict[str, Dict[str, str]]:
        """List reusable preset templates."""
        return {}

    async def save_preset(self, name: str, settings: Dict[str, str]) -> Tuple[bool, str]:
        """Save a reusable preset template."""
        return False, f"Saving templates is not supported by driver '{self.name}'."

    def get_wire_api(self) -> str:
        """Return wire endpoint protocol ('responses' or 'chat_completions')."""
        raw = str(self.config.get("wire_api") or "chat_completions").strip().lower()
        return "responses" if raw == "responses" else "chat_completions"

    def endpoint_path(self) -> str:
        return "/responses" if self.get_wire_api() == "responses" else "/chat/completions"

    def format_completion_payload(self, messages: list, spec: GenerationSpec) -> Dict[str, Any]:
        """Build the standard OpenAI-compatible completion body from a spec.

        SYNCHRONOUS and side-effect-free. The base/OpenAI dialect is strict: it
        NEVER emits `reasoning_budget`, `reasoning_effort`, or
        `chat_template_kwargs`. Thinking-capable routers override this and
        forward the model-specific keys generically off the spec.
        """
        payload = {
            "messages": messages,
            "temperature": spec.temperature,
            "top_p": spec.top_p,
        }
        if spec.max_tokens is not None:
            payload["max_tokens"] = spec.max_tokens
        return payload

    def _to_responses_tools(self, tools: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                entry = {"type": "function", "name": fn.get("name", "")}
                if fn.get("description"):
                    entry["description"] = fn["description"]
                if "parameters" in fn:
                    entry["parameters"] = fn["parameters"]
                converted.append(entry)
            else:
                converted.append(t)
        return converted

    def _to_responses_content(self, content: Any, role: str) -> Any:
        text_type = "output_text" if role == "assistant" else "input_text"
        if isinstance(content, str):
            return [{"type": text_type, "text": content}]
        if isinstance(content, list):
            parts: List[Dict[str, Any]] = []
            for item in content:
                if isinstance(item, dict):
                    itype = item.get("type")
                    if itype == "text" or ("text" in item and itype is None):
                        parts.append({"type": text_type, "text": str(item.get("text", ""))})
                    elif itype == "image_url":
                        img = item.get("image_url")
                        url = img.get("url", "") if isinstance(img, dict) else str(img or "")
                        parts.append({"type": "input_image", "image_url": url})
                    else:
                        parts.append(item)
                elif isinstance(item, str):
                    parts.append({"type": text_type, "text": item})
            return parts
        return [{"type": text_type, "text": str(content or "")}]

    def _responses_tool_output(self, content: Any) -> Any:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return self._to_responses_content(content, role="user")
        return str(content or "")

    def format_responses_payload(
        self,
        messages: list,
        spec: GenerationSpec,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Build a stateless OpenAI / OpenResponses `/responses` payload from messages & spec."""
        instructions_parts: List[str] = []
        input_items: List[Dict[str, Any]] = []

        for m in messages:
            role = m.get("role")
            if role == "system":
                txt = str(m.get("content") or "").strip()
                if txt:
                    instructions_parts.append(txt)
            elif role == "context":
                ctx_text = m.get("content") if isinstance(m.get("content"), str) else json.dumps(m.get("content") or "")
                if tools and self.supports_synthetic_tool_context:
                    call_id = m.get("call_id") or f"call_ctx_{len(input_items)}"
                    input_items.append({
                        "type": "function_call",
                        "call_id": call_id,
                        "name": "context_snapshot",
                        "arguments": json.dumps({"providers": m.get("providers") or []}),
                    })
                    input_items.append({
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": ctx_text,
                    })
                else:
                    input_items.append({
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"<acquired_context>\n{ctx_text}\n</acquired_context>"}],
                    })
            elif role == "assistant":
                if spec.supports_thinking and m.get("reasoning_content"):
                    input_items.append({
                        "type": "reasoning",
                        "summary": [],
                        "content": [{"type": "reasoning_text", "text": m["reasoning_content"]}],
                    })
                if m.get("content"):
                    input_items.append({
                        "type": "message",
                        "role": "assistant",
                        "content": self._to_responses_content(m["content"], role="assistant"),
                    })
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    input_items.append({
                        "type": "function_call",
                        "call_id": tc.get("id", ""),
                        "name": fn.get("name", ""),
                        "arguments": fn.get("arguments", "{}"),
                    })
            elif role == "tool":
                input_items.append({
                    "type": "function_call_output",
                    "call_id": m.get("tool_call_id", ""),
                    "output": self._responses_tool_output(m.get("content", "")),
                })
            elif role == "user":
                input_items.append({
                    "type": "message",
                    "role": "user",
                    "content": self._to_responses_content(m.get("content", ""), role="user"),
                })

        payload: Dict[str, Any] = {
            "input": input_items,
            "store": False,
            "temperature": spec.temperature,
            "top_p": spec.top_p,
        }
        if instructions_parts:
            payload["instructions"] = "\n\n".join(instructions_parts)
        if spec.max_tokens is not None:
            payload["max_output_tokens"] = spec.max_tokens
        if tools:
            payload["tools"] = self._to_responses_tools(tools)
            payload["tool_choice"] = "auto"
        return payload

    @staticmethod
    def parse_wire_response(data: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str], Optional[int]]:
        """Normalize either `/responses` or `/chat/completions` JSON into (msg, finish_reason, total_tokens)."""
        if "choices" in data and data["choices"]:
            choice0 = data["choices"][0]
            msg = dict(choice0.get("message") or {})
            finish_reason = choice0.get("finish_reason")
            usage = data.get("usage") or {}
            return msg, finish_reason, usage.get("total_tokens")

        text_parts: List[str] = []
        reasoning_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict):
                        ptype = part.get("type")
                        if ptype in ("output_text", "text") and part.get("text"):
                            text_parts.append(part["text"])
                        elif ptype == "refusal" and part.get("refusal"):
                            text_parts.append(part["refusal"])
                    elif isinstance(part, str) and part:
                        text_parts.append(part)
            elif itype == "reasoning":
                item_r: List[str] = []
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("text"):
                        item_r.append(part["text"])
                if not item_r:
                    for part in item.get("summary") or []:
                        if isinstance(part, dict) and part.get("text"):
                            item_r.append(part["text"])
                reasoning_parts.extend(item_r)
            elif itype == "function_call":
                args_val = item.get("arguments")
                tool_calls.append({
                    "id": item.get("call_id") or item.get("id") or f"call_{len(tool_calls)}",
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": args_val if isinstance(args_val, str) else json.dumps(args_val or {}),
                    },
                })

        msg = {
            "role": "assistant",
            "content": "\n".join(text_parts) if len(text_parts) > 1 else (text_parts[0] if text_parts else ""),
        }
        if reasoning_parts:
            msg["reasoning_content"] = "\n".join(reasoning_parts)
        if tool_calls:
            msg["tool_calls"] = tool_calls

        status = data.get("status")
        incomplete_reason = (data.get("incomplete_details") or {}).get("reason")
        if status == "incomplete" and incomplete_reason in ("max_output_tokens", "length"):
            finish_reason = "length"
        elif status == "completed":
            finish_reason = "tool_calls" if tool_calls else "stop"
        else:
            finish_reason = incomplete_reason or status

        usage = data.get("usage") or {}
        total_tokens = usage.get("total_tokens")
        if total_tokens is None and ("input_tokens" in usage or "output_tokens" in usage):
            total_tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        return msg, finish_reason, total_tokens

    def parse_response(self, data: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str], Optional[int]]:
        return self.parse_wire_response(data)
