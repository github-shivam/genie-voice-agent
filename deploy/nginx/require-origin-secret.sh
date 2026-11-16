#!/bin/sh
# Runs when the web container starts: the nginx image runs /docker-entrypoint.d/*.sh in order and
# stops if one fails. frontend/Dockerfile installs this as 05-..., before 20-envsubst-on-templates.sh
# writes the config.
#
# With an empty ORIGIN_VERIFY_SECRET the X-Origin-Verify map key is "", which every request without
# the header matches, so the CloudFront-only check would silently let everything through. The
# container therefore refuses to start without a secret. Local runs, where there is no CloudFront,
# opt out with ALLOW_NO_ORIGIN_SECRET=1 (deploy/docker-compose.build.yml sets it).
set -eu

secret=$(printf '%s' "${ORIGIN_VERIFY_SECRET:-}" | tr -d '[:space:]')
if [ -n "$secret" ]; then
    exit 0
fi

if [ "${ALLOW_NO_ORIGIN_SECRET:-}" = "1" ]; then
    echo "$0: ORIGIN_VERIFY_SECRET is empty and ALLOW_NO_ORIGIN_SECRET=1: requests are not checked for X-Origin-Verify (local runs only)." >&2
    exit 0
fi

echo "$0: ORIGIN_VERIFY_SECRET is empty, so nginx could not tell CloudFront's requests from anyone else's. Set it in /opt/genie/.env to the X-Origin-Verify value on the CloudFront origin (see docs/deploy.md). For a local run without CloudFront, set ALLOW_NO_ORIGIN_SECRET=1." >&2
exit 1
