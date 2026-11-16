#!/usr/bin/env bash
# One-time setup of an Ubuntu 24.04 EC2 instance for Voice AI Genie. Safe to run again.
#   scp deploy/ec2-setup.sh ubuntu@<elastic-ip>:~
#   ssh ubuntu@<elastic-ip> "sudo bash ec2-setup.sh"
# Installs Docker Engine, the Compose plugin and the AWS CLI (to read the settings from Secrets
# Manager), creates /opt/genie and /opt/genie/.env (with a fresh ORIGIN_VERIFY_SECRET and
# BACKEND_SECRET_ID=genie/backend), and lets the login user run docker. See docs/deploy.md.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run it with sudo: sudo bash $0" >&2
  exit 1
fi

DEPLOY_USER="${SUDO_USER:-ubuntu}"
APP_DIR=/opt/genie
ENV_FILE="$APP_DIR/.env"

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
  echo "Installing Docker Engine and the Compose plugin..."
  apt-get update
  apt-get install -y ca-certificates curl openssl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${UBUNTU_CODENAME:-$VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

systemctl enable --now docker
usermod -aG docker "$DEPLOY_USER"

# fetch-backend-env.sh reads the backend settings from Secrets Manager with the AWS CLI and
# python3 (python3 ships with Ubuntu; installed here in case it was removed).
if ! command -v python3 >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
  apt-get update
  apt-get install -y python3 curl
fi
if ! command -v aws >/dev/null 2>&1 && [ ! -x /snap/bin/aws ]; then
  echo "Installing the AWS CLI..."
  snap install aws-cli --classic
fi

install -d -o "$DEPLOY_USER" -g "$DEPLOY_USER" -m 750 "$APP_DIR"

if [ ! -f "$ENV_FILE" ]; then
  printf 'TAG=latest\nORIGIN_VERIFY_SECRET=\n' > "$ENV_FILE"
fi
# Name of the Secrets Manager secret with the backend settings. Added once; set it empty in .env
# to write backend.env by hand instead.
if ! grep -q '^BACKEND_SECRET_ID=' "$ENV_FILE"; then
  echo "BACKEND_SECRET_ID=genie/backend" >> "$ENV_FILE"
fi
if ! grep -q '^BACKEND_SECRET_REGION=' "$ENV_FILE"; then
  echo "BACKEND_SECRET_REGION=" >> "$ENV_FILE"
fi
if ! grep -q '^ORIGIN_VERIFY_SECRET=.' "$ENV_FILE"; then
  secret="$(openssl rand -hex 32)"
  if grep -q '^ORIGIN_VERIFY_SECRET=' "$ENV_FILE"; then
    sed -i "s/^ORIGIN_VERIFY_SECRET=.*/ORIGIN_VERIFY_SECRET=${secret}/" "$ENV_FILE"
  else
    echo "ORIGIN_VERIFY_SECRET=${secret}" >> "$ENV_FILE"
  fi
  echo "Generated a new ORIGIN_VERIFY_SECRET."
fi
chown "$DEPLOY_USER:$DEPLOY_USER" "$ENV_FILE"
chmod 600 "$ENV_FILE"

echo
echo "Docker: $(docker --version)"
echo "Compose: $(docker compose version)"
echo "AWS CLI: $(PATH="$PATH:/snap/bin" aws --version 2>&1)"
echo
echo "Put this value in the CloudFront origin's custom header X-Origin-Verify:"
grep '^ORIGIN_VERIFY_SECRET=' "$ENV_FILE" | cut -d= -f2-
echo
secret_id="$(grep '^BACKEND_SECRET_ID=' "$ENV_FILE" | tail -n 1 | cut -d= -f2-)"
if [ -n "$secret_id" ]; then
  echo "Backend settings are read from the Secrets Manager secret '$secret_id' at every deploy."
  echo "Create it if you have not yet (see docs/deploy.md); the instance role must be allowed to read it."
elif [ ! -f "$APP_DIR/backend.env" ]; then
  echo "Next: create $APP_DIR/backend.env from backend/.env.example (see docs/deploy.md)."
fi
echo "Log out and back in once so '$DEPLOY_USER' can run docker without sudo."
