import argparse
import asyncio
import hashlib
import os
import string
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from claude_agent_sdk import query, ClaudeAgentOptions, HookMatcher, ResultMessage
from observers import AGENT_AGENT_CONVERSATION, OBSERVERS, configure, get_observer, observe_query

TARGET_FILE: str  # path of the file under review, set at startup
# Review rounds: round 1 covers all fixes, round 2 only the redone ones.
MAX_ROUNDS = 2

# Short model names accepted by --proposer, --validator and --applier.
MODELS = {
    "fable": "claude-fable-5-2",
    "opus": "claude-opus-5-5",
    "sonnet": "claude-sonnet-5-5",
    "haiku": "claude-haiku-5-5",
}

# Thinking settings. "summarized" makes the SDK return thinking text.
THINKING = {"type": "adaptive", "display": "summarized"}
NO_THINKING = {"type": "disabled"}


@dataclass(frozen=True)
class Profile:
    """Everything that defines how one agent runs. The model is always written here,
    so the model of the user's Claude Code session is never used."""

    model: str
    effort: str  # low, medium, high, xhigh or max
    thinking: dict


# Profile of each agent.
PROFILES = {
    "proposer": Profile(MODELS["opus"], "high", THINKING),  # bug detection and fix proposal
    "validator": Profile(MODELS["sonnet"], "medium", THINKING),  # verdict per fix
    "applier": Profile(MODELS["haiku"], "low", NO_THINKING),  # applies approved fixes and comments
}

CORRECT = "CORRECT"
INCORRECT = "INCORRECT"
NOT_A_BUG = "NOT_A_BUG"
VERDICTS = (CORRECT, INCORRECT, NOT_A_BUG)

# Fields of a fix proposal and their Python types.
PROPOSAL_FIELDS = {
    "id": int,
    "function": str,
    "line_start": int,
    "line_end": int,
    "before": str,
    "current": str,
    "after": str,
    "replacement": str,
    "cause": str,
    "assumptions": str,
}

# Body template proposal for responses; used to avoid response drift.
PROPOSAL_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "proposals": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer", "description": "fix number"},
                        "function": {"type": "string", "description": "name of the function the fix is in"},
                        "line_start": {"type": "integer"},
                        "line_end": {"type": "integer"},
                        "before": {"type": "string", "description": "3 lines before the current lines, copied exactly"},
                        "current": {"type": "string", "description": "the lines to replace, copied exactly with indentation"},
                        "after": {"type": "string", "description": "3 lines after the current lines, copied exactly"},
                        "replacement": {"type": "string", "description": "the new lines, with indentation"},
                        "cause": {"type": "string", "description": "why the current lines crash"},
                        "assumptions": {"type": "string", "description": "the choice or assumption the fix rests on"},
                    },
                    "required": list(PROPOSAL_FIELDS),
                },
            }
        },
        "required": ["proposals"],
    },
}

# Body template for verdict responses; used to avoid response drift.
VERDICT_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "verdict": {"type": "string", "enum": list(VERDICTS)},
                        "reason": {"type": "string"},
                    },
                    "required": ["id", "verdict", "reason"],
                },
            }
        },
        "required": ["verdicts"],
    },
}


# Prompt templates: one text file per prompt in prompts/, each with its placeholders.
PROMPTS_DIR = Path(__file__).parent / "prompts"
PROMPT_PLACEHOLDERS = {
    "proposer_rules": set(),
    "proposer": {"target_file", "rules"},
    "proposer_redo": {"target_file", "rules", "listing", "ids"},
    "validator": {"target_file", "listing", "correct", "incorrect", "not_a_bug"},
    "applier_intro": {"target_file"},
    "applier_fixes": {"items"},
    "applier_comments": {"items"},
    "applier_check": {"target_file"},
}


def load_prompts() -> dict[str, str]:
    """Reads every template once. A missing file, or a file whose placeholders differ
    from PROMPT_PLACEHOLDERS, stops the program here, before any model call."""
    templates = {}
    for name, expected in PROMPT_PLACEHOLDERS.items():
        path = PROMPTS_DIR / f"{name}.txt"
        if not path.is_file():
            raise FileNotFoundError(f"prompt file not found: {path}")
        text = path.read_text(encoding="utf-8").removesuffix("\n")
        found = {field for _, field, _, _ in string.Formatter().parse(text) if field is not None}
        if found != expected:
            raise ValueError(f"{path}: placeholders {sorted(found)}, expected {sorted(expected)}")
        templates[name] = text
    return templates


PROMPTS = load_prompts()

# Templates each agent uses, to compute its prompt version.
ROLE_PROMPTS = {
    "proposer": ("proposer_rules", "proposer", "proposer_redo"),
    "validator": ("validator",),
    "applier": ("applier_intro", "applier_fixes", "applier_comments", "applier_check"),
}


def prompt_version(role: str) -> str:
    """Short SHA-256 fingerprint of the templates one agent uses. It changes when any
    of those files changes."""
    text = "\n".join(PROMPTS[name] for name in ROLE_PROMPTS[role])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def render(name: str, **values: str) -> str:
    """Fills the placeholders of one template. Values are inserted as they are."""
    return PROMPTS[name].format(**values)


@dataclass
class AgentResult:
    text: str
    structured: Any = None


# Tools whose file path is checked against TARGET_FILE, per agent (agent 2 has no tools).
GUARDED_TOOLS = {"proposer": "Read", "applier": "Read|Edit"}


def path_guard(allowed_path: str):
    """Hook for PreToolUse: denies any call whose file_path is not allowed_path. Paths
    are compared after resolving relative parts and symbolic links. A call without a
    file_path is denied too."""
    allowed = os.path.realpath(allowed_path)

    async def guard(input_data, tool_use_id, context):
        requested = input_data["tool_input"].get("file_path")
        if isinstance(requested, str) and os.path.realpath(requested) == allowed:
            return {}  # no decision: the normal permissions apply
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"Only {allowed_path} may be accessed.",
            }
        }

    return guard


def make_options(role: str, model: str | None = None, **extra) -> ClaudeAgentOptions:
    """Options of one agent: its profile (model, effort, thinking), no MCP servers at
    all, and a path guard on its file tools. model, if given (the command line),
    replaces only the profile's model. on_failure="block": if the guard itself fails,
    the call is blocked instead of falling through to the normal permissions."""
    profile = PROFILES[role]
    hooks = {}
    if role in GUARDED_TOOLS:
        hooks["PreToolUse"] = [
            HookMatcher(
                matcher=GUARDED_TOOLS[role], hooks=[path_guard(TARGET_FILE)], on_failure="block"
            )
        ]
    return ClaudeAgentOptions(
        model=model or profile.model,
        effort=profile.effort,
        thinking=profile.thinking,
        strict_mcp_config=True,
        mcp_servers={},
        hooks=hooks,
        **extra,
    )


async def run_agent(
    label: str,
    requested_model: str | None,
    prompt: str,
    options: ClaudeAgentOptions,
    version: str | None = None,
) -> AgentResult:
    """Runs one independent query() session and returns its final text and structured
    output. What the observer does with the messages is not this function's business."""
    final_text = ""
    structured = None
    async for message in observe_query(
        query, label, requested_model, prompt, options, version
    ):
        if isinstance(message, ResultMessage):
            final_text = message.result or ""
            structured = message.structured_output
    return AgentResult(text=final_text, structured=structured)


def format_proposal(p: dict) -> str:
    """One fix as readable text, for agent 2 and for a redo by agent 1."""
    return (
        f"Fix {p['id']} - function {p['function']}, lines {p['line_start']}-{p['line_end']}\n"
        f"Why it crashes: {p['cause']}\n"
        f"Assumptions: {p['assumptions']}\n"
        f"Context before:\n{p['before']}\n"
        f"Current lines:\n{p['current']}\n"
        f"Context after:\n{p['after']}\n"
        f"Replacement:\n{p['replacement']}"
    )


# ---------------------------------------------------------------- agent 1: proposer

def build_proposer_prompt() -> str:
    """What agent 1 receives the first time."""
    return render("proposer", target_file=TARGET_FILE, rules=PROMPTS["proposer_rules"])


def build_redo_prompt(rejected: dict[int, dict], verdicts: dict[int, dict]) -> str:
    """The handoff agent 2 -> agent 1: only the rejected fixes and why. Agent 1 has
    no memory of the first round, so the fixes are shown again."""
    listing = "\n\n".join(
        f"{format_proposal(p)}\nReviewer's objection: {verdicts[i]['reason']}"
        for i, p in rejected.items()
    )
    ids = ", ".join(str(i) for i in rejected)
    return render(
        "proposer_redo",
        target_file=TARGET_FILE,
        rules=PROMPTS["proposer_rules"],
        listing=listing,
        ids=ids,
    )


def parse_proposals(structured: Any) -> dict[int, dict] | None:
    """Returns the fixes by id ({} if agent 1 found no bugs), or None if the shape is
    not exactly as required."""
    if not isinstance(structured, dict):
        return None
    items = structured.get("proposals")
    if not isinstance(items, list):
        return None
    result: dict[int, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            return None
        for name, kind in PROPOSAL_FIELDS.items():
            if type(item.get(name)) is not kind:
                return None
        if item["id"] in result:
            return None
        result[item["id"]] = item
    return result


async def run_proposer(
    model: str | None,
    rejected: dict[int, dict] | None = None,
    verdicts: dict[int, dict] | None = None,
) -> dict[int, dict] | None:
    """Agent 1: reads TARGET_FILE and PROPOSES fixes. It cannot edit anything.
    Without arguments it reviews the whole file; with rejected it redoes only those."""
    prompt = build_proposer_prompt() if rejected is None else build_redo_prompt(rejected, verdicts)
    # tools= limits the built-in tools available to this agent.
    options = make_options("proposer", model, tools=["Read"], output_format=PROPOSAL_SCHEMA)
    result = await run_agent(
        label="agent1-proposer",
        requested_model=options.model,
        prompt=prompt,
        options=options,
        version=prompt_version("proposer"),
    )
    return parse_proposals(result.structured)


# --------------------------------------------------------------- agent 2: validator

def build_validator_prompt(proposals: dict[int, dict]) -> str:
    """The handoff agent 1 -> agent 2. Agent 2 has no memory of agent 1."""
    listing = "\n\n".join(format_proposal(p) for p in proposals.values())
    return render(
        "validator",
        target_file=TARGET_FILE,
        listing=listing,
        correct=CORRECT,
        incorrect=INCORRECT,
        not_a_bug=NOT_A_BUG,
    )


def parse_verdicts(structured: Any, expected_ids) -> dict[int, dict] | None:
    """Returns the verdicts by id, or None unless there is exactly one valid verdict
    for every expected id and nothing else."""
    if not isinstance(structured, dict):
        return None
    items = structured.get("verdicts")
    if not isinstance(items, list):
        return None
    result: dict[int, dict] = {}
    for item in items:
        if (
            not isinstance(item, dict)
            or type(item.get("id")) is not int
            or item.get("verdict") not in VERDICTS
            or type(item.get("reason")) is not str
            or item["id"] in result
        ):
            return None
        result[item["id"]] = item
    return result if set(result) == set(expected_ids) else None


async def run_validator(
    model: str | None,
    proposals: dict[int, dict],
) -> dict[int, dict] | None:
    """Agent 2: judges agent 1's fixes. No tools at all."""
    options = make_options("validator", model, tools=[], output_format=VERDICT_SCHEMA)
    result = await run_agent(
        label="agent2-validator",
        requested_model=options.model,
        prompt=build_validator_prompt(proposals),
        options=options,
        version=prompt_version("validator"),
    )
    return parse_verdicts(result.structured, proposals.keys())


def build_comment(verdict: dict) -> str:
    """The exact comment line agent 3 writes above a function that was not fixed."""
    label = "not a bug" if verdict["verdict"] == NOT_A_BUG else "unresolved bug"
    reason = " ".join(verdict["reason"].split())  # single line
    return f"# Review ({label}): {reason}"


# ---------------------------------------------------------------- agent 3: applier

def build_applier_prompt(fixes: list[dict], comments: list[tuple[str, str]]) -> str:
    """The handoff agent 2 -> agent 3: approved fixes, and comments for the rest."""
    parts = [render("applier_intro", target_file=TARGET_FILE)]
    if fixes:
        items = "\n\n".join(
            f"Fix {p['id']} - function {p['function']}\n"
            f"Current lines:\n{p['current']}\n"
            f"Replacement:\n{p['replacement']}"
            for p in fixes
        )
        parts.append(render("applier_fixes", items=items))
    if comments:
        items = "\n".join(f"- function {function}: {text}" for function, text in comments)
        parts.append(render("applier_comments", items=items))
    parts.append(render("applier_check", target_file=TARGET_FILE))
    return "\n\n".join(parts)


async def run_applier(
    model: str | None,
    fixes: list[dict],
    comments: list[tuple[str, str]],
) -> str:
    """Agent 3: applies approved fixes and writes the comments. It always has write
    access, so call it ONLY with what agent 2 decided (see main)."""

    options = make_options("applier", model, tools=["Read", "Edit"], allowed_tools=["Read", "Edit"])
    result = await run_agent(
        label="agent3-applier",
        requested_model=options.model,
        prompt=build_applier_prompt(fixes, comments),
        options=options,
        version=prompt_version("applier"),
    )
    return result.text


# --------------------------------------------------------------------------- main

def emit_conversation(title: str, payload: str) -> None:
    """Tells the observer the exact text one agent hands to the next."""
    get_observer().emit(AGENT_AGENT_CONVERSATION, title=title, payload=payload)


async def main(
    proposer_model: str | None,
    validator_model: str | None,
    applier_model: str | None,
) -> int:
    """Runs the pipeline. Returns the process exit code: 0 if it finished, 1 if it stopped."""
    proposals = await run_proposer(proposer_model)
    if proposals is None:
        print("\nStopped: agent 1 did not return a valid list of fixes.", file=sys.stderr)
        return 1
    if not proposals:
        print("\nNo bugs found. The file was not changed.")
        return 0

    decided: dict[int, dict] = {}  # fix id -> latest verdict
    to_review = dict(proposals)

    for round_number in range(1, MAX_ROUNDS + 1):
        emit_conversation(f"AGENT 1 -> AGENT 2 (round {round_number})", build_validator_prompt(to_review))
        verdicts = await run_validator(validator_model, to_review)
        if verdicts is None:
            print(
                "\nStopped: agent 2 did not return exactly one verdict per fix. Nothing passed to agent 3.",
                file=sys.stderr,
            )
            return 1
        decided.update(verdicts)

        rejected = {i: proposals[i] for i, v in verdicts.items() if v["verdict"] == INCORRECT}
        if not rejected or round_number == MAX_ROUNDS:
            break

        emit_conversation(f"AGENT 2 -> AGENT 1 (round {round_number})", build_redo_prompt(rejected, verdicts))
        redone = await run_proposer(proposer_model, rejected, verdicts)
        if not redone or not set(redone) <= set(rejected):
            # Rejected fixes stay rejected and become comments.
            print("\nAgent 1's redo was discarded: invalid, or it returned fixes that were not rejected.")
            break
        proposals.update(redone)
        to_review = redone  # rejected fix not redone by agent 1 stays rejected

    fixes = [proposals[i] for i, v in sorted(decided.items()) if v["verdict"] == CORRECT]
    comments = [
        (proposals[i]["function"], build_comment(v))
        for i, v in sorted(decided.items())
        if v["verdict"] != CORRECT
    ]
    emit_conversation("AGENT 2 -> AGENT 3", build_applier_prompt(fixes, comments))
    summary = await run_applier(applier_model, fixes, comments)
    print(f"\nAgent 3 result:\n{summary}")
    return 0


def model_name(value: str) -> str:
    """Turns a short name (sonnet) into its full ID. A full ID (claude-...) is kept as
    it is. Anything else is rejected now, not after another agent has already run."""
    if value in MODELS:
        return MODELS[value]
    if value.startswith("claude-"):
        return value
    raise argparse.ArgumentTypeError(
        f"unknown model {value!r}. Use one of: {', '.join(MODELS)}, "
        "or a full ID that starts with 'claude-'"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Three-agent review and fix of a file")
    parser.add_argument("file", help="path of the file to review and fix")
    names = f"{', '.join(MODELS)} or a full ID"
    for role, number in (("proposer", 1), ("validator", 2), ("applier", 3)):
        parser.add_argument(
            f"--{role}",
            type=model_name,
            default=None,
            help=f"replaces the model of agent {number} ({names}; default: {PROFILES[role].model})",
        )
    parser.add_argument(
        "--observer",
        choices=list(OBSERVERS),
        default=None,
        help="what is shown while running (default: AGENT_OBSERVER, else handoffs)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="same as --observer full, and takes priority over --observer",
    )
    args = parser.parse_args()
    if not os.path.isfile(args.file):
        parser.error(f"file not found: {args.file}")  # fail before any model call
    return args


if __name__ == "__main__":
    args = parse_args()
    TARGET_FILE = args.file
    configure(verbose=args.verbose, name=args.observer)  # observer selected once at startup
    sys.exit(asyncio.run(main(args.proposer, args.validator, args.applier)))
