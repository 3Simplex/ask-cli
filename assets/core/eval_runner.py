import asyncio
import re
import json
import requests
from rich.console import Console
from assets.core.registry import EVAL_REGISTRY, EvalResult
from assets.core import defaults
from datetime import datetime

console = Console()

async def dispatch_evaluator(ctx, evaluator_name: str, input_data: dict, agent=None, internal_msgs=None) -> EvalResult:
    """Finds the evaluator plugin, sets up its routing/history, and executes it."""
    if evaluator_name not in EVAL_REGISTRY:
        return EvalResult(status="FAIL", reasoning=f"Evaluator '{evaluator_name}' not registered.")

    # Create a shallow copy so we don't permanently mutate the registry
    config = EVAL_REGISTRY[evaluator_name].copy()

    # Overlay any user overrides from config.json
    user_overrides = ctx.config.get("evaluators", {}).get(evaluator_name, {})
    config.update(user_overrides)

    handler = config["handler"]
    stateful = config.get("stateful", False)
    history_window = config.get("history_window", 10)

    # 1. Dynamic Model & API Routing (Override context temporarily)
    orig_model = ctx.config.get("model")
    orig_api_base = ctx.config.get("api_base")
    orig_api_key = ctx.config.get("api_key")

    if config.get("model_override"):
        ctx.config["model"] = config["model_override"]
    if config.get("api_override"):
        ctx.config["api_base"] = config["api_override"]
    if config.get("api_key_override"):
        ctx.config["api_key"] = config["api_key_override"]

    try:
        # 2. History Injection (If Stateful)
        eval_msgs = None
        if stateful and internal_msgs:
            from assets.core.blocks import project_blocks_for_state
            from assets.core.media import content_to_text_summary
            active_state = getattr(agent, "state_name", None) or ""
            live_msgs = [m for m in internal_msgs if not m.get("gc") and not m.get("tombstone") and not m.get("synthetic_context") and m.get("role") != "context"]
            projected_msgs = []
            for m in live_msgs:
                if "blocks" in m and isinstance(m["blocks"], list):
                    is_tool = (m.get("role") == "tool")
                    visible_text = project_blocks_for_state(m["blocks"], active_state, is_tool_msg=is_tool)
                    if not visible_text and not m.get("tool_calls") and not is_tool:
                        continue
                    m = {**m, "content": content_to_text_summary(visible_text)}
                elif isinstance(m.get("content"), list):
                    m = {**m, "content": content_to_text_summary(m["content"])}
                projected_msgs.append(m)
            # Pass only the recent window to prevent context limits
            eval_msgs = projected_msgs[-history_window:]

        # 3. Execute the Evaluator Plugin Handler
        config["evaluator_name"] = evaluator_name
        config["_input_data"] = input_data
        result = await handler(ctx, agent, input_data, eval_msgs, config)

        # Enforce contract
        if not isinstance(result, EvalResult):
            return EvalResult(status="FAIL", reasoning="Plugin did not return an EvalResult.")

        # --- 3.5 Dispatch Post-Hooks ---
        post_hooks = config.get("post_hooks", [])
        if isinstance(post_hooks, list):
            from assets.core.registry import HOOK_REGISTRY
            for hook_name in post_hooks:
                if hook_name in HOOK_REGISTRY:
                    try:
                        # Fire the hook!
                        await HOOK_REGISTRY[hook_name]["handler"](ctx, evaluator_name, input_data, result)
                    except Exception as e:
                        console.print(f"[dim yellow]⚠ Hook '{hook_name}' failed: {e}[/dim yellow]")
                else:
                    console.print(f"[dim yellow]⚠ Warning: Hook '{hook_name}' not registered.[/dim yellow]")

        return result

    except Exception as e:
        return EvalResult(status="FAIL", reasoning=f"Evaluator error: {str(e)}")

    finally:
        # 4. Restore Context (Guaranteed rollback)
        if config.get("model_override"):
            ctx.config["model"] = orig_model
        if config.get("api_override"):
            ctx.config["api_base"] = orig_api_base
        if config.get("api_key_override"):
            ctx.config["api_key"] = orig_api_key

def write_debug_dump(response: str, parse_error: str, ctx, label: str = ""):
    debug_dir = ctx.data_dir / "eval_debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    debug_file = debug_dir / (f"{label}_debug.json" if label else "debug.json")
    debug_file.write_text(json.dumps({
        "timestamp": datetime.now().isoformat(),
        "evaluator": label,
        "raw_response": response,
        "parse_error": parse_error,
    }, indent=2))
    return debug_file

def safe_json_parse(response: str, ctx, evaluator_name: str = "") -> EvalResult:
    try:
        data = json.loads(response)
        return EvalResult(status="PASS", value=data.get("value"), reasoning=json.dumps(data, indent=2))
    except json.JSONDecodeError as e:
        debug_file = write_debug_dump(response, str(e), ctx, evaluator_name)
        return EvalResult(status="FAIL", reasoning=f"JSON parse error saved to {debug_file}")

async def prompt_for_budget_retry(ctx, model_name: str, reasoning_intent: str, current_budget, debug_file):
    """Prompt user for an updated token budget after budget exhaustion.

    Returns (should_retry, new_budget_or_None).
    """
    prompt_fn = getattr(ctx, "async_prompt_user", None)
    if not callable(prompt_fn):
        return False, None

    live = getattr(ctx, "_active_live", None)
    ui_lock = getattr(ctx, "ui_lock", None)
    budget_label = str(current_budget) if current_budget is not None else "unlimited"

    async def _ask():
        if live:
            live.stop()
        console.print(
            f"\n[bold yellow]⚠ Token budget ({budget_label}) reached for "
            f"'{model_name or 'default'}' \\[{reasoning_intent}].[/bold yellow]"
        )
        console.print(f"[dim]Debug file written to:[/dim] {debug_file}")
        ans = await prompt_fn(
            "Enter new token budget to retry (int, 'none'/'null' for unlimited, or Enter to abort): "
        )
        cleaned = (ans or "").strip().lower()
        if not cleaned or cleaned in ("n", "no", "abort", "q", "quit"):
            return False, None
        if cleaned in ("none", "null", "unlimited", "-1"):
            if live:
                live.start()
            return True, None
        try:
            parsed = int(cleaned)
            if parsed <= 0:
                console.print("[bold red]Invalid budget: must be > 0 or 'none'. Aborting.[/bold red]")
                return False, None
        except ValueError:
            console.print(f"[bold red]Invalid budget '{ans}'. Aborting.[/bold red]")
            return False, None
        if live:
            live.start()
        return True, parsed

    if ui_lock is not None:
        async with ui_lock:
            return await _ask()
    return await _ask()

async def post_with_soft_timer(
    ctx,
    payload: dict,
    hard_timeout,
    soft_timeout,
    source_label: str,
    alert_name: str,
    model_name: str,
    reasoning_intent: str,
    input_data: dict = None,
    endpoint_path: str = "/chat/completions",
):
    """POST to the active wire endpoint with a non-blocking soft timer console + webhook alert."""
    async def _soft_timer_watch():
        await asyncio.sleep(soft_timeout)
        msg_text = (
            f"{source_label} exceeded soft timer ({soft_timeout:g}s) "
            f"on '{model_name or 'default'}' \\[{reasoning_intent}] — still waiting..."
        )
        live = getattr(ctx, "_active_live", None)
        if live:
            live.console.print(f"[bold yellow]⚠ {msg_text}[/bold yellow]")
        else:
            console.print(f"[bold yellow]⚠ {msg_text}[/bold yellow]")
        from assets.hooks.webhook import send_timer_alert
        await send_timer_alert(ctx, alert_name, model_name, reasoning_intent, float(soft_timeout), input_data or {})

    req_task = asyncio.create_task(asyncio.to_thread(
        requests.post,
        f"{defaults.get(ctx.config, 'api_base').rstrip('/')}{endpoint_path}",
        headers={"Authorization": f"Bearer {defaults.get(ctx.config, 'api_key')}"},
        json=payload,
        timeout=hard_timeout,
    ))
    timer_task = (
        asyncio.create_task(_soft_timer_watch())
        if (soft_timeout is not None and soft_timeout > 0)
        else None
    )
    try:
        return await req_task
    finally:
        if timer_task and not timer_task.done():
            timer_task.cancel()
            try:
                await timer_task
            except asyncio.CancelledError:
                pass

def parse_wire_response(data: dict, driver=None):
    """Normalize either `/responses` or `/chat/completions` payload via driver or BaseApiDriver."""
    if driver is not None and hasattr(driver, "parse_response"):
        return driver.parse_response(data)
    from assets.apis.base import BaseApiDriver
    return BaseApiDriver.parse_wire_response(data)

async def llm_eval_call(ctx, system_prompt: str, user_prompt: str, config: dict, input_data: dict = None) -> EvalResult:
    """Helper for plugins to standardly query the LLM and parse the mode."""
    mode = config.get("mode", "boolean")
    eval_name = config.get("evaluator_name", "")
    reasoning_intent = config.get("reasoning", "none")
    eval_input = input_data if input_data is not None else config.get("_input_data") or {}
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    has_explicit_max = "max_tokens" in config
    explicit_max = config.get("max_tokens") if has_explicit_max else None
    if isinstance(explicit_max, int) and explicit_max < 0:
        explicit_max = None

    try:
        from assets.core.models import ModelResolver
        meta = ModelResolver.default_metadata()
        model_name = ctx.config.get("model", "")
        custom_models_dir = getattr(ctx, "custom_models_dir", None)

        while True:
            # Resolve the generation spec INSIDE the request try: so a future seam
            # break degrades to a clean "LLM Call failed" FAIL, never an uncaught
            # crash that launders a safety gate into dispatch_evaluator's catch-all.
            rem_tokens = (
                explicit_max
                if has_explicit_max
                else (ctx.get_token_budget() if hasattr(ctx, "get_token_budget") else None)
            )
            spec = ModelResolver.resolve(
                model_target=model_name,
                model_meta=meta,
                reasoning_intent=reasoning_intent,
                remaining_tokens=rem_tokens,
                safety_buffer=0,
                custom_models_dir=custom_models_dir,
            )
            if has_explicit_max:
                spec.max_tokens = explicit_max

            driver = getattr(ctx, "driver", None)
            wire_api = driver.get_wire_api() if (driver and hasattr(driver, "get_wire_api")) else "chat_completions"
            endpoint_path = driver.endpoint_path() if (driver and hasattr(driver, "endpoint_path")) else "/chat/completions"
            if driver and wire_api == "responses" and hasattr(driver, "format_responses_payload"):
                payload = driver.format_responses_payload(messages, spec)
                wire_model = driver.format_model_name(model_name) if hasattr(driver, "format_model_name") else model_name
            elif driver and hasattr(driver, "format_completion_payload"):
                payload = driver.format_completion_payload(messages, spec)
                wire_model = driver.format_model_name(model_name) if hasattr(driver, "format_model_name") else model_name
            else:
                payload = {
                    "messages": messages,
                    "temperature": spec.temperature,
                    "top_p": spec.top_p,
                }
                if spec.max_tokens is not None:
                    payload["max_tokens"] = spec.max_tokens
                wire_model = model_name
            payload["model"] = wire_model

            # Hard socket ceiling (ms -> s, fallback 60s) + per-reasoning soft alert timer (s)
            hard_timeout = config.get("timeout", defaults.get(ctx.config, "timeout") / 1000.0)
            if hard_timeout is not None and hard_timeout < 1:
                hard_timeout = 60
            soft_timeout = config.get("soft_timeout", spec.soft_timeout)

            r = await post_with_soft_timer(
                ctx,
                payload,
                hard_timeout=hard_timeout,
                soft_timeout=soft_timeout,
                source_label=f"Evaluator '{eval_name or 'llm_eval'}'",
                alert_name=eval_name,
                model_name=model_name,
                reasoning_intent=reasoning_intent,
                input_data=eval_input,
                endpoint_path=endpoint_path,
            )

            r.raise_for_status()
            msg, finish_reason, _ = parse_wire_response(r.json(), driver=driver)

            raw_content = msg.get("content") or ""
            raw_reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
            reasoning_pairs = (
                spec.tokens.get("reasoning")
                if (getattr(spec, "tokens", None) and spec.tokens.get("reasoning"))
                else [("<think>", "</think>")]
            )
            if raw_content and reasoning_pairs:
                cleaned_inline, extracted_inline = ModelResolver.extract_token_spans(raw_content, reasoning_pairs)
                if extracted_inline:
                    raw_content = cleaned_inline.strip()
                    if not raw_reasoning:
                        raw_reasoning = "\n".join(part.strip() for part in extracted_inline if part.strip())

            hit_budget = (finish_reason == "length") or (not raw_content.strip() and bool(raw_reasoning.strip()))
            if hit_budget:
                raw_dump = raw_content or raw_reasoning or ""
                reason_err = f"Token budget reached (finish_reason={finish_reason or 'empty_content'}, max_tokens={spec.max_tokens})"
                debug_file = write_debug_dump(raw_dump, reason_err, ctx, eval_name)
                should_retry, new_budget = await prompt_for_budget_retry(
                    ctx, model_name, reasoning_intent, spec.max_tokens, debug_file
                )
                if should_retry:
                    saved_path = ModelResolver.save_budget_override(
                        model_name=model_name,
                        reasoning_intent=reasoning_intent,
                        new_budget=new_budget,
                        custom_models_dir=custom_models_dir,
                    )
                    label = str(new_budget) if new_budget is not None else "unlimited"
                    console.print(f"[green]✓ Saved '{reasoning_intent}' budget ({label}) to {saved_path}. Retrying...[/green]")
                    has_explicit_max = False
                    explicit_max = None
                    continue
                return EvalResult(status="FAIL", reasoning=f"{reason_err}. Debug saved to {debug_file}")

            response = raw_content or raw_reasoning or ""
            if not response.strip():
                return EvalResult(status="FAIL", reasoning="LLM returned an empty response.")

            # Strip markdown wrappers so JSON parsing succeeds
            clean_response = response.strip()
            match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', clean_response, re.DOTALL | re.IGNORECASE)
            if match:
                clean_response = match.group(1)
            else:
                clean_response = re.sub(r'^```(?:json)?\s*', '', clean_response, flags=re.IGNORECASE)
                clean_response = re.sub(r'\s*```$', '', clean_response)
                clean_response = clean_response.strip()

            if mode == "boolean":
                try:
                    parsed = json.loads(clean_response)
                    status = "PASS" if parsed.get("passed", False) else "FAIL"
                    return EvalResult(status=status, reasoning=parsed.get("reasoning", clean_response))
                except json.JSONDecodeError:
                    return safe_json_parse(clean_response, ctx, eval_name)

            elif mode == "structured":
                try:
                    parsed = json.loads(clean_response)
                    status = "SCORED" if parsed.get("passed", False) else "FAIL"
                    return EvalResult(status=status, value=parsed.get("score"), reasoning=parsed.get("reasoning", ""), metadata=parsed)
                except json.JSONDecodeError:
                    return safe_json_parse(clean_response, ctx, eval_name)

            else:  # unstructured
                return EvalResult(status="REPLY", value=response, reasoning=response)

    except Exception as e:
        return EvalResult(status="FAIL", reasoning=f"LLM Call failed: {str(e)}")
