// Deterministic Host/DOM seam tests; no browser, network, or Provider.
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const html = fs.readFileSync(new URL("../src/serverfs_mcp/agent_tasks_app.html", import.meta.url), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const clone = value => JSON.parse(JSON.stringify(value));
const tick = () => new Promise(resolve => setImmediate(resolve));
const IDS = [...html.matchAll(/id="([^"]+)"/g)].map(m => m[1]);
class Element {
  constructor() { this.handlers = {}; this.children = []; this.textContent = ""; this.disabled = false; this.hidden = false; this.checked = false; }
  addEventListener(name,fn) { this.handlers[name] = fn; }
  replaceChildren(...children) { this.children = children; }
  append(child) { this.children.push(child); }
  querySelectorAll() { return this.children; }
  click(trusted = true) { this.handlers.click?.({isTrusted:trusted}); }
  change() { this.handlers.change?.({isTrusted:true}); }
}
function makeView(options = {}) {
  const el = Object.fromEntries(IDS.map(id => [id,new Element()]));
  const messages = [], calls = [];
  const state = {
    row:{task_id:"agt_test",runtime:"codex",status:"waiting_for_approval",workdir:"repo"},
    task:{task_id:"agt_test",workdir_alias:"repo",status:"waiting_for_approval",
      result:{completeness:"partial",retrievable:true,snapshot_id:"snap1"},
      pending_request:{task_id:"agt_test",request_id:"req1",kind:"approval",status:"pending",
        payload:{available_decisions:["approve_once","deny"],command_display:"<img src=x onerror=alert(1)>"}}
    },
    nextTask:null, stalePage:false, cancelStatus:"cancelled"
  };
  const origin = "https://host.example";
  let listener;
  const parent = {postMessage(message,target) {
    messages.push([clone(message),target]);
    if (message.method !== "tools/call") return;
    const {name,arguments:args} = message.params;
    calls.push([name,clone(args)]);
    let value;
    if(name==="get_agent_task") {
      value = state.nextTask ?? state.task; state.nextTask = null;
    } else if(name==="list_agent_tasks") {
      value = {tasks:[state.row],next_cursor:"next"};
    } else if(name==="read_agent_task_events") {
      value = {events:[{event_type:"agent.message",payload:{text:"<script>evil</script>"}}]};
    } else if(name==="read_agent_task_result") {
      value = {snapshot_id:state.stalePage?"new-snap":"snap1",text:"中文",eof:args.offset_bytes>0,
               next_offset_bytes:args.offset_bytes+6};
    } else if(name==="respond_agent_approval") {
      value = {task_id:args.task_id,request_id:args.request_id,resolved:true};
    } else if(name==="cancel_agent_task") {
      value = {task_id:args.task_id,status:state.cancelStatus};
    } else throw Error("Unexpected tool");
    queueMicrotask(()=>deliver({id:message.id,result:{structuredContent:clone(value)}}));
  }};
  function deliver(value,source=parent,srcOrigin=origin) {
    listener({source,origin:srcOrigin,data:{jsonrpc:"2.0",...value}});
  }
  const window = {parent,addEventListener(name,fn){assert.equal(name,"message");listener=fn;}};
  vm.runInNewContext(script,{window,document:{getElementById:id=>el[id],createElement:()=>new Element()},
    setTimeout,clearTimeout});
  assert.equal(messages[0][0].method,"ui/initialize");
  deliver({id:1,result:{protocolVersion:"2026-01-26",hostCapabilities:{serverTools:{}}}},{});
  assert.equal(messages.length,1);
  deliver({id:1,result:{protocolVersion:"2026-01-26",hostCapabilities:options.noTools?{}:{serverTools:{}}}});
  assert.equal(messages[1][0].method,"ui/notifications/initialized");
  deliver({method:"ui/notifications/tool-input",params:{arguments:{workdir:"repo",status:"all",limit:10}}});
  deliver({method:"ui/notifications/tool-result",params:{structuredContent:{tasks:[state.row],next_cursor:"next"}}});
  assert.equal(el.tasks.children.length,1);
  assert.equal(calls.length,0);
  return {el,messages,calls,state,deliver,parent};
}
{
  const v=makeView({noTools:true});
  assert.equal(v.el.refresh.disabled,true);
  v.el.tasks.children[0].click(); await tick();
  assert.equal(v.calls.length,0);
}
{
  const v=makeView();
  v.deliver({method:"ui/notifications/tool-result",params:{structuredContent:{tasks:[]}}},v.parent,"https://evil.example");
  assert.equal(v.el.tasks.children.length,1);
  v.el.tasks.children[0].click(false); await tick();
  assert.equal(v.calls.length,0);
  v.el.tasks.children[0].click(); await tick();
  assert.deepEqual(v.calls,[["get_agent_task",{task_id:"agt_test"}]]);
  assert.ok(v.el.request.textContent.includes("<img src=x onerror=alert(1)>"));
  assert.equal(v.el.allow.disabled,true);
  v.el.allow.click(); await tick();
  assert.equal(v.calls.length,1);
  v.el.confirm.checked=true;v.el.confirm.change();
  v.el.allow.click(false); await tick();
  assert.equal(v.calls.length,1);
  v.el.result.click();await tick();
  assert.deepEqual(v.calls.at(-1),["read_agent_task_result",{task_id:"agt_test",offset_bytes:0,max_bytes:16384,snapshot_id:"snap1"}]);
  assert.equal(v.el.output.textContent,"中文");
  v.el.more.click();await tick();
  assert.equal(v.calls.at(-1)[1].offset_bytes,6);
  assert.equal(v.el.more.disabled,true);
  v.el.events.click();await tick();
  assert.ok(v.el.output.textContent.includes("<script>evil</script>"));
  v.el.allow.click();v.el.allow.click();await tick();await tick();
  assert.deepEqual(v.calls.slice(-2),[["get_agent_task",{task_id:"agt_test"}],
    ["respond_agent_approval",{task_id:"agt_test",request_id:"req1",decision:"approve_once"}]]);
  assert.equal(v.calls.filter(x=>x[0]==="respond_agent_approval").length,1);
  assert.equal(v.el.detail.hidden,true);
  v.deliver({id:999,method:"ui/resource-teardown"});
  assert.equal(v.messages.at(-1)[0].id,999);
  assert.equal(v.el.refresh.disabled,true);
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  v.el.confirm.checked=true;v.el.confirm.change();
  v.state.nextTask=clone(v.state.task);
  v.state.nextTask.pending_request.request_id="req2";
  v.el.allow.click();await tick();
  assert.equal(v.calls.filter(x=>x[0]==="respond_agent_approval").length,0);
  assert.equal(v.el.confirm.checked,false);
  assert.equal(v.el.allow.disabled,true);
  assert.ok(v.el.notice.textContent.includes("changed"));
}
{
  const v=makeView();
  v.state.task.pending_request.payload.response_options=[{option_id:"opaque"}];
  v.el.tasks.children[0].click();await tick();
  assert.equal(v.el.approval.hidden,true);
  assert.equal(v.el.allow.disabled,true);
}
{
  const v=makeView();
  v.state.task.workdir_alias="other";
  v.el.tasks.children[0].click();await tick();
  assert.equal(v.el.detail.hidden,true);
  assert.equal(v.el.allow.disabled,true);
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  v.state.stalePage=true;
  v.el.result.click();await tick();
  assert.equal(v.el.detail.hidden,true);
  assert.equal(v.el.more.disabled,true);
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  assert.equal(v.el.cancelTask.hidden,false);
  assert.equal(v.el.cancel.disabled,true);
  v.el.cancel.click();await tick();
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,0);
  v.el.cancelConfirm.checked=true;v.el.cancelConfirm.change();
  v.el.cancel.click(false);await tick();
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,0);
  v.el.cancel.click();await tick();await tick();
  assert.deepEqual(v.calls.slice(-2),[["get_agent_task",{task_id:"agt_test"}],
    ["cancel_agent_task",{task_id:"agt_test"}]]);
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,1);
  assert.equal(v.el.cancelTask.hidden,true);
  assert.ok(v.el.notice.textContent.includes("not proven"));
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  v.el.cancelConfirm.checked=true;v.el.cancelConfirm.change();
  v.state.nextTask=clone(v.state.task);
  v.state.nextTask.status="succeeded";
  v.state.nextTask.pending_request=null;
  v.el.cancel.click();await tick();await tick();
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,0);
  assert.equal(v.el.cancelTask.hidden,true);
  assert.ok(v.el.notice.textContent.includes("no cancellation was sent"));
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  v.state.cancelStatus="succeeded";
  v.el.cancelConfirm.checked=true;v.el.cancelConfirm.change();
  v.el.cancel.click();await tick();await tick();
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,1);
  assert.ok(v.el.notice.textContent.includes("became terminal before cancellation took effect"));
  assert.ok(!v.el.notice.textContent.includes("Cancellation recorded."));
}
{
  const v=makeView();
  v.el.tasks.children[0].click();await tick();
  v.el.cancelConfirm.checked=true;v.el.cancelConfirm.change();
  v.state.nextTask=clone(v.state.task);
  v.state.nextTask.workdir_alias="other";
  v.el.cancel.click();await tick();await tick();
  assert.equal(v.calls.filter(x=>x[0]==="cancel_agent_task").length,0);
  assert.equal(v.el.detail.hidden,true);
}
console.log("APP_VIEW_SEAM_PASS");
