#!/usr/bin/env bash
# Compare a series commit with a plain `git revert` of its upstream commit
# applied to the same parent. Prints IDENTICAL, or the diff between the two.
# Usage: bash scripts/compare-plain-revert.sh <series-commit> <upstream-commit> [checkout]
set -euo pipefail

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }
[[ $# -ge 2 ]] || fail "Usage: $0 <series-commit> <upstream-commit> [checkout]"
project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
checkout=${3:-"$project_root/work/linux-cfs-6.12"}
commit=$(git -C "$checkout" rev-parse --verify "$1^{commit}")
upstream=$(git -C "$checkout" rev-parse --verify "$2^{commit}")

scratch=$(mktemp -d)
trap 'git -C "$checkout" worktree remove --force "$scratch" >/dev/null 2>&1 || true; rm -rf "$scratch"' EXIT
git -C "$checkout" worktree add -q --detach --no-checkout "$scratch" "$commit^"
git -C "$checkout" sparse-checkout list > "$scratch.sparse" 2>/dev/null || true
if [[ -s "$scratch.sparse" ]]; then
    git -C "$scratch" sparse-checkout set --no-cone --stdin < "$scratch.sparse"
fi
rm -f "$scratch.sparse"
git -C "$scratch" checkout -q --detach "$commit^"

if git -C "$scratch" revert --no-commit "$upstream" >/dev/null 2>&1; then
    plain=$(git -C "$scratch" write-tree)
    if [[ $plain == $(git -C "$checkout" rev-parse "$commit^{tree}") ]]; then
        echo "IDENTICAL: $commit equals a plain revert of $upstream"
    else
        echo "DIFFERS: $commit vs plain revert of $upstream (plain -> series):"
        git -C "$checkout" diff "$plain" "$commit"
    fi
else
    echo "CONFLICTS: a plain revert of $upstream does not apply cleanly on $commit^"
    git -C "$scratch" diff --name-only --diff-filter=U | sed 's/^/  conflict: /'
fi
