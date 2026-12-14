#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
unset PYTHONOPTIMIZE
# Keep the checkout free of __pycache__, including in proofs that re-run themselves.
export PYTHONDONTWRITEBYTECODE=1

CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
shopt -s nullglob
proofs=(tests/reference/*.py)
if (($# > 0)); then
  proofs=()
  for arg in "$@"; do
    if [[ $arg != tests/reference/*.py || $arg == tests/reference/*/* || ! -f $arg ]]; then
      printf 'error: %s is not a .py file directly under tests/reference\n' "$arg" >&2
      exit 2
    fi
    # A proof named twice would share one log/rc/s file between two workers.
    [[ " ${proofs[*]-} " == *" $arg "* ]] || proofs+=("$arg")
  done
fi
if ((${#proofs[@]} == 0)); then
  printf '%s\n' 'No Python reference proofs found in tests/reference.' >&2
  exit 1
fi
# Start the measured longest proofs first (average hosted seconds over 8 green runs, 10 Dec) without adding to the selected set.
ordered=()
for priority in \
  tests/reference/worker_plan.py \
  tests/reference/worker_merge.py \
  tests/reference/worker_merge_app.py \
  tests/reference/worker_owner_answer.py \
  tests/reference/worker_verify_ci_wait.py \
  tests/reference/worker_merge_threads.py \
  tests/reference/worker_verify.py \
  tests/reference/worker_verify_unproven.py \
  tests/reference/worker_duo.py \
  tests/reference/worker_main_green.py \
  tests/reference/worker_verify_routing.py \
  tests/reference/worker_build.py \
  tests/reference/cross_repo_parent.py \
  tests/reference/worker_merge_boundary.py \
  tests/reference/project_files.py \
  tests/reference/folder_projects.py \
  tests/reference/folder_finder.py \
  tests/reference/folder_snapshot.py \
  tests/reference/folder_delivery.py \
  tests/reference/agent_summary.py \
  tests/reference/worker_answer.py \
  tests/reference/parent_verify.py \
  tests/reference/north_star_v2.py \
  tests/reference/provider_check.py \
  tests/reference/worker_scope.py \
  tests/reference/member_plan.py \
  tests/reference/worker_hosted_review.py \
  tests/reference/deploy_host.py \
  tests/reference/live_ui.py \
  tests/reference/onboard_facts.py \
  tests/reference/worker_design.py \
  tests/reference/worker_models.py \
  tests/reference/cli_ask.py; do
  for proof in "${proofs[@]}"; do
    [[ $proof != "$priority" ]] || ordered+=("$proof")
  done
done
for proof in "${proofs[@]}"; do
  [[ " ${ordered[*]-} " == *" $proof "* ]] || ordered+=("$proof")
done
proofs=("${ordered[@]}")
# SHARD=i/n (CI) keeps every n-th proof from the ordered list, starting at i, so the slow ones spread across shards.
# The static checks run once, on the last shard (the lightest); with no SHARD they run here as before.
lint=1
if [[ -n ${SHARD-} ]]; then
  if [[ ! $SHARD =~ ^([0-9]{1,3})/([0-9]{1,3})$ ]] || ((10#${BASH_REMATCH[2]} == 0 || 10#${BASH_REMATCH[1]} >= 10#${BASH_REMATCH[2]})); then
    printf 'error: SHARD=%s must be i/n with 0 <= i < n\n' "$SHARD" >&2
    exit 2
  fi
  shard_i=$((10#${BASH_REMATCH[1]}))
  shard_n=$((10#${BASH_REMATCH[2]}))
  lint=$((shard_i == shard_n - 1))
  ordered=()
  for ((k = shard_i; k < ${#proofs[@]}; k += shard_n)); do ordered+=("${proofs[k]}"); done
  proofs=(${ordered[@]+"${ordered[@]}"})
fi
if [[ -n ${LIST_ONLY-} ]]; then
  ((${#proofs[@]} == 0)) || printf '%s\n' "${proofs[@]}"
  exit 0
fi
if ((lint)); then
  uv run --locked --no-python-downloads --python 3.15.2 ruff check lattice scripts tests/reference
  uv run --locked --no-python-downloads --python 3.15.2 lint-imports --no-cache
  uv run --locked --no-python-downloads --python 3.15.2 ty check --error-on-warning lattice scripts
fi
# An empty shard (more shards than proofs) has nothing to build or run.
((${#proofs[@]} > 0)) || exit 0
# 4 at once: the proofs mostly wait rather than compute, but the CI runner also runs other jobs; at 8 a 5-second child wait timed out there (15 Nov).
jobs=4
out=$(mktemp -d "${TMPDIR:-/tmp}/reference.XXXXXX")
trap 'rm -rf "$out"' EXIT
wheel_dir=$(cd -- "$out" && pwd -P)/wheels
uv --no-config build --wheel --out-dir "$wheel_dir" --no-python-downloads --python 3.15.2
wheels=("$wheel_dir"/*.whl)
if ((${#wheels[@]} != 1)) || [[ ! -f ${wheels[0]} ]]; then
  printf '%s\n' 'Reference fixture build must produce exactly one wheel.' >&2
  exit 1
fi
export LATTICE_REFERENCE_WHEEL="${wheels[0]}"
printf '%s\n' "${proofs[@]}" | xargs -P "$jobs" -I{} bash -c '
  name=$(basename "$1" .py)
  rc=0
  SECONDS=0
  uv run --locked --no-python-downloads --python 3.15.2 python "$1" >"$2/$name.log" 2>&1 || rc=$?
  echo "$rc" >"$2/$name.rc"
  echo "$SECONDS" >"$2/$name.s"
  printf "Finished %s (exit %s) %ss\n" "$1" "$rc" "$SECONDS"
' _ {} "$out"
failed=()
timings=
for proof in "${proofs[@]}"; do
  name=$(basename "$proof" .py)
  printf 'Running %s\n' "$proof"
  cat "$out/$name.log"
  timings="$timings$(cat "$out/$name.s" 2>/dev/null || echo 0) $name"$'\n'
  if [[ $(cat "$out/$name.rc" 2>/dev/null) != 0 ]]; then
    failed+=("$proof")
  fi
done
printf '%s' "$timings" | sort -rn | awk 'NR <= 5 { printf "%s%s %ss", (NR > 1 ? ", " : "Slowest: "), $2, $1 } END { print "" }'
if ((${#failed[@]} > 0)); then
  printf 'FAILED %s\n' "${failed[@]}" >&2
  exit 1
fi
