"""Agent implementation for orchestrating LLM interactions."""

import logging
import sys
from base64 import b64encode
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from json import JSONDecodeError, dump, loads
from os import getenv
from pathlib import Path
from typing import Any, Self

from addict import Dict
from dotenv import load_dotenv
from langchain.messages import AnyMessage, HumanMessage, RemoveMessage
from langchain.tools import BaseTool
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.prebuilt.tool_node import ToolNode
from langgraph.types import StateSnapshot
from langgraph_swarm import create_swarm
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from telebot.types import Message as TelegramMessage

from ..utils import Timer, extract_response, parse_tool_call_markup
from .config import get_agent_config
from .tools import get_tools
from .utils import (
    Flag,
    Usage,
    checkpointer,
    format_called_tool,
    pre_agent_hook,
    summarize_and_rephrase,
    token_counter,
)

load_dotenv()

log = logging.getLogger(__name__)

CONFIG_DIR = getenv("CONFIG_DIR") or "./config"


def _raw_model_summary(msg: Any) -> str:
    """Compact one-line dump of a raw model message for empty-reply diagnosis.

    The swarm swallows provider-side quirks (filtered refusals, cut streams)
    as content-less messages without raising, so log the raw shape when the
    retry loop detects an empty reply - otherwise the failure is invisible.
    """
    if msg is None:
        return "no message"
    kwargs: dict[str, Any] = getattr(msg, "additional_kwargs", None) or {}
    meta: dict[str, Any] = getattr(msg, "response_metadata", None) or {}
    content = getattr(msg, "content", "")
    preview = content if isinstance(content, str) else str(content)
    tool_names = [tool.get("name") for tool in getattr(msg, "tool_calls", None) or []]
    return (
        f"content={preview[:200]!r} tool_calls={tool_names} "
        f"refusal={kwargs.get('refusal')!r} "
        f"reasoning={str(kwargs.get('reasoning_content'))[:80]!r} "
        f"finish={meta.get('finish_reason')!r} "
        f"model={meta.get('model_name')!r} "
        f"usage={getattr(msg, 'usage_metadata', None)}"
    )


def _last_error(messages: list[AnyMessage]) -> str | None:
    """Most recent tool error of the turn, as a short actionable cause.

    When the empty-reply retry loop exhausts its budget, the model likely got
    stuck after a failed tool (e.g. a 403 from search, an unavailable dev
    server). Surfacing that error gives the user the real cause and a
    fallback path instead of a vague "internal error".
    """
    for msg in reversed(messages):
        if getattr(msg, "type", "") != "tool":
            continue
        text, _ = extract_response(msg)
        content = (text or "").strip()
        if not content:
            continue
        if getattr(msg, "status", None) == "error" or content.lower().startswith(
            ("error", "failed", "exception")
        ):
            return content.splitlines()[0][:300]
    return None


def _media_blocks(media: list[dict]) -> list[dict]:
    """Convert internal media dicts into multimodal content blocks.

    Internal format is {'type': 'media', 'data': bytes, 'mime_type': ...};
    raw bytes are not JSON-serializable and every chat integration expects
    its own block shape, so encode to base64 here - the single choke point
    before HumanMessage construction. Images use image_url data URLs
    (understood by OpenAI-compatible gateways such as OpenRouter).
    """
    blocks: list[dict] = []
    for m in media:
        data = m.get("data")
        mime = m.get("mime_type", "")
        if not isinstance(data, bytes):
            blocks.append(m)
            continue
        b64 = b64encode(data).decode()
        # Standard "audio" block: OpenAI's translator turns it into
        # input_audio (the shape OpenRouter forwards upstream) - the raw
        # input_audio block raised "Unrecognized message part type" upstream.
        if mime.startswith("audio/"):
            blocks.append({"type": "audio", "mime_type": mime, "base64": b64})
        else:
            blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                }
            )
    return blocks


class Agent:
    """Agent class for managing LLM interactions and tool execution."""

    agents: Dict = Dict()
    tools: Sequence[BaseTool | Callable[..., Any] | dict[str, Any]] | ToolNode | None
    console: Console
    dev: bool
    debug: bool
    user_config: dict[str, Any]

    def __init__(
        self,
        tools: (
            Sequence[BaseTool | Callable[..., Any] | dict[str, Any]] | ToolNode | None
        ) = None,
        persist: bool = False,
        dev: bool = False,
        debug: bool = False,
        generate_png: bool = False,
    ) -> None:
        all_tools: list[Any] = []
        if tools:
            if isinstance(tools, list):
                all_tools.extend(tools)
            else:
                all_tools.append(tools)
        self.tools = all_tools
        self.console = Console()
        self.dev = dev
        self.debug = debug

        # Load user config
        user_config_path = Path(CONFIG_DIR) / "user_config.json"
        self.user_config = {}
        if user_config_path.exists():
            with user_config_path.open() as f:
                self.user_config = loads(f.read())

        # Create swarm per group from user config
        for group_name, group_config in self.user_config.items():
            if group_name in self.agents:
                continue
            group_agents = group_config.get("agents") or []
            config = get_agent_config(
                all_tools,
                only_agents=group_agents or None,
                config_name=group_name.title(),
            )
            if not config:
                continue
            swarm = self.agents[group_name] = Dict()
            swarm.config = config
            swarm.active = {}
            swarm.agent = create_swarm(
                agents=swarm.config.agents,
                default_active_agent=swarm.config.active,
            ).compile(checkpointer=checkpointer(dev, persist), debug=debug)
            if generate_png:
                graph_file = f"{CONFIG_DIR}/{group_name}_graph.png"
                swarm.agent.get_graph().draw_mermaid_png(output_file_path=graph_file)
                print(f"{group_name} Graph saved to {graph_file}")

        if generate_png:
            sys.exit()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> None:
        pass

    @staticmethod
    async def load_tools() -> list[BaseTool]:
        return await get_tools()

    @staticmethod
    async def init(
        dev: bool = False,
        enable_tools: bool = True,
        enable_persist: bool = False,
        debug: bool = False,
        generate_png: bool = False,
    ) -> Agent:
        tools = (await Agent.load_tools()) if enable_tools else None
        return Agent(tools, enable_persist, dev, debug, generate_png)

    async def state(self, swarm: Any, thread_id: str) -> StateSnapshot:
        # Sync get_state would run checkpointer calls on the event-loop
        # thread, which AsyncSqliteSaver rejects - aget_state works for
        # both the SQLite and in-memory savers.
        state: StateSnapshot = await swarm.agent.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        return state

    def _group_users(self, group: str) -> dict[str, str]:
        """Return the user_id -> name mapping of a config group."""
        cfg = self.user_config.get(group)
        users = cfg.get("users") if isinstance(cfg, dict) else None
        return users if isinstance(users, dict) else {}

    def is_allowed(self, user_id: int | str) -> bool:
        """Check if a Telegram user ID is listed in any group (admin or allowed)."""
        uid = str(user_id)
        return any(uid in self._group_users(g) for g in self.user_config)

    def is_admin(self, user_id: int | str) -> bool:
        """Check if a Telegram user ID is listed in the admin group."""
        return str(user_id) in self._group_users("admin")

    def _save_user_config(self) -> None:
        with (Path(CONFIG_DIR) / "user_config.json").open("w", encoding="utf-8") as f:
            dump(self.user_config, f, indent=2, ensure_ascii=False)
            f.write("\n")

    def add_allowed_user(self, user_id: int | str, name: str) -> None:
        """Add a user to the allowed mapping and persist user_config.json."""
        allowed = self.user_config.setdefault("allowed", {})
        users = allowed.setdefault("users", {})
        if not isinstance(users, dict):
            users = allowed["users"] = {}
        users[str(user_id)] = name
        self._save_user_config()

    def remove_allowed_user(self, user_id: int | str) -> bool:
        """Remove a user from the allowed mapping and persist; False if absent."""
        users = self._group_users("allowed")
        uid = str(user_id)
        if uid not in users:
            return False
        del users[uid]
        self._save_user_config()
        return True

    def _match_group(self, user_id: str, name: str) -> str | None:
        """Resolve the config group handling a user.

        Real Telegram users match by ID. Name is the fallback for
        pseudo-users that have no real ID (relay self-prompt, CLI), which
        carry a configured display name. "-1" is the Developer sentinel
        entry for that pseudo-user.
        """
        if user_id:
            group = next(
                (g for g in self.user_config if user_id in self._group_users(g)),
                None,
            )
            if group:
                return group
        name_lower = name.lower()
        return next(
            (
                g
                for g in self.user_config
                if any(n.lower() == name_lower for n in self._group_users(g).values())
            ),
            None,
        )

    async def chat(
        self, content: str | TelegramMessage | Any
    ) -> AsyncGenerator[tuple[str, str, bool, dict[str, Any]]]:
        thread_id, user, uid = "test", "Developer", ""
        chat_prefix = ""
        is_relay = False
        date = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        media: list[dict] = []
        if isinstance(content, str):
            content = content.strip()
        elif isinstance(content, TelegramMessage):
            thread_id = str(content.chat.id)
            chat_prefix = f"[chat_id:{thread_id}]"
            is_relay = content.message_id == 0
            uid = str(content.from_user.id) if content.from_user else ""
            if content.from_user:
                user = content.from_user.first_name
            media = getattr(content, "media", [])
            content = (content.text or "").strip()
            self.console.print(
                Panel(escape(content), title="👤 User", border_style="white")
            )

        # Determine user group from config; reject unknown users silently
        group = self._match_group(uid, user)
        if group is None:
            # Relay-injected messages (message_id 0, token-authed) don't carry a
            # configured sender: route to the group already handling this chat's
            # thread, falling back to the first group that has a real swarm.
            if is_relay:
                group = next(
                    (
                        g
                        for g, s in self.agents.items()
                        if thread_id in getattr(s, "active", {})
                    ),
                    next((g for g in self.user_config if g in self.agents), None),
                )
                log.warning("Relay message routed to group '%s'", group)
            if group is None:
                return  # Unknown user: no reply

        swarm = self.agents.get(group)
        if swarm is None or not getattr(swarm, "agent", None):
            return  # Group has no valid config: no reply

        # The in-memory `active` map starts empty on every process start while a
        # checkpointed thread keeps its own `active_agent`: re-adopt the
        # persisted agent or the in-memory map stays stale forever. Without
        # this, the tool whitelist below, the status/log panels and the manager
        # notifications all name the wrong agent - every tool the agent really
        # running the turn calls is reported "Invalid tool" and hidden from the
        # user (no tool lines in Telegram, no download-manager panel).
        state = await self.state(swarm, thread_id)
        persisted_agent = state.values.get("active_agent")
        swarm.active[thread_id] = (
            persisted_agent
            if isinstance(persisted_agent, str)
            and persisted_agent in swarm.config.tools_by_agent
            else swarm.config.active
        )

        if not content and not media:
            yield (
                swarm.active[thread_id],
                "...?",
                True,
                {},
            )  # Avoid empty reply
        else:
            content = f"{user}: {content}" if content else f"{user}: [media]"
            messages: list[AnyMessage | RemoveMessage] = []

            # ReContext - skip for media-only messages or short conversations
            # Threshold 200k: the main models expose ~1M context and implicit
            # caching makes old tokens 75-90% cheaper, so keep history intact
            # as long as possible
            history_msgs = state.values.get("messages", [])
            history_tokens = token_counter(history_msgs)
            is_media_only = content.endswith(("[media]", "[voice message]"))
            if is_media_only or history_tokens < 100000:
                recontext_logs = content
            else:
                mem_timer = Timer()
                recontext = await summarize_and_rephrase(state, content)
                summary = (
                    f"Chat Summary: {recontext.summary}"
                    if recontext.summary and recontext.summary != "None"
                    else ""
                )
                if summary:
                    # Compact history in place: drop every prior message,
                    # keep a trimmed tail + the summary. The thread_id never
                    # changes, so the checkpoint itself is the whole mapping
                    # and a restart loses nothing.
                    messages = [
                        RemoveMessage(REMOVE_ALL_MESSAGES),
                        *pre_agent_hook(
                            state.values,
                            max_tokens=2000,
                        ).get("messages", []),
                        HumanMessage("# " + summary),
                    ]
                content = (
                    recontext.user_message
                    if ":" in recontext.user_message
                    else f"{user}: {recontext.user_message}"
                )
                recontext_logs = f"{summary}\n{content}" if summary else content
                self.console.print(
                    Panel(
                        escape(recontext_logs),
                        title=f"💡 ReContext ({mem_timer.done()})",
                        border_style="light_steel_blue1",
                    )
                )
            if media:
                messages.append(
                    HumanMessage(
                        content=[
                            {
                                "type": "text",
                                "text": f"{chat_prefix}[{date}] {content}",
                            },
                            *_media_blocks(media),
                        ]
                    )
                )
            else:
                messages.append(HumanMessage(f"{chat_prefix}[{date}] {content}"))
            config: Any = {
                "configurable": {"thread_id": thread_id},
                "max_concurrency": 4,
                "recursion_limit": 100,
            }
            total_agent_calls, total_tool_calls = 0, 0
            calls_by_tool: dict[str, int] = {}
            timers_by_call: dict[str, Timer] = {}  # call id -> per-call timer
            called_tool: str | None = None
            ignore_tool_result: bool = False
            tool_block: dict[str, str] = {}  # tool call id -> live status line
            tool_names: dict[str, str] = {}  # tool call id -> tool name
            start_time = end_time = datetime.now(UTC).timestamp()
            usage: Usage = Usage()
            forced_messages: list[AnyMessage] = []
            pending_images: list[str] = []
            extra: dict[str, Any] = {}
            final, retry = False, 0
            while not final:
                pending_images.clear()
                # Per-attempt state: a stream that yields no chunk at all must
                # still reach the empty-reply retry below.
                step: str = ""
                done: bool = False
                async for _, chunk in swarm.agent.astream(
                    {"messages": forced_messages or messages}, config, subgraphs=True
                ):
                    msg_type = "model"
                    msg: Any = None
                    if "model" in chunk:
                        msg = chunk[msg_type]["messages"][-1]
                        if not msg.tool_calls:
                            total_agent_calls += 1
                        called_tool = None
                    elif "tools" in chunk:
                        msg_type = "tools"
                        tool_results: list[Any] = list(chunk[msg_type]["messages"])
                        msg = tool_results[-1]
                    else:
                        continue

                    # Content
                    text, reasoning = extract_response(msg)
                    if reasoning:
                        self.console.print(
                            Panel(
                                escape(reasoning),
                                title=f"🧠 {swarm.active[thread_id]} Reasoning",
                                border_style="grey50",
                            )
                        )

                    # Tools
                    tool_calls: Any = None
                    if hasattr(msg, "tool_calls") and msg.tool_calls:
                        listed = []
                        for tool in msg.tool_calls:
                            total_tool_calls += 1
                            called_tool = tool.get("name")
                            call_id = str(tool.get("id") or called_tool)
                            timers_by_call[call_id] = Timer()
                            calls_by_tool[called_tool] = (
                                calls_by_tool.get(called_tool, 0) + 1
                            )
                            tool_args = tool.get("args")
                            tool_details = f": {tool_args}" if tool_args else ""
                            listed.append(f"-> {called_tool}{tool_details}")
                        tool_calls = "\n".join(listed)

                    # Ignore invalid tools
                    if ignore_tool_result:
                        ignore_tool_result = False
                        continue
                    elif (
                        msg_type == "model"
                        and called_tool
                        and called_tool
                        not in swarm.config.tools_by_agent.get(
                            swarm.active[thread_id], []
                        )
                    ):
                        self.console.print(
                            Panel(
                                escape(
                                    f"{swarm.active[thread_id]}: Invalid tool '{called_tool}'"
                                ),
                                title="❌ Tool Error",
                                border_style="red",
                            )
                        )
                        ignore_tool_result = True
                        continue

                    # Logging
                    step = ""
                    done = False
                    extra = {}

                    if msg_type == "tools":  # Process ALL parallel tool results
                        for tmsg in tool_results:
                            tname = str(getattr(tmsg, "name", "") or "")
                            tcall = (
                                str(getattr(tmsg, "tool_call_id", "") or "") or tname
                            )
                            ttext, _ = extract_response(tmsg)
                            if not ttext:
                                continue
                            ttimer = timers_by_call.get(tcall)
                            if not ttext.startswith(
                                "Thread purpose:"
                            ):  # Ignore think tool result
                                self.console.print(
                                    Panel(
                                        escape(ttext),
                                        title=(
                                            "🛠️ Result"
                                            + (f" ({ttimer.done()})" if ttimer else "")
                                        ),
                                        border_style="green3",
                                    )
                                )
                            if tname:
                                called_tool = tname
                            if (
                                tname
                                and tname != "think"
                                and not str(tname).startswith("transfer_to_")
                            ):
                                result: Any = None
                                with suppress(JSONDecodeError, TypeError):
                                    result = loads(ttext)
                                if isinstance(result, dict):
                                    pending_images.extend(
                                        result[key]
                                        for key in ("graph_path", "image_path")
                                        if result.get(key)
                                    )
                                if isinstance(result, dict) and result.get("timeout"):
                                    elapsed = (
                                        ttimer.done()
                                        if ttimer
                                        else result.get("timeout_at", "?")
                                    )
                                    step = f"🔸 {format_called_tool(tname)}: Timeout after {elapsed}"
                                    extra["tool_ok"] = None  # Timeout: not an error
                                else:
                                    step = "✅"
                                    sample = ttext.lower()[:50]
                                    for flag in Flag:
                                        if flag.value in sample:
                                            step = "❌"
                                            break
                                    step += f" {format_called_tool(tname)}"
                                    if ttimer:
                                        step += f": {ttimer.done()}"
                                    extra["tool_ok"] = step.startswith("✅")
                                if tcall in tool_block:
                                    tool_block[tcall] = step
                                else:
                                    # Result without a matching call line
                                    # (id mismatch across providers): attach
                                    # to the pending same-name line, else
                                    # append its own - a result must never
                                    # displace other lines from the block.
                                    pending = next(
                                        (
                                            key
                                            for key, tool_name in tool_names.items()
                                            if tool_name == tname
                                            and tool_block.get(key, "").startswith("🛠️")
                                        ),
                                        None,
                                    )
                                    if pending:
                                        tool_block[pending] = step
                                    else:
                                        tool_block[tcall] = step
                                        tool_names.setdefault(tcall, tname)
                                step = "\n".join(tool_block.values())
                                extra["tool_block"] = True
                                extra["tool"] = tname
                                extra["output"] = ttext
                    elif text:
                        if not text.startswith(
                            "Thread purpose:"
                        ):  # Ignore think tool result
                            self.console.print(
                                Panel(
                                    escape(text),
                                    title=f"🤖 {swarm.active[thread_id]}",
                                    border_style="bright_cyan",
                                )
                            )
                        if not tool_calls:  # Final result
                            step, done = text, True
                        else:  # Explanatory text alongside tool calls
                            yield (
                                swarm.active[thread_id],
                                text,
                                False,
                                {"model_text": True},
                            )

                    if tool_calls:
                        if str(called_tool).startswith(
                            "transfer_to_"
                        ):  # Call transfer tools
                            self.console.print(
                                Panel(
                                    escape(tool_calls),
                                    title="🔁 Transfer",
                                    border_style="purple",
                                )
                            )
                            step, done = (
                                f"🔁 {format_called_tool(called_tool)}",
                                False,
                            )
                            swarm.active[thread_id] = (
                                str(called_tool)[12:].replace("_", " ").title().strip()
                            )
                        elif called_tool == "think":  # Call think tool
                            self.console.print(
                                Panel(
                                    escape(tool_calls),
                                    title="💭 Think",
                                    border_style="hot_pink",
                                )
                            )
                        else:  # Call regular tools
                            self.console.print(
                                Panel(
                                    escape(tool_calls),
                                    title="🛠️ Tool",
                                    border_style="red",
                                )
                            )
                            for t in msg.tool_calls:
                                name = t.get("name")
                                if name and not str(name).startswith("transfer_to_"):
                                    call_id = str(t.get("id") or name)
                                    tool_names[call_id] = str(name)
                                    tool_block[call_id] = (
                                        f"🛠️ {format_called_tool(name)}..."
                                    )
                            fallback = next(
                                (
                                    format_called_tool(t.get("name"))
                                    for t in msg.tool_calls
                                    if t.get("name")
                                    and not str(t.get("name")).startswith(
                                        "transfer_to_"
                                    )
                                ),
                                format_called_tool(called_tool or "tool"),
                            )
                            step = "\n".join(tool_block.values()) or f"🛠️ {fallback}..."
                            extra["tool_block"] = True

                    # Usage
                    if hasattr(msg, "usage_metadata") and msg.usage_metadata:
                        timer = datetime.now(UTC).timestamp() - end_time
                        end_time += timer
                        usage.add_usage(msg.usage_metadata)
                        self.console.print(
                            Panel(
                                escape(
                                    " | ".join(
                                        [
                                            f"{k}: {v}"
                                            for k, v in msg.usage_metadata.items()
                                        ]
                                    )
                                ),
                                title=f"📊 Usage ({timer:.2f} sec)",
                                border_style="yellow",
                            )
                        )

                    # Intermediate step
                    if step and not done:
                        if self.dev:
                            step_text, step_timer = step, ""
                            if step and step[0] in "✅❌":
                                step_text, step_timer = step.split(" ", 1)
                            intermediate_step = (
                                f"{swarm.active[thread_id]} -> YIELD: {step_text}"
                            )
                            if extra:
                                intermediate_step += (
                                    f" {extra.get('tool', '')} {step_timer}"
                                )
                            self.console.print(intermediate_step)
                        yield swarm.active[thread_id], step, False, extra

                # Usage Summary
                self.console.print(
                    Panel(
                        escape(
                            f"{usage}\ntotal_calls: {total_agent_calls + total_tool_calls} | agent_calls: {total_agent_calls} | tool_calls: {total_tool_calls}{(' (' + ', '.join([k + ': ' + str(v) for k, v in calls_by_tool.items()]) + ')') if calls_by_tool else ''}"
                        ),
                        title=f"📊 Usage Summary ({end_time - start_time:.2f} sec)",
                        border_style="bright_yellow",
                    )
                )

                # Avoid interruptions
                if retry < 3:
                    retry += 1
                    forced_messages = []
                    end_date = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
                    last_messages = (await self.state(swarm, thread_id)).values.get(
                        "messages", []
                    )
                    # Markup tool calls auto-recovery: the model serialized
                    # its tool calls as plain text (GLM-family leak) so they
                    # were never executed. Re-prompt silently - the user only
                    # ever sees the eventual proper reply, never the leak.
                    _, leaked_calls = parse_tool_call_markup(step or "")
                    if leaked_calls:
                        log.warning(
                            "Tool calls serialized as text (thread %s): %s",
                            thread_id,
                            [(c["name"], c["args"]) for c in leaked_calls],
                        )
                        available = swarm.config.tools_by_agent.get(
                            swarm.active[thread_id], []
                        )
                        names = list(dict.fromkeys(c["name"] for c in leaked_calls))
                        missing = [n for n in names if n not in available]
                        transfer_hint = (
                            f" Tool(s) {', '.join(missing)} are not available to "
                            "you: transfer the task to the responsible agent "
                            "instead of calling them yourself."
                            if missing
                            else ""
                        )
                        forced_messages.append(
                            HumanMessage(
                                f"[{end_date}] SYSTEM ALERT: Your last reply "
                                "contained tool call(s) as plain text "
                                f"({', '.join(names)}); they were NOT executed "
                                "and the raw markup was never shown to anyone. "
                                "Re-issue the same tool calls through your "
                                "native tool-calling mechanism, not as message "
                                f"text.{transfer_hint} Do not mention this alert."
                            )
                        )
                        self.console.print(
                            Panel(
                                escape("ALERT: Tool calls as plain text"),
                                title="↩ Back on Track",
                                border_style="medium_violet_red",
                            )
                        )
                        continue
                    # Guard: state may hold <2 messages on early failure
                    before_last_msg = (
                        last_messages[-2] if len(last_messages) >= 2 else None
                    )
                    if (
                        before_last_msg is not None
                        and before_last_msg.type == "tool"
                        and before_last_msg.name.startswith("transfer_to_")
                        and (not step or len(step) < 50)
                    ):  # Avoid stop after transfer
                        last_messages.pop()
                        forced_messages.append(
                            HumanMessage(
                                f"[{end_date}] SYSTEM ALERT: It seems you interrupted in the middle of your process after BECOMING the new agent. Agent delegation doesn't exist, you have to continue by yourself. Resume your process, without mentioning this alert message."
                            )
                        )
                        self.console.print(
                            Panel(
                                escape("ALERT: Stopped after transfer"),
                                title="↩ Back on Track",
                                border_style="medium_violet_red",
                            )
                        )
                        continue
                    if not step or not done:  # Avoid empty reply
                        log.warning(
                            "Empty reply from agent '%s' (thread %s): %s",
                            swarm.active[thread_id],
                            thread_id,
                            _raw_model_summary(
                                last_messages[-1] if last_messages else None
                            ),
                        )
                        last_messages.pop()
                        forced_messages.append(
                            HumanMessage(
                                f"[{end_date}] SYSTEM ALERT: It seems you interrupted in the middle of your process without providing a final reply to the user. Resume your process and reply, without mentioning this alert message."
                            )
                        )
                        self.console.print(
                            Panel(
                                escape("ALERT: Empty reply"),
                                title="↩ Back on Track",
                                border_style="medium_violet_red",
                            )
                        )
                        continue
                if not step or not done:  # Avoid empty reply when retry >= 3
                    state_msgs = (await self.state(swarm, thread_id)).values.get(
                        "messages", []
                    )
                    log.error(
                        "Empty reply persisted after %d retries from agent "
                        "'%s' (thread %s): %s",
                        retry,
                        swarm.active[thread_id],
                        thread_id,
                        _raw_model_summary(state_msgs[-1] if state_msgs else None),
                    )
                    cause = _last_error(state_msgs)
                    step = (
                        f"⚠️ I couldn't complete the task after 3 attempts. "
                        f"Last error: {cause}. Try again, or ask me for a "
                        "different approach."
                        if cause
                        else "The same internal error occurred 3 times in a row... "
                        "Please try again."
                    )

                # Final step
                # Markup-leak guard (last resort once the silent re-prompt
                # budget is exhausted - e.g. a non-repaired provider keeps
                # leaking): strip the spans and never render them to the
                # user (prod 2026-09-21 leaked raw <tool_call> spans).
                prose, leaked = parse_tool_call_markup(step or "")
                if leaked:
                    log.warning(
                        "Tool-call markup persisted after %d retries (thread %s): %s",
                        retry,
                        thread_id,
                        [(c["name"], c["args"]) for c in leaked],
                    )
                    step = prose.strip() or (
                        "⚠️ I couldn't complete that action: my tool "
                        "request came out malformed. Please try again."
                    )
                if self.dev:
                    self.console.print(
                        f"{swarm.active[thread_id]} -> FINAL: "
                        + (
                            f"{step[:21]}...{step[-21:]}"
                            if step and len(step) > 45
                            else step
                        )
                    )

                # Exit safe loop
                final = True
                if pending_images:
                    extra["images"] = list(pending_images)
                yield swarm.active[thread_id], step, True, extra


async def run_agent(dev: bool = False, generate_png: bool = False) -> None:
    """Run the agent in CLI mode."""
    with await Agent.init(dev=True, generate_png=generate_png) as agent:
        while True:
            try:
                content = input("> ").strip()
                if not content:
                    break
                async for _, step, done, _ in agent.chat(content):
                    if dev and step and not done:
                        input("Press enter to continue...")
            except KeyboardInterrupt:
                break
