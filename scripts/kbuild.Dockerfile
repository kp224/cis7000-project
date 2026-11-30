# Local x86-64 cross-build image for scripts/check-sched-build.sh.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libc6-dev gcc-x86-64-linux-gnu binutils-x86-64-linux-gnu make bc bison \
    flex libssl-dev libelf-dev git ca-certificates python3 cpio kmod perl \
    xz-utils qemu-system-x86 && rm -rf /var/lib/apt/lists/*
