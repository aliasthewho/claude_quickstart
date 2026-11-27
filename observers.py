"""Observers: who is told what the agents do, and what each one does with it.

agent.py never prints or logs diagnostics. It calls observe_query() once around the
SDK's query() and get_observer().emit(...) once per handoff. The observer is chosen a
single time at startup (see configure) with the AGENT_OBSERVER environment variable:

    none      nothing at all (production default)
    handoffs  only the text one agent hands to the next (development default)
    full      everything: thinking summaries, output, tools, results, cost
    json      one JSON line per event with metadata only: no code, no reasoning
"""
import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

# Event names. Every event carries the agent label, except the conversation one.
AGENT_THINKING = "agent_thinking"
AGENT_OUTPUT = "agent_output"
AGENT_TOOL_USED = "agent_tool_used"
TOOL_USED_RESULT = "tool_used_result"
END = "end"
AGENT_AGENT_CONVERSATION = "agent_agent_conversation"

ENV_VAR = "AGENT_OBSERVER"
DEFAULT_OBSERVER = "handoffs"


def _short(value: Any, limit: int = 300) -> str:
    """Truncates long values so console output stays readable."""
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else f"{text[:limit]}... [+{len(text) - limit} chars]"


def _format_conversation(data: dict) -> str:
    return f"\n===== {data['title']} =====\n{data['payload']}"


# ------------------------------------------------------------------------ observers

class Observer:
    """Receives events. wants_messages tells observe_query whether it needs the SDK's
    messages at all; if False they are not even translated."""

    wants_messages = True

    def emit(self, event: str, agent: str | None = None, **data: Any) -> None:
        raise NotImplementedError


class NullObserver(Observer):
    wants_messages = False

    def emit(self, event: str, agent: str | None = None, **data: Any) -> None:
        pass


class HandoffsObserver(Observer):
    wants_messages = False

    def emit(self, event: str, agent: str | None = None, **data: Any) -> None:
        if event == AGENT_AGENT_CONVERSATION:
            print(_format_conversation(data))


def _cost(usd: float | None) -> str:
    return f"${usd:.4f}" if usd is not None else "n/a"


def _model_matches(requested: str, answered: str) -> bool:
    """True if answered is the requested model ID, or the same ID plus a dated suffix."""
    return answered == requested or answered.startswith(f"{requested}-")


def _mismatch(requested: str | None, answered: list[str]) -> bool:
    """True if a model was requested and some response came from a different one."""
    return bool(requested) and any(not _model_matches(requested, m) for m in answered)


def _format_billed(billed: list[dict]) -> str:
    if not billed:
        return "n/a"
    return ",".join(f"{b['model']}({b['provider'] or '?'})" for b in billed)


def _format_end(agent: str | None, data: dict) -> str:
    flag = " MISMATCH" if data["mismatch"] else ""
    return (
        f"Done: {data['subtype']}\n"
        f"[{agent}] asked={data['requested_model'] or 'default'} "
        f"answered={','.join(data['answered_by']) or 'n/a'} "
        f"billed={_format_billed(data['billed'])}{flag} "
        f"prompt={data['prompt_version'] or 'n/a'} "
        f"cost={_cost(data['cost_usd'])} duration={data['duration_ms']}ms turns={data['turns']}"
    )


_FULL_FORMATS: dict[str, Callable[[str | None, dict], str]] = {
    AGENT_THINKING: lambda a, d: f"[{a}][think] {d['text']}",
    AGENT_OUTPUT: lambda a, d: f"[{a}][say] {d['text']}",
    AGENT_TOOL_USED: lambda a, d: f"[{a}][tool] {d['tool']} {_short(d['input'])}",
    TOOL_USED_RESULT: lambda a, d: (
        f"[{a}][result{' ERROR' if d['is_error'] else ''}] {_short(d['content'])}"
    ),
    END: _format_end,
    AGENT_AGENT_CONVERSATION: lambda a, d: _format_conversation(d),
}


class FullObserver(Observer):
    def emit(self, event: str, agent: str | None = None, **data: Any) -> None:
        print(_FULL_FORMATS[event](agent, data))


# What the json observer keeps from each event: sizes and numbers, never the content.
_JSON_METADATA: dict[str, Callable[[dict], dict]] = {
    AGENT_THINKING: lambda d: {"chars": len(d["text"])},
    AGENT_OUTPUT: lambda d: {"chars": len(d["text"])},
    AGENT_TOOL_USED: lambda d: {"tool": d["tool"], "input_chars": len(str(d["input"]))},
    TOOL_USED_RESULT: lambda d: {"is_error": d["is_error"], "chars": len(str(d["content"]))},
    END: lambda d: {
        key: d[key]
        for key in ("subtype", "requested_model", "answered_by", "billed", "mismatch", "prompt_version", "cost_usd", "duration_ms", "turns")
    },
    AGENT_AGENT_CONVERSATION: lambda d: {"title": d["title"], "chars": len(d["payload"])},
}


class JsonObserver(Observer):
    """One JSON line per event through the standard logging module (logger
    'agent.events'). If the application has not attached a handler to that logger,
    lines go to stderr."""

    def __init__(self) -> None:
        self._log = logging.getLogger("agent.events")
        if not self._log.handlers:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._log.addHandler(handler)
            self._log.propagate = False
        if self._log.level == logging.NOTSET:
            self._log.setLevel(logging.INFO)

    def emit(self, event: str, agent: str | None = None, **data: Any) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "agent": agent,
            **_JSON_METADATA.get(event, lambda d: {})(data),
        }
        self._log.info(json.dumps(record))


OBSERVERS: dict[str, type[Observer]] = {
    "none": NullObserver,
    "handoffs": HandoffsObserver,
    "full": FullObserver,
    "json": JsonObserver,
}

# Quiet until configure() runs, so importing this module never prints anything.
_observer: Observer = NullObserver()


def get_observer() -> Observer:
    return _observer


def set_observer(observer: Observer) -> None:
    global _observer
    _observer = observer


def configure(verbose: bool = False, name: str | None = None) -> Observer:
    """Chooses the observer once, at startup. Priority: verbose (means 'full'), then
    name (the --observer option), then the AGENT_OBSERVER variable, then the default.
    An unknown name is an error."""
    name = "full" if verbose else (name or os.environ.get(ENV_VAR) or DEFAULT_OBSERVER)
    if name not in OBSERVERS:
        raise ValueError(f"{ENV_VAR}={name!r} is not valid. Use one of: {', '.join(OBSERVERS)}")
    set_observer(OBSERVERS[name]())
    return get_observer()


# ------------------------------------------------------------- around the SDK's query

def _announce(
    observer: Observer,
    label: str,
    requested_model: str | None,
    prompt_version: str | None,
    message: Any,
    models_seen: list[str],
) -> None:
    """Translates one SDK message into zero or more events."""
    match message:
        case AssistantMessage():
            if message.model not in models_seen:
                models_seen.append(message.model)
            for block in message.content:
                match block:
                    case ThinkingBlock():
                        observer.emit(AGENT_THINKING, label, text=block.thinking)
                    case TextBlock():
                        observer.emit(AGENT_OUTPUT, label, text=block.text)
                    case ToolUseBlock():
                        observer.emit(AGENT_TOOL_USED, label, tool=block.name, input=block.input)
        case UserMessage(content=list() as blocks):
            # Tool results come back to the model wrapped in a UserMessage.
            for block in blocks:
                if isinstance(block, ToolResultBlock):
                    observer.emit(
                        TOOL_USED_RESULT, label, content=block.content, is_error=bool(block.is_error)
                    )
        case ResultMessage():
            observer.emit(
                END,
                label,
                subtype=message.subtype,
                requested_model=requested_model,
                answered_by=list(models_seen),
                billed=[
                    {"model": model, "provider": usage.get("provider"), "cost_usd": usage.get("costUSD")}
                    for model, usage in (message.model_usage or {}).items()
                ],
                mismatch=_mismatch(requested_model, models_seen),
                prompt_version=prompt_version,
                cost_usd=message.total_cost_usd,
                duration_ms=message.duration_ms,
                turns=message.num_turns,
            )


async def observe_query(
    query_fn: Callable[..., AsyncIterator[Any]],
    label: str,
    requested_model: str | None,
    prompt: str,
    options: Any,
    prompt_version: str | None = None,
) -> AsyncIterator[Any]:
    """Runs query_fn and yields exactly the same messages, telling the current observer
    about each one on the way. The caller never sees the observer."""
    observer = get_observer()
    models_seen: list[str] = []
    async for message in query_fn(prompt=prompt, options=options):
        if observer.wants_messages:
            _announce(observer, label, requested_model, prompt_version, message, models_seen)
        yield message
