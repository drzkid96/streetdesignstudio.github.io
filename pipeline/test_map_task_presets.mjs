/* Node-only behavior checks; no browser or complete site build is needed. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {TASK_PRESETS,resolveTaskPreset,setupMapTaskPresets} from '../public/js/map/task-presets.js';
import {setQuery} from '../public/js/map/state.js';

const read=path=>JSON.parse(readFileSync(new URL('../'+path,import.meta.url),'utf8'));
const saved=read('data/reference/map/street-layer-snapshot-20261205.json');
const reference=read('data/reference/map/basemap-layers-20261130.json').layers;

function fixture({withoutStreet=false}={}){
  const buttons=Object.keys(TASK_PRESETS).map(id=>({dataset:{mapTask:id},disabled:true,attributes:{},
    setAttribute(name,value){this.attributes[name]=value;}}));
  const status={textContent:'Choose a starting set of layers.'},listeners=new Map(),windowListeners=new Map();
  const root={querySelectorAll:()=>buttons,querySelector:()=>status,
    addEventListener:(kind,fn)=>listeners.set(kind,fn),removeEventListener:kind=>listeners.delete(kind)};
  globalThis.window={addEventListener:(kind,fn)=>windowListeners.set(kind,fn),removeEventListener:kind=>windowListeners.delete(kind)};
  globalThis.location=new URL('https://streetdesignstudio.github.io/map/?city=0656000&since=2024&b=aerial&stops=atlas&retained=keep#17/34.14/-118.15');
  const history=[];
  globalThis.history={state:{saved:true},pushState(state,title,url){history.push({state,type:'push'});globalThis.location=new URL(url);},
    replaceState(state,title,url){history.push({state,type:'replace'});globalThis.location=new URL(url);}};
  const calls=[],state={street:['transit_routes'],reference:['osm_kerbs']};
  const layers=withoutStreet?null:{specs:Object.fromEntries(saved.registry.layers.map(spec=>[spec.id,spec])),index:saved.index,
    getState:()=>state.street,setState(ids){calls.push('street');state.street=[...ids];}};
  const references={specs:new Map(reference.map(spec=>[spec.id,{row:{querySelector:()=>({disabled:false})}}])),
    getState:()=>state.reference,setState(ids){calls.push('reference');state.reference=[...ids];}};
  const dispose=setupMapTaskPresets({root,layers,references,setQuery});
  return {buttons,status,listeners,windowListeners,state,calls,history,dispose,layers,references,
    choose:id=>buttons.find(button=>button.dataset.mapTask===id).onclick()};
}

test('loading task presets leaves shared and manually selected layers unchanged',()=>{
  const f=fixture();assert.deepEqual(f.state,{street:['transit_routes'],reference:['osm_kerbs']});
  assert.deepEqual(f.calls,[]);assert.deepEqual(f.history,[]);f.dispose();
});

test('an explicit concept choice changes only the requested layer sets and preserves camera/context/year',()=>{
  const f=fixture();f.choose('concept');
  assert.deepEqual(f.state,{street:[],reference:['county_street_centerlines','curbs','back_sidewalk','driveways']});
  for(const [key,value] of Object.entries({city:'0656000',since:'2024',b:'aerial',stops:'atlas',retained:'keep'}))assert.equal(location.searchParams.get(key),value);
  assert.equal(location.hash,'#17/34.14/-118.15');assert.deepEqual(f.history,[{state:{saved:true},type:'push'}]);
  assert.equal(f.buttons[0].attributes['aria-pressed'],'true');f.dispose();
});

test('traffic observations include ready observed data and exclude control, transit and parking inventory',()=>{
  const f=fixture();f.choose('traffic');
  const expected=saved.registry.layers.filter(spec=>spec.kind==='observed'&&saved.index[spec.id]?.count>0&&saved.index[spec.id]?.tiles).map(spec=>spec.id);
  assert.deepEqual(f.state.street,expected);assert.ok(expected.length>=4);
  assert.deepEqual(f.state.reference,['county_street_centerlines']);assert.equal(location.searchParams.get('since'),'2024');f.dispose();
});

test('manual layer adjustments clear the preset indicator without reapplying it',async()=>{
  const f=fixture();f.choose('curb');const calls=f.calls.length;
  f.state.reference=['curbs'];f.listeners.get('change')({target:{closest:()=>true}});await Promise.resolve();
  assert.deepEqual(f.state.reference,['curbs']);assert.equal(f.calls.length,calls);
  assert.ok(f.buttons.every(button=>button.attributes['aria-pressed']==='false'));assert.match(f.status.textContent,/Custom layer selection/);f.dispose();
});

test('history restoration preserves the restored layer state instead of repeating the previous preset',async()=>{
  const f=fixture();f.choose('concept');f.state.street=['county_signals'];f.state.reference=[];const calls=f.calls.length;
  f.windowListeners.get('popstate')();await Promise.resolve();
  assert.equal(f.calls.length,calls);assert.deepEqual(f.state,{street:['county_signals'],reference:[]});f.dispose();
});

test('missing street observations disable that task while available reference tasks remain usable',()=>{
  const f=fixture({withoutStreet:true});assert.equal(f.buttons.find(button=>button.dataset.mapTask==='traffic').disabled,true);
  assert.equal(f.buttons.find(button=>button.dataset.mapTask==='concept').disabled,false);f.dispose();
});

test('unavailable reference layers are omitted and reported without inventing geometry',()=>{
  const result=resolveTaskPreset('concept',{referenceReady:id=>id==='curbs'});
  assert.deepEqual(result.reference,['curbs']);assert.equal(result.unavailable,3);assert.equal(result.ready,true);
  assert.equal(resolveTaskPreset('unknown'),null);
});
