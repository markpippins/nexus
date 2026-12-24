# Conduit UI — Reference Guide

## Configuration

- Environment: production, staging, development
- Theme: light, dark, system
- Language: en-US

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| PORT | 4015 | Production server listen port |
| CONDUIT_MCP_TARGET | http://localhost:3100 | conduit-mcp upstream (MCP/SSE routes) |
| CONDUIT_SRV_TARGET | http://localhost:3104 | conduit-srv upstream (REST routes) |
| TACKLE_SRV_TARGET | http://localhost:3410 | tackle-srv upstream (AI config and roles) |
| NODE_ENV | production | Runtime environment |

## Commands

| Command | Description |
|---------|-------------|
| npm start | Start dev server |
| npm run build | Production build |
| npm test | Run unit tests |

## Troubleshooting

- **CORS errors**: Verify the backend is running and API_URL is correct
- **Blank screen**: Check browser console for module loading errors
- **WebSocket disconnects**: Ensure WS_URL matches the server address
