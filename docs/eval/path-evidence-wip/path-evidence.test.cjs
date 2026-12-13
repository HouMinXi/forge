"use strict";
const { test } = require("node:test");
const a = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { extract, packet } = require("./path-evidence.cjs");
const manifest = require("./cases.json");
const cases = manifest.cases;
const vocab = {property:"state",value:"sent",effect:"send"};
const program = (code, pre="") => pre + "\nfunction op(send:()=>void, stop:boolean, flag:boolean) { const rec=()=>update({state:'sent'}); " + code + " }";
const rows = (code, pre) => extract({"f.ts":program(code,pre)}, "f.ts",vocab);
test("claim before an early return, then effect",() => {
  const [r] = rows("rec(); if(stop) return; send();");
  a.equal(r.order,"claim_guard_effect"); a.match(r.writer.text,/update/); a.equal(r.guard.text,"stop");
});
test("guard moved before claim, lexical order flips",() => {
  a.deepEqual(rows("if(stop) return; rec(); send();").map(x=>x.order),["guard_claim_effect"]);
});
test("one direct enclosing for loop, effect in awaited race",() => {
  const [r] = rows("rec(); for(let i=0;i<2;i++) { if(stop) return; const p=Promise.race([send()]); }");
  a.equal(r.scopes.claim.loops.length,0); a.equal(r.scopes.guard.loops.length,1); a.equal(r.order,"claim_guard_effect");
});
test("marker and effect in distinct loops do not pair",() =>
  a.deepEqual(rows("for(let i=0;i<2;i++) { rec(); } for(let j=0;j<2;j++) { if(stop) return; send(); }"),[]));
test("opposite explicit if arms do not pair",() =>
  a.deepEqual(rows("if(flag) { rec(); } else { if(stop) return; send(); }"),[]));
test("opposite arms also do not pair if a common later effect exists",() =>
  a.deepEqual(rows("if(flag) { rec(); } else { if(stop) return; } send();"),[]));
test("deferred callback effect not treated as executed",() =>
  a.deepEqual(rows("rec(); if(stop) return; later(() => send());"),[]));
test("callback return not treated as exit of caller",() =>
  a.deepEqual(rows("rec(); later(() => { if(stop) return; }); send();"),[]));
test("short-circuited effect is deliberately unmodeled",() =>
  a.deepEqual(rows("rec(); if(stop) return; flag && send();"),[]));
test("shadowed claim has no literal writer",() =>
  a.deepEqual(rows("{ const rec=()=>noop(); rec(); if(stop) return; send(); }"),[]));
test("mutable claim binding not interpreted as fixed writer",() => {
  const f="function op(send:()=>void, stop:boolean) { let rec=()=>update({state:'sent'}); rec=()=>noop(); rec(); if(stop) return; send(); }";
  a.deepEqual(extract({"a.ts":f},"a.ts",vocab),[]);
});
test("parse failure is refusal not empty result",() =>
  a.throws(()=>extract({"a.ts":"function {- "} ,"a.ts",vocab),/invalid TypeScript/));
test("declared imported factory resolves method in supplied source only",() => {
  const f="import {make} from './writer.ts'; function op(send:()=>void, stop:boolean) { const w=make(); w.mark(); if(stop) return; send(); }";
  const writer="export function make() { return { mark() { update({state:'sent'}); } }; }";
  const [r]=extract({"a.ts":f,"writer.ts":writer},"a.ts",vocab);
  a.equal(r.writer.file,"writer.ts");
  a.deepEqual(extract({"a.ts":f},"a.ts",vocab),[]);
});
const repo=process.env.OMNI_REPO;
test("full original and immediate repaired source, repeated byte-identically",{skip:!repo},() => {
  const outputs = Object.values(cases).map(c => packet(repo,c.sha,c.entry,c.support,manifest.vocabulary));
  for(const [i,c] of Object.values(cases).entries()){
    a.equal(JSON.stringify(packet(repo,c.sha,c.entry,c.support,manifest.vocabulary)),JSON.stringify(outputs[i]));
    a.equal(outputs[i].coverage,"unmeasured");
    a.equal(outputs[i].verdict,"unmeasured");
    a.ok(Object.values(outputs[i].sources).every(x=>/^[0-9a-f]{64}$/.test(x.sha256)));
  }
  const g=(p)=>p.rows.filter(x=>x.guard.text==="globalAttempts > maxGlobalAttempts");
  a.deepEqual(g(outputs[0]).map(x=>[x.order,x.claim.line,x.guard.line,x.returned.line,x.effect.line]),[["claim_guard_effect",800,804,809,897]]);
  a.deepEqual(g(outputs[1]).map(x=>[x.order,x.claim.line,x.guard.line,x.returned.line,x.effect.line]),[["guard_claim_effect",791,771,776,865]]);
  a.ok(outputs[1].rows.some(x=>x.order==="claim_guard_effect"),"repair is not a whole-file clean verdict");
});
test("commits and source paths fail closed",{skip:!repo},() => {
  a.throws(()=>packet(repo,"main",cases.initial.entry,[],manifest.vocabulary),/exact SHA/);
  a.throws(()=>packet(repo,cases.initial.sha,"../secrets.ts",[],manifest.vocabulary),/invalid source scope/);
});
test("effect in the guard's else arm is not a post-if action",() => {
  a.deepEqual(rows("rec(); if(stop) { return; } else { send(); }"),[]);
});
test("effect after the whole if still pairs with the return",() => {
  const result = rows("rec(); if(stop) { return; } else { observe(); } send();");
  a.deepEqual(result.map(r=>r.order),["claim_guard_effect"]);
});
