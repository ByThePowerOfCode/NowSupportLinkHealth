#!/usr/bin/env bash
# Commit everything under results/ with the bot identity and push, rebasing on conflict.
set -euo pipefail
message="${1:-Update link-check results}"
branch="${GITHUB_REF_NAME:?GITHUB_REF_NAME is not set}"

git config user.name "github-actions[bot]"
git config user.email "41898283+github-actions[bot]@users.noreply.github.com"

git add -A results/
if git diff --cached --quiet; then
  echo "No changes under results/ to commit."
  exit 0
fi
git commit -m "${message} [skip ci]"

for attempt in 1 2 3 4 5; do
  if git push origin "HEAD:${branch}"; then
    exit 0
  fi
  echo "Push rejected (attempt ${attempt}); rebasing onto origin/${branch}."
  git pull --rebase origin "${branch}"
  sleep $((attempt * 5))
done
echo "::error::Could not push results after 5 attempts."
exit 1
