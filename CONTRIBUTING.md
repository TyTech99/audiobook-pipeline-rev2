# Contributing to audiobook-pipeline-rev2

## Workflow: branch-level work only

1. Never commit directly to `main`. All work happens on a branch; only approved
   final work is merged into `main`.
2. Branch names are short, kebab-case, and descriptive (for example
   `fix/epub-href-resolution`).
3. One issue per branch. Reference the issue number in the branch name and the
   pull request.
4. Verify after every change: read back what you wrote, run the tests, and
   report real command output — not descriptions of output.

## Issues

1. Search existing issues before filing; never file a duplicate.
2. Every issue body states: what is wrong / what is wanted, evidence
   (`file.py:line`, commands and their outputs), acceptance criteria (the
   "required shape"), scope boundaries, and the target milestone.
3. Claims carry evidence. "Fixed along the way" is a claim, not a verdict —
   verify against `main` and the live deployment before recommending a close.

## Development

1. Environment setup follows `docs/architecture/commissioning.md`.
2. Run tests from the repo root with `pytest` (configuration: `pytest.ini`).
3. Use the dev/test environment as the working sandbox. Never point tests at a
   shared or backing Postgres/Redis instance; tests must fail safe to an
   isolated database (tracked by issue #143).
4. Never commit secrets. Credentials live in environment files outside the
   repo (for example `/etc/audiobook/`, `node.env`), never in tracked files.

## Code style

1. Match the conventions of the surrounding modules.
2. Touch only what the task needs — no drive-by refactors, renames, or
   reformatting.
