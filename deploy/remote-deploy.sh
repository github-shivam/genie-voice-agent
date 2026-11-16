#!/usr/bin/env bash
# Runs on the EC2 instance. The GitHub Actions deploy job pipes it over SSH:
#   ssh ubuntu@<host> "bash -s -- <tag>" < deploy/remote-deploy.sh
# The job first copies docker-compose.yml (from the commit whose images are deployed, which for a
# rollback is an older one) and fetch-backend-env.sh to /opt/genie/incoming/ and logs in to ghcr.io.
# /opt/genie/.env must exist. The script rewrites backend.env from Secrets Manager
# when BACKEND_SECRET_ID is set in .env, and otherwise uses the hand-written backend.env.
#
# TAG in .env always names the last version that passed the health check. If the new version does
# not become healthy, the script puts the previous docker-compose.yml and TAG back, starts them
# again and exits with an error. After a healthy deploy it deletes the images of all other versions.
# It never touches the accounts volume.
set -euo pipefail

TAG="${1:?usage: remote-deploy.sh <image-tag>}"
if ! [[ "$TAG" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "Not a valid image tag: $TAG" >&2
  exit 1
fi

cd /opt/genie
for f in incoming/docker-compose.yml incoming/fetch-backend-env.sh .env; do
  if [ ! -f "$f" ]; then
    echo "Missing /opt/genie/$f (see docs/deploy.md)" >&2
    exit 1
  fi
done

# Value of NAME in .env (the last line wins), without quotes or whitespace. Empty if absent.
setting() {
  sed -n "s/^$1=//p" .env | tail -n 1 | tr -d "\"'[:space:]"
}

# The version running now, to go back to if the new one fails. Compose uses `latest` without a TAG.
PREV_TAG=$(setting TAG)
PREV_TAG=${PREV_TAG:-latest}

# The web container refuses to start without the CloudFront secret (nginx/require-origin-secret.sh).
# Check it here, before anything is pulled or replaced, so the running version stays up.
if [ -z "$(setting ORIGIN_VERIFY_SECRET)" ]; then
  echo "ORIGIN_VERIFY_SECRET is empty in /opt/genie/.env: set it to the X-Origin-Verify value on the CloudFront origin (see docs/deploy.md)" >&2
  exit 1
fi

# The settings first: if the secret cannot be read, nothing has been changed yet.
# fetch-backend-env.sh only writes backend.env, so the new copy is not rolled back.
mv -f incoming/fetch-backend-env.sh fetch-backend-env.sh
bash ./fetch-backend-env.sh --if-configured
if [ ! -f backend.env ]; then
  echo "Missing /opt/genie/backend.env: set BACKEND_SECRET_ID in /opt/genie/.env, or write the file by hand (see docs/deploy.md)" >&2
  exit 1
fi

# nginx (port 8000) answers /health from the backend, so this checks both containers.
wait_healthy() {
  echo "Waiting for http://localhost:8000/health"
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 3 http://localhost:8000/health >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

# Puts the previous compose file and version back. .env still holds PREV_TAG, because it is only
# updated after the health check passes. Always exits with an error: the deploy failed.
roll_back() {
  echo "$1" >&2
  docker compose ps >&2 || true
  docker compose logs --tail 100 >&2 || true
  if [ -f docker-compose.yml.prev ]; then
    mv -f docker-compose.yml.prev docker-compose.yml
  fi
  echo "Rolling back to $PREV_TAG" >&2
  # --pull never: the previous images are still on the instance, and `latest` on ghcr.io may
  # already be the version that just failed.
  if TAG="$PREV_TAG" docker compose up -d --pull never --remove-orphans && wait_healthy; then
    echo "Rolled back: $PREV_TAG is running and healthy. $TAG was not deployed." >&2
  else
    echo "The rollback to $PREV_TAG did not become healthy either. The app is DOWN." >&2
    docker compose ps >&2 || true
    docker compose logs --tail 100 >&2 || true
  fi
  exit 1
}

# A TAG in the environment wins over the one in .env, so .env keeps the previous version until the
# new one is healthy. Pull before replacing the compose file: a failed pull changes nothing.
export TAG
echo "Deploying $TAG (running now: $PREV_TAG)"
docker compose --file incoming/docker-compose.yml --project-directory . pull

cp -f docker-compose.yml docker-compose.yml.prev 2>/dev/null || true
mv -f incoming/docker-compose.yml docker-compose.yml

if ! docker compose up -d --remove-orphans; then
  roll_back "Starting $TAG failed."
fi
if ! wait_healthy; then
  roll_back "$TAG did not become healthy within 60 s."
fi

echo "Healthy."
# Remember what is running, for a later manual `docker compose up -d` and the next rollback.
if grep -q '^TAG=' .env; then
  sed -i "s/^TAG=.*/TAG=${TAG}/" .env
else
  echo "TAG=${TAG}" >> .env
fi
rm -f docker-compose.yml.prev
docker compose ps

# Delete the images of every other version. `docker image prune` only deletes untagged images, and
# each deploy leaves its :<sha> images tagged, so they would pile up until the disk is full. Only
# the version now running is kept: the next deploy rolls back to it with --pull never. Older ones
# are on ghcr.io. Docker refuses to delete an image that a container still uses.
for repo in $(docker compose config --images | sed 's/:[^:/]*$//' | sort -u); do
  docker image ls --format '{{.Tag}}' "$repo" | while read -r old; do
    case "$old" in "$TAG" | "<none>") continue ;; esac
    docker image rm "$repo:$old" >/dev/null || echo "Could not delete $repo:$old" >&2
  done
done
docker image prune -f >/dev/null
