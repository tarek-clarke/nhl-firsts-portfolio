#!/usr/bin/env bash
set -euo pipefail

git -C state add history.sqlite3
if git -C state diff --cached --quiet; then
  exit 0
fi
git -C state -c user.name='github-actions[bot]' \
  -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
  commit -m "$1"
revision="$(git -C state rev-parse HEAD)"
# Checkout's GitHub credentials are scoped to the main worktree.
git push origin "$revision:refs/heads/nhl-bot-state"
