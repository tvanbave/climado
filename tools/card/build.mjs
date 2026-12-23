// Run npm ci --ignore-scripts and npm run build from tools/card.
import { build } from "esbuild";
import { readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { join } from "node:path";

const out = process.argv[2] || fileURLToPath(new URL("../../custom_components/climado/frontend", import.meta.url));
const packages = ["lit", "lit-element", "lit-html", "@lit/reactive-element"];
const licenses = new Set(packages.map(name => readFileSync(join("node_modules", name, "LICENSE"), "utf8").trim()));
if (licenses.size !== 1) throw new Error("Review changed dependency licenses before bundling");
const versions = packages.map(name => name + " " + JSON.parse(readFileSync(join("node_modules", name, "package.json"), "utf8")).version);
const notice = versions.join(", ") + "\n\n" + [...licenses][0] + "\n";
writeFileSync(join(out, "lit.LICENSE.txt"), notice);
await build({
  stdin: { contents: 'export { LitElement, html, css } from "lit";', resolveDir: process.cwd() },
  format: "esm", target: "es2022", bundle: true, minify: true, legalComments: "none",
  banner: { js: "/*! " + versions.join(", ") + " | BSD-3-Clause | See lit.LICENSE.txt */" },
  outfile: join(out, "lit-3.1.0.js"),
});
