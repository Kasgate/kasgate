import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { splitAgentUpdate } from "./seller-agent-listing.ts";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
function run(code) {
  const env = { ...process.env, NEXT_PUBLIC_KASPA_NETWORK: "kaspa:mainnet" };
  delete env.NODE_OPTIONS;
  const out = spawnSync(resolve(root, "node_modules/.bin/tsx"), ["-e", code], { cwd: root, env, encoding: "utf8" });
  assert.equal(out.status, 0, out.stderr);
  return JSON.parse(out.stdout);
}
let cached;
const actions = () => (cached ??= run("\nconst assert = require(\"assert\");\nconst React = require(\"react\");\nglobalThis.React = React;\n\nconst stores = new Map();\nlet current = null;\nReact.useState = function(init) {\n  const c = current, i = c.i++;\n  if (!(i in c.slots)) c.slots[i] = typeof init === \"function\" ? init() : init;\n  return [c.slots[i], (v) => { c.slots[i] = typeof v === \"function\" ? v(c.slots[i]) : v; }];\n};\nReact.useId = function() { const c=current, i=c.i++; return \"id\" + c.key + \"-\" + i; };\nReact.useMemo = function(fn) { current.i++; return fn(); };\nReact.useCallback = function(fn) { current.i++; return fn; };\nReact.useEffect = function() { current.i++; };\nReact.useRef = function(init) { const c=current, i=c.i++; if(!(i in c.slots)) c.slots[i]={current:init}; return c.slots[i]; };\n\nconst requests = [];\nglobalThis.fetch = async (url, init) => {\n  requests.push({ url: String(url), method: init.method, body: init.body ? JSON.parse(init.body) : undefined });\n  return new Response(JSON.stringify({}), { status: 200, headers: { \"content-type\": \"application/json\" } });\n};\n\nconst { EndpointsPanel } = require(\"./components/endpoints-panel.tsx\");\nconst { renderToStaticMarkup } = React && require(\"react-dom/server\");\n\nconst profile = {\n  id: \"11111111-1111-4111-8111-111111111111\", name: \"Profile agent\", description: \"Old description\", category: \"ai\",\n  listing_type: \"agent\", visibility: \"public\", is_public_listed: true, is_active: true,\n  agent: { name: \"Profile agent\", framework: \"Python\", category: \"ai\", connection_type: \"mcp\", logo_url: \"https://example.com/a.png\", description: \"Old description\" },\n  upstream_url: \"\", proxy_url: \"https://gw.example.com/p/profile-agent\",\n  price_currency: \"KAS\", price_sompi: \"175000000\", price_kas: \"1.75\", allowed_methods: [\"GET\"], free_trial_calls: 0,\n};\nconst api = { ...profile, listing_type: \"api\", agent: undefined, visibility: undefined, upstream_url: \"https://api.example.com/v1\" };\n\nasync function run(endpoint, action) {\n  stores.clear(); requests.length = 0;\n  let changed = 0;\n  function expand(node, path) {\n    if (Array.isArray(node)) return node.map((n,i)=>expand(n,path+\".\"+i));\n    if (!node || typeof node !== \"object\" || !node.props) return node;\n    if (typeof node.type === \"function\") {\n      const key=path+\":\"+node.type.name+\":\"+(node.key||\"\");\n      if(!stores.has(key)) stores.set(key,{key,i:0,slots:[]});\n      const c=stores.get(key); c.i=0; current=c;\n      const out=node.type(node.props);\n      return expand(out,key);\n    }\n    return { ...node, props: { ...node.props, children: expand(node.props.children,path+\"/c\") } };\n  }\n  const render=()=>expand(React.createElement(EndpointsPanel,{endpoints:[endpoint],onChanged:()=>changed++,onUnauthorized:()=>{}}),\"root\");\n  function find(node, pred, out=[]) {\n    if(Array.isArray(node)){node.forEach(n=>find(n,pred,out));return out;}\n    if(!node||typeof node!==\"object\"||!node.props)return out;\n    if(pred(node))out.push(node);\n    find(node.props.children,pred,out);\n    return out;\n  }\n  function text(node){\n    if(node==null||typeof node===\"boolean\")return \"\";\n    if(Array.isArray(node))return node.map(text).join(\"\");\n    if(typeof node!==\"object\")return String(node);\n    return text(node.props && node.props.children);\n  }\n  const button=(label)=>find(render(),n=>n.type===\"button\"&&text(n).trim()===label)[0];\n  const tick=()=>new Promise(r=>setTimeout(r,10));\n  function field(suffix){\n    const f=find(render(),n=>[\"input\",\"select\",\"textarea\"].includes(n.type)&&String(n.props.id||\"\").endsWith(suffix))[0];\n    assert.ok(f,\"missing field \"+suffix);\n    return f;\n  }\n  const change=(suffix,value)=>field(suffix).props.onChange({target:{value}});\n  const submit=async()=>{find(render(),n=>n.type===\"form\")[0].props.onSubmit({preventDefault(){}});await tick();};\n  return action({render,find,text,button,tick,field,change,submit,changed:()=>changed});\n}\n\n(async()=>{\n const results={};\n results.edit=await run(profile,async h=>{\n   h.button(\"Edit\").props.onClick();\n   const form=h.find(h.render(),n=>n.type===\"form\")[0];\n   const agentForm=\"data-agent-edit-form\" in form.props;\n   const priceFields=h.find(h.render(),n=>[\"input\",\"textarea\"].includes(n.type)&&/price|kas/i.test(String(n.props.id||\"\"))).length;\n   h.change(\"-name\",\"Updated agent\");\n   h.change(\"-logo\",\"\");\n   h.change(\"-desc\",\"New description\");\n   h.change(\"-vis\",\"private\");\n   await h.submit();\n   return {agentForm,priceFields,requests:requests.slice(),changed:h.changed()};\n });\n results.addUrl=await run(profile,async h=>{\n   h.button(\"Edit\").props.onClick();\n   h.change(\"-url\",\"https://api.example.com/agent\");\n   await h.submit();\n   return requests.slice();\n });\n results.invalid=await run(profile,async h=>{\n   h.button(\"Edit\").props.onClick();\n   h.change(\"-name\",\"\");\n   await h.submit();\n   return requests.slice();\n });\n results.toggle=await run(profile,async h=>{\n   h.button(\"Make private\").props.onClick();\n   await h.tick();\n   return {requests:requests.slice(),changed:h.changed()};\n });\n results.publish=await run({...profile,visibility:\"private\",is_public_listed:false},async h=>{\n   h.button(\"Make public\").props.onClick();\n   await h.tick();\n   return requests.slice();\n });\n results.apiEdit=await run({...api,upstream_url:\"\"},async h=>{\n   h.button(\"Edit\").props.onClick();\n   const form=h.find(h.render(),n=>n.type===\"form\")[0];\n   await h.submit();\n   const blocked=requests.length;\n   h.change(\"-url\",\"https://api.example.com/new\");\n   // submit may still wait for pricing; capture whether the form is the standard one\n   return {agentForm:\"data-agent-edit-form\" in form.props,blocked,toggle:!!h.button(\"Make private\"),urlRequiredText:h.text(h.render()).includes(\"Upstream API URL\")};\n });\n\n const { splitAgentUpdate } = require(\"./lib/seller-agent-listing.ts\");\n results.proxy=requests.length;\n console.log(JSON.stringify(results));\n})().catch(e=>{console.error(e);process.exit(1)});\n"));

test("dashboard edits a profile only agent without an upstream URL", () => {
  const r = actions().edit;
  assert.equal(r.agentForm, true);
  assert.equal(r.priceFields, 0);
  assert.equal(r.changed, 1);
  assert.deepEqual(r.requests, [{
    url: "/api/endpoints/11111111-1111-4111-8111-111111111111",
    method: "PATCH",
    body: {
      agent: { name: "Updated agent", framework: "Python", category: "ai", connection_type: "mcp", logo_url: null, description: "New description" },
      visibility: "private",
    },
  }]);
  const split = splitAgentUpdate(r.requests[0].body);
  assert.deepEqual(split, { ok: true, agent: r.requests[0].body, rest: {} });
  assert.deepEqual(actions().invalid, []);
  const added = actions().addUrl[0].body;
  assert.equal(added.upstream_url, "https://api.example.com/agent");
  assert.deepEqual(added.allowed_methods, ["GET", "POST"]);
});

test("dashboard toggles a profile only agent private and public through PATCH", () => {
  const r = actions();
  assert.equal(r.toggle.changed, 1);
  assert.deepEqual(r.toggle.requests, [{ url: "/api/endpoints/11111111-1111-4111-8111-111111111111", method: "PATCH", body: { visibility: "private" } }]);
  assert.deepEqual(splitAgentUpdate(r.toggle.requests[0].body), { ok: true, agent: { visibility: "private" }, rest: {} });
  assert.deepEqual(r.publish[0].body, { visibility: "public" });
});

test("dashboard still requires an upstream URL when editing an API listing", () => {
  const r = actions().apiEdit;
  assert.equal(r.agentForm, false);
  assert.equal(r.blocked, 0);
  assert.equal(r.toggle, false);
  assert.equal(r.urlRequiredText, true);
});

test("dashboard hides price and proxy URL for profile only agents and keeps them otherwise", () => {
  const code = "\nconst React = require(\"react\"); globalThis.React = React;\nconst { renderToStaticMarkup } = require(\"react-dom/server\");\nconst { EndpointsPanel } = require(\"./components/endpoints-panel.tsx\");\nconst base = { id:\"1\", name:\"Agent\", description:null, category:null, is_active:true, is_public_listed:true,\n upstream_url:\"https://api.example.com/agent\", proxy_url:\"https://gw.example.com/p/agent\", price_currency:\"KAS\",\n price_sompi:\"175000000\", price_kas:\"1.75\", allowed_methods:[\"GET\"], free_trial_calls:0 };\nconst cases = [\n {...base, listing_type:\"agent\", upstream_url:\"\"},\n {...base, listing_type:\"agent\", chargeable:false},\n {...base, listing_type:\"agent\", chargeable:true},\n {...base, listing_type:\"agent\"},\n {...base, listing_type:\"api\"},\n {...base},\n];\nconsole.log(JSON.stringify(cases.map(e=>renderToStaticMarkup(React.createElement(EndpointsPanel,{endpoints:[e],onChanged(){},onUnauthorized(){}})))));\n";
  const pages = run(code);
  for (const p of pages.slice(0, 2)) {
    assert.match(p, /Profile only\. This agent is not charged through KasGate\./);
    assert.doesNotMatch(p, /1\.75|gw\.example\.com\/p\/agent|\/ call/);
  }
  for (const p of pages.slice(2)) {
    assert.match(p, /gw\.example\.com\/p\/agent/);
    assert.match(p, /1\.75/);
    assert.doesNotMatch(p, /data-endpoint-profile-only/);
  }
});
