// switchboard sign-in: a fill-only browser extension (Chrome first; Brave and Edge work the same way).
//
// system/browser-signin/browser_signin.py reads one login from your password manager's CLI and hands it to this
// extension: browser_signin.py -> a local channel only your user can open (a named pipe on Windows, a 0600 unix socket
// on macOS and Linux) -> the native messaging host (signin_host.py, which the browser starts) -> this service worker.
//
// What it does, and all it does:
//   open    opens a background tab at an https URL whose host is one of the request's exact hosts
//   where   the protocol and host of a tab it opened (never the path, the title or page text)
//   scan    whether a tab it opened shows a user name, password or code field, or a bot check (booleans only)
//   fill    puts one value into the user name, password or code field of that tab, in the one frame that showed
//           the field (by its document id), a password only into a real password field
// Every frame it acts in must be https on one of the exact hosts with no port, and so must every frame above it
// (location.ancestorOrigins), so an exact-host frame inside some other site's page gets nothing. A value is sent
// to one frame only, and never with a scan.
//   submit  presses the form's own submit button after a field (or submits the form)
//   close   closes a tab it opened
//   reload  reloads itself from its folder, so updated files run with no click (hands-free updates)
// It never reads a field's value, cookies, storage or page text back, holds no value after a fill, acts on no tab
// it did not open, and refuses every host on deny.json (banks, brokerages, payment, tax, email, password managers,
// account security, and your own list), whatever the request says. Only the native host can reach it: no content
// scripts, no web-accessible resources, no externally_connectable.
//
// These checks stop mistakes and instructions injected into an agent. They do not stop code running as your own
// OS user, which can edit this file; browser_signin.py compares the installed copy with the repo's before each run.

const DEFAULT_HOST = "com.switchboard.signin";
let hostName = null;

// host.json (written by `browser_signin.py install`) names the native host; a broken or missing file uses the default.
async function nativeHost() {
  if (hostName !== null) return hostName;
  try {
    const answer = await fetch(chrome.runtime.getURL("host.json"));
    const data = await answer.json();
    const name = String(data && data.host || "");
    hostName = /^com\.switchboard\.signin(?:_[a-z0-9]+)?$/.test(name) ? name : DEFAULT_HOST;
  } catch (e) {
    hostName = DEFAULT_HOST;
  }
  return hostName;
}

const OPS = new Set(["ping", "open", "where", "scan", "fill", "submit", "close", "reload"]);
const FIELDS = new Set(["user", "password", "code"]);
const HOST_RE = /^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$/;

let port = null;
let deny = null;

// A refusal on one of the checks below (deny list, exact hosts, its own tabs, a bad request). site_signin reports it
// as refused (exit 2), not as an error.
function refuse(message) {
  const e = new Error(message);
  e.refused = true;
  return e;
}

async function loadDeny() {
  if (deny !== null) return deny;
  try {
    const answer = await fetch(chrome.runtime.getURL("deny.json"));
    const data = await answer.json();
    deny = Array.isArray(data.suffixes) ? data.suffixes.map((s) => String(s).toLowerCase()) : [];
    if (!deny.length) deny = null;  // an empty or broken list fails closed below
  } catch (e) {
    deny = null;
  }
  return deny;
}

async function denied(host) {
  const list = await loadDeny();
  if (list === null) return true;
  host = String(host || "").toLowerCase();
  return list.some((d) => host === d || host.endsWith("." + d));
}

// The host of an https URL on the standard port with no user info, or "". An explicit port is refused even when
// it is :443, which the URL parser would otherwise drop.
function httpsHost(url) {
  if (/^[a-z]+:\/\/[^\/?#]*:\d*(?:[\/?#]|$)/i.test(String(url || ""))) return "";
  try {
    const u = new URL(url);
    return u.protocol === "https:" && u.port === "" && !u.username && !u.password ? u.hostname.toLowerCase() : "";
  } catch (e) {
    return "";
  }
}

function cleanHosts(hosts) {
  if (!Array.isArray(hosts) || !hosts.length || hosts.length > 8) return null;
  const out = hosts.map((h) => String(h).toLowerCase());
  return out.every((h) => HOST_RE.test(h)) ? out : null;
}

// The tabs it opened, each with the exact sign-in hosts it was opened for: a later fill or submit may name only
// those hosts, so one request can't widen where a value lands.
async function ours() {
  const got = await chrome.storage.session.get("tabs");
  return new Map(Array.isArray(got.tabs) ? got.tabs.filter((e) => Array.isArray(e) && e.length === 2) : []);
}

async function remember(tab, hosts) {
  const map = await ours();
  if (hosts) map.set(tab, hosts); else map.delete(tab);
  await chrome.storage.session.set({tabs: [...map]});
}

chrome.tabs.onRemoved.addListener((tab) => { remember(tab, null); });

// Runs inside the page, in each frame. Self-contained: executeScript sends only this function's source.
function signinPage(action, hosts, field, value, after) {
  const exact = (protocol, hostname, port) => protocol === "https:" && port === "" &&
    hosts.includes(String(hostname).toLowerCase());
  if (!exact(location.protocol, location.hostname, location.port)) return {on: false};
  // Every frame above this one must be on an exact host too. No ancestorOrigins (not Chromium) fails closed.
  const above = location.ancestorOrigins;
  if (!above) return {on: false};
  for (let i = 0; i < above.length; i++) {
    let u = null;
    try { u = new URL(above[i]); } catch (e) { return {on: false}; }
    if (!exact(u.protocol, u.hostname, u.port)) return {on: false};
  }
  const USER = /user ?name|user ?id|e-?mail|login|sign[- ]?in name/i;
  const CODE = /passcode|one[- ]time|verification code|security code|\bcode\b|\botp\b/i;
  const SUBMIT = /^(?:sign ?in|log ?in|login|continue|next|submit|verify)$/i;
  const BLOCK_TEXT = /press (?:&|and) hold|i'?m not a robot|passkey|security key|windows hello|authenticator app/i;
  const BLOCK_FRAME = /recaptcha|hcaptcha|captcha|challenges\.cloudflare\.com|arkoselabs|funcaptcha/i;
  // A background tab that was never shown has never painted, and some sign-in pages keep the form at
  // visibility: hidden until their first paint. In such a tab a field still needs a size and a display, not
  // visibility; the exact-host and password-field checks are unchanged.
  const hiddenTab = document.visibilityState === "hidden";
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && (s.visibility !== "hidden" || hiddenTab) && s.display !== "none" &&
      !el.disabled;
  };
  const label = (el) => [el.getAttribute("aria-label"), el.getAttribute("placeholder"), el.name, el.id,
    el.getAttribute("autocomplete"), ...(el.labels ? [...el.labels].map((l) => l.innerText) : [])]
    .filter(Boolean).join(" ");
  const inputs = [...document.querySelectorAll("input")].filter(shown);
  const kind = (el) => String(el.type || "text").toLowerCase();
  const password = inputs.find((el) => kind(el) === "password");
  const user = inputs.find((el) => ["text", "email", "tel"].includes(kind(el)) &&
    (/username|email/i.test(el.getAttribute("autocomplete") || "") || USER.test(label(el))));
  const code = password ? undefined : inputs.find((el) => ["text", "tel", "number"].includes(kind(el)) &&
    (el.getAttribute("autocomplete") === "one-time-code" || CODE.test(label(el))));
  const found = {user, password, code};
  if (action === "scan") {
    const frames = [...document.querySelectorAll("iframe")].some((f) => BLOCK_FRAME.test(f.src || "") && shown(f));
    const text = !user && !password && BLOCK_TEXT.test((document.body && document.body.innerText || "").slice(0, 20000));
    // Counts only, never text or values: why a form was not found.
    let diag = {};
    try {
      const all = [...document.querySelectorAll("input")];
      const why = (el) => {
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return [r.width > 0 && r.height > 0 ? "" : "size", s.visibility === "hidden" ? "visibility" : "",
          s.display === "none" ? "display" : "", el.disabled ? "disabled" : "", el.type === "hidden" ? "type" : ""]
          .filter(Boolean).join("+") || "ok";
      };
      diag = {inputs: all.length, shown: inputs.length, ready: String(document.readyState),
        view: `${globalThis.innerWidth}x${globalThis.innerHeight}`, visibility: String(document.visibilityState),
        hidden_by: all.map(why).join(",").slice(0, 80)};
    } catch (e) {
      diag = {};
    }
    return {on: true, user: !!user, password: !!password, code: !!code, blocked: frames || text, diag};
  }
  if (action === "fill") {
    const el = found[field];
    if (!el) return {on: true, filled: false};
    if (field === "password" && kind(el) !== "password") return {on: true, filled: false};
    el.focus();
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    setter.call(el, value);
    el.dispatchEvent(new Event("input", {bubbles: true}));
    el.dispatchEvent(new Event("change", {bubbles: true}));
    return {on: true, filled: true};
  }
  if (action === "submit") {
    const el = found[after];
    if (!el) return {on: true, submitted: false};
    const buttons = [...document.querySelectorAll("button, input[type=submit], input[type=button]")].filter(shown);
    const text = (b) => (b.tagName === "INPUT" ? b.value : b.innerText || b.getAttribute("aria-label") || "").trim();
    const later = buttons.filter((b) => el.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    const own = later.find((b) => el.form && b.form === el.form && (b.type === "submit" || SUBMIT.test(text(b))))
      || later.find((b) => SUBMIT.test(text(b)));
    if (own) {
      own.click();
    } else if (el.form && el.form.requestSubmit) {
      el.form.requestSubmit();
    } else {
      for (const type of ["keydown", "keypress", "keyup"]) {
        el.dispatchEvent(new KeyboardEvent(type, {key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}));
      }
    }
    return {on: true, submitted: true};
  }
  return {on: true};
}

// Scan every frame with no value: each frame's own check answers {on: false} unless it and all frames above it are on
// an exact host. Answers carry the frame's id and document id.
async function scanFrames(tab, hosts) {
  let results = [];
  let failed = "";
  try {
    results = await chrome.scripting.executeScript({target: {tabId: tab, allFrames: true}, func: signinPage,
      args: ["scan", hosts, "", "", ""]});
  } catch (e) {
    failed = String(e && e.message || e).slice(0, 120);  // the browser's own error, never page text
  }
  const answers = (results || []).filter((r) => r && r.result && r.result.on)
    .map((r) => ({...r.result, frameId: r.frameId, documentId: r.documentId}));
  return {answers, failed};
}

// The one frame to act in: the top frame when it has the field, else the first other frame that has it.
function pick(answers, field) {
  return answers.find((a) => a.frameId === 0 && a[field]) || answers.find((a) => a[field]) || null;
}

async function inPage(tab, action, hosts, field, value, after) {
  const {answers, failed} = await scanFrames(tab, hosts);
  if (action === "scan") {
    if (!answers.length) return {on: false, user: false, password: false, code: false, blocked: false,
      diag: failed ? {failed} : undefined};
    const top = answers.find((a) => a.frameId === 0) || answers[0];
    const form = pick(answers, "password") || pick(answers, "user") || pick(answers, "code");
    return {on: true, user: answers.some((a) => a.user), password: answers.some((a) => a.password),
      code: answers.some((a) => a.code), blocked: answers.some((a) => a.blocked), diag: top.diag,
      frame: form ? form.frameId : null};
  }
  const target = pick(answers, action === "fill" ? field : after);
  if (!target) return action === "fill" ? {filled: false} : {submitted: false};
  // Only that document: if the frame navigated since the scan, the document id no longer exists and nothing runs.
  const to = target.documentId ? {tabId: tab, documentIds: [target.documentId]} : {tabId: tab, frameIds: [target.frameId]};
  let results = [];
  try {
    results = await chrome.scripting.executeScript({target: to, func: signinPage,
      args: [action, hosts, field || "", value || "", after || ""]});
  } catch (e) {
    results = [];
  }
  const answer = (results || []).map((r) => r && r.result).find((r) => r && r.on);
  if (action === "fill") return {filled: !!(answer && answer.filled)};
  return {submitted: !!(answer && answer.submitted)};
}

async function ownTab(msg) {
  const tab = Number(msg.tab);
  const opened = Number.isInteger(tab) ? (await ours()).get(tab) : undefined;
  if (!opened) throw refuse("not a tab this extension opened");
  const info = await chrome.tabs.get(tab);
  return {tab, info, opened};
}

async function handle(msg) {
  const op = String(msg.op || "");
  if (!OPS.has(op)) throw refuse("unknown request");
  if (op === "ping") {
    return {version: chrome.runtime.getManifest().version, extension: chrome.runtime.id,
      deny: (await loadDeny()) !== null};
  }
  if (op === "reload") {
    setTimeout(() => chrome.runtime.reload(), 200);
    return {reloading: true};
  }
  if (op === "open") {
    const hosts = cleanHosts(msg.hosts);
    const host = httpsHost(msg.url);
    if (!hosts || !host || !hosts.includes(host)) {
      throw refuse("the start page is not https on one of the exact hosts (standard port only)");
    }
    for (const h of hosts) if (await denied(h)) throw refuse(`${h} is on the deny list: no login is ever filled there`);
    const tab = await chrome.tabs.create({url: String(msg.url), active: false});
    await remember(tab.id, hosts);
    return {tab: tab.id};
  }
  const {tab, info, opened} = await ownTab(msg);
  if (op === "close") {
    await chrome.tabs.remove(tab);
    return {closed: true};
  }
  const url = info.pendingUrl || info.url || "";
  const host = httpsHost(url);
  if (op === "where") {
    return {https: !!host, host: host || "", loading: info.status !== "complete"};
  }
  const hosts = cleanHosts(msg.hosts);
  if (!hosts) throw refuse("hosts must list exact host names");
  if (host && await denied(host)) throw refuse(`${host} is on the deny list: no login is ever filled there`);
  // scan, fill and submit: only the hosts the tab was opened for, none of them on the deny list
  if (!hosts.every((h) => opened.includes(h))) throw refuse("the request names hosts this tab was not opened for");
  for (const h of hosts) if (await denied(h)) throw refuse(`${h} is on the deny list: no login is ever filled there`);
  if (!host || !hosts.includes(host)) {
    // A scan of a tab that left the hosts injects nothing and says so; fill and submit are refused.
    if (op === "scan") return {on: false, user: false, password: false, code: false, blocked: false, off_host: true};
    throw refuse("the tab is not on one of the exact https sign-in hosts");
  }
  if (op === "scan") return await inPage(tab, "scan", hosts);
  if (op === "fill") {
    const field = String(msg.field || "");
    if (!FIELDS.has(field) || typeof msg.value !== "string" || !msg.value) throw refuse("bad fill request");
    return await inPage(tab, "fill", hosts, field, msg.value);
  }
  const after = String(msg.after || "");
  if (!FIELDS.has(after)) throw refuse("bad submit request");
  return await inPage(tab, "submit", hosts, "", "", after);
}

function onMessage(msg) {
  const id = msg && msg.id;
  handle(msg || {}).then(
    (result) => port && port.postMessage({id, ok: true, ...result}),
    (error) => port && port.postMessage({id, ok: false, refused: !!(error && error.refused),
      error: String(error && error.message || error).slice(0, 200)}));
}

async function connect() {
  if (port) return;
  const name = await nativeHost();
  if (port) return;
  try {
    port = chrome.runtime.connectNative(name);
  } catch (e) {
    port = null;
    return;
  }
  port.onMessage.addListener(onMessage);
  port.onDisconnect.addListener(() => { port = null; });
}

chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.alarms.create("switchboard-signin-connect", {periodInMinutes: 1});
chrome.alarms.onAlarm.addListener(connect);
connect();
