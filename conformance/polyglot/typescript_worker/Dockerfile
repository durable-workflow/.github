# TypeScript workers and driver for the polyglot TypeScript scenario.
#
# package.json pins @durable-workflow/sdk to one exact npm version, and
# package-lock.json records the registry tarball and its integrity. npm ci
# installs only that tarball from the npm registry and refuses any other
# bytes. The sources here run with Node.js type stripping, so the scenario
# itself has no build step.
FROM node:24@sha256:4263982f73a031278ff65ad6b3ddcc9d1c636d841d09cc827b291030995dec3b

ENV NODE_ENV=production
WORKDIR /app
COPY package.json package-lock.json *.tgz ./
RUN set -eu; \
    npm ci --ignore-scripts --no-audit --no-fund --omit=dev --registry https://registry.npmjs.org/; \
    node -e ' \
        const lock = require("./package-lock.json").packages["node_modules/@durable-workflow/sdk"]; \
        const pinned = require("./package.json").dependencies["@durable-workflow/sdk"]; \
        const installed = require("@durable-workflow/sdk/package.json"); \
        if (installed.name !== "@durable-workflow/sdk" || installed.version !== pinned || lock.version !== pinned) { \
            throw new Error("the installed SDK is not the pinned npm version"); \
        } \
        console.log(JSON.stringify({ package: installed.name, version: installed.version, resolved: lock.resolved, integrity: lock.integrity }));'
COPY src ./src

USER node
CMD ["node", "src/worker.ts"]
