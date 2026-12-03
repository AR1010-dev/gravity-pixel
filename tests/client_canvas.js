const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.env.CLIENT_JS, "utf8");
const drawn = [];
const rects = [];
const frames = [];
let now = 0;

const ctx = {
  imageSmoothingEnabled: true,
  font: "10px monospace",
  textAlign: "left",
  fillStyle: "#000000",
  clearRect() {},
  fillRect(x, y, w, h) { rects.push({ x, y, w, h }); },
  fillText(text, x, y) {
    drawn.push({ text, x, y, font: this.font, fill: this.fillStyle });
  },
  measureText(text) {
    const size = parseFloat(this.font) || 10;
    return { width: text.length * size * 0.6 };
  },
};

const canvas = { width: 256, height: 256, getContext: () => ctx };
const listeners = {};
const sandbox = {
  document: {
    getElementById: () => canvas,
    addEventListener: (type, fn) => { listeners[type] = fn; },
  },
  performance: { now: () => now },
  requestAnimationFrame: (fn) => { frames.push(fn); },
  setInterval: () => 0,
  WebSocket: Object.assign(function WebSocket() {}, { OPEN: 1 }),
  location: { host: "127.0.0.1:3000", protocol: "http:" },
  fetch: async () => ({ ok: false, status: 500 }),
  console,
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

function pump(steps = 400, stepMs = 16) {
  for (let i = 0; i < steps; i += 1) {
    if (frames.length === 0) return;
    const pending = frames.splice(0, frames.length);
    now += stepMs;
    for (const fn of pending) fn();
  }
}

const checks = [];
function check(name, ok, detail) {
  checks.push({ name, ok: Boolean(ok), detail });
}
function key(k) { listeners.keydown({ key: k, preventDefault() {} }); }

pump(400, 16);

check("intro finished, nothing scheduled", frames.length === 0);
check("title bar text", drawn.some((i) => i.text === "NBJAT v0.02a" && i.y === 13));
check("title bar brand", drawn.some((i) => i.text === "GRAVITY SYSTEMS"));
check("bios boot line", drawn.some((i) => i.text === "NBJAT BIOS v0.02a"));
check("boot line runs", drawn.some((i) => i.text === "RUN NBJAT.EXE"));
check(
  "status bar text",
  drawn.some((i) => /^(ONLINE|OFFLINE)\s+(NO ROOM|ROOM \d+)$/.test(i.text)),
  JSON.stringify(drawn.filter((i) => /ONLINE|OFFLINE/.test(i.text)).slice(-1)),
);
check("status bar rect", rects.some((r) => r.y === 240 && r.h === 12 && r.x === 4));
check("title bar rect", rects.some((r) => r.y === 4 && r.h === 13 && r.x === 4));
check("chrome inside canvas", drawn.every((i) => i.x >= 0 && i.x < 256 && i.y > 0 && i.y < 256));

drawn.length = 0;
rects.length = 0;
key("h");
key("i");
pump(4, 16);
check("prompt is C:\\>", drawn.some((i) => i.text === "C:\\> hi" && i.x === 8),
  JSON.stringify(drawn.map((i) => i.text)));
let caret = rects.find((r) => r.w === 6 && r.h === 10);
const promptLine = drawn.find((i) => i.text === "C:\\> hi");
check("caret sits on the prompt row (row 7)", caret && caret.x === 50 && caret.y === 106, JSON.stringify(caret));
check("caret aligns to prompt baseline", promptLine && promptLine.y === 114 && promptLine.y - caret.y === 8, JSON.stringify(promptLine));

drawn.length = 0;
rects.length = 0;
key("ArrowLeft");
key("o");
pump(4, 16);
check("mid-string insert", drawn.some((i) => i.text === "C:\\> hoi"),
  JSON.stringify(drawn.map((i) => i.text)));
caret = rects.find((r) => r.w === 6 && r.h === 10);
check("caret tracks insert", caret && caret.x === 50, JSON.stringify(caret));

drawn.length = 0;
rects.length = 0;
key("Enter");
pump(4, 16);
check("echo uses DOS prompt", drawn.some((i) => i.text === "C:\\> hoi"));
check("prompt cleared", drawn.some((i) => i.text === "C:\\> "));
caret = rects.find((r) => r.w === 6 && r.h === 10);
check("caret back to prompt start", caret && caret.x === 38, JSON.stringify(caret));

const failed = checks.filter((c) => !c.ok);
for (const c of checks) {
  const detail = c.detail === undefined ? "" : ` -- ${c.detail}`;
  console.log(`${c.ok ? "ok  " : "FAIL"} ${c.name}${c.ok ? "" : detail}`);
}
console.log(`${checks.length - failed.length}/${checks.length} checks passed`);
process.exit(failed.length ? 1 : 0);
