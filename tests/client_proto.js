const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.env.CLIENT_JS, "utf8");
const drawn = [];
const frames = [];
const listeners = {};
let now = 0;
const ctx = {
  imageSmoothingEnabled: true,
  font: "10px monospace",
  textAlign: "left",
  fillStyle: "#000000",
  clearRect() {},
  fillRect() {},
  fillText(text) { drawn.push(text); },
  measureText(text) { return { width: text.length * 6 }; },
};
const canvas = { width: 256, height: 256, getContext: () => ctx };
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

function pump(ms) {
  for (let elapsed = 0; elapsed < ms; elapsed += 16) {
    const pending = frames.splice(0, frames.length);
    now += 16;
    for (const fn of pending) fn();
  }
}
pump(4000);
drawn.length = 0;
for (const ch of "x {constructor}") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);

const echo = drawn.filter((line) => line.includes("constructor"));
console.log("  drawn:", JSON.stringify(echo));
const literal = echo.some((line) => line.includes("{constructor}"));
console.log(literal
  ? "ok   {constructor} stays literal"
  : "FAIL prototype lookup leaked into the echo");
process.exit(literal ? 0 : 1);
