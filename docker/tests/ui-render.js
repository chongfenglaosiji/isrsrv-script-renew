#!/usr/bin/env node
/* Render check for the admin panel UI.
 *
 * Mounts the real app against a real DOM (jsdom) with a stubbed API and asserts
 * that it produces content. A Vue template error does not throw at load time —
 * it leaves an empty #app, i.e. a blank page — and no curl-based test sees that.
 *
 *   npm install --no-save jsdom
 *   node docker/tests/ui-render.js [assets-dir]
 *
 * Uses the vendored production build, so it exercises exactly what ships.
 */
const fs = require("fs");
const path = require("path");
const vm = require("vm");

let JSDOM;
try {
  ({ JSDOM } = require("jsdom"));
} catch (e) {
  console.error("FAIL: jsdom is required: npm install --no-save jsdom");
  process.exit(2);
}

const assets = process.argv[2] || process.env.ASSETS_DIR ||
  path.join(__dirname, "..", "assets");
const vuePath = path.join(assets, "vue.global.prod.js");
const appPath = path.join(assets, "app.js");

for (const p of [vuePath, appPath]) {
  if (!fs.existsSync(p)) {
    console.error("FAIL: missing " + p);
    process.exit(2);
  }
}

const dom = new JSDOM("<!doctype html><html><body><div id='app'></div></body></html>",
                      { url: "http://localhost/", pretendToBeVisual: true });
const doc = dom.window.document;

/* --- canned API responses ------------------------------------------------ */
const STATUS = {
  running: true, heartbeat_age: 3, heartbeat_fresh: true, server_id: "01",
  game_installed: true, config_dir: "/cfg", config_files: ["server_01.json"],
  save: { bytes: 734003200, backups_bytes: 10485760 },
  memory: { used: 1610612736, limit: 4294967296 },
  console_lines: 200, restartable: true,
  backups: [{ name: "a.tar.gz", size: 1024, mtime: 1700000000 }],
};
const SERVER = {
  file: "server_01.json", dir: "/cfg",
  items: [{ name: "MaxPlayers", value: 64, type: "int", group: "基础",
            label: "最大玩家数", desc: "同时在线人数上限" }],
  other: [], groups: ["基础"],
};
const ROUTES = {
  "/api/status": STATUS, "/api/server": SERVER,
  "/api/logs": { logs: ["console"] }, "/api/backups": { backups: STATUS.backups },
  "/api/config": { files: [] }, "/api/steam/job": { state: "idle", lines: [], total: 0 },
  "/api/console": { lines: ["[Server]: Save completed."], alive: true, running: true },
};

function fakeFetch(url) {
  const key = String(url).split("?")[0];
  const body = ROUTES[key] !== undefined ? ROUTES[key] : {};
  return Promise.resolve({
    ok: true, status: 200,
    headers: { get: () => "application/json" },
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(JSON.stringify(body)),
  });
}

const sandbox = {
  console, setTimeout, clearTimeout, setInterval, clearInterval,
  queueMicrotask, Promise, JSON, Math, Date, Object, Array, String, Number,
  navigator: dom.window.navigator, document: doc,
  Element: dom.window.Element, SVGElement: dom.window.SVGElement, Node: dom.window.Node,
  HTMLElement: dom.window.HTMLElement, Text: dom.window.Text, Comment: dom.window.Comment,
  DocumentFragment: dom.window.DocumentFragment, MutationObserver: dom.window.MutationObserver,
  fetch: fakeFetch,
  requestAnimationFrame: (cb) => setTimeout(cb, 0),
};
sandbox.window = sandbox;
sandbox.self = sandbox;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
try {
  vm.runInContext(fs.readFileSync(vuePath, "utf8"), sandbox, { filename: "vue.global.prod.js" });
  vm.runInContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: "app.js" });
} catch (e) {
  console.error("FAIL: script threw while loading:", e.message);
  process.exit(1);
}

setTimeout(() => {
  const html = doc.body.innerHTML;
  const checks = [
    ["placeholder replaced (app mounted)", !html.includes("正在加载面板")],
    ["renders .shell", !!doc.querySelector(".shell")],
    ["header title present", html.includes("Interstellar Rift")],
    ["status pill present", !!doc.querySelector(".pill")],
    ["six tabs present", doc.querySelectorAll(".tabs button").length === 6],
    ["config tab labelled", html.includes("服务器配置")],
    ["save size card", html.includes("存档占用")],
    ["memory card", html.includes("容器内存")],
    ["save size formatted (not a dash)", /存档占用<\/div><div class="v sm">[0-9]/.test(html)],
    ["console preview on status page", html.includes("游戏控制台")],
    ["restart button present", html.includes("重启服务端")],
    ["console input on logs tab", html.includes("向游戏控制台发送命令")],
  ];
  let bad = 0;
  for (const [name, ok] of checks) {
    console.log((ok ? "  ok   " : "  FAIL ") + name);
    if (!ok) bad++;
  }
  if (bad) {
    console.error("\n--- rendered DOM (first 800 chars) ---");
    console.error(html.slice(0, 800));
    console.error("\nIf #app is empty, the template failed to compile.");
    process.exit(1);
  }

  /* --- typing in a config field must survive a re-render -----------------
   * The status poll re-renders every 5 seconds. A one-way :value binding used
   * to snap the field back to the stored value while the user was typing. */
  const tabBtn = Array.from(doc.querySelectorAll(".tabs button"))
    .find(b => b.textContent.trim() === "服务器配置");
  tabBtn.dispatchEvent(new dom.window.MouseEvent("click", { bubbles: true }));

  setTimeout(() => {
    const field = doc.querySelector('input[data-n="MaxPlayers"]');
    if (!field) {
      console.error("  FAIL  config field for MaxPlayers was not rendered");
      process.exit(1);
    }
    field.value = "99";
    field.dispatchEvent(new dom.window.Event("input", { bubbles: true }));
    const afterType = field.value;

    // Wait out one full status-poll cycle so a re-render definitely happens.
    setTimeout(() => {
      const still = doc.querySelector('input[data-n="MaxPlayers"]');
      const ok = still && still.value === "99";
      console.log((ok ? "  ok   " : "  FAIL ") + "typed value survives a re-render (typed=" +
                  afterType + ", now=" + (still && still.value) + ")");
      if (!ok) {
        console.error("\nThe field reverted: bind to a draft value, not :value=\"it.value\".");
        process.exit(1);
      }
      console.log("\nUI RENDER OK (" + doc.body.innerHTML.length + " bytes)");
      process.exit(0);
    }, 6000);
  }, 600);
}, 1500);
