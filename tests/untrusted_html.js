// Mail text, AI answers and stored plans reach the page as HTML strings: whatever they hold must stay text. And the
// email frame must not let a message's own markup reach the network before "Show images" (DNS prefetch).
"use strict";
const { load } = require("./dom_sandbox");
const { t: { frameDoc, recentList, planCard } } = load(["frameDoc", "recentList", "planCard"]);
const fail = (m) => { console.log("UNTRUSTED FAIL " + m); process.exit(1); };
const EVIL = `x" onmouseover="alert(1)" data-x="<img src=https://e.example/p.gif>`;

const doc = frameDoc({ body: `<link rel="dns-prefetch" href="//t.e.example"><p>hi</p>` }, false);
const head = doc.slice(0, doc.indexOf("<body>"));
if (!/<meta http-equiv="x-dns-prefetch-control" content="off">/.test(head)) fail("the frame must turn DNS prefetch off in its head");
if (!head.includes("default-src 'none'")) fail("the frame keeps its CSP");

const items = [{ account: "A", email: "a@x.com", subject: EVIL, snippet: EVIL, ts: 1 }];
const list = recentList(items, () => ({ action: EVIL, text: EVIL }));
if (list.includes('onmouseover="') || list.includes("<img")) fail("recentList let markup through: " + list);

const plan = { addr: "s@shop.com", status: "new", mode: "words", count: 3, accounts: [], reason: EVIL, groups: [],
  default: EVIL, sampled: EVIL, subjects: [{ subject: "a", count: 1 }] };
const card = planCard(plan, 0);
if (card.includes('onmouseover="') || card.includes("<img")) fail("planCard let markup through");
console.log("UNTRUSTED OK");
