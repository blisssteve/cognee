#!/usr/bin/env bash
# Run focused tests only from committed source, in an ephemeral offline container.
set -euo pipefail
repo=$(git rev-parse --show-toplevel)
cd "$repo"
test -z "$(git status --porcelain)" || { echo 'Commit changes before testing' >&2; exit 1; }
PYTEST_SITE=${PYTEST_SITE:-/home/steve/cognee/.venv/lib/python3.11/site-packages}
for p in pytest _pytest pluggy iniconfig pytest_asyncio; do test -d "$PYTEST_SITE/$p" || { echo "Missing test dependency $p" >&2; exit 1; }; done
scratch=${TMPDIR:?Set TMPDIR to a private scratch directory}
ctx=$(mktemp -d "$scratch/stable166-isolation.XXXXXXXX")
trap 'rm -rf "$ctx"' EXIT
mkdir -p "$ctx/source" "$ctx/testdeps"
git archive HEAD | tar -x -C "$ctx/source"
for p in pytest _pytest pluggy iniconfig pytest_asyncio; do cp -R "$PYTEST_SITE/$p" "$ctx/testdeps/"; done
cp "$PYTEST_SITE/py.py" "$ctx/testdeps/"
cat > "$ctx/Dockerfile" <<'EOF'
FROM cognee-cognee:latest
COPY source /candidate
COPY testdeps /testdeps
WORKDIR /candidate
EOF
image="stable166-isolated-tests:$(git rev-parse --short=12 HEAD)"
docker build --network none -q -t "$image" "$ctx" >/dev/null
docker run --rm --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,size=512m --entrypoint /usr/bin/env "$image" -i PATH=/app/.venv/bin:/usr/bin:/bin HOME=/tmp PYTHONPATH=/candidate:/testdeps PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 SYSTEM_ROOT_DIRECTORY=/tmp/system DATA_ROOT_DIRECTORY=/tmp/data /app/.venv/bin/python -m pytest -p pytest_asyncio.plugin -c /dev/null --confcutdir=cognee/tests/unit/migration -o cache_dir=/tmp/pytest-cache "$@"
