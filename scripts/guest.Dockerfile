# x86-64 guest root filesystem for scripts/qemu-boot-check.sh: Python for the
# smoke checks and the pinned rt-app for a short periodic workload.
FROM --platform=linux/amd64 debian:bookworm-slim AS rt-app
ARG RT_APP_REPOSITORY
ARG RT_APP_COMMIT
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    git gcc make autoconf automake libtool pkg-config libjson-c-dev libc6-dev
RUN git clone -q "$RT_APP_REPOSITORY" /rt-app && cd /rt-app && \
    git checkout -q --detach "$RT_APP_COMMIT" && ./autogen.sh && ./configure && \
    make -j"$(nproc)" && test -x src/rt-app

FROM --platform=linux/amd64 debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 \
    libjson-c5 util-linux procps kmod && rm -rf /var/lib/apt/lists/*
COPY --from=rt-app /rt-app/src/rt-app /usr/local/bin/rt-app
