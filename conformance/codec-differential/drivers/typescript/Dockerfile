# TypeScript SDK decoder for the codec differential harness. package-lock.json
# records the registry tarball and its integrity, and npm ci refuses any
# other bytes.
FROM node:24-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8

ENV NODE_ENV=production
WORKDIR /app
COPY package.json package-lock.json *.tgz ./
RUN npm ci --ignore-scripts --no-audit --no-fund --omit=dev --registry https://registry.npmjs.org/ \
    && node -e 'const v = require("@durable-workflow/sdk/package.json").version; if (v !== require("./package.json").dependencies["@durable-workflow/sdk"]) { throw new Error(`installed ${v}`); }'
COPY decode.mjs ./
USER node
ENTRYPOINT ["node", "/app/decode.mjs"]
