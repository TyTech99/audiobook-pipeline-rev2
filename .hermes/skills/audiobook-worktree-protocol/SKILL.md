---
name: audiobook-worktree-protocol
description: Use when editing the audiobook-pipeline-rev2 repo. Work in a worktree + branch, never in the shared checkout.
category: devops
version: "1.0"
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [git, worktree, multi-agent, audiobook, protocol, collaboration]
    related_skills: [audiobook-tts, hermes-usage]
---

# Audiobook Team Worktree Protocol

How the audiobook-pipeline team (cos, pm, dev agents + operator) works on
`TyTech99/audiobook-pipeline-rev2` without stomping on each other. This repo is
shared: the team keeps one primary checkout, and every code change happens in
its own git worktree on its own branch.

## When to use this

- Before making any code, docs, or config change in the audiobook-pipeline-rev2 repo.
- When you are an agent (cos / pm / dev) about to edit, commit, or push here.
- When onboarding a new worker/profile for this repo.

## The golden rule

The shared primary checkout is **the base only**. Never `git checkout`, edit,
commit, or push directly in it. A single working tree can only hold one branch
checked out at a time — if two workers flip branches in the same tree they
overwrite each other. Isolation comes from **worktrees**: one repo, one
directory + one branch per worker.

- Shared primary (base): `/home/ty/Projects/GitHub/TyTech99/audiobook-pipeline-rev2`
- Repo: `https://github.com/TyTech99/audiobook-pipeline-rev2.git` (GitHub — use `gh`, not the Gitea tools)

## How to do the work (pick one)

1. **Worktree mode (recommended):** launch with `hermes -w` (a.k.a. `--worktree`).
   You get an isolated checkout + branch. This is the documented Hermes
   multi-agent pattern ("use worktree mode when running multiple agents on the
   same repo" — it prevents git conflicts).
2. **Project-linked task:** a kanban task linked to the project automatically
   gets a worktree at `<primary>/.worktrees/<task-id>` on branch
   `<project-slug>/<task-id>`.
3. **Manual worktree:** from the primary (fetch first, do not check out):
   `git -C <primary> worktree add <primary>/.worktrees/<topic> -b <topic> origin/main`
   then `cd` into that worktree and work there.

## Branch + commit rules

- Branch off `origin/main` (fetch first). Name by topic, e.g.
  `fix/convert-admission-gate`, `feat/recipe-schema`.
- Commit on your branch; push the branch: `git push -u origin <branch>`.
- Open a PR against `main`. **Never push directly to `main`.**
- One logical change per branch / PR.

## Cleanup

- After merge: `git -C <primary> worktree remove <primary>/.worktrees/<topic>`
  (or `hermes worktree prune` to clear stale worktrees); delete the merged branch.

## Why this matters

- A shared working tree holds one branch at a time; direct checkout = stomping.
  Worktrees give each worker their own directory + branch.
- Keeps `main` clean and reviewable — every change lands via branch + PR.

## Operator / setup exception

The operator (or a setup task they explicitly approve) may commit directly to
`main` for one-time repo setup — e.g. adding this protocol. Ongoing worker
changes always go through worktree + branch + PR.