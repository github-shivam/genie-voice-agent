import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const vadDir = path.join(path.dirname(fileURLToPath(import.meta.url)), "public", "vad");
const TYPES = {
  ".mjs": "text/javascript",
  ".js": "text/javascript",
  ".wasm": "application/wasm",
  ".onnx": "application/octet-stream",
};

// onnxruntime loads its WebAssembly glue with a runtime import() of /vad/ort-wasm-*.mjs. In
// development Vite rewrites that to "...mjs?import" and refuses to serve a file from public/ for
// it, so voice-activity detection could not start. Serving /vad/ as plain files fixes that; the
// production build is not affected (the files are simply copied into dist/vad/).
function serveVadAssets() {
  return {
    name: "serve-vad-assets",
    configureServer(server) {
      server.middlewares.use("/vad", (req, res, next) => {
        const name = decodeURIComponent((req.url || "").split("?")[0]).replace(/^\/+/, "");
        const file = path.join(vadDir, name);
        if (!file.startsWith(vadDir + path.sep) || !fs.existsSync(file)) return next();
        res.setHeader("Content-Type", TYPES[path.extname(file)] || "application/octet-stream");
        fs.createReadStream(file).pipe(res);
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), serveVadAssets()],
  server: {
    port: 5173,
    proxy: { "/api": "http://localhost:8000" },
  },
});
