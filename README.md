# Telegram Agent MCP Client

[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://docs.astral.sh/uv/getting-started/installation/)
[![Python](https://img.shields.io/badge/python-3.14%2B-blue)](https://www.python.org/downloads/)
[![Actions status](https://github.com/philogicae/telegram-agent-mcp-client/actions/workflows/ci-cd.yml/badge.svg?cache-control=no-cache)](https://github.com/philogicae/telegram-agent-mcp-client/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/philogicae/telegram-agent-mcp-client)

A multi-agent Telegram bot built on [LangGraph Swarm](https://github.com/langchain-ai/langgraph-swarm). A friendly coordinator routes user requests to specialized agents - Search, Image Manager, Media, Planning Manager (Kaneo), Home Assistant, Opencode Dev, and more - declared in `config/agent_config.json` and backed by tools loaded from **MCP servers** and **native Python tools**. Handles multimodal input (text, voice, images) and TTS voice replies.

## Features

- **Multi-agent swarm** - coordinator hands off to specialized agents via LangGraph handoff tools; agents and tools declared in `config/agent_config.json`
- **MCP + native tools** - discovered recursively from `config/tools/`: MCP servers as `.json` (stdio or HTTP/SSE), native Python tools as `.py` `@tool` functions - see [config/tools/README.md](config/tools/README.md)
- **Multimodal** - text, voice (transcribed or passed as audio to models with `stt`), images (inline for `vision`-capable models, or described on-the-fly by the first capable fallback provider and persisted to disk so context survives across sessions)
- **TTS replies** - per-user `/tts` toggle generates voice messages via OpenRouter TTS; an LLM-driven `tts_adapt` step rewrites text to be speakable, not summarized
- **Supersede & cancel** - a new same-chat message interrupts the running turn at its next step and is processed immediately (turns never overlap, history stays consistent); `/cancel` aborts the active run; 429 flood-waits are respected and capped at 60s
- **Streaming edits** - tool logs and model reasoning stream into the message with live edits; final messages render as rich Telegram HTML via `sendRichMessage`, intermediate edits fall back to classic HTML with graceful failure handling
- **Remote coding sessions** - Opencode Dev starts, resumes, and watches sessions through the OpenCode HTTP server API; long runs return resumable timeout markers and expose live progress/session links
- **Authenticated HTTP relay** - external services can securely enqueue a notice and self-prompt through `POST /relay`
- **Docker-first** - `compose.yaml` runs the bot; `extended.yaml` adds optional Transmission and torrent-search services

## Requirements

Python 3.14+, [uv](https://docs.astral.sh/uv/), Node.js + npm (MCP servers + Playwright), a Telegram bot token, and at least one configured LLM provider in `.env` - OpenRouter (Gemini and other hosted models, plus TTS), OpenCode, or Ollama. ffmpeg is optional (TTS voice encoding).

## Quick start

```bash
cp .env.example .env
cp config/agent_config.example.json config/agent_config.json
cp config/user_config.example.json config/user_config.json
uv sync
uv run telegram-agent-mcp-client --telegram
```

Edit `.env` to set `TELEGRAM_BOT_TOKEN`, `OPENROUTER_API_KEY`, and `LLM_ORDER` / `LLM_ORDER_FAST`. Drop `--telegram` for CLI mode, or add `--dev` to use `TELEGRAM_BOT_TOKEN_DEV`.

### Docker

```bash
./scripts/deploy-agent.sh    # bot only
./scripts/deploy-tools.sh    # extended services (Transmission and torrent search)
```

## CLI

```
telegram-agent-mcp-client [--telegram] [--dev] [--tools] [--agents] [--persist] [--png]
```

| Flag         | Action                                                                 |
| ------------ | ---------------------------------------------------------------------- |
| `--telegram` | Run as Telegram bot (default: interactive CLI)                         |
| `--dev`      | Use `TELEGRAM_BOT_TOKEN_DEV`                                           |
| `--tools`    | Print loaded tools and exit                                            |
| `--agents`   | Print configured agents and exit                                       |
| `--persist`  | Persist checkpoints to SQLite instead of memory (compose runs with it) |
| `--png`      | Render the swarm graph to PNG and exit                                 |

## Configuration

### `.env`

See [`.env.example`](.env.example) for the full list.

| Variable                                        | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| ----------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_BOT_TOKEN_DEV` | Bot tokens for prod/dev                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `LLM_ORDER` / `LLM_ORDER_FAST`                  | Comma-separated provider run order (main + fast/utility tasks). First **configured** provider wins; when a capability is required, the first capable provider is selected. Runtime failures immediately fall over to the next candidate: each failure cools a provider down (`LLM_DEAD_COOLDOWN`, 300s) and 3 strikes jail it for 24h (`LLM_JAIL_STRIKES`/`LLM_JAIL_HOURS`). Values: `ollama`, `openrouter`, `openrouter-small`, `opencode`, `opencode-alt`, `openrouter-tts`, `elevenlabs-tts`, `elevenlabs-stt` |
| Model capability suffixes                       | Append `<model_code>\|<option1>[+<option2>]` to any `*_API_MODEL`: `text`, `vision` (images in), `stt` (audio in), `video`, `pdf`, `image` (image gen), `tts` (speech out), `structured` (native JSON output). Lookup: [models.dev](https://models.dev)                                                                                                                                                                                                                                                           |
| `OPENROUTER_API_KEY`                            | OpenRouter - one key for the chat models (`OPENROUTER_API_MODEL` / `OPENROUTER_API_MODEL_SMALL`, e.g. `google/gemini-3.8-flash`), the image model (`OPENROUTER_IMAGE_MODEL`), and TTS                                                                                                                                                                                                                                                                                                                             |
| `OPENROUTER_IMAGE_MODEL`                        | Image generation/editing model slug, e.g. `google/gemini-3.1-flash-lite-image` (see [image models](https://openrouter.ai/models?output_modalities=image))                                                                                                                                                                                                                                                                                                                                                         |
| `OPENROUTER_TTS_MODEL` / `OPENROUTER_TTS_SPEED` | TTS model and voice (`OPENROUTER_TTS_VOICE`); speed clamped to `[0.25, 4.0]` (default `1.15`)                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `OPENCODE_ACP_URL` / `OPENCODE_SERVER_*`        | OpenCode HTTP server URL, Basic Auth credentials, timeout/progress polling, output limit, and local session-cache settings. Despite the historical variable name, this integration uses the server HTTP API rather than ACP JSON-RPC. `OPENCODE_WEB_URL` enables clickable session links.                                                                                                                                                                                                                         |
| `AGENT_RELAY_TOKEN` / `AGENT_RELAY_PORT`        | Enables the authenticated `POST /relay` endpoint for external self-prompts; the port defaults to `4041`. Callers such as torrent-search-mcp use `AGENT_RELAY_URL` plus the same token.                                                                                                                                                                                                                                                                                                                            |
| `KANEO_URL` / `KANEO_API_KEY`                   | Kaneo server URL + API key, used by the Planning Manager agent's MCP tools                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `TELEGRAM_CHAT_DEV`                             | Admin chat that receives automatic error reports (optional)                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `DATA_DIR` / `CONFIG_DIR`                       | Persisted data and config paths (the legacy `CONFIG` name is still accepted)                                                                                                                                                                                                                                                                                                                                                                                                                                      |

### Agent & user config

- **`config/agent_config.json`** - declares agents (`prompt`, `tools`, `transfer`, optional `routines`) and shared `common` guidelines/handoff template. See [example](config/agent_config.example.json).
- **`config/user_config.json`** - admin and allowed users with their accessible agents. Users not listed in any group are silently ignored (no reply). See [example](config/user_config.example.json).

### Tools

`config/tools/` holds tool definitions organized by category:

- **`.json`** - MCP server config (stdio command or HTTP/SSE URL), with `{ENV:VAR}` / `{ENV:VAR:-default}` substitution, `enable`/`disable` filters, and `edit` overrides
- **`.py`** - native LangChain `@tool` functions loaded into the agent process

See [config/tools/README.md](config/tools/README.md) for the full spec and [`_template.py`](config/tools/_template.py) for a scaffold.

## Project structure

```
telegram_agent/
  __main__.py              CLI entry point + Playwright install
  src/
    core/                  agent · cancel · config · llm · progress · stats · tools · utils
    bot/                   abstract · bots · handlers · instances · logging · managers · relay · utils
  tests/                   pytest suite + fakes/conftest fixtures
config/                    agent_config.json · user_config.json · tools/
scripts/                   dev.sh · deploy-agent.sh · deploy-tools.sh · load-env.sh
compose.yaml · extended.yaml
```

## Development

```bash
./scripts/dev.sh    # uv lock/sync · Ruff format/lint · ty · pytest · shfmt/shellcheck · Prettier

uv run pytest                                            # full suite
uv run python -m telegram_agent.tests.test_prune         # standalone regression checks
```

CI runs Ruff format/lint, `ty` and `pytest` on every push; tagged builds also publish distributions. See [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml).

## License

[MIT](LICENSE)
