#!/bin/sh
# Run this checkout's CLI with its own Python environment.
set -eu

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
project_python="$repo_dir/.venv/bin/python"

if [ ! -x "$project_python" ]; then
    printf '%s\n' \
        "Project Python environment is missing: $project_python" \
        "From $repo_dir, install it with:" \
        "uv sync --locked --extra human --link-mode copy" >&2
    exit 1
fi

cd "$repo_dir"
exec "$project_python" -m zepuppeteer "$@"
