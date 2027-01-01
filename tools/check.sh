#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync basedpyright --level error
uv run --no-sync vulture
uv run --no-sync xenon --max-absolute C --max-modules B --max-average A minerva lazar_library
uv run --no-sync pytest
