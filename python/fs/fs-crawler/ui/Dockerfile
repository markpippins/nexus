FROM node:18-alpine

WORKDIR /app

# Copy package files, lockfile included
COPY package.json package-lock.json ./

# Install from the committed lock: the same tree CI and the repo review
RUN npm ci

# Copy source code
COPY . .

# Expose port
EXPOSE 3004

# Start development server
# Drop privileges: the base image runs as root by default.
RUN chown -R node:node /app
USER node
CMD ["npm", "run", "dev"]
