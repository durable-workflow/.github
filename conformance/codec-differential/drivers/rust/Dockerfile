# Rust SDK decoder for the codec differential harness. Cargo.lock pins the
# published crate and its dependencies.
FROM rust:1.89-bookworm@sha256:948f9b08a66e7fe01b03a98ef1c7568292e07ec2e4fe90d88c07bb14563c84ff AS build
# A shared builder can cap build parallelism, for example with CARGO_BUILD_JOBS=4.
ARG CARGO_BUILD_JOBS
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --release --locked \
    && cargo tree --locked --depth 0 -i durable-workflow

FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
COPY --from=build /build/target/release/decode /usr/local/bin/decode
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/decode"]
