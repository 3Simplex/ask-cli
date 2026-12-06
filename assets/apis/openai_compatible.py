import asyncio
import requests
from typing import Dict, Any, List
from assets.core.registry import ask_api
from assets.apis.base import BaseApiDriver

@ask_api(name="openai-compatible", description="Generic driver for OpenAI-compatible REST APIs")
class OpenAiCompatibleDriver(BaseApiDriver):

    def __init__(self, name: str, config: Dict[str, Any], ctx=None):
        super().__init__(name, config, ctx)
        self._models_cache: List[Dict[str, Any]] = []

    def _get_headers(self) -> dict:
        headers = {}
        if self.config.get("api_key"):
            headers["Authorization"] = f"Bearer {self.config['api_key']}"
        return headers

    async def _fetch_models_data(self) -> List[Dict[str, Any]]:
        """Fetch and cache model metadata from the /models endpoint."""
        if self._models_cache:
            return self._models_cache

        api_base = self.config.get("api_base", "").rstrip("/")
        if not api_base:
            return []

        try:
            r = await asyncio.to_thread(
                requests.get,
                f"{api_base}/models",
                headers=self._get_headers(),
                timeout=5
            )
            if r.status_code == 200:
                self._models_cache = r.json().get("data", [])
                return self._models_cache
        except Exception:
            pass
        return []

    async def is_running(self) -> bool:
        api_base = self.config.get("api_base", "").rstrip("/")
        if not api_base:
            return False

        base = api_base.removesuffix("/v1")
        for path in ["/v1/models", "/models", "/health", "/"]:
            try:
                r = await asyncio.to_thread(
                    requests.get,
                    f"{base}{path}",
                    headers=self._get_headers(),
                    timeout=2
                )
                if r.status_code in (200, 401, 403):
                    return True
            except Exception:
                pass
        return False

    async def list_available_models(self) -> list[str]:
        data = await self._fetch_models_data()
        models = [m.get("id") for m in data if m.get("id")]
        if models:
            return sorted(models)

        default_model = self.config.get("default_model")
        return [default_model] if default_model else []

    async def list_loaded_models(self) -> list[str]:
        return await self.list_available_models()

    async def get_context_limit(self, model_name: str) -> int:
        """Dynamically detect context window from the upstream server's model metadata."""
        data = await self._fetch_models_data()
        target = model_name.lower().strip()

        for m in data:
            mid = str(m.get("id", "")).lower().strip()
            if mid == target or mid.endswith(f"/{target}"):
                # 1. OpenRouter standard field: "context_length"
                if m.get("context_length") and int(m["context_length"]) > 0:
                    return int(m["context_length"])

                # 2. Alternative schemas (max_context_length, n_ctx_train, meta)
                if m.get("max_context_length") and int(m["max_context_length"]) > 0:
                    return int(m["max_context_length"])

                meta = m.get("meta") or m.get("metadata") or {}
                if isinstance(meta, dict):
                    ctx_val = meta.get("n_ctx_train") or meta.get("context_length")
                    if ctx_val and int(ctx_val) > 0:
                        return int(ctx_val)

        # Fallback to config override if specified, otherwise a standard baseline
        return self.config.get("max_tokens", 8192)

    def _resolve_output_ceiling(self):
        model_name = self.ctx.config.get("model", "") if self.ctx else ""
        max_output = None

        if self._models_cache and model_name:
            target = model_name.lower().strip()
            for m in self._models_cache:
                if str(m.get("id", "")).lower().strip() in (target, f"google/{target}"):
                    tp = m.get("top_provider") or {}
                    if isinstance(tp, dict) and tp.get("max_completion_tokens"):
                        max_output = int(tp["max_completion_tokens"])
                    elif m.get("max_completion_tokens"):
                        max_output = int(m["max_completion_tokens"])
                    break

        return max_output or self.config.get("max_output_tokens")

    def format_completion_payload(self, messages: list, spec) -> Dict[str, Any]:
        payload = super().format_completion_payload(messages, spec)
        ceiling = self._resolve_output_ceiling()
        if spec.max_tokens is not None:
            eff_ceiling = ceiling if ceiling is not None else 8192
            payload["max_tokens"] = min(spec.max_tokens, eff_ceiling)
        elif ceiling is not None:
            payload["max_tokens"] = ceiling
        return payload

    def format_responses_payload(self, messages: list, spec, tools=None) -> Dict[str, Any]:
        payload = super().format_responses_payload(messages, spec, tools=tools)
        ceiling = self._resolve_output_ceiling()
        if spec.max_tokens is not None:
            eff_ceiling = ceiling if ceiling is not None else 8192
            payload["max_output_tokens"] = min(spec.max_tokens, eff_ceiling)
        elif ceiling is not None:
            payload["max_output_tokens"] = ceiling
        return payload
