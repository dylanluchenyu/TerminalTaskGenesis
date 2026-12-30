FROM debian:bookworm-slim
WORKDIR /app
RUN ["/bin/sh", "-ec", "apt-get update && apt-get install -y --no-install-recommends python3 && rm -rf /var/lib/apt/lists/*"]
COPY --from=ghcr.io/astral-sh/uv@sha256:95f2aa1fe59274951cfe9b0cbc7972e879ff1004bc8945d130a32eb0dbd85945 /uv /opt/ttg-uv
RUN export UV_PYTHON_INSTALL_DIR=/opt/rewardkit/python UV_NO_CACHE=1 UV_HTTP_TIMEOUT=240 && /opt/ttg-uv venv --managed-python --python 3.12 /opt/rewardkit/venv && /opt/ttg-uv pip install --python /opt/rewardkit/venv/bin/python 'harbor-rewardkit==0.2.4' 'jsonschema>=4.18' && rm /opt/ttg-uv
ENV LITELLM_LOCAL_MODEL_COST_MAP=True
COPY . /tests/
RUN /bin/sh -n /tests/test.sh && /opt/rewardkit/venv/bin/python -I -m py_compile /tests/runner.py /tests/criteria/checks.py && /opt/rewardkit/venv/bin/python -I /tests/runner.py --syntax
