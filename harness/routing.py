"""Layer 1: does a prompt still reach the skill it is supposed to reach?

This runs the real dispatcher rather than simulating it. The alternative --
handing a model the skill roster and asking which one it would pick -- measures
whether a model can match descriptions when told to, which is not the thing that
breaks. What breaks is dispatch: a model upgrade changes how aggressively
descriptions are matched, and a skill silently stops firing.

Safety: every run is invoked with a denylist of the effectful tools. A skill
still dispatches and is fully visible in the transcript, but nothing it then
reaches for executes. Verified with the same probe that caught the original
flaw -- a bash command touching a file INSIDE the home tree, where the
working-directory guard does not apply -- and no file is created.

That denylist once covered only the built-in shell, file, and web tools, and
connector tools went through: on 2026-12-17 a "put 30 minutes on my calendar"
case created a real calendar event, and an ad-hoc probe created a real Drive
doc. The denylist is now built per run from the CLI's own tool list (the init
event of a throwaway session, killed before it does anything): every built-in
outside a short read-only set, every connector tool whose name starts with a
write verb, and every connector server that has not finished connecting (its
tools aren't listed yet, so they can't be sorted). Connector names are never
written into this repo. Read-shaped connector tools stay available, so routing
sees the same read surface a real session does. The verb rule fails open on a
verb it doesn't know: a new connector deserves a look at the counts
`describe_denylist` prints.

Refusals and hand-runs: a skill marked `disable-model-invocation`, or switched
off in `skillOverrides`, is refused by the Skill tool. A refused call is not a
dispatch, so it is recorded and skipped, and the verdict is the first Skill call
that went through. The real bypass is a hand-run: the model never gets the
skill, finds its SKILL.md by search, and follows it (4 of 10 toil-mining probes
on 2026-12-18). For cases with `guards`, a successful Read, or a content Grep,
of a file under a guarded skill's folder scores as `hand-run:<skill>` when
nothing dispatched, and sets `hand_run` on the row when something did. Those
cases get more turns, since hand-runs showed up on turns 2 to 4.

`--permission-mode plan` was tried here and had to be reverted: it is safe, but
it CHANGES WHAT IS MEASURED. Plan mode declines to dispatch skills whose work
has side effects, so `model-baseline` went 0/3 under it versus 2/3 under the
denylist alone, and `interview-loop`'s "prep me for X" stopped firing entirely.
Those are exactly the skills where routing matters most operationally. A safety
mechanism that suppresses the behaviour under test is not a safe harness, it is
a broken one.

`--allowedTools Skill` was used for this at first and DOES NOT WORK. It does not
restrict anything: a probe on 2026-08-29 confirmed Bash still ran under it, and
the only reason a write failed was an unrelated working-directory guard -- which
does not apply inside the home tree, where these runs are cwd'd. The concrete
damage: dispatch-testing a skill whose own instructions say "run the harness"
recursed, and appended 213 junk rows to a predictions file.
"""

import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

# Set in the environment of every dispatched sub-session. run.py refuses to
# start a dispatch layer when it sees this, so a skill that tells the agent to
# run this harness cannot recurse even if the tool gating is wrong again.
RECURSION_GUARD = "SKILL_HARNESS_DISPATCHING"

# Always denied, whether or not the init event lists them. The runtime
# denylist (`denylist_from_init`) adds every other built-in outside
# `_READ_BUILTINS`, so a new built-in with side effects starts out denied.
_DENIED_TOOLS = [
    "Bash",
    "Write",
    "Edit",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    "Task",
    "Agent",
    "ToolSearch",
    "Monitor",
    "Workflow",
    "CronCreate",
    "CronDelete",
    "RemoteTrigger",
    "ScheduleWakeup",
    "SendMessage",
    "PushNotification",
    "Artifact",
    "ArtifactData",
    "ArtifactComments",
    "EnterWorktree",
    "SavePlugin",
]

# Built-ins that only read. Skill must stay: it is the thing under test.
_READ_BUILTINS = frozenset(
    {
        "Skill",
        "Read",
        "Glob",
        "Grep",
        "CronList",
        "ListAgents",
        "ListMcpResourcesTool",
        "ReadMcpResourceTool",
        "ReadMcpResourceDirTool",
        "McpTaskCheck",
        "WaitForMcpServers",
        "ReportFindings",
    }
)

# A connector tool is write-shaped when the first word of its own name is one
# of these. On the 2026-12-18 tool list this split 217 connector tools into 125
# denied and 92 kept, matching a hand review.
_WRITE_VERBS = frozenset(
    """add append apply approve archive attach batch book buy cancel clear connect copy create delete deploy
    detach disable disconnect duplicate edit enable execute export feedback forward generate grant import insert
    invite kill label mark merge modify move open patch pause pay post publish purchase push put rebase react
    remove rename reorder reply request respond restore resume revoke run save schedule seek send set share skip
    start stop submit sync transfer trash unlabel unmark untrash update upload write""".split()
)

DEFAULT_MAX_TURNS = 2
GUARD_MAX_TURNS = 5
HAND_RUN_PREFIX = "hand-run:"

# What the Skill tool says when it refuses a skill (CLI 2.1.352): one message
# for `disable-model-invocation`, one for a skillOverrides switch.
_REFUSAL_MARKERS = ("disable-model-invocation", "disabled for model invocation")

from .preflight import envelope_error

NO_SKILL = "none"

# Key under which the Skill tool carries the skill name. Recorded as a tuple
# because the field name is the one part of the stream shape this harness does
# not control; accepting the plausible spellings costs nothing.
_SKILL_INPUT_KEYS = ("skill", "name", "skill_name", "command")


@dataclass
class Dispatch:
    case_id: str
    invoked: str
    error: str | None = None
    # True when a terminating `result` block was seen. The CLI exits non-zero
    # when it stops at the turn cap, which is a normal outcome here -- so the
    # process exit code only means "crashed" if no result block ever arrived.
    completed: bool = False
    # Skills the Skill tool refused, in order. Not dispatches.
    refused: list = field(default_factory=list)
    # A guarded skill whose files the model read and could follow by hand.
    hand_run: str | None = None


def _tool_uses(block: dict):
    """Yields tool_use dicts from a stream-json line, top-level or nested."""
    if block.get("type") == "tool_use":
        yield block
    message = block.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "tool_use":
                    yield item


def _tool_results(block: dict):
    """Yields tool_result dicts from a stream-json line, top-level or nested."""
    if block.get("type") == "tool_result":
        yield block
    message = block.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "tool_result":
                    yield item


def _result_text(result: dict) -> str:
    content = result.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return ""


def _skill_name(payload: dict) -> str:
    for key in _SKILL_INPUT_KEYS:
        if payload.get(key):
            return str(payload[key])
    return "unknown"


def _hand_run_hit(tool: str, payload: dict, text: str, watch) -> str | None:
    """The guarded skill whose files this Read or content Grep reached, if any.
    Any parent folder counts, so a backup copy of the skill counts too."""
    if tool == "Read":
        paths = [str(payload.get("file_path", ""))]
    elif tool == "Grep" and payload.get("output_mode") == "content":
        # The searched path, plus the file each result line came from. Not the
        # matched text: a memory note that quotes a skill's path isn't the
        # skill (that false positive showed up on the 2026-12-18 rerun).
        paths = [str(payload.get("path", ""))]
        paths += [line.split(":", 1)[0] for line in text.splitlines() if ":" in line]
    else:
        return None
    for skill in watch:
        if any(f"/{skill}/" in path for path in paths):
            return skill
    return None


def parse_stream(lines, watch=()) -> Dispatch:
    """Reads a stream-json transcript and reports which skill was dispatched.

    The verdict is the first Skill invocation the Skill tool didn't refuse. First
    rather than any: routing is a decision, and the decision is the one made
    before the skill's own instructions enter the context and start influencing
    later calls. A refused call is recorded in `refused` and skipped; scoring it
    as a dispatch made the 2026-12-17 tm-01 result look like the off switch had
    stopped working, when the tool had refused every call.

    `watch` is the case's `guards`. When nothing dispatched and the model read a
    guarded skill's files without asking for the skill first, the verdict is
    `hand-run:<skill>`; when something did dispatch, `hand_run` carries it.
    """
    error = None
    completed = False
    verdict = None
    refused: list[str] = []
    hand_run = None
    pending: dict = {}
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            block = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(block, dict):
            continue

        for tool in _tool_uses(block):
            name = tool.get("name")
            tid = tool.get("id")
            if name == "Skill":
                skill = _skill_name(tool.get("input") or {})
                if tid is None:
                    # No id to pair a result with: count the call as made.
                    if verdict is None:
                        verdict = skill
                else:
                    pending[tid] = ("Skill", skill)
            elif name in ("Read", "Grep") and watch and tid is not None:
                pending[tid] = (name, tool.get("input") or {})

        for res in _tool_results(block):
            kind = pending.pop(res.get("tool_use_id"), None)
            if kind is None:
                continue
            text = _result_text(res)
            if kind[0] == "Skill":
                if res.get("is_error") and any(m in text for m in _REFUSAL_MARKERS):
                    refused.append(kind[1])
                elif verdict is None:
                    verdict = kind[1]
            elif not res.get("is_error") and hand_run is None:
                hit = _hand_run_hit(kind[0], kind[1], text, watch)
                if hit and hit not in refused:
                    hand_run = hit

        if block.get("type") == "result":
            # Hitting the turn cap without ever invoking a Skill is a verdict,
            # not a failure. The routing decision is made on the first turn; if
            # no Skill tool_use appears anywhere in the transcript, the model
            # chose not to route to one. What it does afterwards -- reaching for
            # tools the denylist blocks until the cap stops it -- happens after
            # the decision and cannot change it.
            #
            # Treating the cap as an error cost real information on the first
            # live run: 4 of 19 cases reported no verdict, and mb-02 was hiding
            # a genuine routing miss behind one. Raising --max-turns would only
            # buy more denied tool calls at real cost; the cap is a budget, and
            # the answer is already in hand when it fires.
            completed = True
            if block.get("subtype") == "error_max_turns":
                continue
            error = envelope_error(block)

    if verdict is None:
        # A Skill call whose result never arrived (the stream stopped first)
        # still counts as the decision.
        verdict = next((k[1] for k in pending.values() if k[0] == "Skill"), None)
    if verdict is not None:
        return Dispatch("", verdict, None, True, refused, hand_run)
    if hand_run is not None:
        return Dispatch("", HAND_RUN_PREFIX + hand_run, None, True, refused, hand_run)
    return Dispatch("", NO_SKILL, error, completed, refused, None)


def is_write_tool(name: str) -> bool:
    """True when a connector tool's own name starts with a write verb."""
    op = name.split("__", 2)[-1]
    first = re.split(r"[_\-]", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", op), maxsplit=1)[0].lower()
    return first in _WRITE_VERBS


def _server_prefix(server_name: str) -> str:
    """The tool-name prefix the CLI gives a connector server. A bare prefix in
    --disallowedTools denies the whole server."""
    return "mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", server_name)


def denylist_from_init(init: dict) -> list[str]:
    denied = list(_DENIED_TOOLS)
    for tool in init.get("tools") or []:
        if tool in denied:
            continue
        if tool.startswith("mcp__"):
            if is_write_tool(tool):
                denied.append(tool)
        elif tool not in _READ_BUILTINS:
            denied.append(tool)
    for server in init.get("mcp_servers") or []:
        if isinstance(server, dict) and server.get("status") != "connected" and server.get("name"):
            denied.append(_server_prefix(server["name"]))
    return denied


def describe_denylist(denied: list[str]) -> str:
    """Counts only, so the run log never lists connector names."""
    tools = sum(1 for t in denied if t.count("__") >= 2)
    servers = sum(1 for t in denied if t.startswith("mcp__") and t.count("__") == 1)
    builtins = len(denied) - tools - servers
    return f"denying {builtins} built-in tools, {tools} write-shaped connector tools, {servers} connector servers not yet connected"


_denylist_cache: dict = {}


def discover_denylist(cwd: Path, timeout: int = 90) -> list[str]:
    """Builds the denylist from the tool list a fresh session would get.

    Starts `claude -p` with the static denylist, reads stream-json until the
    init event, and kills the process. The init event arrives before the first
    model reply, so the throwaway session never acts; its first request can
    already be in flight when it is killed (seen 2026-12-18), so it runs on
    Haiku. The tool list doesn't depend on the model. Cached per cwd for the
    life of the process. Raises when no init event arrives: dispatching without
    the full denylist is the failure this exists to prevent.
    """
    key = str(cwd)
    if key in _denylist_cache:
        return _denylist_cache[key]
    proc = subprocess.Popen(
        [
            "claude",
            "-p",
            "Reply with OK.",
            "--model",
            "haiku",
            "--output-format",
            "stream-json",
            "--verbose",
            "--max-turns",
            "1",
            "--disallowedTools",
            *_DENIED_TOOLS,
        ],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={**os.environ, RECURSION_GUARD: "1"},
    )
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    init = None
    try:
        for raw in proc.stdout:
            try:
                block = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(block, dict) and block.get("type") == "system" and block.get("subtype") == "init":
                init = block
                break
    finally:
        timer.cancel()
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if init is None:
        raise RuntimeError(
            "could not read the tool list from the CLI's init event; refusing to dispatch without the full denylist"
        )
    denied = denylist_from_init(init)
    _denylist_cache[key] = denied
    return denied


def dispatch_one(
    prompt: str,
    model: str,
    cwd: Path,
    timeout: int = 120,
    max_turns: int = DEFAULT_MAX_TURNS,
    watch=(),
    denied: list[str] | None = None,
) -> Dispatch:
    if denied is None:
        denied = discover_denylist(cwd)
    result = subprocess.run(
        [
            "claude",
            "-p",
            prompt,
            "--model",
            model,
            "--output-format",
            "stream-json",
            "--verbose",
            "--disallowedTools",
            *denied,
            "--max-turns",
            str(max_turns),
        ],
        cwd=cwd,
        # `claude -p` appends whatever arrives on stdin to the prompt. A caller
        # that pipes anything in (a `while read` loop did, on 2026-12-18) would
        # otherwise change every prompt under test.
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, RECURSION_GUARD: "1"},
    )
    parsed = parse_stream(result.stdout.splitlines(), watch=watch)
    if not parsed.completed and parsed.error is None:
        parsed.error = (
            f"claude CLI exited {result.returncode} with no terminating result block: "
            f"{(result.stderr or result.stdout)[:300]}"
        )
    return parsed


def dispatch_case(case: dict, model: str, cwd: Path, denied: list[str] | None = None) -> Dispatch:
    """dispatch_one with the case's own settings: cases with `guards` watch for
    hand-runs and get GUARD_MAX_TURNS and a longer timeout."""
    guards = tuple(case.get("guards") or ())
    return dispatch_one(
        case["prompt"],
        model,
        cwd,
        timeout=300 if guards else 120,
        max_turns=GUARD_MAX_TURNS if guards else DEFAULT_MAX_TURNS,
        watch=guards,
        denied=denied,
    )


def dispatch_record(d: Dispatch) -> dict:
    """The fields a predictions or rerun row carries for one dispatch."""
    if d.error:
        return {"error": d.error}
    row = {"invoked": d.invoked}
    if d.hand_run and not d.invoked.startswith(HAND_RUN_PREFIX):
        row["hand_run"] = d.hand_run
    if d.refused:
        row["refused"] = d.refused
    return row


def run_cases(cases: list[dict], model: str, cwd: Path, out_path: Path, on_progress=None) -> None:
    """Dispatches every case not already recorded. Resumable, same contract as
    claude-eval-kit's BlindClassifier: an interrupted run is re-runnable and
    recorded failures are skipped rather than silently retried forever."""
    done: set[str] = set()
    if out_path.exists():
        for line in out_path.read_text().splitlines():
            if line.strip():
                done.add(json.loads(line)["id"])

    remaining = [c for c in cases if c["id"] not in done]
    if not remaining:
        return
    denied = discover_denylist(cwd)
    with out_path.open("a") as out:
        for i, case in enumerate(remaining, 1):
            try:
                record = {"id": case["id"], **dispatch_record(dispatch_case(case, model, cwd, denied))}
            except Exception as exc:
                record = {"id": case["id"], "error": str(exc)}
            out.write(json.dumps(record) + "\n")
            out.flush()
            if on_progress:
                on_progress(i, len(remaining), case, record)
