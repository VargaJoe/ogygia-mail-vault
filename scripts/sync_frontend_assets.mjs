import { cpSync, mkdirSync, rmSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(root, "node_modules", "@fortawesome", "fontawesome-free");
const target = resolve(root, "ogygia", "static", "vendor", "fontawesome");

rmSync(target, { recursive: true, force: true });
mkdirSync(resolve(target, "css"), { recursive: true });
cpSync(resolve(source, "css", "all.min.css"), resolve(target, "css", "all.min.css"));
cpSync(resolve(source, "webfonts"), resolve(target, "webfonts"), { recursive: true });
cpSync(resolve(source, "LICENSE.txt"), resolve(target, "LICENSE.txt"));
