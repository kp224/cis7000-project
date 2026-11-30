#!/usr/bin/env bash
# Boot a debug (PROVE_LOCKING, SCHED_DEBUG) v6.12 kernel under QEMU and run
# the scheduler smoke checks plus a short rt-app periodic workload with 0, 4
# and 8 busy competitors. Fails on smoke failures, taint, or kernel warnings.
# Usage: bash scripts/qemu-boot-check.sh stock|cfs [authoring-checkout]
# "stock" boots plain v6.12; "cfs" applies the checkout's commits on v6.12.
# Emulated (TCG) timing: a correctness check, never a measurement.
set -euo pipefail

fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
source "$project_root/configs/kernel-source-6.12.env"
source "$project_root/configs/rt-app-source.env"
variant=${1:-}
[[ $variant == stock || $variant == cfs ]] || fail "Usage: $0 stock|cfs [checkout]"
checkout=${2:-"$project_root/work/linux-cfs-6.12"}

image=cis7000-kbuild:bookworm
guest=cis7000-guest:amd64
docker image inspect "$image" >/dev/null 2>&1 ||
    docker build -q -t "$image" -f "$project_root/scripts/kbuild.Dockerfile" "$project_root/scripts"
docker image inspect "$guest" >/dev/null 2>&1 ||
    docker build -q --platform linux/amd64 -t "$guest" \
        --build-arg RT_APP_REPOSITORY="$RT_APP_REPOSITORY" \
        --build-arg RT_APP_COMMIT="$RT_APP_COMMIT" \
        -f "$project_root/scripts/guest.Dockerfile" "$project_root/scripts"
docker volume inspect linux-6.12 >/dev/null 2>&1 ||
    fail "Run scripts/check-sched-build.sh once to create the linux-6.12 volume."

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/patches"
if [[ $variant == cfs ]]; then
    [[ -z $(git -C "$checkout" status --porcelain --untracked-files=no) ]] ||
        fail "$checkout has uncommitted changes; commit them first."
    git -C "$checkout" merge-base --is-ancestor "$LINUX_COMMIT" HEAD ||
        fail "$checkout is not based on $LINUX_COMMIT."
    git -C "$checkout" format-patch -q -o "$stage/patches" "$LINUX_COMMIT..HEAD"
    head=$(git -C "$checkout" rev-parse --short=12 HEAD)
else
    head=$LINUX_COMMIT
fi
container=$(docker create --platform linux/amd64 "$guest")
docker export "$container" > "$stage/rootfs.tar"
docker rm "$container" >/dev/null
cp "$project_root/tests/smoke_scheduler.py" "$stage/"

cat > "$stage/init" <<'EOF'
#!/bin/sh
mount -t proc proc /proc
mount -t sysfs sys /sys
mount -t devtmpfs dev /dev
exec </dev/console >/dev/console 2>&1
mount -t debugfs debugfs /sys/kernel/debug
mount -t cgroup2 cgroup2 /sys/fs/cgroup
mount -t tmpfs tmpfs /tmp
mkdir -p /dev/shm && mount -t tmpfs tmpfs /dev/shm
cd /tmp
echo "== uname $(uname -r)"
echo "== tunables"
ls -1 /sys/kernel/debug/sched/
echo "== smoke"
python3 /smoke_scheduler.py --cpu 2 > /tmp/smoke.json
echo "== smoke_exit $?"
cat /tmp/smoke.json
for n in 0 4 8; do
    pids=
    i=0
    while [ $i -lt $n ]; do
        taskset -c 2 sh -c 'while :; do :; done' &
        pids="$pids $!"
        i=$((i + 1))
    done
    sed "s/\"loop\": 1000/\"loop\": 200/" /periodic.json > /tmp/w.json
    rt-app /tmp/w.json > /tmp/rt-app-$n.out 2>&1
    echo "== workload competitors=$n rt-app_exit $?"
    [ -n "$pids" ] && kill $pids
    wait 2>/dev/null
done
echo "== tainted $(cat /proc/sys/kernel/tainted)"
echo "== dmesg"
dmesg
echo "== end"
sync
echo o > /proc/sysrq-trigger
sleep 30
EOF
chmod +x "$stage/init"
cp "$project_root/benchmarks/rt-app/periodic.json" "$stage/"

results="$project_root/results/qemu-boot/$variant-$head"
mkdir -p "$results"
docker run --rm -v linux-6.12:/src -v "$stage":/stage:ro -v "$results":/results \
    -e LINUX_COMMIT="$LINUX_COMMIT" -e VARIANT="$variant" "$image" bash -euo pipefail -c '
tree=/src/linux-boot
[[ -d $tree ]] || git -C /src/linux worktree add -q --detach $tree "$LINUX_COMMIT"
cd $tree
git reset -q --hard "$LINUX_COMMIT"
git clean -q -fd
shopt -s nullglob
for p in /stage/patches/*.patch; do git apply --index "$p"; done
out=/src/boot-build-$VARIANT
mk="make -s ARCH=x86_64 CROSS_COMPILE=x86_64-linux-gnu- O=$out -j$(nproc)"
mkdir -p $out
if [[ ! -f $out/.config ]]; then
    $mk defconfig >/dev/null
    scripts/config --file $out/.config -e CGROUP_SCHED -e FAIR_GROUP_SCHED \
        -e CFS_BANDWIDTH -e SCHED_AUTOGROUP -e SCHED_DEBUG -e SCHEDSTATS \
        -e PROVE_LOCKING -e DEBUG_ATOMIC_SLEEP -e DEBUG_LIST -e DEBUG_FS \
        -e DEVTMPFS -e BLK_DEV_INITRD -e RD_GZIP -d LOCALVERSION_AUTO \
        --set-str LOCALVERSION "-cis7000-$VARIANT-debug"
    $mk olddefconfig >/dev/null
fi
cp $out/.config /results/config
$mk bzImage > /results/build.log 2>&1 || { tail -40 /results/build.log; exit 1; }
root=/tmp/root
mkdir -p $root
tar -xf /stage/rootfs.tar -C $root
cp /stage/init /stage/smoke_scheduler.py /stage/periodic.json $root/
(cd $root && find . | cpio -o -H newc --quiet | gzip -1) > /tmp/initrd.gz
timeout 3600 qemu-system-x86_64 -machine q35 -cpu max -smp 4 -m 2048 \
    -kernel $out/arch/x86/boot/bzImage -initrd /tmp/initrd.gz \
    -append "console=ttyS0 panic=-1 oops=panic rdinit=/init" \
    -nographic -no-reboot > /results/console.log 2>&1 || true
'

raw_log="$results/console.log"
log="$results/console.normalized.log"
# Serial-console output uses CRLF. Preserve the raw capture and normalize checks.
LC_ALL=C tr -d '\r' < "$raw_log" > "$log"
status=0
grep -q '^== end' "$log" || { echo "Guest did not finish; see $log"; status=1; }
grep -q '^== smoke_exit 0' "$log" || { echo "Smoke checks failed"; status=1; }
for n in 0 4 8; do
    grep -q "^== workload competitors=$n rt-app_exit 0" "$log" ||
        { echo "rt-app workload failed with $n competitors"; status=1; }
done
grep -q '^== tainted 0' "$log" || { echo "Kernel tainted: $(grep '^== tainted' "$log")"; status=1; }
if grep -nE 'WARNING:|BUG:|Oops|possible circular|inconsistent lock state|possible recursive locking|suspicious RCU usage|INFO: |Call Trace' "$log"; then
    echo "Kernel warnings found"; status=1
fi
for t in latency_ns min_granularity_ns wakeup_granularity_ns; do
    if grep -qx "$t" "$log"; then
        echo "tunable present: $t"
    else
        echo "tunable absent: $t"
        [[ $variant != cfs ]] || status=1
    fi
done
echo "Log: $log"
[[ $status -eq 0 ]] && echo "PASS: $variant debug boot" || echo "FAIL: $variant debug boot"
exit $status
