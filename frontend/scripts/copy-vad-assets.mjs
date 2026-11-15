// Copies what the browser needs to run voice-activity detection into public/vad/, so that it is
// served by `vite` in development and ends up in dist/ after `vite build`:
//   - the Silero model and the audio worklet (from @ricky0123/vad-web),
//   - the onnxruntime WASM runtime (from onnxruntime-web).
// Runs before `npm run dev` and `npm run build`. public/vad/ is generated, so it is git-ignored.
import { copyFileSync, existsSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const modules = join(root, "node_modules");
const target = join(root, "public", "vad");

const files = [
  ["@ricky0123/vad-web/dist", "silero_vad_v5.onnx"],
  ["@ricky0123/vad-web/dist", "vad.worklet.bundle.min.js"],
  ["onnxruntime-web/dist", "ort-wasm-simd-threaded.wasm"],
  ["onnxruntime-web/dist", "ort-wasm-simd-threaded.mjs"],
];

mkdirSync(target, { recursive: true });
for (const [dir, name] of files) {
  const from = join(modules, dir, name);
  if (!existsSync(from)) {
    // Not fatal: the app still works, interruption then relies on transcripts alone.
    console.warn(`copy-vad-assets: ${from} not found, voice-activity detection will be unavailable`);
    continue;
  }
  copyFileSync(from, join(target, name));
}
console.log("copy-vad-assets: copied", files.length, "files to public/vad");
