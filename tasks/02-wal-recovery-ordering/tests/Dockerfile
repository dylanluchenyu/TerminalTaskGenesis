FROM python:3.13.1-slim-bookworm
WORKDIR /app
RUN ["/bin/sh", "-ec", "set -eu\nif ! command -v bash >/dev/null 2>&1; then apt-get update && apt-get install -y --no-install-recommends bash && rm -rf /var/lib/apt/lists/*; fi"]
COPY --from=ghcr.io/astral-sh/uv@sha256:95f2aa1fe59274951cfe9b0cbc7972e879ff1004bc8945d130a32eb0dbd85945 /uv /opt/ttg-uv
RUN export UV_PYTHON_INSTALL_DIR=/opt/rewardkit/python UV_NO_CACHE=1 UV_HTTP_TIMEOUT=240 && /opt/ttg-uv venv --managed-python --python 3.12 /opt/rewardkit/venv && /opt/ttg-uv pip install --python /opt/rewardkit/venv/bin/python 'harbor-rewardkit==0.2.4' 'jsonschema>=4.18' && rm /opt/ttg-uv
ENV LITELLM_LOCAL_MODEL_COST_MAP=True
RUN ["mkdir", "-p", "/tests/inputs/input"]
COPY . /tests/
RUN /bin/sh -n /tests/test.sh && /opt/rewardkit/venv/bin/python -I -m py_compile /tests/runner.py /tests/criteria/checks.py
