#!/bin/bash
# Integration test against a real BIND 9, in a throwaway container.
# Usage: tests/integration/run.sh   (needs Docker; the repo is mounted read-only)
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
exec docker run --rm -v "${REPO}:/src:ro" ubuntu:24.04 bash /src/tests/integration/container.sh
