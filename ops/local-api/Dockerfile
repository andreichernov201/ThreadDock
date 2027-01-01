# Test-only official Telegram Bot API build; context is the pinned upstream tree.
ARG BASE=docker.io/library/debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
FROM ${BASE} AS build
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential clang lld cmake ninja-build gperf libssl-dev zlib1g-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY . .
RUN --network=none cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ -DCMAKE_EXE_LINKER_FLAGS=-fuse-ld=lld \
    && cmake --build /build --target telegram-bot-api --parallel 2

FROM ${BASE}
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates libssl3t64 zlib1g libstdc++6 libgcc-s1 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 api && useradd --uid 10001 --gid api --no-create-home api \
    && install -d -o 10001 -g 10001 -m 0700 /var/lib/telegram-bot-api
COPY --from=build /build/telegram-bot-api /usr/local/bin/telegram-bot-api
USER 10001:10001
RUN telegram-bot-api --version 2>&1 | grep -F '10.5'
ENTRYPOINT ["/usr/local/bin/telegram-bot-api"]
CMD ["--local", "--http-port=8081", "--dir=/var/lib/telegram-bot-api", "--temp-dir=/var/lib/telegram-bot-api/tmp", "--verbosity=0"]
