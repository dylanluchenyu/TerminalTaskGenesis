#!/bin/sh
set -eu
bundle=/tests
python=/opt/rewardkit/venv/bin/python
if [ "$#" -gt 0 ]; then
    exec "$python" -I "$bundle/runner.py" "$@"
fi
mkdir -p /logs/verifier
chmod 700 /tests /logs/verifier
rm -f /logs/verifier/reward.json /logs/verifier/reward-details.json /logs/verifier/reward.txt /logs/verifier/checker-error.json
SUBMISSION=/app
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -Rp "$bundle/inputs" "$work/base"
(
    cd "$work/base"
rm -rf -- ./entity_resolver.py
cp -Rp "$SUBMISSION/." .
)
uid=$(id -u)
find "$work/base" ! -user "$uid" -exec chown -h "$uid:$(id -g)" {} +
# Keep the uploaded tree outside the path used by isolated reruns.
cd /
mv /app "$work/handoff"
trap 'mv "$work/handoff" /app && rm -rf "$work"' EXIT
"$python" -I "$bundle/runner.py" "$work/base" "$work/handoff"
