const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.env.CLIENT_JS, "utf8");
const drawn = [];
const frames = [];
const listeners = {};
const stored = new Map();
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
  URL,
  location: { host: "127.0.0.1:3000", protocol: "http:" },
  fetch: async () => ({ ok: false, status: 500 }),
  localStorage: {
    getItem: (key) => stored.get(key) || null,
    setItem: (key, value) => stored.set(key, String(value)),
    removeItem: (key) => stored.delete(key),
  },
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

drawn.length = 0;
for (const ch of "host") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const hostInstructions = drawn.some((line) => line.includes("A BROWSER PAGE CANNOT")) &&
  drawn.some((line) => line.includes("python3 server.py"));
console.log(hostInstructions
  ? "ok   HOST shows self-host instructions"
  : "FAIL HOST instructions were not shown");

drawn.length = 0;
for (const ch of "settings") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const initialName = vm.runInContext("gameState.user", sandbox);
const namePersisted = initialName !== "OPERATOR" && stored.get("nbjat-name") === initialName &&
  vm.runInContext("loadDisplayName()", sandbox) === initialName;
const settingsVisible = drawn.some((line) => line.includes(`NAME: ${initialName}`)) &&
  drawn.some((line) => line.includes("THEME: DOS BLUE")) &&
  drawn.some((line) => line.includes("SERVER:")) &&
  drawn.some((line) => line.includes("DIRECTORY:"));
console.log(settingsVisible
  ? "ok   SETTINGS shows current configuration"
  : "FAIL SETTINGS output is incomplete");

drawn.length = 0;
for (const ch of "status") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const statusVisible = drawn.some((line) => line.includes("CONNECTION: OFFLINE")) &&
  drawn.some((line) => line.includes("ROOM: NONE"));
console.log(statusVisible
  ? "ok   STATUS shows connection and room"
  : "FAIL STATUS output is incomplete");

drawn.length = 0;
for (const ch of "version") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const versionVisible = drawn.some((line) => line.includes("NBJAT-286 v0.02c")) &&
  drawn.some((line) => line.includes("PROTOCOL 1"));
console.log(versionVisible
  ? "ok   VERSION reports client and protocol"
  : "FAIL VERSION output is incomplete");

drawn.length = 0;
for (const ch of "help") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const helpVisible = drawn.some((line) => line.includes("HELP CHAT:"));
drawn.length = 0;
for (const ch of "clear") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const clearPrompted = drawn.some((line) => line.includes("TYPE CLEAR YES"));
drawn.length = 0;
for (const ch of "clear yes") {
  listeners.keydown({ key: ch, preventDefault() {} });
}
listeners.keydown({ key: "Enter", preventDefault() {} });
pump(200);
const clearWorked = clearPrompted && drawn.some((line) => line.includes("SCREEN CLEARED")) &&
  !drawn.some((line) => line.includes("HELP CHAT:"));
console.log(helpVisible && clearWorked
  ? "ok   CLEAR removes prior screen history"
  : "FAIL CLEAR did not remove prior screen history");

sandbox.fetch = async (url) => {
  sandbox.requestedDirectoryUrl = String(url);
  return {
    ok: true,
    json: async () => ({
      servers: [{ name: "PUBLIC ONE", url: "https://public.example.test" }],
    }),
  };
};
vm.runInContext("runCommand('directory https://directory.example.test')", sandbox);
const directoryRequest = vm.runInContext("runCommand('servers')", sandbox);
directoryRequest.then(() => {
  pump(200);
  const serverListVisible = sandbox.requestedDirectoryUrl ===
    "https://directory.example.test/servers" &&
    drawn.some((line) => line.includes("PUBLIC ONE:")) &&
    drawn.some((line) => line.includes("https://public.example.test"));
  console.log(serverListVisible
    ? "ok   SERVERS reads the configured directory"
    : "FAIL SERVERS did not show the public list");
  vm.runInContext("runCommand('/name Bad\\u0007Name')", sandbox);
  const sanitizedName = vm.runInContext("gameState.user", sandbox);
  const aliasWorks = sanitizedName === "BadName" &&
    stored.get("nbjat-name") === sanitizedName;
  console.log(aliasWorks
    ? "ok   slash aliases work and sanitized display names persist"
    : `FAIL name alias/sanitization produced ${JSON.stringify(sanitizedName)}`);
  listeners.keydown({ key: "ArrowUp", preventDefault() {} });
  const historyNavigationWorks = vm.runInContext(
    "commandHistory.length > 0 && currentText() === 'clear yes'",
    sandbox,
  );
  listeners.keydown({ key: "ArrowDown", preventDefault() {} });
  listeners.keydown({ key: "t", preventDefault() {} });
  listeners.keydown({ key: "Tab", preventDefault() {} });
  const completionWorks = vm.runInContext("currentText() === 'theme'", sandbox);
  console.log(historyNavigationWorks
    ? "ok   command history navigates submitted commands"
    : "FAIL command history was not retained");
  console.log(completionWorks
    ? "ok   Tab completes a command"
    : "FAIL Tab did not complete a command");
  process.exit(
    literal && hostInstructions && settingsVisible && helpVisible && clearWorked &&
      statusVisible && versionVisible && serverListVisible && aliasWorks &&
      namePersisted && historyNavigationWorks && completionWorks ? 0 : 1,
  );
});
