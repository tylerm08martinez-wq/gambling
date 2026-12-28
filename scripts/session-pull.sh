#!/bin/bash
# session-pull — bring this checkout up to date when a Claude session opens. Prints only
# on a change or a failure, and never blocks the session.
#
# Not `git pull --rebase`: pull passes its result through .git/FETCH_HEAD, and two
# sessions opening together both append to it, which fails with "Cannot rebase onto
# multiple branches" (2026-12-27).
cd "$(git rev-parse --show-toplevel 2>/dev/null)" 2>/dev/null || exit 0
git rev-parse -q --verify '@{u}' >/dev/null 2>&1 || exit 0
fail() { echo "[gambling auto-pull] FAILED: $1"; echo "$out"; exit 0; }

for _ in 1 2 3; do   # another session's fetch can hold the ref lock for a moment
  out=$(git fetch --quiet --no-write-fetch-head origin 2>&1) && ok=1 && break
  ok=0; sleep 1
done
[ "$ok" = 1 ] || fail "could not reach GitHub"

behind=$(git rev-list --count 'HEAD..@{u}')
[ "$behind" -gt 0 ] || exit 0
if [ -d .git/rebase-merge ] || [ -d .git/rebase-apply ]; then
  out=""; fail "a rebase is already in progress"
fi
if out=$(git rebase --autostash '@{u}' 2>&1); then
  echo "[gambling auto-pull] updated: $behind new commit(s)"
else
  git rebase --abort >/dev/null 2>&1
  [ "$(git rev-list --count 'HEAD..@{u}')" -eq 0 ] || fail "could not rebase onto GitHub"
fi
exit 0
