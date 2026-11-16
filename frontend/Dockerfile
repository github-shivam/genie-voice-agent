# The web container: the built React app served by nginx, which also proxies /api and /health to
# the backend container. Build from the repository root, because the nginx config lives in deploy/:
#   docker build -f frontend/Dockerfile .
# (frontend/Dockerfile.dockerignore decides what is sent from the root.) See docs/deploy.md.

FROM node:24-slim AS build
WORKDIR /src

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

# Vite bakes VITE_* values in at build time (see frontend/.env.example). GitHub Actions passes these
# from the repository variables of the same names; the defaults match the app's own defaults.
ARG VITE_VOICE_BARGE_IN=false
ARG VITE_VOICE_INTERRUPT=true
ENV VITE_VOICE_BARGE_IN=$VITE_VOICE_BARGE_IN \
    VITE_VOICE_INTERRUPT=$VITE_VOICE_INTERRUPT

COPY frontend/ ./
# prebuild copies the voice-activity model and WebAssembly files into public/vad/, so they end up
# in dist/vad/.
RUN npm run build


FROM nginx:alpine

# The official image fills in templates/*.template into conf.d/ when it starts. Only this variable
# is substituted, so nginx's own $variables in the template are left alone. ORIGIN_VERIFY_SECRET is
# the secret CloudFront sends. The container refuses to start while it is empty, unless
# ALLOW_NO_ORIGIN_SECRET=1 (local runs only; see deploy/nginx/require-origin-secret.sh).
ENV NGINX_ENVSUBST_FILTER=^ORIGIN_VERIFY_SECRET$ \
    ORIGIN_VERIFY_SECRET=

COPY --chmod=755 deploy/nginx/require-origin-secret.sh /docker-entrypoint.d/05-require-origin-secret.sh
COPY deploy/nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /src/dist /usr/share/nginx/html

EXPOSE 8000
