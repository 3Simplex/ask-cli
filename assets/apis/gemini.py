# assets/apis/gemini.py
import asyncio
import requests
from typing import Dict, Any, List
from assets.core.registry import ask_api
from assets.apis.base import BaseApiDriver

@ask_api(name="gemini", description="Driver for Google Gemini API via OpenAI compatibility layer")
class GeminiDriver(BaseApiDriver):

    supports_synthetic_tool_context = False

    def get_wire_api(self) -> str:
        return "chat_completions"

    def _default_base(self) -> str:
        # Note: Do not include trailing slash so {api_base}/chat/completions builds correctly
        return self.config.get("api_base", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")

    async def is_running(self) -> bool:
        """Check if Gemini endpoint is reachable with the configured credentials."""
        api_key = self.config.get("api_key", "")
        if not api_key:
            return False
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            r = await asyncio.to_thread(
                requests.get,
                f"{self._default_base()}/models",
                headers=headers,
                timeout=3
            )
            return r.status_code == 200
        except Exception:
            return False

    def format_model_name(self, model_name: str) -> str:
        """Google's OpenAI gateway expects model names without 'models/'."""
        return model_name.removeprefix("models/")

    async def list_available_models(self) -> List[str]:
        api_key = self.config.get("api_key", "")
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            r = await asyncio.to_thread(
                requests.get,
                f"{self._default_base()}/models",
                headers=headers,
                timeout=4
            )
            if r.status_code == 200:
                data = r.json().get("data", [])
                models = [
                    m.get("id", "").removeprefix("models/")
                    for m in data
                    if m.get("id") and "gemini" in m.get("id").lower()
                ]
                if models:
                    return sorted(list(set(models)))
        except Exception:
            pass

        return [
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-1.5-pro",
            "gemini-1.5-flash",
        ]

    async def list_loaded_models(self) -> List[str]:
        # Remote cloud models are immediately available
        return await self.list_available_models()

    async def get_context_limit(self, model_name: str) -> int:
        """Accurately configure large Gemini context windows."""
        name = model_name.lower()
        if "pro" in name:
            return 2097152  # 2M tokens for Gemini Pro models
        if "flash" in name:
            return 1048576  # 1M tokens for Gemini Flash models
        return self.config.get("max_tokens", 1048576)

    def format_completion_payload(self, messages: list, spec) -> Dict[str, Any]:
        payload = super().format_completion_payload(messages, spec)

        # Gemini supports up to a 1M+ input context window, but generation output
        # (max_tokens) is capped at 8,192 tokens per turn. Clamping prevents
        # Google's scheduler from rejecting the request with 503 UNAVAILABLE.
        max_output = self.config.get("max_output_tokens", 8192)
        payload["max_tokens"] = min(spec.max_tokens, max_output) if spec.max_tokens is not None else max_output

        if spec.supports_thinking and spec.reasoning_effort != "none":
            payload["reasoning_effort"] = spec.reasoning_effort

        return payload
