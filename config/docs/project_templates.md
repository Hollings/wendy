# Project templates

### Static sites (index.html detected):
```
project-name/
├── index.html
├── style.css
└── script.js
```

### Game servers (server.ts detected):
```
game-name/
├── server.ts          # Deno server using createGameServer helper
└── public/            # Frontend files (auto-served)
    ├── index.html
    └── game.js
```

## Game Server Helper Library

For multiplayer games, use the helper library:

```typescript
import { createGameServer, loadState, saveState } from "/app/lib.ts";

const game = createGameServer({
  onConnect: (ws, id) => {
    console.log(`Player ${id} connected`);
  },
  onMessage: (ws, id, data) => {
    // Handle player messages
  },
  onDisconnect: (id) => {
    console.log(`Player ${id} disconnected`);
  },
});

// State persists across redeploys in state.json
const state = await loadState({
  players: {},
  gameStarted: false
});

// Update and save state
state.players[playerId] = { name: "Alice", score: 0 };
await saveState(state);

// Messaging
game.broadcast({ type: "update", data: state });  // To all players
game.send(playerId, { type: "welcome" });         // To one player
```

The helper library automatically:
- Serves files from ./public/
- Provides WebSocket at wss://wendy.monster/game/<name>/ws
- Manages player connections and cleanup

Frontend WebSocket connection:
```javascript
const ws = new WebSocket(`wss://${location.host}${location.pathname}ws`);
ws.onmessage = (e) => {
  const msg = JSON.parse(e.data);
  // Handle message
};
ws.send(JSON.stringify({ type: "action", data: {...} }));
```

## Deployment Notes

Workers build, test and report the deployable folder. Only Wendy publishes on wendy.monster.
A verified project report is sufficient unless the user requests review or evidence conflicts.

From the conversation workspace, run `/data/wendy/deploy.sh <project-folder> [site-name]`.
The folder name becomes the site name by default. Use the same site name to update
an existing site. Share the URL printed by the command after a successful deploy.

Max sizes:
- Static sites: 50 MB
- Game servers: 10 MB

Wendy can list deployments with `/data/wendy/deployments.sh list site` or `list game`.
To free a current slot, choose a game from `using_slots`.
Use `/data/wendy/deployments.sh archive game NAME` to stop a server and release its port.
Use `restore game NAME` to bring it back at its original URL with its saved state when a slot is free.
Use `site` for static sites. Archiving one takes its URL offline and keeps its files. Only games use ports.
