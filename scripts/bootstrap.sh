#!/usr/bin/env bash
# Create the private GitHub repo the agent loop works in, from the shell, and seed it.
#
#   scripts/bootstrap.sh [repo-name]
#
# Uses `gh` when it is authenticated. If gh is missing or not authenticated it still
# gives you a private local repo (a bare 'origin' mirror) so the loop's rollback
# semantics are identical and you can attach GitHub later with `git remote set-url`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="${1:-ddr4_ctrl}"
REPO="$ROOT/repos/$NAME"

echo "== hw-loop bootstrap =="
echo "project : $ROOT"
echo "repo    : $REPO"

mkdir -p "$REPO"
cd "$REPO"

if [ ! -d .git ]; then
  git init -q -b main
  echo "git: initialised branch main"
fi

if gh auth status >/dev/null 2>&1; then
  USER="$(gh api user --jq .login)"
  if git remote get-url origin >/dev/null 2>&1; then
    git remote set-url origin "https://github.com/$USER/$NAME.git"
  else
    git remote add origin "https://github.com/$USER/$NAME.git"
  fi
  if ! gh repo view "$USER/$NAME" >/dev/null 2>&1; then
    gh repo create "$USER/$NAME" --private --source "$REPO" --remote origin --push \
      --description "DDR4-3200 16 GiB controller: agent loop ending point"
    echo "github: created private repo $USER/$NAME"
  else
    echo "github: $USER/$NAME already exists"
  fi
else
  MIRROR="$ROOT/.scratch/origin-mirror.git"
  mkdir -p "$ROOT/.scratch"
  [ -d "$MIRROR" ] || git init -q --bare "$MIRROR"
  git remote get-url origin >/dev/null 2>&1 || git remote add origin "$MIRROR"
  echo "github: gh is not authenticated -> using local mirror $MIRROR"
  echo "        run 'gh auth login' then 'git remote set-url origin https://github.com/<you>/$NAME.git'"
fi

# Seed the harness: the goal contract, the golden testbench, the starting module.
python3 "$ROOT/hwloop_cli.py" init --name "$NAME"

echo
echo "Next:  python3 hwloop_cli.py gates   (see what is broken)"
echo "       python3 hwloop_cli.py run     (run the loop until PERFECT)"
