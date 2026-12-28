# KasGate MCP server (@kasgate/mcp-server): stdio transport, built from the repository root.
# Build from the repo root:  docker build -t kasgate-mcp .
# Run (interactive stdio):   docker run --rm -i kasgate-mcp
# Only packages/mcp-server-node is copied; no keys, tokens or other secrets are baked into the image.

FROM node:22.24.0-alpine AS builder
WORKDIR /build

COPY packages/mcp-server-node/package.json packages/mcp-server-node/package-lock.json ./
RUN npm ci

COPY packages/mcp-server-node/tsconfig.json packages/mcp-server-node/tsconfig.build.json ./
COPY packages/mcp-server-node/src ./src
RUN npm run build

FROM node:22.24.0-alpine AS runtime
WORKDIR /app

COPY packages/mcp-server-node/package.json packages/mcp-server-node/package-lock.json ./
RUN npm ci --omit=dev && npm cache clean --force

COPY --from=builder /build/dist ./dist
COPY packages/mcp-server-node/server.json ./server.json

ENV NODE_ENV=production \
    HOME=/tmp

USER node

ENTRYPOINT ["node", "/app/dist/cli.js"]
