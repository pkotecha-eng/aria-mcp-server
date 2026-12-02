"""Tests for hooks/aria_hooks.py. Pure logic plus a temp state directory; no network."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

HOOKS_DIR = Path(__file__).resolve().parent.parent / "hooks"
sys.path.insert(0, str(HOOKS_DIR))

import aria_hooks as hooks  # noqa: E402

ARIA = "mcp__plugin_aria_aria-clinical-research__"
PAPER = (
    "[Paper 1]\nTitle: A\nAuthors: X\nJournal/Year: J (2020)\nAbstract: abc\n"
    "URL: https://pubmed.ncbi.nlm.nih.gov/12345678/"
)


def run(event: hooks.Event, tmp: Path, **fields: Any) -> hooks.Output:
    data: Dict[str, Any] = {"session_id": "s1", "prompt_id": "p1", **fields}
    return hooks.run(event, json.dumps(data), tmp)


def search(tmp: Path, tool: str = "search_pubmed", args: Optional[Dict[str, Any]] = None, **fields: Any) -> hooks.Output:
    return run(hooks.Event.PRE_TOOL, tmp, tool_name=ARIA + tool, tool_input=args or {"query": "x"}, **fields)


def result(tmp: Path, text: str, args: Optional[Dict[str, Any]] = None) -> hooks.Output:
    response = {"content": [{"type": "text", "text": json.dumps({"result": text})}], "structuredContent": {"result": text}}
    return run(hooks.Event.POST_TOOL, tmp, tool_name=ARIA + "search_pubmed",
               tool_input=args or {"query": "x"}, tool_response=response)


def stop(tmp: Path, message: str, **fields: Any) -> hooks.Output:
    return run(hooks.Event.STOP, tmp, last_assistant_message=message, stop_hook_active=False, **fields)


def session(tmp: Path) -> hooks.Session:
    return hooks.Session(tmp, {"session_id": "s1"})


def audits(tmp: Path) -> List[str]:
    return sorted(json.loads(p.read_text())["outcome"] for p in (tmp / "sessions" / "s1" / "audit").glob("*.json"))


# ---------------------------------------------------------------- identifiers

@pytest.mark.parametrize("text,expected", [
    ("https://pubmed.ncbi.nlm.nih.gov/12345678/", {"PMID:12345678"}),
    ("PMID: 12345678", {"PMID:12345678"}),
    ("**PMID:** 12345678", {"PMID:12345678"}),
    ("pmid 12345678", {"PMID:12345678"}),
    ("PMIDs: 12345678, 23456789 and 34567890", {"PMID:12345678", "PMID:23456789", "PMID:34567890"}),
    ("PMID: 12345678, 2020 patients", {"PMID:12345678"}),
    ("NCT01234567", {"NCT01234567"}),
    ("nct01234567", {"NCT01234567"}),
    ("NCT 01234567", {"NCT01234567"}),
    ("NCT ID: NCT01234567", {"NCT01234567"}),
    ("ISRCTN12345678", {"ISRCTN12345678"}),
    ("ISRCTN 12345678", {"ISRCTN12345678"}),
    ("ISRCTN ID: 12345678", {"ISRCTN12345678"}),
    ("ANCT01234567 and ISRCTN 2 trials", set()),
    ("no identifiers here", set()),
    ("NCT1 is malformed but is still checked", {"NCT1"}),
])
def test_extract_ids(text: str, expected: set) -> None:
    assert hooks.extract_ids(text) == expected


def test_iter_strings_decodes_nested_json_and_keeps_newlines() -> None:
    response = {"content": [{"type": "text", "text": json.dumps({"result": PAPER})}]}
    texts = list(hooks.iter_strings(response))
    assert PAPER in texts
    assert hooks.extract_ids("\n".join(texts)) == {"PMID:12345678"}


def test_iter_strings_keeps_bracketed_plain_text() -> None:
    assert list(hooks.iter_strings("[Paper 1]\nTitle: A")) == ["[Paper 1]\nTitle: A"]


def test_unverified_ids() -> None:
    assert hooks.unverified_ids("PMID: 12345678 and NCT01234567", {"PMID:12345678"}) == ["NCT01234567"]


# ---------------------------------------------------------------- PreToolUse rules

def _call(tool: str, **args: Any) -> hooks.ToolInput:
    return hooks.parse_tool_input({"tool_name": ARIA + tool, "tool_input": args})


def test_isrctn_id_search_denied_and_topic_search_allowed() -> None:
    assert hooks.deny_reason(_call("search_isrctn", query="ISRCTN12345678"))
    assert hooks.deny_reason(_call("search_isrctn", query="insomnia adolescents")) is None


def test_nct_lookup_needs_status_all() -> None:
    assert hooks.deny_reason(_call("search_clinical_trials", condition="NCT01234567"))
    assert hooks.deny_reason(_call("search_clinical_trials", condition="NCT01234567", status="RECRUITING"))
    assert hooks.deny_reason(_call("search_clinical_trials", condition="x", intervention="NCT01234567"))
    assert hooks.deny_reason(_call("search_clinical_trials", condition="NCT01234567", status="ALL")) is None
    assert hooks.deny_reason(_call("search_clinical_trials", condition="epilepsy")) is None


def test_unknown_aria_tool_is_denied(tmp_path: Path) -> None:
    out = search(tmp_path, tool="search_foo")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_bad_argument_type_denies(tmp_path: Path) -> None:
    out = search(tmp_path, tool="search_isrctn", args={"query": 5})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_non_aria_tool_name_is_a_hook_error() -> None:
    with pytest.raises(hooks.HookError):
        hooks.parse_tool_input({"tool_name": "Bash", "tool_input": {}})


# ---------------------------------------------------------------- search budget

def test_cap_reminder_and_never_allow(tmp_path: Path) -> None:
    outputs = [search(tmp_path) for _ in range(hooks.SEARCH_CAP)]
    for number, out in enumerate(outputs, 1):
        if number == hooks.REMIND_AT:
            assert f"search {number} of at most {hooks.SEARCH_CAP}" in out["hookSpecificOutput"]["additionalContext"]
        else:
            assert out is None
        assert out is None or "permissionDecision" not in out["hookSpecificOutput"]
    sixteenth = search(tmp_path)
    assert sixteenth["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "limit reached" in sixteenth["hookSpecificOutput"]["permissionDecisionReason"]


def test_denied_calls_take_no_slot(tmp_path: Path) -> None:
    for _ in range(hooks.SEARCH_CAP + 3):
        search(tmp_path, tool="search_isrctn", args={"query": "ISRCTN12345678"})
    assert not (tmp_path / "sessions" / "s1" / "searches").exists()
    assert search(tmp_path) is None


def test_failed_searches_count(tmp_path: Path) -> None:
    for _ in range(hooks.SEARCH_CAP):
        search(tmp_path)
        run(hooks.Event.POST_TOOL_FAILURE, tmp_path, tool_name=ARIA + "search_pubmed", tool_input={"query": "x"})
    assert search(tmp_path)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_claim_slot_is_atomic_under_parallel_calls(tmp_path: Path) -> None:
    with ThreadPoolExecutor(max_workers=16) as pool:
        claims = list(pool.map(lambda _: hooks._claim_slot(tmp_path / "slots", hooks.SEARCH_CAP), range(40)))
    assert sorted(c for c in claims if c is not None) == list(range(1, hooks.SEARCH_CAP + 1))
    assert claims.count(None) == 25


def test_budget_resets_on_a_new_user_prompt(tmp_path: Path) -> None:
    run(hooks.Event.PROMPT, tmp_path, prompt="first")
    for _ in range(hooks.SEARCH_CAP):
        search(tmp_path)
    assert search(tmp_path)["hookSpecificOutput"]["permissionDecision"] == "deny"
    run(hooks.Event.PROMPT, tmp_path, prompt="second", prompt_id="p2")
    assert search(tmp_path, prompt_id="p2") is None


def test_system_notice_does_not_reset_budget_or_allow_ids(tmp_path: Path) -> None:
    run(hooks.Event.PROMPT, tmp_path, prompt="check NCT01234567")
    search(tmp_path)
    notice = '<agent-message from="a">\nreport NCT77777777\n</agent-message>'
    assert run(hooks.Event.PROMPT, tmp_path, prompt=notice, prompt_id="p2") is None
    search(tmp_path, prompt_id="p2")
    assert (tmp_path / "sessions" / "s1" / "searches" / "p1" / "2").exists()
    assert not (tmp_path / "sessions" / "s1" / "searches" / "p2").exists()
    assert session(tmp_path).allowed_ids() == {"NCT01234567"}


@pytest.mark.parametrize("tag", hooks.SYSTEM_TAGS)
def test_each_system_tag_is_ignored_anywhere_in_a_prompt(tmp_path: Path, tag: str) -> None:
    run(hooks.Event.PROMPT, tmp_path, prompt=f"typed text NCT01234567 {tag} x>")
    assert session(tmp_path).allowed_ids() == set()
    assert not (tmp_path / "sessions" / "s1" / "budget_prompt").exists()


# ---------------------------------------------------------------- PostToolUse

def _notes(out: hooks.Output) -> str:
    return out["hookSpecificOutput"]["additionalContext"] if out else ""


def test_post_tool_records_ids_and_reminds_on_cut_field(tmp_path: Path) -> None:
    out = result(tmp_path, PAPER.replace("abc", "abc..."))
    assert "cut" in _notes(out)
    assert session(tmp_path).allowed_ids() == {"PMID:12345678"}


def test_clean_result_has_no_reminder(tmp_path: Path) -> None:
    assert result(tmp_path, PAPER) is None


def test_duplicate_structured_content_is_counted_once(tmp_path: Path) -> None:
    assert "cut off" not in _notes(result(tmp_path, PAPER, {"query": "x", "max_results": 2}))


def test_result_count_equal_to_max_results_is_flagged(tmp_path: Path) -> None:
    two = PAPER + "\n\n" + PAPER.replace("[Paper 1]", "[Paper 2]")
    assert "may be cut off" in _notes(result(tmp_path, two, {"query": "x", "max_results": 2}))


def test_default_max_results_applies_when_omitted(tmp_path: Path) -> None:
    five = "\n\n".join(PAPER.replace("[Paper 1]", f"[Paper {i}]") for i in range(1, 6))
    assert "may be cut off" in _notes(result(tmp_path, five))


def test_empty_result_reminder(tmp_path: Path) -> None:
    assert "Reformulate" in _notes(result(tmp_path, "No papers found."))


def test_unrecognized_output_is_never_treated_as_clean(tmp_path: Path) -> None:
    assert "not in a recognized format" in _notes(result(tmp_path, "Something unexpected"))


def test_na_exclusion_and_dropped_note(tmp_path: Path) -> None:
    trial = "[Trial 1]\nNCT ID: NCT01234567\nExclusion Criteria: N/A\nURL: u"
    assert "not available" in _notes(result(tmp_path, trial))
    dropped = PAPER + "\n\nNote: 1 PubMed record(s) could not be parsed and were omitted; this list may be incomplete."
    assert "omitted" in _notes(result(tmp_path, dropped))


def test_failure_records_no_ids_and_arms(tmp_path: Path) -> None:
    out = run(hooks.Event.POST_TOOL_FAILURE, tmp_path, tool_name=ARIA + "search_pubmed",
              tool_input={"query": "PMID: 99999999"})
    assert "failed" in _notes(out)
    assert session(tmp_path).allowed_ids() == set() and session(tmp_path).armed


def test_unknown_tool_output_is_not_trusted(tmp_path: Path) -> None:
    with pytest.raises(hooks.HookError):
        run(hooks.Event.POST_TOOL, tmp_path, tool_name=ARIA + "search_foo", tool_input={}, tool_response="x")


def test_missing_tool_response_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(hooks.HookError):
        run(hooks.Event.POST_TOOL, tmp_path, tool_name=ARIA + "search_pubmed", tool_input={})


# ---------------------------------------------------------------- Stop checks

def test_unarmed_session_is_untouched(tmp_path: Path) -> None:
    assert stop(tmp_path, "PMID: 99999999 NCT01234567") is None
    assert not (tmp_path / "sessions" / "s1" / "audit").exists()


def test_seen_id_passes_and_is_audited(tmp_path: Path) -> None:
    search(tmp_path)
    result(tmp_path, PAPER)
    assert stop(tmp_path, "See PMID: 12345678.") is None
    assert audits(tmp_path) == ["passed"]


def test_unseen_id_blocks_twice_then_warns_as_unverified(tmp_path: Path) -> None:
    search(tmp_path)
    first = stop(tmp_path, "PMID: 99999999")
    second = stop(tmp_path, "PMID: 99999999")
    third = stop(tmp_path, "PMID: 99999999")
    assert first["decision"] == second["decision"] == "block" and "PMID:99999999" in first["reason"]
    assert "decision" not in third and "PMID:99999999" in third["systemMessage"]
    assert audits(tmp_path) == ["blocked", "blocked", "unverified"]


def test_each_prompt_gets_its_own_stop_blocks(tmp_path: Path) -> None:
    search(tmp_path)
    for _ in range(3):
        stop(tmp_path, "PMID: 99999999")
    assert stop(tmp_path, "PMID: 99999999", prompt_id="p2")["decision"] == "block"


def test_user_supplied_id_is_allowed(tmp_path: Path) -> None:
    run(hooks.Event.PROMPT, tmp_path, prompt="Is NCT01234567 real?")
    search(tmp_path)
    assert stop(tmp_path, "ARIA couldn't confirm NCT01234567.") is None


def test_model_written_id_cannot_become_user_supplied(tmp_path: Path) -> None:
    run(hooks.Event.AUTHORED, tmp_path, tool_name="Agent", tool_input={"prompt": "note NCT55555555"})
    run(hooks.Event.PROMPT, tmp_path, prompt="please check NCT55555555")
    search(tmp_path)
    assert stop(tmp_path, "NCT55555555 is confirmed")["decision"] == "block"


def test_id_the_user_wrote_first_stays_allowed_after_model_repeats_it(tmp_path: Path) -> None:
    run(hooks.Event.PROMPT, tmp_path, prompt="check NCT01234567")
    run(hooks.Event.AUTHORED, tmp_path, tool_name="Agent", tool_input={"prompt": "look up NCT01234567"})
    search(tmp_path)
    assert stop(tmp_path, "NCT01234567 could not be confirmed") is None


def test_final_message_ids_are_recorded_as_model_written(tmp_path: Path) -> None:
    stop(tmp_path, "background says NCT66666666")
    run(hooks.Event.PROMPT, tmp_path, prompt="what about NCT66666666?", prompt_id="p2")
    assert session(tmp_path).allowed_ids() == set()


def test_subagent_stop_without_message_is_skipped_not_passed(tmp_path: Path) -> None:
    search(tmp_path)
    assert run(hooks.Event.STOP, tmp_path, agent_id="agent1", stop_hook_active=False) is None
    assert audits(tmp_path) == ["unverified"]


def test_subagent_message_is_checked(tmp_path: Path) -> None:
    search(tmp_path)
    out = stop(tmp_path, "NCT01234567", agent_id="agent1")
    assert out["decision"] == "block"


def test_corrupt_state_blocks_then_warns(tmp_path: Path) -> None:
    search(tmp_path)
    ids = tmp_path / "sessions" / "s1" / "ids"
    ids.mkdir(parents=True)
    (ids / "bad.json").write_text("not json")
    assert stop(tmp_path, "no ids at all")["decision"] == "block"
    assert stop(tmp_path, "no ids at all")["decision"] == "block"
    assert "decision" not in stop(tmp_path, "no ids at all")
    assert audits(tmp_path) == ["blocked", "blocked", "unverified"]


@pytest.mark.parametrize("record", [
    '{"source": "tool"}',
    '{"source": "tool", "ids": ["NCT1"], "extra": 1}',
    '{"source": "other", "ids": []}',
    '{"source": "tool", "ids": ["not an id"]}',
    "[]",
])
def test_id_records_are_strict(record: str) -> None:
    with pytest.raises(hooks.HookError):
        hooks.parse_id_record(record)


def test_missing_message_on_main_stop_is_an_error_path(tmp_path: Path) -> None:
    search(tmp_path)
    assert run(hooks.Event.STOP, tmp_path, stop_hook_active=False)["decision"] == "block"


def test_stop_fallback_on_unreadable_input(tmp_path: Path) -> None:
    assert "systemMessage" in hooks.run(hooks.Event.STOP, "not json", tmp_path)
    err = OSError("disk")
    assert hooks.stop_fallback({"stop_hook_active": False}, err)["decision"] == "block"
    assert "systemMessage" in hooks.stop_fallback({"stop_hook_active": True}, err)
    assert "systemMessage" in hooks.stop_fallback({}, err)


# ---------------------------------------------------------------- failure paths

def test_pre_tool_errors_deny_the_search(tmp_path: Path) -> None:
    for fields in (
        {"session_id": "../escape"},
        {"prompt_id": "a/b"},
        {"tool_input": "not an object"},
    ):
        data = {"session_id": "s1", "prompt_id": "p1", "tool_name": ARIA + "search_pubmed",
                "tool_input": {"query": "x"}, **fields}
        out = hooks.run(hooks.Event.PRE_TOOL, json.dumps(data), tmp_path)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", fields
    assert not (tmp_path.parent / "escape").exists()


def test_relative_data_dir_is_rejected() -> None:
    out = hooks.run(hooks.Event.PRE_TOOL, json.dumps(
        {"session_id": "s", "prompt_id": "p", "tool_name": ARIA + "search_pubmed", "tool_input": {"query": "x"}}),
        Path("relative"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_prompt_hook_never_blocks_on_error(tmp_path: Path) -> None:
    with pytest.raises(hooks.HookError):
        hooks.run(hooks.Event.PROMPT, "{}", tmp_path)


# ---------------------------------------------------------------- skill and slash command

def test_skill_invocation_arms_the_session(tmp_path: Path) -> None:
    run(hooks.Event.SKILL, tmp_path, tool_name="Skill", tool_input={"skill": "other"})
    assert not session(tmp_path).armed
    run(hooks.Event.SKILL, tmp_path, tool_name="Skill", tool_input={"skill": "aria:aria-clinical-research"})
    assert session(tmp_path).armed


def test_expansion_arms_and_records_typed_arguments(tmp_path: Path) -> None:
    run(hooks.Event.EXPANSION, tmp_path, command_name="aria:aria-clinical-research", command_args="NCT01234567")
    assert session(tmp_path).armed and session(tmp_path).allowed_ids() == {"NCT01234567"}


def test_expansion_ignores_ids_the_model_wrote_first(tmp_path: Path) -> None:
    run(hooks.Event.AUTHORED, tmp_path, tool_name="SendMessage", tool_input={"message": "NCT01234567"})
    run(hooks.Event.EXPANSION, tmp_path, command_name="x", command_args="NCT01234567")
    assert session(tmp_path).allowed_ids() == set()


# ---------------------------------------------------------------- command line and hooks.json

def test_command_line_round_trip(tmp_path: Path) -> None:
    data = {"session_id": "s1", "prompt_id": "p1", "tool_name": ARIA + "search_foo", "tool_input": {}}
    done = subprocess.run([sys.executable, str(HOOKS_DIR / "aria_hooks.py"), "pre-tool", "--data-dir", str(tmp_path)],
                          input=json.dumps(data), capture_output=True, text=True)
    assert done.returncode == 0
    assert json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_hooks_json_matches_the_code() -> None:
    config = json.loads((HOOKS_DIR / "hooks.json").read_text())["hooks"]
    events = {e.value for e in hooks.Event}
    aria_matcher = ""
    for groups in config.values():
        for group in groups:
            for handler in group["hooks"]:
                assert handler["command"] == "python3" and handler["timeout"] <= 30
                assert handler["args"][1] in events
                assert handler["args"][2:] == ["--data-dir", "${CLAUDE_PLUGIN_DATA}"]
    pre = config["PreToolUse"]
    aria_matcher = pre[0]["matcher"]
    assert pre[0]["hooks"][0]["onFailure"] == "block"
    for name in ("mcp__plugin_aria_aria-clinical-research__search_pubmed", "mcp__aria-clinical-research__search_isrctn"):
        assert re.search(aria_matcher, name)
    assert not re.search(aria_matcher, "mcp__other__search_pubmed")
    authored = re.compile(pre[1]["matcher"])
    assert all(authored.search(n) for n in ("Agent", "SendMessage", "SubagentHandback", "ScheduleWakeup", "CronCreate"))
    assert not authored.search("AgentX")
    assert config["Stop"][0]["hooks"][0]["args"][1] == "stop" == config["SubagentStop"][0]["hooks"][0]["args"][1]
