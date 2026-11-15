#!/usr/bin/env bash
# Deploy strava_hub. Lives in ~/strava_hub on the VPS.
#
# GitHub Actions calls it through a forced-command SSH key (see README), so the
# CI key can do nothing but this:
#     echo "$GHCR_TOKEN" | ssh ubuntu@vps <image-tag>
# By hand:  cd ~/strava_hub && ./deploy.sh [image-tag]   (default: current tag)
cd "$(dirname "$0")"

TAG="${SSH_ORIGINAL_COMMAND:-$1}"
if [ -z "$TAG" ]; then
  TAG=$(sed -n 's/^IMAGE_TAG=//p' .env 2>/dev/null)
fi
TAG="${TAG:-latest}"
if [[ ! "$TAG" =~ ^[A-Za-z0-9._-]{1,64}$ ]]; then
  echo "refusing tag: $TAG"
  exit 1
fi

TOKEN=""
if [ ! -t 0 ]; then
  read -r -t 5 TOKEN
fi

if [ -n "$TOKEN" ]; then
  echo "$TOKEN" | docker login ghcr.io -u ilisparrow --password-stdin >/dev/null || exit 1
fi
echo "IMAGE_TAG=$TAG" > .env
docker compose pull
PULLED=$?
if [ -n "$TOKEN" ]; then
  docker logout ghcr.io >/dev/null
fi
if [ $PULLED -ne 0 ]; then
  echo "pull failed"
  exit 1
fi
docker compose down
docker compose up -d

for i in $(seq 30); do
  if curl -fsS http://172.17.0.1:8150/api/health >/dev/null 2>&1; then
    echo "strava_hub $TAG is up"
    exit 0
  fi
  sleep 1
done
echo "strava_hub did not become healthy"
docker compose logs --tail 50
exit 1
