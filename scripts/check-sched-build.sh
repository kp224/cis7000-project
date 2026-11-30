#!/usr/bin/env bash
# Compile-check kernel/sched for CFS-6.12 work in a local x86-64 cross-build
# container. Applies the commits on top of v6.12 in an authoring checkout to a
# full, case-sensitive v6.12 tree in a Docker volume, then builds kernel/sched
# under a SMP debug config and a !SMP config.
# Usage: bash scripts/check-sched-build.sh [authoring-checkout]
# Needs Docker. Builds the image from scripts/kbuild.Dockerfile and clones the
# pinned tree into the volume on first use. Not a substitute for the full m510
# build.
set -euo pipefail

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
source "$project_root/configs/kernel-source-6.12.env"
checkout=${1:-"$project_root/work/linux-cfs-6.12"}
[[ -d "$checkout" ]] || fail "$checkout does not exist."
[[ -z $(git -C "$checkout" status --porcelain --untracked-files=no) ]] ||
    fail "$checkout has uncommitted changes; commit them first."
git -C "$checkout" merge-base --is-ancestor "$LINUX_COMMIT" HEAD ||
    fail "$checkout is not based on $LINUX_COMMIT."

image=cis7000-kbuild:bookworm
docker image inspect "$image" >/dev/null 2>&1 ||
    docker build -q -t "$image" -f "$project_root/scripts/kbuild.Dockerfile" "$project_root/scripts"
docker volume inspect linux-6.12 >/dev/null 2>&1 || {
    docker volume create linux-6.12 >/dev/null
    docker run --rm -v linux-6.12:/src "$image" git clone -q --depth 1 \
        --branch "$LINUX_TAG" "$LINUX_REPOSITORY" /src/linux
}

patches=$(mktemp -d)
trap 'rm -rf "$patches"' EXIT
count=$(git -C "$checkout" rev-list --count "$LINUX_COMMIT..HEAD")
[[ $count -gt 0 ]] && git -C "$checkout" format-patch -q -o "$patches" "$LINUX_COMMIT..HEAD"
printf 'Checking %s commit(s) on %s\n' "$count" "$LINUX_COMMIT"

docker run --rm -v linux-6.12:/src -v "$patches":/patches:ro \
    -e LINUX_COMMIT="$LINUX_COMMIT" "$image" bash -euo pipefail -c '
cd /src/linux
[[ $(git rev-parse HEAD) == "$LINUX_COMMIT" ]] || git checkout -q -f "$LINUX_COMMIT"
git reset -q --hard "$LINUX_COMMIT"
git clean -q -fd
shopt -s nullglob
for p in /patches/*.patch; do git apply --index "$p"; done
mk="make -s ARCH=x86_64 CROSS_COMPILE=x86_64-linux-gnu- -j$(nproc)"
status=0
for variant in smp-debug up; do
    out=/src/build-$variant
    mkdir -p "$out"
    if [[ ! -f $out/.config ]]; then
        $mk O=$out defconfig >/dev/null
        if [[ $variant == smp-debug ]]; then
            scripts/config --file $out/.config -e CGROUP_SCHED -e FAIR_GROUP_SCHED \
                -e CFS_BANDWIDTH -e SCHED_AUTOGROUP -e SCHED_DEBUG -e SCHEDSTATS \
                -e SCHED_CORE -e PROVE_LOCKING -e DEBUG_ATOMIC_SLEEP -e UCLAMP_TASK \
                -e UCLAMP_TASK_GROUP -e NUMA_BALANCING
        else
            scripts/config --file $out/.config -d SMP -e CGROUP_SCHED \
                -e FAIR_GROUP_SCHED -e CFS_BANDWIDTH -e SCHED_DEBUG
        fi
        $mk O=$out olddefconfig >/dev/null
    fi
    log=$out/sched.log
    if $mk O=$out kernel/sched/ >"$log" 2>&1; then
        printf "%s: kernel/sched builds\n" "$variant"
    else
        printf "%s: kernel/sched FAILED\n" "$variant"; status=1
    fi
    grep -E "warning:|error:" "$log" | sed "s|^|  $variant: |" || true
done
exit $status
'
