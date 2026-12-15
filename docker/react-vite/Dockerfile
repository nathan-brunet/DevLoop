# Built only by an explicit user operation after generating the real trusted
# package-lock.json described in docker/react-vite/README.md.
FROM node:24-bookworm-slim
LABEL io.devloop.react-vite-contract="devloop-react-vite-toolchain-v1"

RUN apt-get update \
    && apt-get install --no-install-recommends -y python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/devloop-toolchain
COPY docker/react-vite/toolchain/package.json docker/react-vite/toolchain/package-lock.json ./
# The lock is generated and reviewed explicitly by the user.  No target
# manifest is ever copied here and install scripts are disabled.
RUN npm ci --ignore-scripts

COPY docker/react-vite/toolchain/vite.config.js ./vite.config.js
COPY devloop /opt/devloop/devloop
USER 65534:65534
