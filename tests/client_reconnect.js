const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.env.CLIENT_JS, "utf8");
const drawn = [];
const frames = [];
const listeners = {};
const timers = [];
let timerSeq = 1;
let now = 0;

function FakeSocket(url) {
  this.url = url;
  this.readyState = 0;
  this.sent = [];
  this.handlers = {};
  this.closed = false;
  FakeSocket.instances.push(this);
}
FakeSocket.OPEN = 1;
FakeSocket.instances = [];
FakeSocket.prototype.addEventListener = function (type, fn) {
  (this.handlers[type] = this.handlers[type] || []).push(fn);
};
FakeSocket.prototype.send = function (data) {
  this.sent.push(JSON.parse(data));
};
FakeSocket.prototype.close = function () {
  this.readyState = 3;
  this.drop();
};
FakeSocket.prototype.emit = function (type, event) {
  for (const fn of this.handlers[type] || []) fn(event || {});
};
FakeSocket.prototype.open = function () {
  this.readyState = 1;
  this.emit("open");
};
FakeSocket.prototype.message = function (payload) {
  this.emit("message", { data: JSON.stringify(payload) });
};
FakeSocket.prototype.drop = function () {
  if (this.closed) return;
  this.closed = true;
  this.readyState = 3;
  this.emit("close");
};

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
  setTimeout: (fn, delay) => {
    const id = timerSeq++;
    timers.push({ id, fn, delay, done: false, cancelled: false });
    return id;
  },
  clearTimeout: (id) => {
    const found = timers.find((item) => item.id === id);
    if (found) found.cancelled = true;
  },
  WebSocket: FakeSocket,
  URL,
  Math: Object.assign(Object.create(Math), { random: () => 0.5 }),
  location: {
    host: "ar1010-dev.github.io",
    hostname: "ar1010-dev.github.io",
    protocol: "https:",
  },
  localStorage: {
    getItem: (key) => key === "nbjat-chat-server"
      ? "https://ar1010-dev.github.io"
      : null,
    setItem() {},
  },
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
function type(text) {
  for (const ch of text) listeners.keydown({ key: ch, preventDefault() {} });
}
function enter() {
  listeners.keydown({ key: "Enter", preventDefault() {} });
}
function pendingTimer() {
  return timers.filter((item) => !item.done && !item.cancelled).pop();
}
function fireTimer() {
  const timer = pendingTimer();
  if (!timer) throw new Error("no pending timer");
  timer.done = true;
  timer.fn();
  return timer;
}
function lastSocket() {
  return FakeSocket.instances[FakeSocket.instances.length - 1];
}
function lines() {
  drawn.length = 0;
  pump(16);
  return drawn.slice();
}
function count(list, text) {
  return list.filter((line) => line === text).length;
}

const results = [];
const check = (name, ok, detail) => {
  results.push({ name, ok: Boolean(ok), detail: detail === undefined ? "" : detail });
};

pump(4000);

type("join 42");
enter();
check("JOIN opens one socket", FakeSocket.instances.length === 1,
  String(FakeSocket.instances.length));

const first = lastSocket();
check("GitHub Pages defaults to the Render chat backend",
  first.url === "wss://gravity-pixel-ar1010-dev-chat.onrender.com/chat",
  first.url);
first.open();
check("join frame sent on open",
  first.sent.length === 1 && first.sent[0].type === "join"
    && first.sent[0].room === "42",
  JSON.stringify(first.sent));

first.message({ type: "joined", room: "42" });
first.message({ type: "history", messages: [
  { id: 1, name: "Bob", text: "m1", createdAt: "2026-01-02T03:01:00" },
  { id: 2, name: "Bob", text: "m2", createdAt: "2026-01-02T03:02:00" },
] });
const initial = lines();
check("history renders once",
  count(initial, "[03:01] Bob: m1") === 1 && count(initial, "[03:02] Bob: m2") === 1,
  JSON.stringify(initial.filter((l) => l.includes("Bob"))));

first.drop();
const firstRetry = pendingTimer();
check("disconnect schedules a retry", Boolean(firstRetry));
check("first retry delay is the base", firstRetry && firstRetry.delay === 500,
  String(firstRetry && firstRetry.delay));

fireTimer();
check("retry opens a new socket", FakeSocket.instances.length === 2,
  String(FakeSocket.instances.length));
const second = lastSocket();
check("retry targets the same endpoint",
  second.url === "wss://gravity-pixel-ar1010-dev-chat.onrender.com/chat",
  second.url);
second.open();
check("retry rejoins the same room",
  second.sent[0].type === "join" && second.sent[0].room === "42",
  JSON.stringify(second.sent));

second.message({ type: "joined", room: "42" });
second.message({ type: "history", messages: [
  { id: 1, name: "Bob", text: "m1", createdAt: "2026-01-02T03:01:00" },
  { id: 2, name: "Bob", text: "m2", createdAt: "2026-01-02T03:02:00" },
  { id: 3, name: "Bob", text: "m3", createdAt: "2026-01-02T03:03:00" },
] });
const replayed = lines();
check("replayed history is not duplicated",
  count(replayed, "[03:01] Bob: m1") === 1 && count(replayed, "[03:02] Bob: m2") === 1,
  JSON.stringify(replayed.filter((l) => l.includes("Bob"))));
check("messages missed while offline appear once",
  count(replayed, "[03:03] Bob: m3") === 1,
  JSON.stringify(replayed.filter((l) => l.includes("m3"))));
check("reconnect is reported to the user",
  replayed.includes("RECONNECTED TO ROOM 42"), JSON.stringify(replayed));

second.message({ type: "message", id: 3, name: "Bob", text: "m3", createdAt: "2026-01-02T03:03:00" });
check("duplicate live frame is ignored", frames.length === 0,
  "pending frames: " + frames.length);

second.message({ type: "message", id: 4, name: "Bob", text: "m4", createdAt: "2026-01-02T03:04:00" });
const live = lines();
check("new live frame renders", count(live, "[03:04] Bob: m4") === 1,
  JSON.stringify(live.filter((l) => l.includes("m4"))));
check("duplicate never entered the history", count(live, "[03:03] Bob: m3") === 1,
  JSON.stringify(live.filter((l) => l.includes("m3"))));

second.drop();
const delays = [pendingTimer().delay];
for (let index = 0; index < 6; index += 1) {
  fireTimer();
  lastSocket().drop();
  delays.push(pendingTimer().delay);
}
check("backoff doubles and then caps",
  JSON.stringify(delays.slice(0, 6)) === JSON.stringify([500, 1000, 2000, 4000, 8000, 15000]),
  JSON.stringify(delays));
check("retries stay capped at the maximum", delays[6] === 15000,
  String(delays[6]));

type("leave");
enter();
check("LEAVE cancels the pending retry", pendingTimer() === undefined,
  String(timers.filter((t) => !t.done && !t.cancelled).length));
check("LEAVE marks the retry cancelled", timers.some((t) => t.cancelled));

type("say hi");
enter();
const left = lines();
check("SAY after LEAVE reports no room", left.includes("JOIN A ROOM FIRST"),
  JSON.stringify(left.filter((l) => l.includes("ROOM"))));

type("join 7");
enter();
const seventh = lastSocket();
seventh.open();
check("manual join clears retry state", pendingTimer() === undefined);
seventh.drop();
check("drop after a manual join retries again", Boolean(pendingTimer()));
const beforeJoin = FakeSocket.instances.length;
type("join 8");
enter();
check("manual join connects immediately",
  FakeSocket.instances.length === beforeJoin + 1,
  String(FakeSocket.instances.length - beforeJoin));
check("manual join cancels the pending retry", pendingTimer() === undefined);
lastSocket().open();
check("manual join targets the new room",
  lastSocket().sent[0].room === "8", JSON.stringify(lastSocket().sent));

type("leave");
enter();
sandbox.location.host = "";
vm.runInContext("chatServerUrl = null", sandbox);
const socketsBeforeMissingServer = FakeSocket.instances.length;
type("join 9");
enter();
check("standalone join asks for a server",
  FakeSocket.instances.length === socketsBeforeMissingServer,
  String(FakeSocket.instances.length));
type("server https://chat.example.test");
enter();
type("join 9");
enter();
check("standalone page joins configured server",
  lastSocket().url === "wss://chat.example.test/chat", lastSocket().url);
lastSocket().open();
check("configured server receives join frame",
  lastSocket().sent[0].room === "9", JSON.stringify(lastSocket().sent));
lastSocket().message({ type: "joined", room: "9" });
lastSocket().message({ type: "message", id: 11, name: "Bob", text: "saved" });
const socketBeforeManualReconnect = lastSocket();
const socketsBeforeManualReconnect = FakeSocket.instances.length;
type("reconnect");
enter();
check("RECONNECT opens a fresh socket immediately",
  FakeSocket.instances.length === socketsBeforeManualReconnect + 1,
  String(FakeSocket.instances.length));
check("RECONNECT closes the old socket without scheduling a retry",
  socketBeforeManualReconnect.closed && pendingTimer() === undefined,
  String(pendingTimer()));
const manualReconnect = lastSocket();
manualReconnect.open();
check("RECONNECT rejoins the same room",
  manualReconnect.sent[0].room === "9", JSON.stringify(manualReconnect.sent));
manualReconnect.message({ type: "joined", room: "9" });
check("RECONNECT requests messages newer than the watermark",
  manualReconnect.sent.some((item) => item.type === "since" && item.id === 11),
  JSON.stringify(manualReconnect.sent));

const failed = results.filter((item) => !item.ok);
for (const item of results) {
  console.log((item.ok ? "ok   " : "FAIL ") + item.name
    + (item.ok ? "" : " -> " + item.detail));
}
console.log(results.length - failed.length + "/" + results.length + " checks passed");
process.exit(failed.length ? 1 : 0);
