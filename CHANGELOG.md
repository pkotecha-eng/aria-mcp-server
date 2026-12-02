# Changelog

## [Unreleased]
### Added
- Plugin 0.2.0: hooks that enforce parts of the `aria-clinical-research` skill (`hooks/`, see
  `DECISIONS.md`). They deny an ISRCTN search by ID, an NCT lookup without `status=ALL`, an
  unknown ARIA tool, and any ARIA search past 15 per user prompt (reminder at 8). They add
  reminders after a search (result count equal to `max_results`, a cut `...` field,
  `Exclusion Criteria: N/A`, empty, failed or unrecognized output). They check that every
  PMID, NCT ID and ISRCTN ID in a final answer appeared in ARIA results or the user's prompts.
- The ID check ignores prompts Claude Code submits itself (`<task-notification>`,
  `<agent-message>`), and records IDs Claude writes as model-written, so a later prompt
  can't make them allowed. See `DECISIONS.md` section 5.
- `tests/test_hooks.py`.

### Changed
- The plugin now needs `python3` (3.9+) on `PATH`, in addition to `uv`. Hook failures block
  searches only on Claude Code 2.1.295 or later.
- Skill budget wording: aim for about 8 searches; the plugin caps at 15 per prompt. The server
  and its tools are unchanged.
- sdist also excludes `hooks/` and `tests/test_hooks.py`.

## [0.3.0] - 2026-11-21
### Added
- Claude Code plugin packaging (`.claude-plugin/plugin.json` and `marketplace.json`),
  the `aria-clinical-research` agent skill, and an eval harness (`evals/`).
- README section on installing as a Claude Code plugin.
- Strict Pydantic models for parsed records (`Paper`, `Trial`, `IsrctnTrial`), a `SearchResult`
  wrapper, and `RecordParseError` / `UpstreamParseError`, with offline tests in `tests/test_tools.py`.

### Changed
- **Breaking for Python importers of `aria_mcp_server.tools`:** `search_pubmed`,
  `search_clinical_trials` and `search_isrctn` now return `SearchResult[...]` (validated models in
  `.records`, plus a `.dropped` count) instead of `list[dict]`, and the `format_*_for_claude`
  functions take that type. MCP tool names, arguments and output format are unchanged, so
  nothing changes for anyone using the server over MCP.
- Plugin version 0.1.1: the plugin now starts the server with `aria-mcp-server>=0.2.2`
  (was `>=0.2.1`). Existing 0.1.0 installs get this on update.
- sdist now excludes `skills/`, `evals/`, `.claude-plugin/`, `.github/`, `.env` and `dist/`.
- README now says Python 3.10+, matching `requires-python = ">=3.10"`
  (it previously said 3.12+).
- CI job renamed from `security` to `ci`; it still runs pip-audit and the tests.
  Any required status check named `security` must be updated.
- CI test step no longer swallows failures (`|| echo` removed), so a failing test now fails the build.

### Fixed
- Records that fail to parse are no longer dropped silently. They are logged and counted, and
  results end with `Note: N <source> record(s) could not be parsed and were omitted; this list
  may be incomplete.` If the upstream returned records and none could be parsed, the tool now
  raises an error instead of reporting "no results".
- PubMed articles listed by esearch but not returned by efetch are counted as omitted instead of
  vanishing.
- ISRCTN trials with an empty `<primary_outcome/>` or `<secondary_outcome/>` element were dropped
  entirely; they are now kept.

## [0.2.2] - 2026-11-17
### Fixed
- Tool descriptions for `search_clinical_trials` and `search_isrctn` now state the
  empty-result messages the code actually returns ("No clinical trials found
  matching those criteria." and "No ISRCTN trials found matching those criteria.");
  previously the descriptions omitted "matching those criteria". Descriptions only.

### Changed
- Added package metadata (description, license, authors, keywords, project URLs)
  so the PyPI page is complete. No behavior change.

## [0.2.1] - 2026-07-13
### Changed
- Consistency pass: all references to search_clinical_trials eligibility 
  criteria (tool description, output_schema, docstring, server instructions 
  block) now uniformly describe inclusion/exclusion as separate fields, 
  matching actual v0.2.0 return behavior
- TECHNICAL_REFERENCE.md corrected to match (two output_schema description 
  mismatches from the v0.2.0 doc regeneration also fixed)

## [0.2.0] - 2026-07-12

### Breaking
- `eligibility_criteria` field split into `inclusion_criteria` (600 char cap) and `exclusion_criteria` (800 char cap) on `search_clinical_trials` and `search_isrctn`
- Tool inputs now validated via Pydantic `Field` constraints — previously-accepted out-of-range values (`max_results` outside 1-10, invalid `status` literal, empty `query`/`condition`) now raise a `ValidationError` instead of being silently passed through or clamped

### Fixed
- `structured_content` was broken for all three tools — `output_schema` declared a dict but tool functions returned raw strings, causing `ToolError` for any MCP client enforcing the schema
- ISRCTN exclusion criteria was never reliably surfacing due to a flawed combined-string parse; now reads `inclusion_criteria`/`exclusion_criteria` directly from separate upstream fields, mirroring the CT.gov structure
- ISRCTN `primary_outcome`/`secondary_outcomes` always appended `"..."` regardless of whether truncation occurred (present since v0.1.8) — now conditional, matching the pattern already used elsewhere in the file
- Truncated `inclusion_criteria`/`exclusion_criteria` fields (both CT.gov and ISRCTN) now signal truncation with `"..."` only when content is actually cut, instead of silently ending mid-sentence at the char cap

### Changed
- Removed dead `max_results` clamp logic in `server.py` — redundant with Pydantic's `Field(ge=1, le=10)` validation, which already rejects out-of-range values before the function body runs
- Docstrings corrected: `max_results` behavior now described as "rejected" rather than "clamped"

### Removed
- `httpx` dependency (declared since v0.1.0, never actually imported or used anywhere in the codebase — `requests` has been the real HTTP client throughout)

## [0.1.9] - 2026-05-04
### Fixed
- Relaxed ISRCTN relevance filter from `all()` to `any()` on significant words (>3 chars) — improves recall for medical conditions with synonyms (e.g. "beta thalassemia" now matches "thalassemia major")

## [0.1.8] - 2026-05-03
### Added
- `search_isrctn` tool: UK/European clinical trials via ISRCTN registry (no API key required)
- Primary and secondary outcomes fields for both ClinicalTrials.gov and ISRCTN results
- Relevance filtering for ISRCTN results (query terms must appear in title or condition)

## [0.1.7] - 2026-04-28
- Add behavioral disclosure to tool descriptions (rate limits, auth, pagination)
- Add output_schema descriptions for improved tool definition quality

## [0.1.6] - 2026-04-27
- Add output_schema with result descriptions for both tools

## [0.1.5] - 2026-04-26
- Add Annotated type hints with descriptions to tool parameters

## [0.1.4] - 2026-04-25
- Improve tool docstrings with Returns and Notes sections

## [0.1.2] - 2026-04-23
- Initial publication to Official Anthropic MCP Registry
- Add PyPI packaging with pyproject.toml

## [0.1.0] - 2026-04-14
- Initial release
- search_pubmed and search_clinical_trials tools
- Resources: trial phases, FDA databases, high-impact journals
- Prompts: clinical-research-brief, adverse-event-analysis, trial-eligibility-checker
