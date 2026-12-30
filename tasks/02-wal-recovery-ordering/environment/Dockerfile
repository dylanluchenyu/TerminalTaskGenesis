FROM python:3.13.1-slim-bookworm
WORKDIR /app
RUN ["/bin/sh", "-ec", "set -eu\nif ! command -v bash >/dev/null 2>&1; then apt-get update && apt-get install -y --no-install-recommends bash && rm -rf /var/lib/apt/lists/*; fi"]
RUN ["mkdir", "-p", "/app/input"]
COPY workspace/ /app/
