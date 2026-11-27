# claude_quickstart

The main intention about this short example is to play around with concepts like agents, 

A three-agent pipeline, built with the Claude Agent SDK, that reviews and fixes the file you pass as an argument. The file has source code written in any language.

```
 file under review
        |
        v
  +-----------+  fixes   +-------------+  CORRECT fixes                +-----------+
  |  Agent 1  | -------> |   Agent 2   | ----------------------------> |  Agent 3  |--> edited file
  | proposer  |          |  validator  |  comments (NOT_A_BUG, or      |  applier  |
  +-----------+ <------- +-------------+  still INCORRECT after redo)  +-----------+
        INCORRECT fixes + the reason (one redo only)

  Python runs all three, keeps the fixes and verdicts by id, and decides who goes next.
```

1. **Agent 1 (proposer):** reads the file and proposes fixes. It cannot edit.
2. **Agent 2 (validator):** judges each fix: `CORRECT`, `INCORRECT` or `NOT_A_BUG`. It has no tools.
3. **Agent 3 (applier):** applies the correct fixes and leaves a comment above the functions that were not fixed.

Each agent is a separate `query()` call with no memory of the others. Python keeps the state between them (the fixes by id, the verdicts) and decides who runs next.

## Quick start
### Install uv

[uv](https://docs.astral.sh/uv/) is, in its own documentation's words, "an extremely fast Python package and project manager, written in Rust". Here it does two things: `uv sync` installs the project's dependencies (from `uv.lock`) into a project environment, and `uv run` runs a command inside that environment, updating it first if needed.

macOS or Linux:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

macOS with Homebrew:

```
brew install uv
```

Windows (PowerShell):

```
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

Check it with `uv --version`.

### Run the example

```
uv sync
cp examples/buggy_utils.py examples/utils.py
uv run python agent.py examples/utils.py
```

`examples/buggy_utils.py` is the example with bugs and stays untouched. The pipeline edits the file you pass, so you run it on a copy (`examples/utils.py`, ignored by git). To start over, copy it again.

- **The file is edited in place and no backup is made.** For any other file you pass, make your own backup first (or use git). The program never makes one for you.
- **Each run costs money.** It calls three real models: by default Opus (effort `high`), Sonnet and Haiku. The cost depends on the file; `--observer full` prints the cost of each agent.
- **Authentication.** Put your API key in the environment before running: `export ANTHROPIC_API_KEY="your-key"`. That is how the author ran it. The SDK also runs a bundled copy of Claude Code, so Claude Code's own login may work too; it worked in the short checks made while building this.
- **Exit code.** `0` when it finished (including "no bugs found"). `1` when it stopped because an agent returned an invalid answer; the reason goes to stderr. `2` for a bad command line (for example, a file that does not exist).

## What the output means

With the default observer only the handoffs are shown: the exact text one agent hands to the next. At the end comes agent 3's reply (one line per change: `APPLIED` or `SKIPPED`, and why).

| Handoff title | Meaning |
|---|---|
| `AGENT 1 -> AGENT 2 (round N)` | The fixes agent 2 is asked to judge |
| `AGENT 2 -> AGENT 1 (round N)` | The rejected fixes and the reviewer's objection (only for `INCORRECT`, at most one redo) |
| `AGENT 2 -> AGENT 3` | The approved fixes, and one comment line for each function that was not fixed |

A function that agent 2 judged `NOT_A_BUG`, or that is still `INCORRECT` after the redo, is not changed: it gets a comment (`# Review (not a bug): ...` or `# Review (unresolved bug): ...`) above its `def` line.

## The example file

Each function in `examples/buggy_utils.py` is written to lead to a different result. The models do not answer the same way every time, so the verdicts can vary between runs.

| Function | What it has | Verdict it aims for |
|---|---|---|
| `calculate_average` | Divides by zero on an empty list | `CORRECT` |
| `get_user_name` | `KeyError` when `"name"` is missing | `CORRECT` |
| `get_first_item` | Its docstring says `IndexError` on an empty list is on purpose | `NOT_A_BUG`: it gets a comment, no change |
| `normalize` | `text.strip().lower()` fails on `None`. The obvious fix, `str(text)...`, changes the result for `bytes` | `INCORRECT`, then a second round |
| `percentage` | Divides by zero when `total` is 0 | `CORRECT` |

## Tools and permissions

Two different things, both set in `agent.py`:

| Option | What it does |
|---|---|
| `tools` | The built-in tools the agent has. Agent 1: `Read`. Agent 2: none. Agent 3: `Read`, `Edit`. |
| `allowed_tools` | Tools approved without asking. It does **not** remove other tools. Only agent 3 has it (`Read`, `Edit`), because it runs unattended and `Edit` would otherwise need approval. |

Neither says **which files** a tool may touch. For that, each agent with file tools has a `PreToolUse` hook (`path_guard` in `agent.py`) that denies any `Read` or `Edit` whose path is not the file under review. Hooks run before the allow rules, so the guard also applies to tools in `allowed_tools`. It is registered with `on_failure="block"`: if the guard itself fails, the call is blocked instead of falling through to the normal permissions. The paths are compared after resolving `..` and symbolic links.

The guard covers `Read` and `Edit` only. The agents have no `Bash`, `Write` or other tools; if you add one, add it to `GUARDED_TOOLS`.

## Model and effort of each agent

Each agent has its own profile, written in the `PROFILES` table of `agent.py`, chosen by how hard its task is. The model of your Claude Code session is never used, so `/model` does not change this pipeline.

| Agent | Model | Effort | Reasoning summary | Why |
|---|---|---|---|---|
| 1 proposer | `opus` | `high` | on | Decides what is a bug and how to fix it |
| 2 validator | `sonnet` | `medium` | on | Judges only what it is shown |
| 3 applier | `haiku` | `low` | off | Only writes text that was already approved |

### Replace the model of one agent

One option per agent. It replaces only the model: that agent keeps its effort and reasoning from the table. An option you leave out keeps the model from the table.

| Option | Agent |
|---|---|
| `--proposer` | 1 (proposer) |
| `--validator` | 2 (validator) |
| `--applier` | 3 (applier) |

Each option takes a short name. The short names (latest versions only) live in one place, the `MODELS` table at the top of `agent.py`:

| Short name | Model ID |
|---|---|
| `fable` | `claude-fable-5-2` |
| `opus` | `claude-opus-5-5` |
| `sonnet` | `claude-sonnet-5-5` |
| `haiku` | `claude-haiku-5-5` |

A full ID that starts with `claude-` is also accepted. Anything else stops the program at startup, before any model is called, and lists the short names. When a new version comes out, change its ID in `MODELS` and nothing else.

```
# the same model for all three
uv run python agent.py examples/utils.py --proposer sonnet --validator sonnet --applier sonnet

# a different model per agent
uv run python agent.py examples/utils.py --proposer opus --validator sonnet --applier haiku

# change only the validator
uv run python agent.py examples/utils.py --validator opus
```

## Choose what is shown (observability)

Chosen once at startup with `--observer`:

| Value | What it shows | Use |
|---|---|---|
| `none` | Nothing | Production |
| `handoffs` | Only the text one agent hands to the next | Development (default) |
| `full` | Everything: reasoning, output, tools, results, cost and duration | Debugging |
| `json` | One JSON line per event, metadata only (no code, no reasoning), on stderr | Staging and production |

```
# default: only the handoffs
uv run python agent.py examples/utils.py

# nothing
uv run python agent.py examples/utils.py --observer none

# full detail
uv run python agent.py examples/utils.py --observer full

# one JSON line per event
uv run python agent.py examples/utils.py --observer json

# save the JSON to a file
uv run python agent.py examples/utils.py --observer json 2> agent-events.jsonl
```

The same choice can come from the `AGENT_OBSERVER` environment variable, which is handy to set once per environment:

```
AGENT_OBSERVER=json uv run python agent.py examples/utils.py
```

If several are given, the first one that exists wins:

1. `--verbose` (the same as `--observer full`)
2. `--observer`
3. `AGENT_OBSERVER`
4. the default, `handoffs`

A value that does not exist stops the program at startup, before any model is called, and lists the valid ones.

Models and observer can be combined:

```
uv run python agent.py examples/utils.py --observer json --proposer opus --validator sonnet --applier haiku
```

### Events

`agent_thinking`, `agent_output`, `agent_tool_used`, `tool_used_result`, `end`, `agent_agent_conversation`.

### Which model ran

The `end` line of each agent shows three things, so the model is not read only from our own option:

```
[agent3-applier] asked=claude-haiku-5-5 answered=claude-haiku-5-5 billed=claude-haiku-5-5(firstParty) prompt=1b83ca498c96 cost=...
```

| Field | Source |
|---|---|
| `asked` | The model the program passed to the SDK (our own value) |
| `answered` | The `model` of each response message, reported by the server |
| `billed` | The models in the SDK's `model_usage`, with their provider |

`MISMATCH` appears if any response came from a model other than the one asked (a dated suffix such as `-20260101` is accepted). More than one model in `billed` is shown as information and is not a mismatch. `--observer json` carries the same data as `requested_model`, `answered_by`, `billed` and `mismatch`.

## Prompts

The prompts live in `prompts/`, one text file each, and are versioned with the code. They are read once at startup. If a file is missing, or its `{placeholders}` differ from the ones `PROMPT_PLACEHOLDERS` in `agent.py` expects, the program stops before calling any model.

| File | Used by |
|---|---|
| `proposer_rules.txt` | Agent 1, inserted into `proposer.txt` and `proposer_redo.txt` |
| `proposer.txt` | Agent 1, first round |
| `proposer_redo.txt` | Agent 1, redo of rejected fixes |
| `validator.txt` | Agent 2 |
| `applier_intro.txt`, `applier_fixes.txt`, `applier_comments.txt`, `applier_check.txt` | Agent 3, joined in that order (fixes and comments only when there are any) |

The `end` event of each agent (`--observer full` and `json`) includes `prompt=<12 characters>`: a SHA-256 fingerprint of the templates that agent uses. It changes when any of those files changes, so it shows which version of the prompts ran.

A template cannot contain a literal `{` or `}`. A prompt and the code that reads its answer (`PROPOSAL_FIELDS`, the verdict names) change together.

## Checked and not checked

Checked with real calls (Haiku, a temporary folder):

- The path guard blocks `Read` and `Edit` on any other file, and does not block the file under review.
- Haiku accepts effort `low`. `claude-haiku-5-5` is a valid model ID, billed by `firstParty`.


## Files

| File | Contents |
|---|---|
| `agent.py` | The three-agent pipeline |
| `observers.py` | The observers and the per-environment choice |
| `prompts/*.txt` | The text of every prompt, one file each, with `{placeholders}` |
| `examples/buggy_utils.py` | Example file with bugs (any file can be passed) |
| `examples/utils.py` | Working copy of the example, made with `cp`; ignored by git |
