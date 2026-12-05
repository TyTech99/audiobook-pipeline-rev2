---
name: audiobook-issue-sop
description: Use for ANY issue-board work on TyTech99/audiobook-pipeline-rev2 — create, update, reframe, triage, close, comment. The team SOP: approval rules, evidence standards, role routing, and the verification steps for every issue write.
category: devops
version: "1.0"
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [audiobook, issues, github, sop, triage, lifecycle, rev2]
    related_skills: [audiobook-tts, audiobook-worktree-protocol, audiobook-dev-quickstart]
---

# Audiobook issue SOP — GitHub board for TyTech99/audiobook-pipeline-rev2

The board is public. Every write to it — create, body edit, comment, label,
milestone, assign, close, reopen — is a public write and follows the operator's
hard rule: **ty's explicit per-action approval, with his verbatim words quoted
in the ask that carries it out.** No approval, no write. Read-only work
(`gh issue list`, `gh issue view`) is always fine.

Use `gh` (authenticated as TyTech99). The Gitea tools and
`triage-gitea-issues` never apply to this repo.

## Who does what

1. **PM (`@audiobook-pipeline-pm`)** — owns issue content: drafts bodies,
   verifies claims, files/updates/closes after approval, and holds any write
   until it has ty's verbatim go (quote it in the ask).
2. **cos (`@audiobook-pipeline-cos`)** — routes: takes ty's instruction,
   passes it verbatim to the PM with what is approved, relays the result back.
   Never reword ty's approval.
3. **Devs** — reference the issue in the branch topic and PR body. "Closes #N"
   in a PR only when ty approved that close path for that issue.
4. **qa (`@audiobook-pipeline-qa`)** — its PASS verdict (with evidence) is the
   close evidence for the implementation issue it validated.

## Create

1. Search first: `gh issue list --state all --search '<topic>'` — never file a
   duplicate; if intent overlaps an open issue, say so and propose reframing it.
2. Draft the title + body and show ty before filing. The body carries:
   what's wrong / what's wanted, evidence (`file.py:line`, commands + outputs),
   a "required shape" acceptance section when it's an implementation issue
   (the pattern #125 set), scope boundaries, and the target milestone.
3. Never invent terms — every name, number, and file in a body must come from
   something read this turn.
4. File once, then read back (`gh issue view <n>`) and report the URL.

## Update / reframe

1. A reframe preserves the original text as history/context and carries: ty's
   verbatim governing intent, the approved fix spec, scope, and implementation
   notes (the pattern the #7 reframe set).
2. Label and milestone changes ride the same approval rule as body edits.

## Close

1. Close only with verified evidence in the close note: the commit/PR that
   fixed it, or the verification that it is stale — commands + outputs,
   `file.py:line` citations.
2. "Fixed along the way" is a claim, not a verdict: verify against `main` and
   the live deployment first. Per-issue verdict: open / stale / partial with
   citations. Partial stays open with a scope note; stale closes with the
   evidence.
3. Supersession: if issue A's intent is completed by issue B's implementation,
   A stays open until B lands; then close A referencing B's PR/commit.
4. After closing, read back (`gh issue view <n> --comments`) and report the
   URL. A close that cannot be read back did not happen.

## Triage

1. Context before issues: read repo state and live-deployment facts first,
   then the board, then decide. An agent that opens the board first produces a
   triage it has to retract.
2. Triage output is per-issue verdicts with evidence, presented to ty for
   approval — the board itself is touched only after.
3. Any claim about issue state is backed by a fresh `gh` read this turn,
   never memory, never another bot's word unverified.

## Comments

Comments (including close notes) are public writes — same approval rule,
same evidence standard. A close note without evidence is not a close note.