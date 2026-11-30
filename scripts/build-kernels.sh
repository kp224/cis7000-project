#!/usr/bin/env bash
# Build both full kernels on the x86-64 CloudLab node; does not install them.
set -euo pipefail
project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
SERIES=${SERIES:-6.6}
case "$SERIES" in
    6.6) suffix=; cfs_suffix=; source_env=kernel-source.env ;;
    6.12) suffix=-6.12; cfs_suffix=-6.12-build; source_env=kernel-source-6.12.env ;;
    *) echo "Unsupported SERIES: $SERIES (expected 6.6 or 6.12)." >&2; exit 1 ;;
esac
source "$project_root/configs/$source_env"
[[ $(uname -s) == Linux && $(uname -m) == x86_64 ]] || {
    echo 'Run this on the x86-64 Linux test node.' >&2; exit 1;
}
jobs=${JOBS:-8}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo 'JOBS must be positive.' >&2; exit 1; }
# The project now uses one hardware type for every fresh dataset.
node_type=${NODE_TYPE:-m510}
[[ "$node_type" == m510 ]] || { echo 'This project requires an m510 node.' >&2; exit 1; }
drivers=(BLK_DEV_NVME MLX4_EN)
common="$project_root/work/kernel-config$suffix"
results="$project_root/results/cloudlab-build$suffix"
mkdir -p "$common" "$results"

# The 6.12 config must use the exact saved 6.6 baseline, including on cache hits.
if [[ $SERIES == 6.12 ]]; then
    baseline="$project_root/results/cloudlab-build"
    baseline_manifest="$common/ready.config.baseline.sha256"
    for input in seed.config lsmod.txt; do
        [[ -f "$baseline/$input" ]] || {
            echo "SERIES=6.12 requires both 6.6 baseline files; missing: $baseline/$input" >&2
            exit 1
        }
    done
    baseline_hashes=$(cd "$baseline" && sha256sum seed.config lsmod.txt)
    if [[ -f "$common/ready.config" ]]; then
        [[ -f "$baseline_manifest" && $(cat "$baseline_manifest") == "$baseline_hashes" ]] || {
            echo "Refusing cached 6.12 config: baseline hashes are missing or differ from $baseline. Remove $common/ready.config to regenerate." >&2
            exit 1
        }
    fi
fi

for variant in eevdf cfs; do
    tree="$project_root/work/linux-$variant$suffix"
    [[ $variant != cfs ]] || tree="$project_root/work/linux-cfs$cfs_suffix"
    status=$(git -C "$tree" status --porcelain)
    [[ -z "$status" && -f "$tree/Makefile" ]] || {
        echo "$tree must be clean and fully checked out." >&2; exit 1;
    }
done
[[ $(git -C "$project_root/work/linux-eevdf$suffix" rev-parse HEAD) == "$LINUX_COMMIT" ]]
if [[ $SERIES == 6.6 ]]; then
    [[ $(git -C "$project_root/work/linux-cfs$cfs_suffix" rev-parse 'HEAD^{tree}') == \
    2519def936d64df42abe40b623249424845e5e6c ]]
else
    tree="$project_root/work/linux-cfs$cfs_suffix"
    git -C "$tree" merge-base --is-ancestor "$LINUX_COMMIT" HEAD
    patch_count=$(awk 'END { print NR }' "$project_root/patches/cfs-$SERIES/series")
    [[ $patch_count -gt 0 && $(git -C "$tree" rev-list --count "$LINUX_COMMIT..HEAD") == "$patch_count" ]]
    git -C "$tree" rev-parse 'HEAD^{tree}' | tee "$results/cfs.tree"
fi

# Derive the shared config once, retaining this node's loaded drivers.
config="$common/ready.config"
if [[ ! -f "$config" ]]; then
    if [[ $SERIES == 6.12 ]]; then
        cp "$project_root/results/cloudlab-build/seed.config" "$results/seed.config"
    else
        cp "/boot/config-$(uname -r)" "$results/seed.config"
    fi
    cp "$results/seed.config" "$common/.config"
    if [[ $SERIES == 6.12 ]]; then
        cp "$project_root/results/cloudlab-build/lsmod.txt" "$results/lsmod.txt"
    else
        lsmod > "$results/lsmod.txt"
    fi
    tree="$project_root/work/linux-eevdf$suffix"
    make -C "$tree" O="$common" LOCALVERSION= olddefconfig
    make -C "$tree" O="$common" LOCALVERSION= \
        LSMOD="$results/lsmod.txt" localmodconfig </dev/null
    "$tree/scripts/config" --file "$common/.config" \
        --disable DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT --disable DEBUG_INFO_DWARF4 \
        --disable DEBUG_INFO_DWARF5 --disable DEBUG_INFO_BTF \
        --disable DEBUG_INFO_BTF_MODULES --enable DEBUG_INFO_NONE \
        --set-str SYSTEM_TRUSTED_KEYS '' --set-str SYSTEM_REVOCATION_KEYS '' \
        --disable MODULE_SIG --disable LOCALVERSION_AUTO \
        --enable SCHED_DEBUG --enable SCHEDSTATS
    make -C "$tree" O="$common" LOCALVERSION= olddefconfig
    config="$common/.config"
fi

# Check cached configs too, so changing NODE_TYPE cannot skip driver checks.
for key in "${drivers[@]}" EXT4_FS SERIAL_8250_CONSOLE EFI BLK_DEV_INITRD NFS_FS; do
    grep -Eq "^CONFIG_${key}=[ym]$" "$config" || {
        echo "Missing required driver for $node_type: CONFIG_$key" >&2; exit 1;
    }
done
for key in FTRACE TRACING EVENT_TRACING TRACEPOINTS; do
    grep -q "^CONFIG_${key}=y$" "$config" || {
        echo "Missing scheduler tracing support: CONFIG_$key" >&2; exit 1;
    }
done
if [[ "$config" != "$common/ready.config" ]]; then
    if [[ $SERIES == 6.12 ]]; then
        # Bind the cache to the inputs actually used, and detect baseline changes.
        [[ $(cd "$results" && sha256sum seed.config lsmod.txt) == "$baseline_hashes" &&
           $(cd "$baseline" && sha256sum seed.config lsmod.txt) == "$baseline_hashes" ]] || {
            echo '6.6 baseline inputs changed during config generation; refusing to cache.' >&2
            exit 1
        }
        printf '%s\n' "$baseline_hashes" > "$baseline_manifest"
    fi
    cp "$config" "$common/ready.config"
fi
printf '%s\n' "$node_type" > "$results/node-type.txt"
gcc --version > "$results/compiler.txt"
for variant in eevdf cfs; do
    tree="$project_root/work/linux-$variant$suffix"
    [[ $variant != cfs ]] || tree="$project_root/work/linux-cfs$cfs_suffix"
    out="$project_root/work/build-$variant$suffix"
    mkdir -p "$out"
    cp "$common/ready.config" "$out/.config"
    "$tree/scripts/config" --file "$out/.config" --set-str LOCALVERSION "-cis7000-$variant"
    make -C "$tree" O="$out" LOCALVERSION= olddefconfig
    release=$(make -s -C "$tree" O="$out" LOCALVERSION= kernelrelease)
    [[ $release == "$SERIES.0-cis7000-$variant" ]]
    cp "$out/.config" "$results/$variant.config"
    make -C "$tree" O="$out" LOCALVERSION= -j"$jobs" bzImage modules \
        2>&1 | tee "$results/$variant.log"
    printf '%s\n' "$release" > "$results/$variant.release"
done
diff -u <(grep -v '^CONFIG_LOCALVERSION=' "$results/eevdf.config") \
    <(grep -v '^CONFIG_LOCALVERSION=' "$results/cfs.config")
echo 'Both kernels built with matching configs (apart from their release names).'
