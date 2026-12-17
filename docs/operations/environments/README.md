# Environment cards

Each `<alias>.md` file in this directory defines one environment. The alias is
the filename stem, such as `5060`, and is the short token people and agents use.

## Resolution

1. If the user names an environment alias, read `<alias>.md`.
2. Otherwise use the default alias in `AGENTS.md`, currently `5060`.
3. If the file is missing, stop and ask the user. Do not guess host details.

## Card contents

Keep each card short and factual. Include:

- alias and role
- host name and address
- SSH alias, user, and key name, plus the non-secret SSH config stanza
- operating system, Python, and Docker versions
- repository checkout paths and the worktree rule
- deployed paths, services, and state files
- code transfer method when the agent host is separate from the target
- guardrails, such as test data isolation and production boundaries

Do not put private keys, passwords, tokens, or env-file contents in a card.
Machine-local SSH configuration and keys stay on each machine.

## Adding an environment

Add `<alias>.md` here. The shared skills read the card by alias, so no skill
change is needed for a new environment. Update the default in `AGENTS.md` only
if the default changes.
