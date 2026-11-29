# --- build stage ---
FROM node:22-slim AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY tsconfig.json ./
COPY src ./src
RUN npm run build

# --- runtime stage ---
FROM node:22-slim AS runtime
WORKDIR /app
ENV NODE_ENV=production
ENV TRANSPORT=http
ENV PORT=8108
# ALLOWED_ROOT should be bind-mounted from the host (see docker-compose.snippet.yaml)
ENV ALLOWED_ROOT=/data
# Least capability unless the operator opts in (inspect | write | exec).
ENV COMMANDER_PROFILE=inspect

COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY --from=build /app/dist ./dist

# Run unprivileged; bind-mounted directories must be readable (and, for
# writable roots, writable) by uid 1000.
USER node

EXPOSE 8108
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD node -e "fetch('http://localhost:' + (process.env.PORT || 8108) + '/health').then(r => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))"

CMD ["node", "dist/index.js"]
