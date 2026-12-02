# Decisions

## Plugin hooks (2026-11-30)

These hooks enforce part of the `aria-clinical-research` skill in the Claude Code plugin.

### 1. Stdlib-only Python, run with `python3`

**Decision:** The hooks use only the standard library, target Python 3.9+, and are launched with `python3`.

**Why:** `Stop` fails open if its hook can't start. With `uv run --script` and Pydantic, startup also depends on preparing an environment, which can fail on a first run offline, after a cache clear or during a slow download. Stdlib-only code removes that step.

**Tradeoffs:**
- `python3` on `PATH` becomes a new requirement. The server itself needs only `uv`.
- `Stop` still fails open if `python3` can't start or the hook times out. `PreToolUse` sets `onFailure: "block"` (Claude Code 2.1.295+), so a missing `python3` should also deny searches. Answers given without a search would go unchecked.
- This is an exception, for `hooks/` only, to the author's Pydantic v2 convention. Frozen dataclasses, enums and explicit parsers validate hook input and state instead. State files reject unknown keys; hook input ignores unused fields.

### 2. Search budget: remind at 8, cap at 15

**Decision:** Claude gets a reminder at the 8th ARIA search. At most 15 searches are allowed per user prompt, and the 16th is denied. Failed calls and retries count; calls denied by a hook don't.

**Why:** The skill said to stop at "roughly 8-10" calls, with no recorded rationale. Treating that as a hard limit would leave little room for NCT ID checks (one call each), retries and the reformulations required before saying "insufficient data". The reminder encourages wrapping up, and the cap stops runaway searching. `SKILL.md` wording was changed to match.

**Status:** Both numbers are judgment calls and **have not been measured**. Revisit after evals.

**What to check:** per-run ARIA call counts in `calls.json` (the summary reports only the mean), especially runs above 8 or near 15, and whether the extra calls changed the result. The eval harness loads the skill without the plugin, so it shows how many calls the agent makes with no cap, not how the hooks behave.

### 3. IDs from user prompts are allowed

**Decision:** The final-answer ID check accepts any PMID, NCT ID or ISRCTN ID that appears in successful ARIA output or in a user prompt from the session, including pasted text. There is no check on how the answer words it.

**Why:** The skill requires answers such as "ARIA couldn't confirm `<ID>`", so blocking every unseen ID would block correct answers. An earlier design allowed a user's ID only on a line saying it was unconfirmed. It was dropped by choice: matching on wording can be bypassed and can block correct answers.

**Tradeoff:** An answer can present a user's ID as a confirmed finding, even if it doesn't exist, and the hook won't catch it. This is looser than the skill, whose rule still applies as guidance.

**Exceptions:** prompts Claude Code writes itself, and IDs Claude wrote before you did. See section 5.

### 4. No methods-note gate

**Decision:** No hook checks that the final answer has a methods note, or that the note reports failed or capped calls. This option was considered and not chosen.

**Why:** Code can't reliably judge a free-text note. A gate would rely on wording matches, so it could block accurate notes phrased differently and pass notes that contain the expected words but misreport the searches.

**What covers it instead:** The skill still requires the note. Hooks remind Claude about failed, empty, capped and truncated results, but reminders don't enforce anything. The evals' gap-honesty judge covers only the criteria written for each case; it isn't a general methods-note check.

### 5. Prompts that Claude Code writes itself

**Found in testing (2026-11-30):** When a background subagent finishes, its report is submitted back as a prompt, so `UserPromptSubmit` fired for it. It had the same fields as a typed prompt, and a new `prompt_id`. Two formats were seen: `<task-notification>` (headless) and `<agent-message>` (interactive, a `SubagentHandback`). With the first version of the hooks, an ID Claude wrote was saved as one you supplied, and the notice also reset the 15-search cap.

**Decision:** Two layers, with no dependence on the transcript.
1. Prompts containing `<task-notification` or `<agent-message` are ignored: no allowed IDs and no new search budget.
2. Authorship tracking: IDs Claude writes in `Agent`, `SendMessage`, `SubagentHandback`, `ScheduleWakeup` and `CronCreate` inputs, and in its final messages, are recorded as model-written. A later prompt can't make them allowed, whatever its format.

**Costs:** If Claude wrote an ID before you did, typing it later won't allow it. A prompt of yours that contains either tag loses all its IDs and doesn't start a new budget. Both fail closed.

**Checked:** two headless runs (foreground, background) and one interactive run (background), Claude Code 2.1.332. All passed for the routes tested.

### 6. Possible future improvement: transcript fields

**What exists:** In an interactive session the transcript has structured fields for who wrote a prompt: `origin.kind` (`human`, `peer`, `task-notification`), `promptSource` (`typed`, `system`) and `turnOrigin`. The hook's `prompt_id` matched the entry's `promptId` for both prompts I compared. It would allow recording IDs only when `origin.kind` is `human` and `promptSource` is `typed`, instead of listing known tags.

**Not used now:**
- The schema is undocumented and tied to the Claude Code version tested (2.1.332).
- Headless runs with `--no-session-persistence`, which the eval harness uses, never write the transcript file.
- Whether the entry exists when `UserPromptSubmit` fires is unproven; the docs say the transcript is written asynchronously and may lag.
- Slash-command prompts have `origin.kind: "human"` but no `promptSource` at all (seen in a live interactive session). An allowlist on `promptSource == "typed"` would have rejected the user's own `/aria:aria-clinical-research`.

**To adopt it:** measure that timing, interactive and headless with persistence on, and keep the current layers as a logged fallback when the transcript is missing. Recording nothing in that case would block the "ARIA couldn't confirm `<ID>`" answers the skill requires. The transcript sits in the user's home folder, so a model with file access could in principle edit it.

### 7. Untested limits

The prompt-recording gate passed only for the routes tested. Not tested:
- **Scheduled and `/loop` prompts.** They submit text that Claude wrote. Authorship tracking may catch IDs written through `ScheduleWakeup` or `CronCreate`. Each could start its own prompt ID and reset the search cap.
- **Messages from other agents or sessions.** Their text isn't seen by these hooks.
- **Background shell or monitor notices.** Their format wasn't checked; they may not use the two known tags.
- **Interactive `SubagentStop` block delivery.** Not observed. The subagent's report arrives through `SubagentHandback` and isn't ID-checked there. Claude's final answer still is.

### 8. Skill and slash-command hooks: checked against real input

**Checked 2026-12-02** with a throwaway plugin (headless, Claude Code 2.1.332), then the captured inputs were replayed through the real handlers.
- `UserPromptExpansion`: `command_name` is `<plugin>:<skill>` (for this plugin, `aria:aria-clinical-research`), `command_args` is the text after the command, with `expansion_type: "slash_command"` and `command_source: "plugin"`. This matches `on_expansion`.
- `PostToolUse` on `Skill`: `tool_input.skill` is `<plugin>:<skill>`, with `args` when given. This matches `on_skill` and the `^Skill$` matcher.

**Not observed:** the raw input in an interactive session. There, the slash command loaded the skill without a `Skill` tool call, so only `UserPromptExpansion` can arm the ID check on that route. The check also turns on at the first ARIA search. Both hooks were kept because their inputs match what the code uses.
