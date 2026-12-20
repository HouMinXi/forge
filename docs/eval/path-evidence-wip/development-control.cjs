// Usage: FORGE_TYPESCRIPT="$HOME/code/OmniRoute/node_modules/typescript" node development-control.cjs "$HOME/code/OmniRoute"
// Executes only the exact retry-loop slices from two local Git objects, with an in-memory request stub.
// Not a whole application integration test or a blind holdout. The initial red is expected.
"use strict";
const assert = require("node:assert/strict");
const cp = require("node:child_process");
const vm = require("node:vm");
const ts = require(process.env.FORGE_TYPESCRIPT);
const repo = process.argv[2];
const file = "open-sse/services/combo/roundRobinCombo.ts";
// Exact development pair, not a held-out benchmark. Run only with the pinned public commits.
const cases = [
  {name:"initial", sha:"7c7b7af439b959418bf4f7d0377d8d516e416fce", from:800, to:904},
  {name:"repair", sha:"aed73870314cbbe783364fbec6da8883a1b88061", from:768, to:872},
];
let executions=0;
async function run(spec, limit) {
  const source = cp.execFileSync("git", ["--no-replace-objects","-C",repo,"show",spec.sha+":"+file],
    {encoding:"utf8",timeout:5000, env:{...process.env,GIT_NO_LAZY_FETCH:"1",GIT_TERMINAL_PROMPT:"0"}});
  const slice=source.split("\n").slice(spec.from-1,spec.to).join("\n");
  assert.match(slice,/if \(globalAttempts > maxGlobalAttempts\)/);
  assert.match(slice,/handleSingleModel\(attemptBody, modelStr,/);
  const compiled=ts.transpileModule("(async () => {\n"+slice+
    "\nreturn 'sent';\n}\n})()",{compilerOptions:{target:ts.ScriptTarget.ES2022},reportDiagnostics:true});
  assert.deepEqual(compiled.diagnostics.map(d=>d.code),[]);
  const events=[];
  const record=()=>events.push("trace");
  const dummy=new vm.Script("("+JSON.stringify({model:"dev"})+")");
  const context=vm.createContext({},{codeGeneration:{strings:false,wasm:false}});
  const data=dummy.runInContext(context);
  Object.assign(context,{
    target:data,modelStr:"dev",maxRetries:0,clientGone:()=>false,globalAttempts:0,maxGlobalAttempts:limit,
    traceDispatched:record,trace:{dispatched:record},log:{warn(){},info(){}},
    buildContextBudgetResponse:(_,__,p)=>p.terminalReason,lastError:null,rrOutcomes:[],modelCount:1,
    exhaustedProviders:new Set(),exhaustedConnections:new Set(),buildRecoveryHint:()=>null,
    counter:0,offset:0,body:data,toPositiveInteger:()=>null,resolveReasoningBufferedMaxTokens:()=>null,
    reasoningTokenBufferEnabled:false,expandComboSystemPromptIfPresent:b=>b,combo:data,provider:"unknown",
    resolveTargetFingerprint:()=>null,preContentTransportRecovery:false,rrEvents:{attempt(){}},
    targetForAttempt:data,emptyTurnConnectionId:null,config:data,rrSafetyPromise:new Promise(()=>{}),
    handleSingleModel:()=>{events.push("request");return Promise.resolve(null);},
  });
  const result=await new vm.Script(compiled.outputText,{filename:spec.name}).runInContext(context,{timeout:1500});
  return {result,events};
}
// A pending Promise alone does not keep Node alive. Fail unless every control completes.
process.exitCode=1;
(async()=>{
  for (const spec of cases) {
    const actual=await run(spec,0);
    assert.equal(actual.result,"max_attempts_exceeded",spec.name+" wrong branch");
    assert.equal(actual.events.includes("request"),false,spec.name+" request on blocked path");
    let verdict;
    try {
      executions++;
      assert.deepEqual(actual.events,[],spec.name+" must not report a dispatch on a blocked path");
      verdict="PASS";
    } catch(e) {
      if (!(e instanceof assert.AssertionError) || spec.name!=="initial") throw e;
      assert.deepEqual(actual.events,["trace"],"initial failed for the wrong reason");
      verdict="FAIL_EXPECTED";
    }
    assert.equal(verdict,spec.name==="initial"?"FAIL_EXPECTED":"PASS");
    const healthy=await run(spec,1);
    assert.equal(healthy.result,"sent");
    assert.deepEqual(healthy.events,["trace","request"]);
    console.log(spec.name, spec.sha, verdict, JSON.stringify(actual), "positive-control",JSON.stringify(healthy));
  }
  assert.equal(executions,2);
  process.exitCode=0;
})().catch(e=>{console.error(e);process.exitCode=1;});
