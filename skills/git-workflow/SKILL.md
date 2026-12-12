---
name: git-workflow
description: Reviewing and committing changes with git: status, diff review, focused commit messages.
tools: git_status, git_diff, git_commit, git_log
tags: git, vcs, commit
---
1. `git_status` to see what changed; make sure no junk files (caches, temp outputs) are included.
2. `git_diff` to review every change before committing.
3. Commit with an imperative, specific message: "Fix rounding in pricing.apply_discount".
4. `git_log` to confirm the commit exists.
