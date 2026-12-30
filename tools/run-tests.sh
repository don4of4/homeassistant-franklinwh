#!/bin/sh
# Run the test suite in a throwaway container of the Home Assistant image.
#
# The image has everything the tests need except pytest, so a small image with
# pytest on top is built first (cached after the first run). The repository is
# mounted read-only and the container has no network. A running Home Assistant
# is only asked which image it uses; nothing is copied into it or run in it.
#
#   FWH_IMAGE      image to test against. Default: the one FWH_CONTAINER runs,
#                  or the current stable release if there is no such container.
#   FWH_CONTAINER  name of your Home Assistant container.
#   DOCKER         "sudo docker" or podman, if you need that.
#
# Arguments are passed to pytest.
set -eu

DOCKER="${DOCKER:-docker}"
CONTAINER="${FWH_CONTAINER:-ix-home-assistant-home-assistant-1}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"

IMAGE="${FWH_IMAGE:-$($DOCKER inspect -f '{{.Config.Image}}' "$CONTAINER" 2>/dev/null || true)}"
IMAGE="${IMAGE:-ghcr.io/home-assistant/home-assistant:stable}"
echo "Testing against $IMAGE"
# One tag per version, so that two versions can be tested at the same time.
TEST_IMAGE="franklinwh-tests:$(printf %s "${IMAGE##*/}" | tr -c 'A-Za-z0-9_.-' -)"

printf 'FROM %s\nRUN python -m pip install --no-cache-dir pytest\n' "$IMAGE" |
    $DOCKER build -q -t "$TEST_IMAGE" - >/dev/null

exec $DOCKER run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$REPO:/src:ro" -w /src --entrypoint python "$TEST_IMAGE" \
    -m pytest tests -q -p no:cacheprovider "$@"
