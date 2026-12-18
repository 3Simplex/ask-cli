# Agent State Kit 🧰

A modular, agentic harness — designed as a **complete toolkit** for building and deploying purpose-built AI agents.

## Philosophy

The Agent State Kit is not an agent. It is a **framework** for building agents.

The three agents that ship with it — `ask`, `linux`, and `dev` — are **examples**, not the destination. They demonstrate the system's capabilities, but they are not the point. The point is the harness itself: a modular, composable system where you define your own agents, states, tools, and context_providers.

### Core Principles

1. **Modularity is the default.** Every component — agents, states, tools, context_providers — are independently definable and swappable.
2. **State machines drive execution.** Agents don't just "do things." They transition through states, each with different tool access, reasoning budgets, and system prompts.
3. **Context is dynamic.** context_providers are resolved at runtime, not baked in. They can be cached, refreshed, or triggered by state changes.
4. **The harness is the product.** The value is in the framework, not the pre-built agents. The examples are a starting point for inspiration.

## First-Run Setup (OOBE) 
                                                                                                                       
On first launch, the OOBE wizard auto-detects a running Llama.cpp router at `http://localhost:9931/v1`. If found, it configures the connection automatically. If not, it prompts you to:

1. Configure auto-start for a local llama-server (provides binary path and models directory), or
2. Provide your own API connection details

API keys are encrypted using Fernet with a machine-specific key derived from the hostname.

## Quick Start

# Agent State Kit, defaults to the "ask" demo agent.
    ask "How do I use this?"

# Unlock tools with -i interactive mode, user-in-the-middle built into 'run' tool.
    ask -i "Help me build a new agent"

# Assign an --agent {by-name}, or -a {name} for short.
    ask -i --agent linux "Check my logs for errors."

# Switch API provider / router on the fly
    ask -ap freetoken "Explain this repo"

# Inspect and manage API providers & routers
    ask -ap                         (List all configured providers and statuses)
    ask -ap llama-cpp -start        (Start router daemon)
    ask -ap llama-cpp -load         (List available models to load)
    ask -ap llama-cpp -load qwen    (Load specific model into router)
    ask -ap freetoken -stop         (Stop running daemon)

# Approve tools using --auto with security evaluator permission gate.
    ask --auto -i -a dev -c repo-status-report "Show me the git status and report changes."

# Attach multimodal media (images, video, audio — repeatable)
    ask -m screenshot.png "What error is shown here?"

## Architecture

```
ask-cli/
├── ask.py                        # CLI entry point
├── check_skills.py               # Build-time skill integrity gate (--check)
├── oobe.py                       # First-run setup wizard (OOBE)
├── docs/                         # Documentation (start at docs/index.md)
├── tests/                        # Offline unittest suite
├── assets/
│   ├── agent.py                  # Core Agent class (state machine, TTL overrides, context)
│   ├── context.py                # Runtime context, media permissions, rate limiting
│   ├── core/                     # Blocks, defaults, eval runner, journal, media, models, registry
│   ├── agents/                   # Agent profiles (JSON)
│   │   ├── ask.json              # Agent State Kit (demo agent) ← default
│   │   ├── linux.json            # Linux CLI assistant
│   │   └── dev.json              # Software development agent
│   ├── apis/                     # API drivers (OpenAI-compatible, Gemini, llama-cpp, freetoken)
│   ├── evaluators/               # Pluggable evaluators (security_watcher, state_guard, gold_star_eval, skill_lint)
│   ├── extensions/               # Turn/tool extensions (scratch, scope_to_states, skills, ttl)
│   ├── hooks/                    # Post-evaluation hooks (webhook_notify, skill_hash)
│   ├── models/                   # Declarative model profiles (tokens, multimodal, sampling)
│   ├── routines/                 # Built-in markdown routines
│   ├── skills/                   # Built-in skills & developer review store
│   ├── states/                   # State definitions per agent
│   │   ├── ask/
│   │   │   └── states.json
│   │   ├── linux/
│   │   │   └── states.json
│   │   └── dev/
│   │       └── states.json
│   └── tools/                    # Tool implementations (run, read, search, gc, *_state)
└── default.nix                   # Nix flake build
```
