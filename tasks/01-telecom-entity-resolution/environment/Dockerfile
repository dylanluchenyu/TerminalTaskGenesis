FROM debian:bookworm-slim
WORKDIR /app
RUN ["/bin/sh", "-ec", "apt-get update && apt-get install -y --no-install-recommends python3 bash && rm -rf /var/lib/apt/lists/*"]
RUN ["mkdir", "-p", "/app/input_snapshots"]
