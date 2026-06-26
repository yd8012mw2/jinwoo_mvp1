FROM node:20-slim

WORKDIR /app

RUN apt-get update && apt-get install -y git && rm -rf /var/lib/apt/lists/*

# Copy adapter and assets first
COPY adapter/ ./adapter/
COPY assets/ ./assets/
COPY package.json ./

# Install adapter dependencies
RUN npm install

# Asset generation (falls back silently if PIXELDA_API_KEY not set)
RUN node assets/gen/generate.js || echo "pixelda generation skipped — using default sprites"

EXPOSE 9090

CMD ["node", "adapter/index.js"]
