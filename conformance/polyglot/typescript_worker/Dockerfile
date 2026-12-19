# TypeScript workers and driver for the polyglot TypeScript scenario.
#
# The sdk stage builds @durable-workflow/sdk from the exact sdk-typescript
# commit in sdk-typescript.commit with the SDK's own packing script, and
# records the tarball's SHA-256. The runtime stage installs only that tarball
# and runs the TypeScript sources here with Node.js type stripping, so the
# scenario itself has no build step.
FROM node:24@sha256:4263982f73a031278ff65ad6b3ddcc9d1c636d841d09cc827b291030995dec3b AS sdk

WORKDIR /sdk
COPY sdk-typescript.commit /pin/sdk-typescript.commit
RUN set -eu; \
    commit="$(tr -d '[:space:]' < /pin/sdk-typescript.commit)"; \
    printf '%s\n' "$commit" | grep -Eqx '[0-9a-f]{40}'; \
    git init --quiet .; \
    git -c credential.helper= fetch --quiet --depth=1 \
        https://github.com/durable-workflow/sdk-typescript.git "$commit"; \
    git checkout --quiet --detach FETCH_HEAD; \
    test "$(git rev-parse HEAD)" = "$commit"; \
    npm ci --ignore-scripts --no-audit --no-fund; \
    sh test/consumers/pack.sh > /dev/null; \
    mkdir /out; \
    cp test/consumers/.pack/durable-workflow-sdk.tgz /out/durable-workflow-sdk.tgz; \
    sha="$(sha256sum /out/durable-workflow-sdk.tgz | cut -d ' ' -f 1)"; \
    COMMIT="$commit" SHA="$sha" node -e ' \
        const fs = require("node:fs"); \
        const manifest = JSON.parse(fs.readFileSync("package.json", "utf8")); \
        const pin = { repository: "https://github.com/durable-workflow/sdk-typescript", \
            commit: process.env.COMMIT, package: manifest.name, version: manifest.version, \
            tarball: "durable-workflow-sdk.tgz", tarball_sha256: process.env.SHA }; \
        fs.writeFileSync("/out/sdk-typescript.json", JSON.stringify(pin, null, 2) + "\n"); \
        console.log(JSON.stringify(pin));'

FROM node:24@sha256:4263982f73a031278ff65ad6b3ddcc9d1c636d841d09cc827b291030995dec3b

ENV NODE_ENV=production
WORKDIR /app
COPY package.json ./
COPY --from=sdk /out/durable-workflow-sdk.tgz ./vendor/durable-workflow-sdk.tgz
COPY --from=sdk /out/sdk-typescript.json ./sdk-typescript.json
RUN set -eu; \
    sha="$(node -p 'require("./sdk-typescript.json").tarball_sha256')"; \
    printf '%s  %s\n' "$sha" vendor/durable-workflow-sdk.tgz | sha256sum --check --strict -; \
    npm install --ignore-scripts --no-audit --no-fund --omit=dev; \
    node -e ' \
        const installed = require("@durable-workflow/sdk/package.json"); \
        const pin = require("./sdk-typescript.json"); \
        if (installed.name !== pin.package || installed.version !== pin.version) { \
            throw new Error("the installed SDK is not the pinned tarball"); \
        }'
COPY src ./src

USER node
CMD ["node", "src/worker.ts"]
