/**
 * Asset generation script for pixel-office sprites.
 * If PIXELDA_API_KEY is set, calls the pixelda API for each role.
 * Otherwise exits 0 silently (fallback to no sprites — non-breaking).
 */

import { readFileSync, writeFileSync, mkdirSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

const __dirname = dirname(fileURLToPath(import.meta.url));

const API_KEY = process.env.PIXELDA_API_KEY;

if (!API_KEY) {
  // No key — exit silently, game uses CSS/Canvas fallbacks
  process.exit(0);
}

// Read prompts
const promptsPath = join(__dirname, 'prompts.json');
let prompts;
try {
  prompts = JSON.parse(readFileSync(promptsPath, 'utf-8'));
} catch (err) {
  console.error('[generate] Failed to read prompts.json:', err.message);
  process.exit(0);
}

const OUT_DIR = join(__dirname, '..', 'sprites');

try {
  mkdirSync(OUT_DIR, { recursive: true });
} catch {}

/**
 * Call the pixelda API to generate a sprite for a given role.
 * Saves the result as a PNG to assets/sprites/{role}.png
 */
async function generateSprite(role, prompt) {
  const PIXELDA_API_URL = 'https://api.pixelda.com/v1/generate';

  console.log(`[generate] Generating sprite for role: ${role}`);

  try {
    const response = await fetch(PIXELDA_API_URL, {
      method: 'POST',
      headers: {
        'Authorization': `Bearer ${API_KEY}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({
        prompt,
        width: 16,
        height: 16,
        format: 'png',
        frames: 8,
        transparent: true,
      }),
    });

    if (!response.ok) {
      console.warn(`[generate] API returned ${response.status} for role=${role}`);
      return false;
    }

    const data = await response.json();
    const imageData = data.image || data.data;

    if (!imageData) {
      console.warn(`[generate] No image data returned for role=${role}`);
      return false;
    }

    // Decode base64 if necessary
    let buffer;
    if (typeof imageData === 'string') {
      buffer = Buffer.from(imageData, 'base64');
    } else {
      buffer = Buffer.from(imageData);
    }

    const outPath = join(OUT_DIR, `${role}.png`);
    writeFileSync(outPath, buffer);
    console.log(`[generate] Saved sprite: ${outPath}`);
    return true;
  } catch (err) {
    console.warn(`[generate] Error generating sprite for ${role}: ${err.message}`);
    return false;
  }
}

// Generate all sprites
let succeeded = 0;
let failed = 0;

for (const [role, prompt] of Object.entries(prompts)) {
  const ok = await generateSprite(role, prompt);
  if (ok) succeeded++;
  else failed++;
}

console.log(`[generate] Done: ${succeeded} succeeded, ${failed} failed.`);

if (succeeded === 0 && failed > 0) {
  // All failed — exit non-zero so Dockerfile can print fallback message
  process.exit(1);
}
