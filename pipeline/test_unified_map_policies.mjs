/* Node-only checks: data contracts, native style validation and a map API fixture.
   This does not initialize a browser, WebGL, Selenium, or a browser automation runtime. */
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {validateStyleMin} from '@maplibre/maplibre-gl-style-spec';
import * as pmtiles from 'pmtiles';
import {setQuery,hasCameraHash,createURLs,contextState,referenceState,resetMapURL} from '../public/js/map/state.js';
import {safeHTTPURL,featureSelection,signRecordKey,signFaceDescriptor,referenceTileSets,referenceSource,referenceStyleLayer,streetStyleLayers,activeStreetLayers} from '../public/js/map/data-utils.js';
import {createMunicipalLayers} from '../public/js/map/municipal-layers.js';
import {createRangeSource,prepareArchive} from '../public/js/map/range-source.js';
import {createCADExport} from '../public/js/map/cad-export.js';

const read=path=>readFile(new URL('../'+path,import.meta.url),'utf8');
const snapshot=JSON.parse(await read('data/reference/map/street-layer-snapshot-20261205.json'));
const displayPolicy=JSON.parse(await read('public/js/map/display-policy.json'));
const references=JSON.parse(await read('data/reference/map/basemap-layers-20261130.json')).layers;
const base='https://streetdesignstudio.github.io/';
const index={'r1-1':{icon:1},'r2-1':{icon:1},'w13-1p':{icon:1},'r10-15ca':{icon:1},'om1-1':{icon:1}};
function locationFixture(href){
  globalThis.location=new URL(href);const calls=[];
  globalThis.history={state:{retained:'state'},replaceState(state,title,url){calls.push(['replace',state]);globalThis.location=new URL(url);},pushState(state,title,url){calls.push(['push',state]);globalThis.location=new URL(url);}};
  return calls;
}

test('query writes preserve unrelated parameters, query escaping, history state, and camera hash',()=>{
  const calls=locationFixture(base+'map/?city=0656000&topic=crosswalks&retained=one%20two#17/34.14/-118.15');
  setQuery({l:'county_signals,transit_stops',code:'R1-1'});
  assert.equal(location.searchParams.get('retained'),'one two');assert.equal(location.searchParams.get('city'),'0656000');
  assert.equal(location.hash,'#17/34.14/-118.15');assert.deepEqual(calls,[['replace',{retained:'state'}]]);
  setQuery({code:null},{push:true});assert.equal(location.searchParams.has('code'),false);assert.equal(calls.at(-1)[0],'push');
  setQuery({code:null});assert.equal(calls.length,2);
});
test('camera detection ignores ordinary page anchors',()=>{
  assert.equal(hasCameraHash('#17/34.14/-118.15/0/0'),true);assert.equal(hasCameraHash('#curbs'),false);assert.equal(hasCameraHash(''),false);
});
test('map reset clears owned filters and camera while retaining agency mode and unrelated parameters',()=>{
  const url=resetMapURL(base+'map/?agency=pasadena&retained=one%20two&code=R1-1&city=0656000&county=06037&issuer=ladot&topic=crosswalks&lat=34.1&lon=-118.1&z=17&l=county_signals&r=none&since=2024&b=aerial&stops=atlas&highways=1&boundaries=0&inspect=1#17/34.1/-118.1');
  assert.deepEqual([...url.searchParams.keys()],['agency','retained','code']);
  assert.equal(url.searchParams.get('retained'),'one two');assert.equal(url.hash,'');
  assert.deepEqual(contextState(url.searchParams),{basemap:'local',stops:false,highways:false,boundaries:true,inspect:false});
  assert.deepEqual(referenceState(url.searchParams,['curbs','driveways']),['curbs','driveways']);
  assert.equal(resetMapURL(base+'map/?since=2024#sources').hash,'#sources');
});
test('saved explicit context controls restore with deterministic, exclusive transit ownership',()=>{
  assert.deepEqual(contextState(new URLSearchParams()),{basemap:'local',stops:false,highways:false,boundaries:true,inspect:false});
  const state=contextState(new URLSearchParams('b=aerial&stops=atlas&highways=1&boundaries=0&inspect=1'));
  assert.deepEqual(state,{basemap:'aerial',stops:true,highways:true,boundaries:false,inspect:true});
  assert.equal(contextState(new URLSearchParams('stops=atlas&l=transit_stops')).stops,false);
  assert.equal(contextState(new URLSearchParams('b=unknown')).basemap,'local');
});
test('reference defaults apply only when r is omitted, while explicit all-off survives restoration',()=>{
  const defaults=['county_street_centerlines','curbs','back_sidewalk','driveways'];
  assert.deepEqual(referenceState(new URLSearchParams('l=county_signals'),defaults),defaults);
  assert.deepEqual(referenceState(new URLSearchParams('r=none'),defaults),[]);
  assert.deepEqual(referenceState(new URLSearchParams('r='),defaults),[]);
  assert.deepEqual(referenceState(new URLSearchParams('r=driveways,curbs,driveways'),defaults),['driveways','curbs']);
  // Equivalent to back/forward between a default view, explicit off, and a saved selection.
  assert.deepEqual(['','r=none','r=curbs',''].map(query=>referenceState(new URLSearchParams(query),defaults)),[defaults,[],['curbs'],defaults]);
});
test('producer data and canonical SSS art resolve to their distinct owners',()=>{
  locationFixture(base+'map/');
  const urls=createURLs({dataset:{siteBase:'/',inventoryBase:'https://streetdesignstudio.github.io/streetdesign-map-data/',iconBase:'/signs/map-icons/2026-11-30/'}});
  assert.equal(urls.dataURL('data/layers/county_signals.pmtiles'),'https://streetdesignstudio.github.io/streetdesign-map-data/data/layers/county_signals.pmtiles');
  assert.equal(urls.iconURL('r1-1.png'),base+'signs/map-icons/2026-11-30/r1-1.png');
  assert.equal(urls.catalogURL('county_signals'),base+'map/data/#county_signals');
});
test('source links accept only HTTP(S) and resolve producer-relative files',()=>{
  assert.equal(safeHTTPURL('javascript:alert(1)',base),null);assert.equal(safeHTTPURL('data:text/html,test',base),null);
  assert.equal(safeHTTPURL('',base),null);assert.equal(safeHTTPURL('../a.gpkg',base+'data/'),base+'a.gpkg');
});
test('a stalled archive range is aborted and retried with unchanged byte range and ETag',async()=>{
  const requests=[],retries=[],bytes=new Uint8Array([80,77,84,105]).buffer;
  const source=createRangeSource({getKey:()=>base+'archive.pmtiles',getBytes(offset,length,signal,etag){
    requests.push({offset,length,signal,etag});
    return requests.length===1?new Promise((resolve,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true})):Promise.resolve({data:bytes,etag});
  }},{timeoutMs:10,retryDelayMs:0,onRetry:event=>retries.push(event)});
  const result=await source.getBytes(127,4,undefined,'"source-v1"');
  assert.equal(result.data,bytes);assert.equal(result.etag,'"source-v1"');assert.equal(requests.length,2);
  assert.ok(requests[0].signal.aborted);assert.equal(requests[1].signal.aborted,false);
  assert.ok(requests.every(request=>request.offset===127&&request.length===4&&request.etag==='"source-v1"'));
  assert.equal(retries.length,1);assert.equal(retries[0].reason,'TimeoutError');source.destroy();
});
test('map cancellation is immediate and never starts a retry',async()=>{
  let requests=0,retries=0;const controller=new AbortController();
  const source=createRangeSource({getKey:()=>base+'archive.pmtiles',getBytes(offset,length,signal){
    requests++;return new Promise((resolve,reject)=>{if(signal.aborted)reject(signal.reason);else signal.addEventListener('abort',()=>reject(signal.reason),{once:true});});
  }},{retryDelayMs:0,onRetry:()=>retries++});
  const pending=source.getBytes(0,127,controller.signal);controller.abort();
  await assert.rejects(pending,{name:'AbortError'});assert.ok(requests<=1);assert.equal(retries,0);source.destroy();
});
test('archive retries are bounded and missing archives fail without retry',async()=>{
  for(const [message,expected] of [['Bad response code: 503',3],['Bad response code: 404',1]]){
    let requests=0;const source=createRangeSource({getKey:()=>base+'archive.pmtiles',async getBytes(){requests++;throw Error(message);}},{retryDelayMs:0});
    await assert.rejects(source.getBytes(0,127),{message});assert.equal(requests,expected);source.destroy();
  }
});
test('native FetchSource range validation and response metadata survive a transport retry',async()=>{
  const original=globalThis.fetch,calls=[];
  globalThis.fetch=async(url,options)=>{
    calls.push({url,range:new Headers(options.headers).get('range')});
    if(calls.length===1)throw new TypeError('Failed to fetch');
    return new Response(new Uint8Array([1,2,3,4]),{status:206,headers:{'Content-Length':'4','Content-Range':'bytes 12-15/127',ETag:'"fixture"','Cache-Control':'max-age=600'}});
  };
  try{
    const source=createRangeSource(new pmtiles.FetchSource(base+'archive.pmtiles'),{retryDelayMs:0});
    const result=await source.getBytes(12,4,undefined,'"fixture"');
    assert.deepEqual([...new Uint8Array(result.data)],[1,2,3,4]);assert.equal(result.etag,'"fixture"');assert.equal(result.cacheControl,'max-age=600');
    assert.deepEqual(calls,[{url:base+'archive.pmtiles',range:'bytes=12-15'},{url:base+'archive.pmtiles',range:'bytes=12-15'}]);source.destroy();
  }finally{globalThis.fetch=original;}
});
test('archive registration is lazy and preserves the canonical source key',()=>{
  const protocol=new pmtiles.Protocol(),url=base+'archive.pmtiles';
  const archive=prepareArchive(protocol,pmtiles,url);
  assert.equal(archive.source.getKey(),url);assert.equal(protocol.get(url),archive);
  assert.equal(prepareArchive(protocol,pmtiles,url),archive);archive.source.destroy();
});
test('selected source geometry, IDs, attributes, and provenance survive GeoJSON serialization',()=>{
  const f={id:'source-7',geometry:{type:'LineString',coordinates:[[-118,34],[-118.01,34.02]]},properties:{id:29,year:2022,name:'Source street'}};
  const selection=featureSelection(f,{source:'Agency',geometry_role:'display tile'}),saved=JSON.parse(JSON.stringify(selection));
  assert.equal(saved.id,'source-7');assert.deepEqual(saved.geometry,f.geometry);assert.deepEqual(saved.properties,f.properties);
  assert.deepEqual(saved.sss,{source:'Agency',geometry_role:'display tile'});assert.equal(f.sss,undefined);
});
test('area-local scanned sign IDs remain distinct and duplicate source records share a stable key',()=>{
  const r={src:'fp',p:{id:'S-001',area:'hds'},ll:[-118,34]};
  assert.notEqual(signRecordKey(r),signRecordKey({...r,p:{...r.p,area:'culver'}}));
  assert.equal(signRecordKey(r),signRecordKey({...r,ll:[-117.9,34]}));
  assert.notEqual(signRecordKey(r),signRecordKey({...r,src:'county'}));
});
test('unknown sign codes and missing art have no text-marker fallback',()=>{
  for(const key of ['nocode','?unknown','unpublished',''])assert.equal(signFaceDescriptor(key,index),null);
  assert.equal(signFaceDescriptor('r2-1@35',{}),null);
  assert.deepEqual(signFaceDescriptor('r1-1',index),{kind:'library',key:'r1-1'});
  assert.deepEqual(signFaceDescriptor('r10-15',index),{kind:'library',key:'r10-15ca'});
});
test('numeric sign values are constrained and aliases remain tied to a published face',()=>{
  assert.deepEqual(signFaceDescriptor('r2-125',index,{'r2-125':'r2-1@25'}),{kind:'numeric',code:'r2-1',value:'25'});
  assert.deepEqual(signFaceDescriptor('r2-1@<svg>',index),{kind:'numeric',code:'r2-1',value:'?'});
  assert.deepEqual(signFaceDescriptor('tn1',index,{}, {face:'om1-1'}),{kind:'library',key:'om1-1'});
  assert.equal(signFaceDescriptor('tn1',index,{}, {face:'not-published'}),null);
});
test('unpublished or malformed references remain unavailable for rendering',()=>{
  assert.deepEqual(referenceTileSets({status:'download-only',tiles:{url:'a.pmtiles',sourceLayer:'curbs'}},base),[]);
  for(const tiles of [null,{url:'javascript:bad',sourceLayer:'curbs'},{url:'a.pmtiles',sourceLayer:[]},{url:'a.pmtiles',sourceLayer:[null]}])assert.deepEqual(referenceTileSets({tiles},base),[]);
  assert.equal(referenceTileSets({tiles:[{url:'a.pmtiles',sourceLayer:'x'},{url:'b.pmtiles',sourceLayer:['sides']}]},base).length,2);
});
test('reference overzoom uses a source pyramid limit without a display ceiling',()=>{
  const tiles={url:'curbs.pmtiles',sourceLayer:'curb_face',minzoom:13,maxzoom:17};
  const source=referenceSource(tiles,base),layer=referenceStyleLayer({geom:'line'},tiles,'reference-curbs','curb_face','reference-curbs-0');
  assert.equal(source.maxzoom,17);assert.equal(layer.maxzoom,undefined);assert.equal(layer.minzoom,13);
  assert.deepEqual(validateStyleMin({version:8,sources:{'reference-curbs':source},layers:[layer]}),[]);
});
test('all 19 reference themes preserve their own vintage and validate all geometry styles',()=>{
  assert.equal(references.length,19);
  for(const spec of references){
    assert.ok(spec.sourceDate,spec.id);assert.ok(spec.source?.url,spec.id);
    const tiles={url:'reference.pmtiles',sourceLayer:spec.sourceLayers[0],minzoom:13,maxzoom:17};
    const layer=referenceStyleLayer(spec,tiles,'ref',tiles.sourceLayer,'ref-layer');
    assert.deepEqual(validateStyleMin({version:8,sources:{ref:referenceSource(tiles,base)},layers:[layer]}),[],spec.id);
    assert.equal(JSON.stringify(layer).includes('year'),false,spec.id);
  }
});
test('20 active street layers exclude signs while all 22 source definitions and metadata remain intact',()=>{
  const original=JSON.stringify(snapshot),active=activeStreetLayers(snapshot.registry,displayPolicy);
  assert.deepEqual(displayPolicy.sign_inventory.deferred_layer_ids,['ladot_stop_yield','osm_control']);
  assert.equal(active.length,26);assert.equal(snapshot.registry.layers.length,28);
  for(const id of displayPolicy.sign_inventory.deferred_layer_ids){
    assert.equal(active.some(layer=>layer.id===id),false);
    assert.ok(snapshot.registry.layers.find(layer=>layer.id===id));assert.ok(snapshot.index[id].tiles);
  }
  for(const id of ['ladot_signals','county_signals'])assert.ok(active.find(layer=>layer.id===id));
  assert.equal(JSON.stringify(snapshot),original);
  for(const policy of [null,{}, {sign_inventory:{deferred_layer_ids:[]}}])assert.throws(()=>activeStreetLayers(snapshot.registry,policy));
});
test('all 22 archived registry layers reference their actual source-layer IDs and valid MapLibre styles',()=>{
  assert.equal(snapshot.registry.layers.length,28);
  const ids=new Set();
  for(const spec of snapshot.registry.layers){
    const group=snapshot.registry.groups.find(g=>g.id===spec.group),layers=streetStyleLayers(spec,group);
    assert.ok(snapshot.index[spec.id]?.tiles,spec.id);
    for(const layer of layers){assert.equal(layer['source-layer'],spec.id);assert.equal(ids.has(layer.id),false);ids.add(layer.id);}
    const errors=validateStyleMin({version:8,glyphs:'https://example.org/{fontstack}/{range}.pbf',sources:{['dl-'+spec.id]:{type:'vector',url:'pmtiles://https://example.org/data.pmtiles'}},layers});
    assert.deepEqual(errors,[],spec.id);
  }
  assert.equal(snapshot.registry.layers.filter(l=>l.id==='county_signals').length,1);
});

class MapFixture {
  constructor(){this.layers=[{id:'background'},{id:'sss-basemap-anchor'},{id:'existing-reference'},{id:'sss-overlay-anchor'}];this.sources=new Map();this.events=new Map();}
  getLayer(id){return this.layers.find(layer=>layer.id===id);}
  addLayer(layer,before){const at=this.layers.findIndex(item=>item.id===before);at<0?this.layers.push(layer):this.layers.splice(at,0,layer);}
  addSource(id,source){this.sources.set(id,{...source,setData(data){this.data=data;}});}
  getSource(id){return this.sources.get(id);}
  getBounds(){return {contains:()=>false,getWest:()=>-119,getSouth:()=>33,getEast:()=>-117,getNorth:()=>35};}
  getZoom(){return 9;}
  on(event,fn){this.events.set(event,fn);}
  off(event){this.events.delete(event);}
  setLayoutProperty(id,key,value){const layer=this.getLayer(id);(layer.layout||={})[key]=value;}
  setPaintProperty(id,key,value){const layer=this.getLayer(id);(layer.paint||={})[key]=value;}
  queryRenderedFeatures(){return [];}
}
test('late municipal base layers cannot cover previously created reference geometry',()=>{
  const map=new MapFixture(),empty={type:'FeatureCollection',features:[]};
  const ctl=createMunicipalLayers({map,maplibre:{},places:[],counties:[],outline:empty,overview:empty,land:empty,boundaries:async()=>empty,allowed:()=>true,onCity(){},onCounty(){},onInspect(){},inspecting:()=>false,onIssue(){}});
  assert.ok(map.layers.findIndex(l=>l.id==='atlas-land-fill')<map.layers.findIndex(l=>l.id==='existing-reference'));
  ctl.destroy();assert.equal(map.events.size,0);
});
test('street inspection remains active when municipal boundary rendering is off',()=>{
  const map=new MapFixture(),empty={type:'FeatureCollection',features:[]};let point;
  const ctl=createMunicipalLayers({map,maplibre:{},places:[],counties:[],outline:empty,overview:empty,land:empty,boundaries:async()=>empty,allowed:()=>true,onCity(){},onCounty(){},onInspect:value=>point=value,inspecting:()=>true,onIssue(){}});
  ctl.setVisible(false);assert.equal(ctl.hitTest({lngLat:{lng:-118.1,lat:34.1}}),true);assert.deepEqual(point,{lng:-118.1,lat:34.1});ctl.destroy();
});
test('native route has one map constructor and no paid Google API or iframe bootstrap',async()=>{
  const main=await read('public/js/map/main.js'),html=await read('src/map/unified.html'),inventory=await read('public/js/map/inventory.js');
  assert.equal((main.match(/new maplibre\.Map\(/g)||[]).length,1);assert.equal(/<iframe\b/i.test(html),false);
  assert.equal(/maps\.googleapis\.com|maps\.gstatic\.com|tile\.googleapis\.com|places\.googleapis\.com/.test(main+html+inventory),false);
  assert.equal(/id:\s*['"]signals['"]/.test(inventory),false);assert.equal(/tag\(/.test(inventory),false);
  assert.equal(/import[^\n]*inventory|createInventory|controllers\.signs/.test(main),false);
  assert.equal(/id="(?:sign-chips|sign-code|sign-filter-form|ramp-photos|only|hint)"/.test(html),false);
});

test('switching away from DWG cancels selection and acquisition without stealing focus',async()=>{
  const nodes=new Map(),focus=[];
  const element=id=>{
    if(!nodes.has(id))nodes.set(id,{hidden:false,disabled:false,value:'EPSG:2229',classList:{toggle(){}},
      setAttribute(){},replaceChildren(){},focus(){focus.push(id);}});
    return nodes.get(id);
  };
  const root={querySelector:selector=>element(selector.slice(1)),addEventListener(){},removeEventListener(){}};
  element('map-cad-open').disabled=true;
  const map=new MapFixture(),canvas={style:{}};map.getCanvas=()=>canvas;
  const previousDocument=globalThis.document;globalThis.document={createElement:()=>({})};
  let signal,controller;
  try{
    controller=createCADExport({root,map,foldLayers(){}},{getLayers:()=>[{id:'curbs',name:'Curb faces',features:[]}],
      getContextLayers:(_bounds,options)=>new Promise((resolve,reject)=>{signal=options.signal;signal.addEventListener('abort',()=>reject(signal.reason),{once:true});}),
      getContextNames:()=>[],getSketch:()=>({features:[]}),stopDrawing(){}});
    assert.equal(element('map-cad-open').disabled,false,'The export control becomes available only after initialization');
    controller.open();element('cad-draw').onclick();
    assert.equal(controller.hitTest({lngLat:{lng:-118.25,lat:34.05}}),true);
    const focused=focus.length;controller.hide();
    assert.equal(element('map-cad-panel').hidden,true);assert.equal(focus.length,focused);
    assert.equal(controller.hitTest({lngLat:{lng:-118.249,lat:34.051}}),false,'Hidden tools must not capture subsequent map clicks');
    controller.open();controller.setBounds([-118.25,34.05,-118.249,34.051]);
    const pending=element('cad-download').onclick();
    assert.equal(signal.aborted,false);assert.equal(element('cad-controls').disabled,true);
    const beforeHide=focus.length;controller.hide();await pending;
    assert.equal(signal.aborted,true);assert.equal(element('cad-controls').disabled,false);
    assert.equal(element('map-cad-panel').hidden,true);assert.equal(focus.length,beforeHide);
    const html=await read('src/map/unified.html');
    assert.match(html,/<button\b[^>]*id="map-cad-open"[^>]*\bdisabled\b[^>]*>/,'The static/fallback map must not expose an inert export button');
  }finally{controller?.destroy();if(previousDocument===undefined)delete globalThis.document;else globalThis.document=previousDocument;}
});
