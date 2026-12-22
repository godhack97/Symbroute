FROM rust@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
COPY tools.json ./tools.json
RUN --mount=type=cache,id=graphify-cargo-registry,target=/usr/local/cargo/registry --mount=type=cache,id=graphify-cargo-target,target=/build/target cargo build --locked --release -j 2 && cp target/release/symbroute /build/symbroute

FROM debian:bookworm-slim AS api
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* && useradd --uid 10001 --create-home symbroute
WORKDIR /service
COPY schema.sql ./schema.sql
COPY --from=builder /build/symbroute /usr/local/bin/symbroute
USER symbroute
EXPOSE 7781
CMD ["symbroute"]

FROM python:3.12-slim AS importer
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
# Upstream extractor is an explicit dependency, not vendored or renamed.
RUN pip install --no-cache-dir 'graphifyy @ git+https://github.com/Graphify-Labs/graphify.git@2229fd5871a460d383406b889fe3ba1f7108a418' 'psycopg[binary]>=3.2,<4' 'httpx>=0.28,<1'
WORKDIR /service
COPY schema.sql ./schema.sql
COPY importer ./
COPY tests ./tests
COPY --from=builder /build/symbroute /usr/local/bin/symbroute
RUN useradd --uid 10001 --create-home symbroute && mkdir /data && chown symbroute /data
USER symbroute
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/service
CMD ["python","sync.py"]
