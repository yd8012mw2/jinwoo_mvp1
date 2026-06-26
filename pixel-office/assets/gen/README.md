# Pixel Office Sprite Generation

The `generate.js` script generates pixel-art character sprites for the SOC visualization using the [Pixelda](https://pixelda.com) API.

## Prerequisites

- A Pixelda API key (sign up at https://pixelda.com)
- Node.js 18+

## Running the generator

```bash
# From the pixel-office directory:
export PIXELDA_API_KEY=your-api-key-here
node assets/gen/generate.js
```

Generated sprites are saved to `assets/sprites/` as PNG files:

| File | Role |
|------|------|
| `analyst.png`    | L1 SOC Analyst agents |
| `supervisor.png` | L2 Section Supervisor agents |
| `director.png`   | L3 Global Director agent |
| `archivist.png`  | Summarization Archivist agent |
| `operator.png`   | Human operator character |

## Customizing prompts

Edit `prompts.json` to change the sprite appearance. Each entry is:

```json
{
  "role_name": "pixel art description prompt"
}
```

## Fallback behavior

If `PIXELDA_API_KEY` is not set (e.g. during Docker build), the generator exits silently and the visualization falls back to colored Canvas circles for character representation — no sprites required for the system to function.

## Re-running after deployment

To regenerate sprites on a running container:

```bash
docker exec -it pixel-office sh -c "PIXELDA_API_KEY=your-key node assets/gen/generate.js"
```

Then restart the container to pick up the new sprites.
