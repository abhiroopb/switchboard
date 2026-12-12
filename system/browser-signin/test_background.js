// Pins system/browser-signin/extension/background.js without a browser: loads it with a fake `chrome` and runs its
// request handler and its in-page function against a small fake page.
// Wrong impls these catch: opening an http page or one off the request's exact hosts; acting on a tab the extension
// did not open; filling a field on a page that left the exact hosts; a deny-listed host getting through because the
// request listed it; a password landing in a text field; a missing deny list failing open; a native host name that
// host.json could point anywhere.
// Run: node system/browser-signin/test_background.js
"use strict";
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = fs.readFileSync(path.join(__dirname, "extension", "background.js"), "utf8");
const DENY = {suffixes: ["chase.com", "gmail.com", "google.com", "bitwarden.com"]};

const TOP = {frameId: 0, documentId: "doc0", result: {on: true, user: true, password: true, code: false, blocked: false, diag: {}}};

function load({deny = DENY, tabs = {}, host = {host: "com.switchboard.signin"}, frames = [TOP]} = {}) {
  const session = {};
  const created = [];
  const scripted = [];
  const natives = [];
  let nextTab = 100;
  const chrome = {
    runtime: {
      getURL: (p) => "ext://" + p, getManifest: () => ({version: "1.0.0"}), id: "hocdgojaoecaglpldielpdbdkkdicpon",
      connectNative: (name) => { natives.push(name); return {onMessage: {addListener() {}}, onDisconnect: {addListener() {}}, postMessage() {}}; },
      onStartup: {addListener() {}}, onInstalled: {addListener() {}}, reload() {},
    },
    alarms: {create() {}, onAlarm: {addListener() {}}},
    storage: {session: {get: async (k) => ({[k]: session[k]}), set: async (o) => Object.assign(session, o)}},
    tabs: {
      onRemoved: {addListener() {}},
      create: async ({url, active}) => { const id = nextTab++; tabs[id] = {url, status: "complete"}; created.push({url, active}); return {id}; },
      get: async (id) => tabs[id], remove: async (id) => { delete tabs[id]; },
    },
    scripting: {executeScript: async (opts) => {
      scripted.push(JSON.parse(JSON.stringify(opts)));
      if (opts.target.allFrames) return JSON.parse(JSON.stringify(frames));  // a scan of every frame
      const id = (opts.target.documentIds || [])[0];
      const frame = frames.find((f) => f.documentId === id) || {frameId: (opts.target.frameIds || [0])[0]};
      return [{frameId: frame.frameId, documentId: id, result: {on: true, filled: true, submitted: true}}];
    }},
  };
  const fetch = async (url) => ({json: async () => {
    if (String(url).endsWith("host.json")) { if (host === null) throw new Error("missing"); return host; }
    if (deny === null) throw new Error("missing");
    return deny;
  }});
  const ctx = vm.createContext({chrome, fetch, URL, setTimeout, console});
  vm.runInContext(SOURCE, ctx);
  return {ctx, tabs, created, scripted, session, natives};
}

// Objects made inside the vm have that realm's prototypes, so compare their JSON.
function same(actual, expected) {
  assert.deepStrictEqual(JSON.parse(JSON.stringify(actual)), JSON.parse(JSON.stringify(expected)));
}

async function rejects(promise, pattern) {
  await assert.rejects(promise, pattern);
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test("open: only https on an exact host, in the background", async () => {
  const {ctx, created} = load();
  const ok = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  assert.ok(Number.isInteger(ok.tab));
  assert.strictEqual(created[0].active, false);
  await rejects(ctx.handle({op: "open", url: "http://login.example.com/", hosts: ["login.example.com"]}), /https/);
  await rejects(ctx.handle({op: "open", url: "https://login.example.com.evil.net/", hosts: ["login.example.com"]}), /exact hosts/);
  await rejects(ctx.handle({op: "open", url: "https://secure.chase.com/", hosts: ["secure.chase.com"]}), /deny list/);
  await rejects(ctx.handle({op: "open", url: "https://mail.google.com/", hosts: ["mail.google.com"]}), /deny list/);
  // review item 5: no explicit port, not even :443, and no user info in the URL
  for (const url of ["https://login.example.com:8443/login", "https://login.example.com:443/login",
    "https://someone@login.example.com/login"]) {
    await rejects(ctx.handle({op: "open", url, hosts: ["login.example.com"]}), /exact hosts/);
  }
});

test("refusals are marked as refusals", async () => {
  // review item 10: the CLI reports these as refused (exit 2), never as an error
  const {ctx} = load();
  for (const msg of [{op: "open", url: "https://secure.chase.com/", hosts: ["secure.chase.com"]}, {op: "eval"},
    {op: "fill", tab: 77, hosts: ["login.example.com"], field: "password", value: "x"}]) {
    let caught = null;
    try { await ctx.handle(msg); } catch (e) { caught = e; }
    assert.ok(caught && caught.refused === true, JSON.stringify(msg));
  }
});

test("a missing deny list fails closed", async () => {
  const {ctx} = load({deny: null});
  await rejects(ctx.handle({op: "open", url: "https://login.example.com/", hosts: ["login.example.com"]}), /deny list/);
});

test("a fill may name only the hosts its tab was opened for", async () => {
  const {ctx, tabs} = load();
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  tabs[tab].url = "https://evil.example.net/";
  await rejects(ctx.handle({op: "fill", tab, hosts: ["login.example.com", "evil.example.net"], field: "password", value: "pw"}),
    /not opened for/);
  await rejects(ctx.handle({op: "submit", tab, hosts: ["evil.example.net"], after: "password"}), /not opened for/);
  // review item 7: a scan runs the same checks as a fill
  await rejects(ctx.handle({op: "scan", tab, hosts: ["evil.example.net"]}), /not opened for/);
});

test("a scan of a tab that left the hosts injects nothing", async () => {
  const {ctx, tabs, scripted} = load();
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  tabs[tab].url = "https://evil.example.net/";
  same(await ctx.handle({op: "scan", tab, hosts: ["login.example.com"]}),
    {on: false, user: false, password: false, code: false, blocked: false, off_host: true});
  tabs[tab].url = "https://login.example.com:8443/";
  same((await ctx.handle({op: "scan", tab, hosts: ["login.example.com"]})).off_host, true);
  assert.strictEqual(scripted.length, 0);
});

test("a value goes to the one frame that showed the field, by document id, never with a scan", async () => {
  // review item 3: the exact-host login iframe gets the password; the top frame (no password field) does not
  const frames = [{frameId: 0, documentId: "top", result: {on: true, user: true, password: false, code: false, blocked: false}},
    {frameId: 7, documentId: "login", result: {on: true, user: false, password: true, code: false, blocked: false}},
    {frameId: 9, documentId: "ad", result: {on: false}}];
  const {ctx, scripted} = load({frames});
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  same(await ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "password", value: "pw"}), {filled: true});
  same(await ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "user", value: "me"}), {filled: true});
  const scans = scripted.filter((c) => c.target.allFrames);
  const fills = scripted.filter((c) => !c.target.allFrames);
  assert.ok(scans.every((c) => c.args[0] === "scan" && c.args[3] === ""));
  same(fills.map((c) => [c.target, c.args[2], c.args[3]]), [
    [{tabId: tab, documentIds: ["login"]}, "password", "pw"],
    [{tabId: tab, documentIds: ["top"]}, "user", "me"]]);
  same((await ctx.handle({op: "scan", tab, hosts: ["login.example.com"]})).frame, 7);
});

test("no frame on an exact host: nothing is filled and no value is sent", async () => {
  const {ctx, scripted} = load({frames: [{frameId: 0, documentId: "d", result: {on: false}}]});
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  same(await ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "password", value: "pw"}), {filled: false});
  assert.ok(scripted.every((c) => c.args[3] === ""));
});

test("tabs it did not open are refused", async () => {
  const {ctx, tabs} = load({tabs: {5: {url: "https://login.example.com/", status: "complete"}}});
  for (const op of ["where", "scan", "fill", "submit", "close"]) {
    await rejects(ctx.handle({op, tab: 5, hosts: ["login.example.com"], field: "password", value: "x", after: "password"}),
      /not a tab this extension opened/);
  }
  assert.ok(tabs[5]);
});

test("fill and submit only while the tab is on an exact host", async () => {
  const {ctx, tabs, scripted} = load();
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login", hosts: ["login.example.com"]});
  same(await ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "password", value: "pw"}),
    {filled: true});
  tabs[tab].url = "https://phish.example.net/";
  await rejects(ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "password", value: "pw"}), /exact https/);
  await rejects(ctx.handle({op: "submit", tab, hosts: ["login.example.com"], after: "password"}), /exact https/);
  tabs[tab].url = "https://www.chase.com/";
  await rejects(ctx.handle({op: "scan", tab, hosts: ["www.chase.com"]}), /deny list/);
  tabs[tab].url = "https://login.example.com/login";
  await rejects(ctx.handle({op: "fill", tab, hosts: ["login.example.com"], field: "cookie", value: "pw"}), /bad fill/);
  await rejects(ctx.handle({op: "eval", tab}), /unknown request/);
  same(scripted.map((c) => c.target), [{tabId: tab, allFrames: true}, {tabId: tab, documentIds: ["doc0"]}]);
  same(scripted[0].args, ["scan", ["login.example.com"], "", "", ""]);
});

test("where gives the host only", async () => {
  const {ctx, tabs} = load();
  const {tab} = await ctx.handle({op: "open", url: "https://login.example.com/login?next=/secret", hosts: ["login.example.com"]});
  const answer = await ctx.handle({op: "where", tab});
  same(answer, {https: true, host: "login.example.com", loading: false});
});

// ── the in-page function, on a fake page ──

function page({host = "login.example.com", protocol = "https:", fields = [], buttons = [], text = "", iframes = [],
  buttonsFirst = false, hiddenTab = false, port = "", ancestors = []}) {
  const order = [];
  function HTMLInputElement() {}
  Object.defineProperty(HTMLInputElement.prototype, "value", {set(v) { this._value = v; }, get() { return this._value; }});
  class El extends HTMLInputElement {
    constructor(props) { super(); Object.assign(this, props); this.events = []; order.push(this); }
    getBoundingClientRect() { return this.hidden ? {width: 0, height: 0} : {width: 100, height: 20}; }
    getAttribute(name) { return this.attrs && name in this.attrs ? this.attrs[name] : null; }
    focus() { this.focused = true; }
    dispatchEvent(e) { this.events.push(e.type); return true; }
    click() { this.clicked = true; }
    compareDocumentPosition(other) { return order.indexOf(other) > order.indexOf(this) ? 4 : 2; }
  }
  const form = {requestSubmit() { form.submitted = true; }};
  const makeInputs = () => fields.map((f) => new El({tagName: "INPUT", type: f.type, name: f.name || "", id: f.id || "",
    labels: [{innerText: f.label || ""}], attrs: f.attrs || {}, form, disabled: false, css: f.css || "visible"}));
  const makeButtons = () => buttons.map((b) => new El({tagName: "BUTTON", type: b.type || "submit", innerText: b.text,
    form, attrs: {}}));
  const btns = buttonsFirst ? makeButtons() : null;
  const inputs = makeInputs();
  const allButtons = btns || makeButtons();
  const frames = iframes.map((src) => new El({tagName: "IFRAME", src, attrs: {}}));
  const document = {
    querySelectorAll(sel) {
      if (sel === "input") return inputs;
      if (sel === "iframe") return frames;
      return allButtons;
    },
    body: {innerText: text},
    visibilityState: hiddenTab ? "hidden" : "visible",
  };
  const ancestorOrigins = ancestors === null ? undefined : Object.assign([...ancestors], {item: (i) => ancestors[i]});
  const ctx = vm.createContext({location: {protocol, hostname: host, port, ancestorOrigins}, document, HTMLInputElement, URL,
    getComputedStyle: (el) => ({visibility: el.css || "visible", display: "block"}), Event: class { constructor(t) { this.type = t; } },
    KeyboardEvent: class { constructor(t) { this.type = t; } }, Node: {DOCUMENT_POSITION_FOLLOWING: 4}});
  const {ctx: ext} = load();
  vm.runInContext("var signinPage = " + ext.signinPage.toString(), ctx);
  return {run: (...args) => ctx.signinPage(...args), inputs, btns: allButtons, form};
}

test("scan sees user and password fields, never values", async () => {
  const p = page({fields: [{type: "text", label: "User Name"}, {type: "password", label: "Password"}]});
  const out = p.run("scan", ["login.example.com"]);
  const {diag, ...flags} = out;
  same(flags, {on: true, user: true, password: true, code: false, blocked: false});
  // the counts-only note on why a form was or wasn't found: never a label, a value or page text
  assert.ok(Object.keys(diag).every((k) => ["inputs", "shown", "ready", "view", "visibility", "hidden_by"].includes(k)));
  assert.ok(!JSON.stringify(diag).includes("User Name"));
});

test("a tab never shown: a CSS-hidden form still counts, and only then", async () => {
  // Some sites keep their sign-in inputs at visibility: hidden until the tab first paints, which a background tab
  // never does. A size and display are still required, and a password still only fits a password field.
  const fields = [{type: "text", label: "User Name", css: "hidden"}, {type: "password", label: "Password", css: "hidden"}];
  const {diag, ...flags} = page({fields, hiddenTab: true}).run("scan", ["login.example.com"]);
  same(flags, {on: true, user: true, password: true, code: false, blocked: false});
  const shown = page({fields, hiddenTab: false}).run("scan", ["login.example.com"]);
  same([shown.user, shown.password], [false, false]);  // a visible tab with a hidden form: nothing to fill
  const p = page({fields: [{type: "text", label: "Password", css: "hidden"}], hiddenTab: true});
  same(p.run("fill", ["login.example.com"], "password", "pw"), {on: true, filled: false});
});

test("off-host or http frames do nothing", async () => {
  const fields = [{type: "password", label: "Password"}];
  same(page({host: "evil.example.net", fields}).run("fill", ["login.example.com"], "password", "pw"), {on: false});
  same(page({protocol: "http:", fields}).run("fill", ["login.example.com"], "password", "pw"), {on: false});
});

test("an exact-host frame inside another site's page does nothing", async () => {
  // review item 3: every frame above must be https on an exact host with no port
  const fields = [{type: "password", label: "Password"}];
  const hosts = ["login.example.com"];
  same(page({fields, ancestors: ["https://evil.example.net"]}).run("fill", hosts, "password", "pw"), {on: false});
  same(page({fields, ancestors: ["https://login.example.com", "https://evil.example.net"]}).run("scan", hosts), {on: false});
  same(page({fields, ancestors: ["https://login.example.com:8443"]}).run("fill", hosts, "password", "pw"), {on: false});
  same(page({fields, ancestors: ["null"]}).run("fill", hosts, "password", "pw"), {on: false});
  same(page({fields, ancestors: null}).run("fill", hosts, "password", "pw"), {on: false});  // unknown: fail closed
  same(page({fields, ancestors: ["https://login.example.com"]}).run("fill", hosts, "password", "pw"), {on: true, filled: true});
});

test("a page on an explicit port does nothing", async () => {
  const fields = [{type: "password", label: "Password"}];
  same(page({fields, port: "8443"}).run("fill", ["login.example.com"], "password", "pw"), {on: false});
  same(page({fields, port: "443"}).run("scan", ["login.example.com"]), {on: false});
});

test("a password goes only into a password field", async () => {
  const p = page({fields: [{type: "text", label: "Password"}]});
  same(p.run("fill", ["login.example.com"], "password", "pw"), {on: true, filled: false});
  assert.strictEqual(p.inputs[0]._value, undefined);
  const q = page({fields: [{type: "email", label: "Email"}, {type: "password", label: "Password"}]});
  same(q.run("fill", ["login.example.com"], "password", "pw"), {on: true, filled: true});
  assert.strictEqual(q.inputs[1]._value, "pw");
  same(q.inputs[1].events, ["input", "change"]);
  assert.strictEqual(q.inputs[0]._value, undefined);
});

test("submit presses the form's own button after the field", async () => {
  const p = page({buttonsFirst: true, buttons: [{text: "Sign in", type: "button"}],
    fields: [{type: "text", label: "User Name"}, {type: "password", label: "Password"}]});
  // the header "Sign in" button comes before the fields in the page, so it is never pressed
  const q = page({fields: [{type: "password", label: "Password"}], buttons: [{text: "Sign In"}]});
  same(q.run("submit", ["login.example.com"], "", "", "password"), {on: true, submitted: true});
  assert.ok(q.btns[0].clicked);
  p.run("submit", ["login.example.com"], "", "", "password");
  assert.ok(!p.btns[0].clicked);
  assert.ok(p.form.submitted);
});

test("a bot check or passkey page is reported, a code step found", async () => {
  assert.strictEqual(page({text: "Press & Hold to confirm you are a human"}).run("scan", ["login.example.com"]).blocked, true);
  assert.strictEqual(page({fields: [{type: "password", label: "Password"}], iframes: ["https://www.google.com/recaptcha/api2/anchor"]})
    .run("scan", ["login.example.com"]).blocked, true);
  const code = page({fields: [{type: "tel", label: "Passcode", attrs: {autocomplete: "one-time-code"}}]}).run("scan", ["login.example.com"]);
  same([code.code, code.password], [true, false]);
});

test("the native host name comes from host.json, and only a switchboard name", async () => {
  const flush = () => new Promise((r) => setTimeout(r, 10));
  let t = load({host: {host: "com.switchboard.signin_test"}});
  await flush();
  same(t.natives, ["com.switchboard.signin_test"]);
  t = load({host: {host: "com.evil.host"}});
  await flush();
  same(t.natives, ["com.switchboard.signin"]);
  t = load({host: null});
  await flush();
  same(t.natives, ["com.switchboard.signin"]);
});

(async () => {
  let failed = 0;
  for (const [name, fn] of tests) {
    try {
      await fn();
      console.log("ok   " + name);
    } catch (e) {
      failed++;
      console.log("FAIL " + name + "\n" + (e && e.stack || e));
    }
  }
  console.log(`${tests.length - failed}/${tests.length} passed`);
  process.exit(failed ? 1 : 0);
})();
