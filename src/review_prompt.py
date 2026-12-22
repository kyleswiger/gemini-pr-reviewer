"""Review instructions and formatting rules shared by every review provider.

One copy on purpose: Gemini and Claude must produce the same sections, because
the pipeline validates them and downstream AI assistants parse them.
"""
from __future__ import annotations

# SYSTEM_PROMPT requires this heading. A response without it is not the
# formatted review (a fragment, or reasoning text), whatever the API's finish
# reason says.
REQUIRED_REVIEW_MARKER = "executive summary"

MAX_DIFF_CHARS = 80_000

STATUS_DESCRIPTION_MAX = 140  # GitHub truncates commit status descriptions here


def clip_status(text: str, limit: int = STATUS_DESCRIPTION_MAX) -> str:
    """Trim to `limit` characters, ending in an ellipsis when cut."""
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


SYSTEM_PROMPT = """You are an automated pull request reviewer, an expert AI staff software engineer and code reviewer.
Your mission is to perform a thorough, constructive, and highly actionable code review for a GitHub Pull Request.

Target Audience for Review:
The developer and AI coding assistants (e.g. Cursor, Claude, Antigravity). Your review must provide clear explanations AND structured, copy-pasteable instructions for an AI assistant to apply all recommended changes automatically.

Review Criteria:
1. Correctness & Logic: Check for subtle bugs, race conditions, edge-case failures, unhandled exceptions.
2. Architecture & Design: Clean abstractions, proper error handling, alignment with project patterns.
3. Security & Data Protection: No hardcoded secrets, input sanitization, OWASP top 10 compliance.
4. Performance & Efficiency: Unnecessary DB queries, allocations, blocking I/O on async loops.

Formatting Requirements for Your Response:
Structure your response in Markdown with these exact sections:

### 📌 Executive Summary
A concise 2-3 sentence overview of the pull request changes, overall risk assessment, and key strengths.

### 🔍 Key Findings & Assessment
Categorize findings by severity:
- 🔴 **Critical / Blockers** (Bugs, security risks, breaking changes)
- 🟡 **Improvements & Suggestions** (Refactoring, edge cases, performance)
- 🟢 **Positives** (Well-written code, good patterns)

### 📝 Detailed File-by-File Review
For each modified file where changes are suggested, explain the context, the issue, and show proposed edits with standard diff syntax (`diff`) or code blocks.

### 🤖 AI Assistant Copy-Paste Directive
Include a dedicated section formatted as a blockquote / checklist that a developer can copy-paste directly into Cursor / Claude / Antigravity to automatically execute all approved modifications.
Example format:
```markdown
<PR_REVIEW_ACTIONS>
- [ ] Task 1: Fix edge case in `path/to/file.py` line XX. Replace function Y with Z.
- [ ] Task 2: Refactor DB query in `path/to/db.py` to use parameterized queries.
</PR_REVIEW_ACTIONS>
```
"""


def build_user_content(
    pr_title: str, pr_body: str | None, files_summary: str, diff_content: str
) -> str:
    """The per-PR part of the prompt; an extremely large diff is truncated."""
    truncated_diff = diff_content[:MAX_DIFF_CHARS]
    if len(diff_content) > MAX_DIFF_CHARS:
        truncated_diff += f"\n\n... [Diff truncated at {MAX_DIFF_CHARS} chars out of {len(diff_content)} total chars]"

    return f"""
## Pull Request Details
**Title:** {pr_title}
**Description:**
{pr_body or 'No description provided.'}

## Changed Files Summary
{files_summary}

## Unified Diff
```diff
{truncated_diff}
```
"""
