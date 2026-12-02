"""Claude Code hooks for the ARIA plugin: enforce parts of the aria-clinical-research skill.

Usage: python3 aria_hooks.py <event> --data-dir DIR   (hook JSON on stdin)

Stdlib only, Python 3.9+ (see DECISIONS.md). Decisions are returned as JSON with exit code 0.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set

REMIND_AT = 8
SEARCH_CAP = 15
MAX_STOP_BLOCKS = 2
DEFAULT_MAX_RESULTS = 5
DEFAULT_STATUS = "RECRUITING"
SKILL_NAMES = frozenset({"aria-clinical-research", "aria:aria-clinical-research"})
# Tags on prompts that Claude Code submits itself.
SYSTEM_TAGS = ("<task-notification", "<agent-message")

Output = Optional[Dict[str, Any]]


class HookError(ValueError):
    """Hook input or stored state is invalid."""


class Event(str, Enum):
    PRE_TOOL = "pre-tool"
    POST_TOOL = "post-tool"
    POST_TOOL_FAILURE = "post-tool-failure"
    SKILL = "skill"
    PROMPT = "prompt"
    EXPANSION = "expansion"
    AUTHORED = "authored"  # PreToolUse on tools that carry model text to a later prompt
    STOP = "stop"  # Stop and SubagentStop


class AriaTool(str, Enum):
    PUBMED = "search_pubmed"
    CLINICAL_TRIALS = "search_clinical_trials"
    ISRCTN = "search_isrctn"


class IdSource(str, Enum):
    TOOL = "tool"
    PROMPT = "prompt"
    MODEL = "model"  # written by Claude; never makes an ID allowed


class Outcome(str, Enum):
    PASSED = "passed"
    BLOCKED = "blocked"
    UNVERIFIED = "unverified"


# ---------------------------------------------------------------- identifiers (pure)

_PMID_URL = re.compile(r"(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)/(\d+)", re.IGNORECASE)
_PMID_LABEL = re.compile(r"\bPMIDs?(?![A-Za-z])[\s:#*_`|\[\]()]*(\d+)", re.IGNORECASE)
# Further items in "PMIDs: 1..., 2...". Needs 5+ digits so a following year is not read as a PMID.
_PMID_NEXT = re.compile(
    r"(?:\s|[*_`\[\]])*(?:(?:,|;|&|and\b)(?:\s|[*_`\[\]])*)+(\d{5,})\b", re.IGNORECASE
)
_NCT = re.compile(r"(?<![A-Za-z0-9])NCT(?:(\d+)|[\s:#-]+(\d{8})(?!\d))", re.IGNORECASE)
_ISRCTN = re.compile(
    r"(?<![A-Za-z0-9])ISRCTN(?:(\d+)|(?:\s*ID)?[\s:#*_`|]+(\d{6,}))", re.IGNORECASE
)
_CANONICAL_ID = re.compile(r"PMID:\d+|NCT\d+|ISRCTN\d+")


def extract_ids(text: str) -> Set[str]:
    """IDs in text as 'PMID:<digits>', 'NCT<digits>' or 'ISRCTN<digits>'.

    Digit counts are mostly not assumed, so a malformed (invented) ID is still checked.
    """
    found = {f"PMID:{m}" for m in _PMID_URL.findall(text)}
    for first in _PMID_LABEL.finditer(text):
        found.add(f"PMID:{first.group(1)}")
        more = _PMID_NEXT.match(text, first.end())
        while more:
            found.add(f"PMID:{more.group(1)}")
            more = _PMID_NEXT.match(text, more.end())
    found.update(f"NCT{a or b}" for a, b in _NCT.findall(text))
    found.update(f"ISRCTN{a or b}" for a, b in _ISRCTN.findall(text))
    return found


def iter_strings(value: Any) -> Iterator[str]:
    """Every string in a tool response, decoding strings that are themselves JSON.

    The MCP response shape is undocumented, so no particular shape is assumed.
    """
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(value)
            except ValueError:
                yield value  # e.g. "[Paper 1]..." is plain text, not JSON
            else:
                yield from iter_strings(decoded)
        else:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from iter_strings(item)


def unverified_ids(message: str, allowed: Set[str]) -> List[str]:
    return sorted(extract_ids(message) - allowed)


# ---------------------------------------------------------------- hook input parsing

def _require_str(data: Dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise HookError(f"hook input field {key!r} must be a string, got {type(value).__name__}")
    return value


def _require_dict(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise HookError(f"hook input field {key!r} must be an object, got {type(value).__name__}")
    return value


def _path_part(data: Dict[str, Any], key: str) -> str:
    """An identifier that is safe to use as a directory name."""
    value = _require_str(data, key)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise HookError(f"hook input field {key!r} is not a safe identifier: {value!r}")
    return value


@dataclass(frozen=True)
class ToolInput:
    """An ARIA tool event. `tool` is None for an unknown name under the ARIA prefix."""

    raw_name: str
    tool: Optional[AriaTool]
    args: Dict[str, Any]


def parse_tool_input(data: Dict[str, Any]) -> ToolInput:
    raw = _require_str(data, "tool_name")
    match = re.fullmatch(r"mcp__(?:plugin_aria_)?aria-clinical-research__(.*)", raw)
    if match is None:
        raise HookError(f"not an ARIA tool name: {raw!r}")
    known = {t.value: t for t in AriaTool}
    return ToolInput(raw_name=raw, tool=known.get(match.group(1)), args=_require_dict(data, "tool_input"))


def _str_arg(args: Dict[str, Any], key: str, default: Optional[str] = None) -> str:
    value = args.get(key, default)
    if not isinstance(value, str):
        raise HookError(f"tool argument {key!r} must be a string")
    return value


# ---------------------------------------------------------------- state

@dataclass(frozen=True)
class IdRecord:
    source: IdSource
    ids: List[str]


def parse_id_record(raw: str) -> IdRecord:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"source", "ids"}:
            raise HookError("ID record must have exactly the keys 'source' and 'ids'")
        source = IdSource(data["source"])
        ids = data["ids"]
    except ValueError as exc:
        raise HookError(f"corrupt ID record: {exc}") from exc
    if not isinstance(ids, list) or not all(
        isinstance(i, str) and _CANONICAL_ID.fullmatch(i) for i in ids
    ):
        raise HookError("corrupt ID record: 'ids' must be a list of identifiers")
    return IdRecord(source=source, ids=ids)


def _write_json(directory: Path, payload: Dict[str, Any]) -> None:
    """One new file per event, renamed into place, so parallel hooks never clash."""
    directory.mkdir(parents=True, exist_ok=True)
    name = uuid.uuid4().hex
    tmp = directory / f"{name}.tmp"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, directory / f"{name}.json")


def _claim_slot(directory: Path, limit: int) -> Optional[int]:
    """Atomically claim the next numbered slot (1..limit); None when all are taken."""
    directory.mkdir(parents=True, exist_ok=True)
    for number in range(1, limit + 1):
        try:
            os.close(os.open(directory / str(number), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        return number
    return None


class Session:
    def __init__(self, data_dir: Path, data: Dict[str, Any]) -> None:
        self.root = data_dir / "sessions" / _path_part(data, "session_id")

    @property
    def armed(self) -> bool:
        """True once ARIA is in use. Raises OSError if that cannot be determined."""
        try:
            (self.root / "armed").stat()
        except FileNotFoundError:
            return False
        return True

    def arm(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "armed").touch()

    def start_budget(self, prompt_id: str) -> None:
        """Remember the user's latest prompt; searches are counted against it."""
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f"{uuid.uuid4().hex}.tmp"
        tmp.write_text(prompt_id, encoding="utf-8")
        os.replace(tmp, self.root / "budget_prompt")

    def budget_key(self, fallback: str) -> str:
        try:
            value = (self.root / "budget_prompt").read_text(encoding="utf-8")
        except FileNotFoundError:
            return fallback
        return _path_part({"budget_prompt": value}, "budget_prompt")

    def record_ids(self, source: IdSource, ids: Set[str]) -> None:
        if ids:
            _write_json(self.root / "ids", {"source": source.value, "ids": sorted(ids)})

    def allowed_ids(self) -> Set[str]:
        records = self._id_records()
        return {i for r in records if r.source is not IdSource.MODEL for i in r.ids}

    def model_ids(self) -> Set[str]:
        return {i for r in self._id_records() if r.source is IdSource.MODEL for i in r.ids}

    def _id_records(self) -> List[IdRecord]:
        records: List[IdRecord] = []
        directory = self.root / "ids"
        if directory.exists():
            for path in directory.iterdir():
                if path.suffix == ".json":
                    records.append(parse_id_record(path.read_text(encoding="utf-8")))
        return records

    def audit(self, outcome: Outcome, ids: List[str], detail: str, agent: str) -> None:
        _write_json(
            self.root / "audit",
            {"outcome": outcome.value, "unverified_ids": ids, "detail": detail, "agent": agent},
        )


# ---------------------------------------------------------------- PreToolUse

def deny_reason(call: ToolInput) -> Optional[str]:
    """Rule checks that need no state. The search cap is applied separately."""
    if call.tool is None:
        return f"Unknown ARIA tool {call.raw_name!r}. Use only: {', '.join(t.value for t in AriaTool)}."
    if call.tool is AriaTool.ISRCTN:
        if any(i.startswith("ISRCTN") for i in extract_ids(_str_arg(call.args, "query"))):
            return (
                "search_isrctn cannot search by ISRCTN ID; it returns nothing. Search by topic "
                "keyword and match the ID against the results. If it is not there, say ARIA "
                "couldn't confirm it."
            )
    if call.tool is AriaTool.CLINICAL_TRIALS:
        text = f"{_str_arg(call.args, 'condition')} {_str_arg(call.args, 'intervention', '')}"
        has_nct = any(i.startswith("NCT") for i in extract_ids(text))
        if has_nct and _str_arg(call.args, "status", DEFAULT_STATUS) != "ALL":
            return (
                "An NCT ID lookup needs status=ALL; the default RECRUITING hides other trials. "
                "Pass the NCT ID as condition with status=ALL, and accept only an exact "
                "'NCT ID:' match."
            )
    return None


def _deny(reason: str) -> Output:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}


def on_pre_tool(data: Dict[str, Any], data_dir: Path) -> Output:
    call = parse_tool_input(data)
    session = Session(data_dir, data)
    # Arm here, not only after the call: if PostToolUse fails, the final ID check still runs.
    session.arm()
    reason = deny_reason(call)
    if reason:
        return _deny(reason)
    budget = session.budget_key(_path_part(data, "prompt_id"))
    number = _claim_slot(session.root / "searches" / budget, SEARCH_CAP)
    if number is None:
        return _deny(
            f"ARIA search limit reached ({SEARCH_CAP} for this prompt). Do not search again. "
            "Answer with what you have and list what you did not search."
        )
    # Never return permissionDecision "allow": that would skip the user's permission prompt.
    if number == REMIND_AT:
        return _context("PreToolUse", [
            f"This is ARIA search {number} of at most {SEARCH_CAP} for this prompt. Start "
            "wrapping up; go further only for ID checks, retries or reformulations. Say what "
            "you did not search."
        ])
    return None


# ---------------------------------------------------------------- PostToolUse

_RECORD_HEADER = re.compile(r"^\[(?:Paper|Trial|ISRCTN Trial) \d+\]$", re.MULTILINE)
_EMPTY_MESSAGES = (
    "No papers found.",
    "No clinical trials found matching those criteria.",
    "No ISRCTN trials found matching those criteria.",
)
# A cut field is "..." directly before the next field label (some values span several lines).
_CUT_FIELD = re.compile(
    r"\.\.\.\n(?=(?:URL|Primary Outcome|Secondary Outcomes|Inclusion Criteria|"
    r"Exclusion Criteria|Sponsor): )"
)
_NA_EXCLUSION = re.compile(r"^Exclusion Criteria: N/A$", re.MULTILINE)


def result_reminders(texts: List[str], max_results: int) -> List[str]:
    # The same result can appear twice in a response (text and structured content).
    results = [
        t for t in dict.fromkeys(s.strip() for s in texts)
        if _RECORD_HEADER.search(t) or t.startswith(_EMPTY_MESSAGES)
    ]
    if not results:
        return [
            "ARIA output was not in a recognized format. Treat the result as unverified, not "
            "as complete or clean."
        ]
    body = "\n\n".join(results)
    count = len(_RECORD_HEADER.findall(body))
    notes: List[str] = []
    if count == 0:
        notes.append(
            "Empty result. Reformulate at least twice before concluding anything; one empty "
            "query does not show that nothing exists."
        )
    elif count >= max_results:
        notes.append(
            f"{count} results returned with max_results={max_results}: the list may be cut off. "
            "Say it may be incomplete."
        )
    if _CUT_FIELD.search(body):
        notes.append("A field ends in '...', so it is cut. Say so, do not complete it, and give the URL.")
    if _NA_EXCLUSION.search(body):
        notes.append(
            "'Exclusion Criteria: N/A' means not available, never 'no exclusions'. Give the URL."
        )
    if "could not be parsed and were omitted" in body:
        notes.append("Some records were omitted as unparseable. Say the list may be incomplete.")
    return notes


def _context(event_name: str, notes: List[str]) -> Output:
    if not notes:
        return None
    return {"hookSpecificOutput": {
        "hookEventName": event_name,
        "additionalContext": "ARIA reminder: " + " ".join(notes),
    }}


def on_post_tool(data: Dict[str, Any], data_dir: Path) -> Output:
    call = parse_tool_input(data)
    session = Session(data_dir, data)
    session.arm()
    if call.tool is None:
        raise HookError(f"unknown ARIA tool ran: {call.raw_name!r}; its output is not trusted")
    if "tool_response" not in data:
        raise HookError("hook input has no 'tool_response'")
    texts = list(iter_strings(data["tool_response"]))
    session.record_ids(IdSource.TOOL, {i for text in texts for i in extract_ids(text)})
    max_results = call.args.get("max_results", DEFAULT_MAX_RESULTS)
    if not isinstance(max_results, int):
        raise HookError("tool argument 'max_results' must be an integer")
    return _context("PostToolUse", result_reminders(texts, max_results))


def on_post_tool_failure(data: Dict[str, Any], data_dir: Path) -> Output:
    parse_tool_input(data)
    Session(data_dir, data).arm()
    # No IDs are recorded: error text can echo the query.
    return _context("PostToolUseFailure", [
        "This ARIA call failed. Retry once. If it fails again, report the source as "
        "unavailable; a failed call is not an empty result."
    ])


# ---------------------------------------------------------------- activation and prompts

def on_skill(data: Dict[str, Any], data_dir: Path) -> Output:
    if _require_dict(data, "tool_input").get("skill") in SKILL_NAMES:
        Session(data_dir, data).arm()
    return None


def is_system_notice(prompt: str) -> bool:
    """True for text Claude Code submits itself, such as a background task's result.

    No input field marks these, so the text is all there is. The tag is matched anywhere and
    the whole prompt is rejected: stripping the block is unsafe, because the model-written
    result inside it could contain a fake closing tag.
    """
    return any(tag in prompt for tag in SYSTEM_TAGS)


def on_authored(data: Dict[str, Any], data_dir: Path) -> Output:
    texts = iter_strings(_require_dict(data, "tool_input"))
    Session(data_dir, data).record_ids(IdSource.MODEL, {i for t in texts for i in extract_ids(t)})
    return None


def on_prompt(data: Dict[str, Any], data_dir: Path) -> Output:
    prompt = _require_str(data, "prompt")
    if is_system_notice(prompt):
        return None  # not typed by the user: no allowed IDs, no new search budget
    session = Session(data_dir, data)
    session.start_budget(_path_part(data, "prompt_id"))
    session.record_ids(IdSource.PROMPT, extract_ids(prompt) - session.model_ids())
    return None


def on_expansion(data: Dict[str, Any], data_dir: Path) -> Output:
    session = Session(data_dir, data)
    if _require_str(data, "command_name") in SKILL_NAMES:
        session.arm()
    # Record what the user typed, not the expanded command text, which the user did not write.
    args = data.get("command_args", "")
    if not isinstance(args, str):
        raise HookError("hook input field 'command_args' must be a string")
    session.record_ids(IdSource.PROMPT, extract_ids(args) - session.model_ids())
    return None


# ---------------------------------------------------------------- Stop / SubagentStop

def _block(reason: str) -> Output:
    return {"decision": "block", "reason": reason}


def _check_answer(data: Dict[str, Any], session: Session) -> List[str]:
    return unverified_ids(_require_str(data, "last_assistant_message"), session.allowed_ids())


def on_stop(data: Dict[str, Any], data_dir: Path) -> Output:
    session = Session(data_dir, data)
    message = data.get("last_assistant_message")
    if isinstance(message, str):
        session.record_ids(IdSource.MODEL, extract_ids(message))
    if not session.armed:
        return None
    agent = _path_part(data, "agent_id") if "agent_id" in data else "main"
    if "agent_id" in data and "last_assistant_message" not in data:
        # Nothing to check here. Never logged as passed; the main answer is still checked.
        session.audit(Outcome.UNVERIFIED, [], "SubagentStop had no message", agent)
        return None
    problem = ""
    ids: List[str] = []
    try:
        ids = _check_answer(data, session)
    except (HookError, OSError) as exc:
        problem = str(exc)
    if not ids and not problem:
        session.audit(Outcome.PASSED, [], "", agent)
        return None
    attempts = session.root / "stop_blocks" / _path_part(data, "prompt_id") / agent
    if _claim_slot(attempts, MAX_STOP_BLOCKS) is not None:
        session.audit(Outcome.BLOCKED, ids, problem, agent)
        if problem:
            return _block(
                f"ARIA could not verify the identifiers in your answer ({problem}). Do not "
                "present any PMID, NCT ID or ISRCTN ID as verified; remove them and say "
                "verification failed."
            )
        return _block(
            "These identifiers are not in any ARIA result from this session or in the user's "
            f"prompts: {', '.join(ids)}. Remove them and the claims that depend on them, or "
            "find them with an ARIA search. Do not alter or reformat an ID to get past this check."
        )
    session.audit(Outcome.UNVERIFIED, ids, problem, agent)
    what = f"could not run ({problem})" if problem else f"found unverified IDs: {', '.join(ids)}"
    return {"systemMessage": f"ARIA ID check {what}. Treat the identifiers in the answer as unverified."}


def stop_fallback(data: Dict[str, Any], error: Exception) -> Output:
    """Used when state cannot be read or written, so blocks cannot be counted."""
    message = f"ARIA ID check could not run ({type(error).__name__}: {error})."
    if data.get("stop_hook_active") is False:
        return _block(
            message + " Do not present any PMID, NCT ID or ISRCTN ID as verified; say "
            "verification failed."
        )
    # Already continuing after a block, or unknown: warn instead of risking a loop.
    return {"systemMessage": message + " Treat the identifiers in the answer as unverified."}


# ---------------------------------------------------------------- entry point

HANDLERS = {
    Event.PRE_TOOL: on_pre_tool,
    Event.POST_TOOL: on_post_tool,
    Event.POST_TOOL_FAILURE: on_post_tool_failure,
    Event.SKILL: on_skill,
    Event.PROMPT: on_prompt,
    Event.EXPANSION: on_expansion,
    Event.AUTHORED: on_authored,
    Event.STOP: on_stop,
}


def run(event: Event, raw: str, data_dir: Path) -> Output:
    data: Dict[str, Any] = {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise HookError("hook input must be a JSON object")
        data = parsed
        if not data_dir.is_absolute():
            raise HookError(f"data directory must be an absolute path, got {str(data_dir)!r}")
        return HANDLERS[event](data, data_dir)
    # Deliberately broad: a crash would exit 1, which lets the action through.
    except Exception as exc:
        if event is Event.PRE_TOOL:
            return _deny(f"ARIA hook error, search blocked ({type(exc).__name__}: {exc})")
        if event is Event.STOP:
            return stop_fallback(data, exc)
        raise  # other events cannot block; a missing ledger entry makes the Stop check block


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ARIA plugin hooks")
    parser.add_argument("event", choices=[e.value for e in Event])
    parser.add_argument("--data-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    output = run(Event(args.event), sys.stdin.read(), args.data_dir)
    if output is not None:
        print(json.dumps(output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
