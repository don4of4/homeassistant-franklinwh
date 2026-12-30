#!/bin/sh
# Start a throwaway Home Assistant with this checkout, on a simulated house.
#
# Nothing reaches FranklinWH or a real aGate: the cloud, the aGate and its
# settings are tests/house.py, in the same process. Everything is gone when you
# stop it with Ctrl+C.
#
#   FWH_IMAGE  Home Assistant image. Default: the current stable release.
#   PORT       port on this computer. Default: 8123.
#   DOCKER     "sudo docker" or podman, if you need that.
set -eu

REPO="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${FWH_IMAGE:-ghcr.io/home-assistant/home-assistant:stable}"

# Only this computer can reach it: the password is "demo".
exec ${DOCKER:-docker} run --rm --init --name franklinwh-demo -p "127.0.0.1:${PORT:-8123}:8123" \
    -e PYTHONDONTWRITEBYTECODE=1 -v "$REPO:/src:ro" --entrypoint sh "$IMAGE" -c '
        mkdir -p /config/.storage /config/custom_components
        ln -s /src/custom_components/franklin_wh /config/custom_components/franklin_wh
        printf "%s\n" "default_config:" "homeassistant:" "  name: Demo house" > /config/configuration.yaml
        python -m homeassistant --script auth -c /config add demo demo >/dev/null
        echo "{\"version\":4,\"minor_version\":1,\"key\":\"onboarding\",\"data\":{\"done\":[\"user\",\"core_config\",\"analytics\",\"integration\"]}}" \
            > /config/.storage/onboarding
        exec python /src/tools/demo.py'
