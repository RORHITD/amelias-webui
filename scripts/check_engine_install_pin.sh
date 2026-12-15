#!/usr/bin/env bash
set -euo pipefail

pin() {
  sed -n "s/^$1 = //p" UPSTREAM_TESTED_ENGINE
}

upstream=https://github.com/NousResearch/hermes-agent.git
fork=https://github.com/RORHITD/amelias-agent.git
ref="$(pin max_ref)"
expected="$(pin max_ref_commit)"
install="$(pin install_commit)"
scratch="$(mktemp -d)"
trap 'rm -r "$scratch"' EXIT
git -C "$scratch" init -q
git -C "$scratch" fetch -q --depth=1 "$upstream" "refs/tags/$ref"
actual="$(git -C "$scratch" rev-parse 'FETCH_HEAD^{commit}')"
test "$actual" = "$expected"
git -C "$scratch" fetch -q --depth=1 "$fork" "$install"
test "$(git -C "$scratch" rev-parse FETCH_HEAD)" = "$install"
test "$(git -C "$scratch" diff --name-only "$expected" "$install")" = scripts/install.sh
curl --fail --silent --show-error --location \
  "https://raw.githubusercontent.com/RORHITD/amelias-agent/$install/scripts/install.sh" \
  --output "$scratch/install.sh"
echo "$(pin installer_sha256)  $scratch/install.sh" | sha256sum -c
mkdir -p "$scratch/hermes_cli"
git -C "$scratch" show "$install:hermes_cli/__init__.py" > "$scratch/hermes_cli/__init__.py"
python3 scripts/check_engine_contract.py --mode version --engine-dir "$scratch"

if [[ ${1:-} == --branches ]]; then
  for branch in main master; do
    git -C "$scratch" fetch -q --depth=1 "$fork" "refs/heads/$branch"
    git -C "$scratch" show "FETCH_HEAD:hermes_cli/__init__.py" > "$scratch/hermes_cli/__init__.py"
    python3 scripts/check_engine_contract.py --mode version --engine-dir "$scratch"
  done
fi
