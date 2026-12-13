"use strict";
const cp = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const ts = require(process.env.FORGE_TYPESCRIPT || "typescript");
const digest = (b) => crypto.createHash("sha256").update(b).digest("hex");
const MAX_FILE = 512 * 1024;
const MAX_ROWS = 128;

function extract(files, entry, spec) {
  const absolute = new Map(Object.entries(files).map(([p, s]) => ["/offline/" + p, s]));
  const host = ts.createCompilerHost({});
  host.fileExists = (f) => absolute.has(f);
  host.readFile = (f) => absolute.get(f);
  host.directoryExists = (d) => [...absolute.keys()].some((f) => f.startsWith(d + "/"));
  host.realpath = (f) => f;
  host.getCurrentDirectory = () => "/offline";
  host.getSourceFile = (f) => absolute.has(f)
    ? ts.createSourceFile(f, absolute.get(f), ts.ScriptTarget.Latest, true, ts.ScriptKind.TS)
    : undefined;
  const prog = ts.createProgram([...absolute.keys()], {
    noLib: true, allowImportingTsExtensions: true, noEmit: true,
    target: ts.ScriptTarget.Latest, module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler,
  }, host);
  if (prog.getSyntacticDiagnostics().length) throw new Error("invalid TypeScript input");
  const checker = prog.getTypeChecker();
  const sf = prog.getSourceFile("/offline/" + entry);
  if (!sf) throw new Error("entry not in source set");
  function span(n) {
    const src = n.getSourceFile();
    const l = (p) => src.getLineAndCharacterOfPosition(p).line + 1;
    return { file: src.fileName.slice("/offline/".length), line: l(n.getStart(src)), end_line: l(n.getEnd()-1), text: n.getText(src).slice(0, 280) };
  }
  function decl(n) {
    let s = checker.getSymbolAtLocation(n);
    if (s && (s.flags & ts.SymbolFlags.Alias)) s = checker.getAliasedSymbol(s);
    const ds = s?.declarations;
    return ds?.length === 1 ? ds[0] : undefined;
  }
  function bodyOf(d) {
    const fn = d && ts.isVariableDeclaration(d) ? d.initializer : d;
    return fn && ts.isFunctionLike(fn) ? fn.body : undefined;
  }
  function constInit(n) {
    const d = decl(n);
    return d && ts.isVariableDeclaration(d) &&
      (d.parent.flags & ts.NodeFlags.Const) ? d.initializer : undefined;
  }
  // Find a literal on an immediate writer invocation, not inside a nested callback.
  function writerIn(body) {
    if (!body) return undefined;
    const matches = [];
    function walk(n) {
      if (ts.isFunctionLike(n)) return;
      if (ts.isCallExpression(n)) {
        for (const a of n.arguments) {
          if (!ts.isObjectLiteralExpression(a)) continue;
          for (const p of a.properties) {
            if (ts.isPropertyAssignment(p) && (ts.isIdentifier(p.name) || ts.isStringLiteral(p.name)) &&
                p.name.text === spec.property && ts.isStringLiteral(p.initializer) &&
                p.initializer.text === spec.value) matches.push(n);
          }
        }
      }
      ts.forEachChild(n, walk);
    }
    walk(body);
    return matches.length === 1 ? matches[0] : undefined;
  }
  function writerFor(call) {
    const e = call.expression;
    if (ts.isIdentifier(e)) {
      const d = decl(e);
      if (d && ts.isVariableDeclaration(d) && !constInit(e)) return undefined;
      return writerIn(bodyOf(d));
    }
    if (!ts.isPropertyAccessExpression(e) || e.questionDotToken ||
        !ts.isIdentifier(e.expression)) return undefined;
    const init = constInit(e.expression);
    if (!init || !ts.isCallExpression(init) || !ts.isIdentifier(init.expression)) return undefined;
    const factory = bodyOf(decl(init.expression));
    if (!factory || !ts.isBlock(factory)) return undefined;
    // Only a direct returned object; record the factory as evidence rather than
    // assuming that a conditional/no-op factory path cannot be taken.
    const props = factory.statements
      .filter((s) => ts.isReturnStatement(s) && s.expression && ts.isObjectLiteralExpression(s.expression))
      .flatMap((s) => [...s.expression.properties])
      .filter((m) => m.name && (ts.isIdentifier(m.name) || ts.isStringLiteral(m.name)) && m.name.text === e.name.text);
    if (props.length !== 1 || !ts.isMethodDeclaration(props[0])) return undefined;
    return writerIn(props[0].body);
  }
  const tables = [];
  function run(fn) {
    if (!fn.body || !ts.isBlock(fn.body)) return;
    const claims = [], exits = [], effects = [];
    let scans = 0;
    function visit(s, ctx) {
      if (++scans > 9000) throw new Error("statement bound");
      if (ts.isBlock(s)) { for (const x of s.statements) visit(x,ctx); return; }
      if (ts.isIfStatement(s)) {
        const last = ts.isBlock(s.thenStatement) ? s.thenStatement.statements.at(-1) : s.thenStatement;
        if (last && ts.isReturnStatement(last)) exits.push({ owner:s, guard:s.expression, ret:last, ctx });
        visit(s.thenStatement, {...ctx, branches:[...ctx.branches,[s, true]]});
        if (s.elseStatement) visit(s.elseStatement, {...ctx, branches:[...ctx.branches,[s,false]]});
        return;
      }
      if (ts.isForStatement(s) || ts.isForOfStatement(s) || ts.isForInStatement(s)) {
        visit(s.statement,{...ctx, loops:[...ctx.loops,s]}); return;
      }
      if (ts.isTryStatement(s)) {
        visit(s.tryBlock,{...ctx, regions:[...ctx.regions,s]}); return;  // no catch/finally inference
      }
      if (ts.isExpressionStatement(s) && ts.isCallExpression(s.expression) && !s.expression.questionDotToken) {
        const w = writerFor(s.expression);
        if (w) claims.push({call:s.expression, writer:w, ctx});
      }
      // Limit effect contexts to direct statements/initializers, without
      // descending into deferred functions, short-circuit expressions, or conditionals.
      function effect(e) {
        if (!e) return;
        if (ts.isAwaitExpression(e) || ts.isParenthesizedExpression(e)) return effect(e.expression);
        if (!ts.isCallExpression(e) || e.questionDotToken) return;
        if (ts.isIdentifier(e.expression) && e.expression.text === spec.effect) {
          const effectDecl = decl(e.expression);
          if (effectDecl && !ts.isVariableDeclaration(effectDecl)) effects.push({ call:e, ctx });
        } else if (ts.isPropertyAccessExpression(e.expression) &&
            e.expression.getText() === "Promise.race" && e.arguments.length === 1 &&
            ts.isArrayLiteralExpression(e.arguments[0])) {
          for (const part of e.arguments[0].elements) effect(part);
        }
      }
      if (ts.isExpressionStatement(s)) effect(s.expression);
      if (ts.isVariableStatement(s)) for (const d of s.declarationList.declarations) effect(d.initializer);
      if (ts.isReturnStatement(s)) effect(s.expression);
    }
    visit(fn.body, { branches:[], loops:[], regions:[] });
    const prefix = (a,b) => a.length <= b.length && a.every((x,i) => b[i]===x);
    const same = (a,b) => a.length===b.length && prefix(a,b);
    const compatible = (a,b) => !a.some(([n,arm]) => b.some(([m,v]) => n===m && arm!==v));
    const describe = (ctx) => ({
      branches:ctx.branches.map(([n, taken]) => ({...span(n.expression), taken})),
      loops:ctx.loops.map((n) => span(n.initializer ?? n.expression ?? n)),
      try_count:ctx.regions.length,
    });
    if (claims.length * exits.length * effects.length > 25000) throw new Error("path search bound");
    for (const a of claims) for (const b of exits) for (const c of effects) {
      // An action in either arm is not an action after the guard.
      if (c.ctx.branches.some(([owner]) => owner===b.owner) ||
          !same(a.ctx.regions,b.ctx.regions) || !same(b.ctx.regions,c.ctx.regions) ||
          !prefix(a.ctx.loops,b.ctx.loops) || !same(b.ctx.loops,c.ctx.loops) ||
          !compatible(a.ctx.branches,b.ctx.branches) || !compatible(b.ctx.branches,c.ctx.branches) ||
          !compatible(a.ctx.branches,c.ctx.branches) || b.ret.getEnd() >= c.call.getStart() ||
          a.call.getEnd() >= c.call.getStart()) continue;
      if (tables.length >= MAX_ROWS) throw new Error("evidence row bound");
      tables.push({
        order:a.call.getEnd() <= b.guard.getStart() ? "claim_guard_effect" :
          b.ret.getEnd() <= a.call.getStart() ? "guard_claim_effect" : "overlapping",
        claim:span(a.call), writer:span(a.writer), guard:span(b.guard), returned:span(b.ret),
        effect:span(c.call),
        scopes:{claim:describe(a.ctx), guard:describe(b.ctx), effect:describe(c.ctx)},
      });
    }
  }
  for (const n of sf.statements) if (ts.isFunctionDeclaration(n)) run(n);
  return tables;
}

function getGit(repo, args) {
  return cp.execFileSync("git", ["--no-replace-objects","-C",repo,...args], {
    encoding:"buffer", maxBuffer:MAX_FILE+1, timeout:15000, stdio:["ignore","pipe","pipe"],
    env:{...process.env, GIT_NO_LAZY_FETCH:"1", GIT_TERMINAL_PROMPT:"0", GIT_OPTIONAL_LOCKS:"0"},
  });
}
function packet(repo, sha, entry, support, spec) {
  if (!/^[a-f0-9]{40}$/.test(sha) || ![spec.property,spec.value,spec.effect].every(x=>/^[\w-]{1,64}$/.test(x)))
    throw new Error("expected exact SHA and explicit semantic vocabulary");
  const all = [entry,...support];
  if (all.length > 12 || new Set(all).size!==all.length ||
      all.some((f)=>!(/^[\w./-]+\.ts$/.test(f)) || f.startsWith("/") ||
        f.split("/").some((p)=>!p || p===".." || p==="." || p.startsWith("-")))) throw new Error("invalid source scope");
  if (getGit(repo,["cat-file","-t",sha]).toString().trim()!=="commit") throw new Error("commit required");
  const files = {}, hashes = {};
  for (const f of all) {
    const b = getGit(repo,["show", "--no-ext-diff", sha+":"+f]);
    if (b.length > MAX_FILE) throw new Error("file byte bound");
    files[f] = new TextDecoder("utf-8", {fatal:true}).decode(b);
    hashes[f] = {sha256:digest(b), bytes:b.length};
  }
  const rows = extract(files,entry,spec);
  return {
    contract:"forge-path-evidence-wip-v1", source_commit:sha, extractor_typescript:ts.version, sources:hashes,
    vocabulary:spec, verdict:"unmeasured", coverage:"unmeasured",
    limits:["source-only lexical witnesses", "no runtime reachability, data-flow, callback or exception proof",
      "no claim that a missing row means a clean file"], rows,
  };
}
if (require.main===module) {
  try {
    const [repo, manifest, id, ...extra]=process.argv.slice(2);
    if(!repo||!manifest||!id||extra.length) throw new Error("usage: node path-evidence.cjs REPO MANIFEST CASE");
    const b=fs.readFileSync(path.resolve(manifest));
    if(b.length>64*1024) throw new Error("manifest byte bound");
    const m=JSON.parse(b), c=m.cases[id];
    if(!Object.hasOwn(m.cases,id)) throw new Error("unknown case");
    process.stdout.write(JSON.stringify(packet(repo,c.sha,c.entry,c.support,m.vocabulary),null,2)+"\n");
  } catch(e) { console.error("path-evidence:", e.message.slice(0,500)); process.exitCode=2; }
}
module.exports = {extract,packet};
