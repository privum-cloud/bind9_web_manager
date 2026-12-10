#!/bin/bash
# Integration test against a real BIND 9, in a throwaway container.
# Usage: tests/integration/run.sh [image]   (needs Docker; the repo is mounted read-only)
# The image defaults to ubuntu:24.04; CI also runs debian:13 (Python 3.13, BIND 9.20).
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE="${1:-ubuntu:24.04}"
exec docker run --rm -v "${REPO}:/src:ro" "$IMAGE" bash /src/tests/integration/container.sh
