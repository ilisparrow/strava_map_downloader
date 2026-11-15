#!/usr/bin/env bash
# Start a local Garage with a strava-inbox bucket and write dev/.env for the hub.
#   dev/setup.sh            then: dev/run_hub.sh
#   dev/setup.sh --down     removes everything
cd "$(dirname "$0")"
if [ "$1" = "--down" ]; then
  docker compose down
  rm -rf garage-data garage.toml .env work
  exit 0
fi
if [ ! -f garage.toml ]; then
  cat > garage.toml <<TOML
metadata_dir = "/var/lib/garage/meta"
data_dir = "/var/lib/garage/data"
db_engine = "lmdb"
replication_factor = 1
rpc_bind_addr = "[::]:3901"
rpc_public_addr = "127.0.0.1:3901"
rpc_secret = "$(openssl rand -hex 32)"
[s3_api]
s3_region = "garage"
api_bind_addr = "[::]:3900"
TOML
fi
docker compose up -d
g() { docker exec strava-dev-garage /garage "$@" 2>/dev/null; }
until g status >/dev/null; do sleep 1; done
if ! g bucket info strava-inbox >/dev/null; then
  node=$(g status | awk '/HEALTHY NODES/{getline; getline; print $1}')
  g layout assign -z dev -c 1G "$node" >/dev/null
  g layout apply --version 1 >/dev/null
  g bucket create strava-inbox >/dev/null
  out=$(g key create strava-hub)
  g bucket allow --read --write strava-inbox --key strava-hub >/dev/null
  cat > .env <<ENV
S3_INTERNAL_ENDPOINT=http://127.0.0.1:3900
S3_PUBLIC_ENDPOINT=http://127.0.0.1:3900
S3_BUCKET=strava-inbox
S3_KEY_ID=$(echo "$out" | awk '/Key ID/{print $NF}')
S3_SECRET=$(echo "$out" | awk '/Secret key/{print $NF}')
ADMIN_TOKEN=dev-admin-token
PUBLIC_URL=http://127.0.0.1:8000
DB_PATH=$PWD/work/hub.sqlite
ENV
fi
echo "Garage ready, hub env in dev/.env"
