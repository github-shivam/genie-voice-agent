#!/usr/bin/env bash
# Runs on the EC2 instance. The GitHub Actions deploy job pipes it over SSH:
#   ssh ubuntu@<host> "bash -s -- <tag>" < deploy/remote-deploy.sh
# It expects docker-compose.yml, fetch-backend-env.sh and .env in /opt/genie (the job copies the
# first two), and the job to have logged in to ghcr.io first. It rewrites backend.env from Secrets
# Manager when BACKEND_SECRET_ID is set in .env, and otherwise uses the hand-written backend.env.
# It never touches the accounts volume.
set -euo pipefail

TAG="${1:?usage: remote-deploy.sh <image-tag>}"
if ! [[ "$TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "Not a valid image tag: $TAG" >&2
  exit 1
fi

cd /opt/genie
for f in docker-compose.yml fetch-backend-env.sh .env; do
  if [ ! -f "$f" ]; then
    echo "Missing /opt/genie/$f (see docs/deploy.md)" >&2
    exit 1
  fi
done

# The settings first: if the secret cannot be read, nothing has been changed yet.
bash ./fetch-backend-env.sh --if-configured
if [ ! -f backend.env ]; then
  echo "Missing /opt/genie/backend.env: set BACKEND_SECRET_ID in /opt/genie/.env, or write the file by hand (see docs/deploy.md)" >&2
  exit 1
fi

# A TAG in the environment wins over the one in .env, so the new version is only written to .env
# once it has been pulled and started.
export TAG
echo "Deploying $TAG"
docker compose pull
docker compose up -d --remove-orphans

# Remember what is running, for a later manual `docker compose up -d`.
if grep -q '^TAG=' .env; then
  sed -i "s/^TAG=.*/TAG=${TAG}/" .env
else
  echo "TAG=${TAG}" >> .env
fi

echo "Waiting for http://localhost:8000/health"
for _ in $(seq 1 30); do
  if curl -fsS --max-time 3 http://localhost:8000/health >/dev/null 2>&1; then
    echo "Healthy."
    docker compose ps
    docker image prune -f >/dev/null
    exit 0
  fi
  sleep 2
done

echo "The app did not become healthy within 60 s." >&2
docker compose ps >&2
docker compose logs --tail 100 >&2
exit 1
