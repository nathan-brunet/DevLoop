# Built explicitly by the user; DevLoop never builds or pulls this image.
FROM node:24-bookworm-slim
LABEL io.devloop.web-static-contract="devloop-web-static-v1"

RUN apt-get update \
    && apt-get install --no-install-recommends -y python3 \
    && rm -rf /var/lib/apt/lists/*

# This trusted copy is deliberately outside /workspace, which is a read-only
# snapshot of the target project mounted only at runtime.
COPY devloop /opt/devloop/devloop
USER 65534:65534
