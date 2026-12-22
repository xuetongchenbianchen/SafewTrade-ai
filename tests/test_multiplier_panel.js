// Run with node tests/test_multiplier_panel.js. No browser, token, or service required.
'use strict';
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const read=name=>fs.readFileSync(__dirname+'/../panel/'+name,'utf8');
const make=()=>({value:'',dataset:{},children:[],removeAttribute(){},classList:{toggle(){}},
  append(node){this.children.push(node);},replaceChildren(...nodes){this.children=nodes;}});
const elements={};
for(const [,id] of read('index.html').matchAll(/\bid="([^"]+)"/g)){
  assert(!elements[id],id);
  elements[id]=make();
}
const get=id=>{assert(elements[id],id);return elements[id];};
const state={
  source:{peer:'A',account:'11',connected:true,groups:[{peer:'A',connected:true},{peer:'B',connected:true}]},
  engine:{armed:false,balance:{ts:1},configured:true,logs:[],runs:[]},
  ai:{enabled:true,configured:true,running:true,logs:[]},messages:[],ts:1,
  swing:{armed:false,config:{leverage:{},manual_add:true},plans:[],summaries:[],estimate_at_max:false}
};
const posts=[];
let confirmed=false, offline=false;
const ctx={window:{},document:{getElementById:get,createElement:make,body:make()},location:{hash:''},
  sessionStorage:{getItem:()=>'offline'},Option:class{},setTimeout(){},clearTimeout(){},confirm:()=>confirmed,
  fetch:async(path,opts)=>{
    if(offline)throw new Error('offline');
    if(path==='/status')return {ok:true,json:async()=>state};
    const body=JSON.parse(opts.body);
    posts.push([path,body]);
    return {ok:true,json:async()=>({result:'ok'})};
  }};
vm.runInNewContext(read('app.js').replace(/poll\(\);\s*$/,''),ctx);
const click=id=>get(id).onclick();
const render=async()=>{await ctx.refresh();assert.match(get('connect').textContent,/在线/);};
(async()=>{
  await render();
  assert(get('a-multiplier').hidden&&get('b-multiplier').hidden);
  for(const group of [state.engine,state.swing])Object.assign(group,{follow_multiplier:1,multiplier_revision:null});
  await render();
  assert(!get('a-multiplier').hidden&&!get('b-multiplier').hidden);
  get('trust').checked=true;
  click('a-multiplier-2');
  assert.equal(get('trust').checked,false);
  click('b-multiplier-3');
  await render();
  assert.equal(get('a-multiplier-2').ariaPressed,'true');
  assert.match(get('a-multiplier-example').textContent,/每笔保证金 2%/);
  assert.match(get('b-multiplier-example').textContent,/2\.4%/);
  assert.equal(posts.length,0);
  await click('arm');
  click('swing-arm');
  await new Promise(setImmediate);
  assert.deepEqual(posts.map(([path,b])=>[path,b.follow_multiplier]),[['/arm',2],['/swing-arm',3]]);
  Object.assign(state.swing,{armed:true,follow_multiplier:3,multiplier_revision:'rev1'});
  await render();
  click('b-multiplier-4');
  await click('b-multiplier-apply');
  assert.equal(posts.length,2);
  confirmed=true;
  const pending=click('b-multiplier-apply');
  assert(get('b-multiplier-apply').disabled&&get('b-multiplier-5').disabled);
  Object.assign(state.swing,{follow_multiplier:4,multiplier_revision:'rev2'});
  await pending;
  assert.deepEqual(posts.at(-1),['/follow-multiplier',{peer:'B',account:'11',follow_multiplier:4,
    expected_multiplier:3,multiplier_revision:'rev1',confirm:'确认调整跟单倍率'}]);
  assert.match(get('b-multiplier-state').textContent,/生效 4×/);
  assert(get('b-multiplier-apply').disabled);
  click('b-multiplier-5');
  state.swing.multiplier_revision='rev3';
  await render();
  assert.equal(get('b-multiplier-4').ariaPressed,'true');
  assert(get('b-multiplier-apply').disabled);
  offline=true;
  await ctx.refresh();
  assert(get('b-multiplier-3').disabled&&get('a-multiplier-3').disabled);
  offline=false;
  Object.assign(state.swing,{armed:false,pending:true,follow_multiplier:1,multiplier_revision:null});
  await render();
  assert(get('b-multiplier-2').disabled&&get('b-multiplier-apply').hidden);
  assert.equal(posts.length,3);
  console.log('Panel multiplier controls passed');
})().catch(err=>{console.error(err);process.exitCode=1;});
