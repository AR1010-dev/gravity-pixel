// Layout regression: every theme must keep all chrome and text inside the
// 256x256 screen, keep the left margin and never push content into the bars.
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.env.CLIENT_JS, "utf8");
const drawn = [];
const rects = [];
const frames = [];
const listeners = {};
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

const checks = [];
function check(name, ok, detail) {
  checks.push({ name, ok: Boolean(ok), detail });
}

function pump(steps = 400, stepMs = 16) {
  for (let i = 0; i < steps; i += 1) {
    now += stepMs;
    for (const fn of frames.splice(0, frames.length)) {
      fn(now);
    }
  }
}

function press(key) {
  listeners.keydown({
    key,
    preventDefault() {},
    ctrlKey: false,
    metaKey: false,
    altKey: false,
  });
}

function type(text) {
  for (const char of text) {
    press(char);
  }
  press("Enter");
  pump(6);
}

pump();

const widthOf = (item) => {
  const size = parseFloat(item.font) || 10;
  return item.text.length * size * 0.6;
};

function frameSnapshot() {
  // The last layout is drawn into `drawn`; group it by baseline.
  const rows = new Map();
  for (const item of drawn) {
    if (!item.text || !item.text.trim()) {
      continue;
    }
    if (!rows.has(item.y)) {
      rows.set(item.y, []);
    }
    rows.get(item.y).push(item);
  }
  return rows;
}

let baseline = null;

for (let theme = 1; theme <= 20; theme += 1) {
  drawn.length = 0;
  rects.length = 0;
  type(`theme ${theme}`);
  const rows = frameSnapshot();
  const label = `theme ${theme}`;

  check(`${label}: switched`, drawn.some((item) => item.text.startsWith("THEME: ")));

  const outside = drawn.filter(
    (item) => item.text && (item.x < 0 || item.x + widthOf(item) > canvas.width + 1
      || item.y > canvas.height || item.y < 0),
  );
  check(`${label}: all text stays on screen`, outside.length === 0,
    JSON.stringify(outside.slice(0, 3)));

  const status = [...rows.entries()].find(([, items]) =>
    items.some((item) => /^(ONLINE|OFFLINE)\b/.test(item.text)));
  check(`${label}: status bar drawn`, Boolean(status), JSON.stringify([...rows.keys()]));

  if (status) {
    const [statusY] = status;
    const above = [...rows.keys()].filter((y) => y < statusY - 1).sort((a, b) => a - b);
    check(`${label}: title bar drawn`, above.length >= 1, JSON.stringify(above));
    const contentRows = above.slice(1);
    check(`${label}: at most 18 content rows`, contentRows.length <= 18,
      String(contentRows.length));
    check(`${label}: content clears the status bar`,
      contentRows.every((y) => statusY - y >= 10), JSON.stringify({ statusY, contentRows }));

    const left = contentRows.length
      ? Math.min(...contentRows.flatMap((y) => rows.get(y).map((item) => item.x)))
      : null;
    check(`${label}: content keeps one left margin`, left === null || left >= 0, String(left));

    if (baseline === null) {
      baseline = { statusY, left };
    } else {
      check(`${label}: status bar stays put`, statusY === baseline.statusY,
        `${statusY} vs ${baseline.statusY}`);
      check(`${label}: margin stays put`, left === baseline.left,
        `${left} vs ${baseline.left}`);
    }
  }
}

const failed = checks.filter((item) => !item.ok);
for (const item of checks) {
  console.log(`${item.ok ? "ok  " : "FAIL"} ${item.name}${item.ok ? "" : " -- " + item.detail}`);
}
console.log(`${checks.length - failed.length}/${checks.length} checks passed`);
process.exit(failed.length ? 1 : 0);
