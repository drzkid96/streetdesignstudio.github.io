import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {zxyToTileId} from 'pmtiles';
import {Pbf} from '../public/vendor/map-cad/readers.js';
import {CAD_LIMITS} from '../public/js/map/cad-geometry.js';
import {MAP_SNAPSHOT_COMMIT,STREET_CATALOG_SHA256,recognizeStreetCatalog,snapshotStreetTile,resolveExportArchive} from '../public/js/map/cad-source-snapshots.js';
import {SOURCE_LIMITS, boundedSource, collectCADLayers, matchesYear, tileBounds, tileFeature, tilesForBounds} from '../public/js/map/cad-sources.js';

const tile = {z:16,x:11240,y:26169}, bounds = tileBounds(tile.z,tile.x,tile.y);
const sourceURL = 'https://example.test/street-data.pmtiles';
const budget = () => ({reserved:0,bytes:0,requests:0});
const feature = (geometry, properties={}, id=1) => ({type:'Feature',id,geometry,properties});
const point = (coordinates,properties={},id=1) => feature({type:'Point',coordinates},properties,id);
const near = (a,b,tolerance=1e-10) => assert.ok(Math.abs(a-b)<tolerance,`${a} should equal ${b}`);
const lat = y => Math.atan(Math.sinh(Math.PI*(1-2*y)))*180/Math.PI;
const ll = (p,t=tile,extent=4096) => [(t.x+p.x/extent)/2**t.z*360-180,lat((t.y+p.y/extent)/2**t.z)];
const xy = (x,y) => ({x,y});
function fakeVector(type,rings,properties={year:2026}) {
  return {type,extent:4096,properties,
    loadGeometry:()=>rings,
    toGeoJSON:()=>feature({type:type===3?'Polygon':'MultiLineString',coordinates:rings.map(r=>r.map(p=>ll(p)))},properties,7),
  };
}
function paths(geometry) {
  if(!geometry)return [];
  if(geometry.type==='LineString')return [geometry.coordinates];
  if(geometry.type==='MultiLineString')return geometry.coordinates;
  if(geometry.type==='GeometryCollection')return geometry.geometries.flatMap(paths);
  return [];
}
function assertInside(geometry,b=bounds){for(const path of paths(geometry))for(const [lon,lat] of path){assert.ok(lon>=b[0]&&lon<=b[2]);assert.ok(lat>=b[1]&&lat<=b[3]);}}

test('immutable export mirrors require an exact known URL, content hash and byte-size edition',()=>{
  const spec={url:'https://streetdesignstudio.github.io/streetdesign-map-data/data/basemap/2026-11-30/driveway_sides.pmtiles',
    sha256:'5af891198a430f35edd15786ab9a6b1960b097f73b74a74cee237b59aa7432dd',bytes:37249809};
  const result=resolveExportArchive(spec);
  assert.equal(result.url,`https://raw.githubusercontent.com/StreetDesignStudio/streetdesign-map-data/${MAP_SNAPSHOT_COMMIT}/data/basemap/2026-11-30/driveway_sides.pmtiles`);
  assert.equal(result.originalUrl,spec.url);assert.equal(result.snapshot.sha256,spec.sha256);
  assert.equal(result.snapshot.gitBlobSha,'b981b2c6296383a61b14622801d3fb371498f494');
  for(const changed of [{...spec,sha256:'0'.repeat(64)},{...spec,bytes:spec.bytes+1},{url:spec.url},
    {...spec,url:spec.url.replace('2026-11-30','2026-12-02')},{...spec,url:spec.url+'?edition=new'},
    {...spec,url:'https://example.test/driveway_sides.pmtiles'}]){
    const actual=resolveExportArchive(changed);assert.equal(actual.url,changed.url);assert.equal(actual.snapshot,undefined);
  }
});

test('only the exact complete street catalog edition enables verified immutable tile descriptors',async()=>{
  const {index}=JSON.parse(await readFile(new URL('../data/reference/map/street-layer-snapshot-20261205.json',import.meta.url),'utf8'));
  const spec={url:'https://streetdesignstudio.github.io/streetdesign-map-data/'+index.ladot_signals.tiles,sourceLayer:'ladot_signals'};
  const edition=await recognizeStreetCatalog(index);assert.ok(edition);assert.equal(edition.catalogSha256,STREET_CATALOG_SHA256);
  const reordered=Object.fromEntries(Object.entries(index).reverse());assert.equal(await recognizeStreetCatalog(reordered),edition);
  const verified=snapshotStreetTile(spec,edition);assert.ok(verified.sha256);assert.ok(verified.bytes>0);
  const resolved=resolveExportArchive(verified);assert.ok(resolved.url.includes('/'+MAP_SNAPSHOT_COMMIT+'/'));
  assert.equal(resolved.snapshot.catalogSha256,STREET_CATALOG_SHA256);
  const changed=structuredClone(index);changed.ladot_signals.built+=' modified';
  assert.equal(await recognizeStreetCatalog(changed),null);
  assert.deepEqual(snapshotStreetTile(spec,await recognizeStreetCatalog(changed)),spec);
  assert.deepEqual(snapshotStreetTile(spec,null),spec);
  assert.equal(resolveExportArchive(snapshotStreetTile(spec,null)).url,spec.url);
  assert.equal(await recognizeStreetCatalog({...index,new_layer:{tiles:'data/layers/future.pmtiles'}}),null);
});

test('area and layer ceilings stop collection before any network request',async()=>{
  let calls=0;const fetcher=async()=>{calls++;throw Error('network should not run');};
  const spec={id:'curbs',name:'Curbs',tiles:[{url:sourceURL,sourceLayer:'curbs'}]};
  await assert.rejects(collectCADLayers([spec],[-118.3,34,-118.2,34.1],{fetcher}),{code:'AREA_LIMIT'});
  await assert.rejects(collectCADLayers(Array.from({length:25},()=>spec),bounds,{fetcher}),/24 layers/);
  await assert.rejects(collectCADLayers([],bounds,{fetcher}),/vector map layer/);
  assert.equal(calls,0);
});

test('tile enumeration owns exact interiors and stops before an excessive high-zoom tile list',()=>{
  assert.deepEqual(tilesForBounds(bounds,16),[tile]);
  assert.deepEqual(tilesForBounds([-118.255,34.045,-118.254,34.046],16),[tile]);
  const west=tileBounds(16,tile.x-1,tile.y);
  assert.deepEqual(tilesForBounds([west[0],bounds[1],bounds[2],bounds[3]],16),[{z:16,x:tile.x-1,y:tile.y},tile]);
  assert.throws(()=>tilesForBounds([-118.26,34.04,-118.25,34.05],22),/too many detailed tiles/);
  assert.throws(()=>tilesForBounds(bounds,23),/unsupported tile resolution/);
  assert.equal(SOURCE_LIMITS.maxTiles,1024);
});

test('buffered line fragments are cropped to tile cores and complementary fragments both survive',()=>{
  const raw=fakeVector(2,[[xy(-80,2048),xy(4176,2048)]]);
  const out=tileFeature(raw,tile,bounds);
  assertInside(out.geometry);
  const p=paths(out.geometry)[0];near(p[0][0],bounds[0]);near(p.at(-1)[0],bounds[2]);
  const next={...tile,x:tile.x+1},nextBounds=tileBounds(next.z,next.x,next.y);
  const nextRaw={...raw,toGeoJSON:()=>feature({type:'LineString',coordinates:[ll(xy(-80,2048),next),ll(xy(4176,2048),next)]},{},7)};
  const combined=[bounds[0],bounds[1],nextBounds[2],bounds[3]];
  const a=tileFeature(raw,tile,combined),b=tileFeature(nextRaw,next,combined);
  near(paths(a.geometry)[0].at(-1)[0],paths(b.geometry)[0][0][0]);
  assert.ok(paths(a.geometry)[0][0][0]<paths(b.geometry)[0].at(-1)[0]);
  assert.equal(a.id,7);assert.equal(b.id,7);
});

test('buffered polygon closures are omitted while real core-edge boundaries and interior holes survive',()=>{
  const buffered=[xy(-80,1000),xy(4176,1000),xy(4176,3000),xy(-80,3000),xy(-80,1000)];
  const out=tileFeature(fakeVector(3,[buffered]),tile,bounds),lines=paths(out.geometry);
  assert.equal(lines.length,2);assertInside(out.geometry);
  for(const p of lines){near(p[0][1],p.at(-1)[1]);assert.ok(p[0][0]!==p.at(-1)[0]);}
  // The known producers use buffered tiles. A genuine edge exactly on the core border
  // must remain; clipping closures occur outside that border in these archives.
  const exact=[xy(0,1000),xy(4096,1000),xy(4096,3000),xy(0,3000),xy(0,1000)];
  const coincident=paths(tileFeature(fakeVector(3,[exact]),tile,bounds).geometry);
  assert.equal(coincident.length,1);assert.equal(coincident[0].length,5);
  assert.deepEqual(coincident[0][0],coincident[0].at(-1));
  near(coincident[0][0][0],bounds[0]);near(coincident[0][1][0],bounds[2]);
  const outer=[xy(300,300),xy(3700,300),xy(3700,3700),xy(300,3700),xy(300,300)];
  const hole=[xy(1000,1000),xy(1000,2000),xy(2000,2000),xy(2000,1000),xy(1000,1000)];
  const intact=paths(tileFeature(fakeVector(3,[outer,hole]),tile,bounds).geometry);
  assert.equal(intact.length,2);
  for(const p of intact){assert.equal(p.length,5);assert.deepEqual(p[0],p.at(-1));}
  const enclosing=[xy(-80,-80),xy(4176,-80),xy(4176,4176),xy(-80,4176),xy(-80,-80)];
  assert.equal(tileFeature(fakeVector(3,[enclosing]),tile,bounds),null);
});

test('bounded source uses credential-free Range requests and accounts actual streamed bytes',async()=>{
  const stats=budget();let options;
  const source=boundedSource(sourceURL,stats,{fetcher:async(url,opts)=>{
    assert.equal(url,sourceURL);options=opts;
    return new Response(new Uint8Array([1,2,3,4]),{status:206,headers:{'content-range':'bytes 4-7/100','content-length':'4','etag':'"v1"'}});
  }});
  const result=await source.getBytes(4,4,undefined,'"v1"');
  assert.equal(options.headers.Range,'bytes=4-7');assert.equal(options.credentials,'omit');assert.equal(options.cache,'no-store');
  assert.deepEqual([...new Uint8Array(result.data)],[1,2,3,4]);assert.equal(result.etag,'"v1"');
  assert.deepEqual(stats,{reserved:4,bytes:4,requests:1});
});

test('weak ETags are ignored, the first strong ETag is pinned, and strong revisions still fail',async()=>{
  const tags=['W/"initial"','"stable"','W/"different-weak"','"stable"','"changed"'];
  const source=boundedSource(sourceURL,budget(),{fetcher:async(_url,{headers})=>{
    const [,start,end]=/^bytes=(\d+)-(\d+)$/.exec(headers.Range);
    return new Response(new Uint8Array(4),{status:206,headers:{'content-range':`bytes ${start}-${end}/100`,'content-length':'4','etag':tags.shift()}});
  }});
  assert.equal((await source.getBytes(0,4)).etag,undefined);
  // A weak validator supplied by an older caller does not become a byte-identity assertion.
  assert.equal((await source.getBytes(4,4,undefined,'W/"initial"')).etag,'"stable"');
  assert.equal((await source.getBytes(8,4,undefined,'"stable"')).etag,undefined);
  assert.equal((await source.getBytes(12,4)).etag,'"stable"');
  // Even without an explicit expected tag, promotion from weak to strong is remembered.
  await assert.rejects(source.getBytes(16,4),/changed during export/);
});

test('CORS-hidden Content-Range permits only a length-bounded 206 with an exact streamed span',async()=>{
  const response=(size,{status=206,type='cors',bodySize=size,contentRange}={})=>{
    const headers={};if(size!==undefined)headers['content-length']=String(size);if(contentRange)headers['content-range']=contentRange;
    const r=new Response(new Uint8Array(bodySize||0),{status,headers});
    Object.defineProperty(r,'type',{value:type});return r;
  };
  const reader=(size,options)=>boundedSource(sourceURL,budget(),{fetcher:async()=>response(size,options)});
  assert.equal((await reader(4).getBytes(4,4)).data.byteLength,4);
  // A PMTiles file smaller than the initial 16 KiB header request can still be read.
  assert.equal((await reader(127).getBytes(0,16384)).data.byteLength,127);
  await assert.rejects(reader(undefined).getBytes(4,4),/bounded data length/);
  await assert.rejects(reader(8).getBytes(4,4),/bounded data length/);
  await assert.rejects(reader(3).getBytes(4,4),/incomplete byte range/);
  await assert.rejects(reader(4,{bodySize:3}).getBytes(4,4),/incomplete/);
  await assert.rejects(reader(4,{type:'basic'}).getBytes(4,4),/invalid byte range/);
  // An exposed contradictory range is never disregarded merely because the response is CORS.
  await assert.rejects(reader(4,{contentRange:'bytes 0-3/100'}).getBytes(4,4),/invalid byte range/);
  await assert.rejects(reader(4,{status:200}).getBytes(4,4),/bounded download/);
});

test('bounded source refuses oversized requests, accumulated source excess and cancellation before fetch',async()=>{
  let calls=0;const fetcher=async()=>{calls++;throw Error('unexpected fetch');};
  const source=boundedSource(sourceURL,budget(),{fetcher});
  await assert.rejects(source.getBytes(0,SOURCE_LIMITS.maxRangeBytes+1),/oversized data request/);
  const nearlyFull={...budget(),reserved:CAD_LIMITS.maxSourceBytes-3};
  await assert.rejects(boundedSource(sourceURL,nearlyFull,{fetcher}).getBytes(0,4),/64 MiB/);
  const controller=new AbortController();controller.abort(Error('user cancelled'));
  await assert.rejects(boundedSource(sourceURL,budget(),{fetcher,signal:controller.signal}).getBytes(0,4),/user cancelled/);
  assert.equal(calls,0);
});

test('ignored ranges, wrong ranges, impossible file lengths and changed editions all fail explicitly',async()=>{
  const cases=[
    {status:200,headers:{'content-length':'100'},offset:0,length:4,pattern:/bounded download/},
    {status:200,headers:{'content-length':'4'},offset:4,length:4,pattern:/bounded download/},
    {status:206,headers:{'content-range':'bytes 1-4/100'},offset:0,length:4,pattern:/invalid byte range/},
    {status:206,headers:{'content-range':'bytes 0-3/2'},offset:0,length:4,pattern:/invalid file length/},
    {status:206,headers:{'content-range':'bytes 0-3/100','etag':'"new"'},offset:0,length:4,pattern:/changed during export/,etag:'"old"'},
  ];
  for(const item of cases){
    const source=boundedSource(sourceURL,budget(),{fetcher:async()=>new Response(new Uint8Array(4),item)});
    await assert.rejects(source.getBytes(item.offset,item.length,undefined,item.etag),item.pattern);
  }
});

test('short or oversized streamed bodies fail rather than accepting a partial tile',async()=>{
  const short=boundedSource(sourceURL,budget(),{fetcher:async()=>new Response(new Uint8Array(3),{status:206,headers:{'content-range':'bytes 0-3/100','content-length':'4'}})});
  await assert.rejects(short.getBytes(0,4),/incomplete/);
  const lyingLength=boundedSource(sourceURL,budget(),{fetcher:async()=>new Response(new Uint8Array(4),{status:206,headers:{'content-range':'bytes 0-3/100','content-length':'3'}})});
  await assert.rejects(lyingLength.getBytes(0,4),/incomplete/);
  let cancelled=false;
  const overflow=boundedSource(sourceURL,budget(),{fetcher:async()=>new Response(new ReadableStream({
    start(c){c.enqueue(new Uint8Array(8));},cancel(){cancelled=true;},
  }),{status:206,headers:{'content-range':'bytes 0-3/100'}})});
  await assert.rejects(overflow.getBytes(0,4),/more data than requested/);assert.equal(cancelled,true);
});

test('a truthful short byte range is accepted only at EOF, not in the middle of a larger file',async()=>{
  const get=(contentRange)=>boundedSource(sourceURL,budget(),{fetcher:async()=>new Response(new Uint8Array(4),{status:206,headers:{'content-range':contentRange,'content-length':'4'}})});
  const eof=await get('bytes 0-3/4').getBytes(0,16384);assert.equal(eof.data.byteLength,4);
  await assert.rejects(get('bytes 0-3/100').getBytes(0,8),/incomplete|range/);
  await assert.rejects(get('bytes 0-3/*').getBytes(0,8),/incomplete|range/);
});

test('year selection follows map numeric-fallback semantics for inline features',async()=>{
  assert.equal(matchesYear({year:2026},2021),true);assert.equal(matchesYear({year:'2023'},2021),true);
  assert.equal(matchesYear({year:2020},2021),false);assert.equal(matchesYear({year:'unknown'},2021),false);
  assert.equal(matchesYear({},2021),false);assert.equal(matchesYear({year:NaN},2021),false);
  assert.equal(matchesYear({},undefined),true);
  const center=[(bounds[0]+bounds[2])/2,(bounds[1]+bounds[3])/2];
  const features=[point(center,{year:2026},1),point(center,{year:2020},2),point(center,{year:'unknown'},3),point(center,{year:'2023'},4),point(center,{},5)];
  const result=await collectCADLayers([{id:'counts',name:'Traffic counts',since:2021,features}],bounds,{fetcher:async()=>{throw Error('inline collection must not fetch');}});
  assert.deepEqual(result.layers[0].features.map(f=>f.id),[1,4]);
  assert.equal(result.sources[0].earliestYear,2021);assert.equal(result.transfer.requests,0);
});

// A real, tiny MVT inside a complete PMTiles v3 archive tests the production readers end to end.
function vectorTile(rows,name='curbs'){
  const output=new Pbf();
  output.writeMessage(3,(layer,p)=>{
    p.writeVarintField(15,2);p.writeStringField(1,name);p.writeVarintField(5,4096);p.writeStringField(3,'year');
    layer.forEach((row,index)=>{
      p.writeMessage(2,(r,q)=>{
        q.writeVarintField(1,r.id);q.writePackedVarint(2,[0,index]);q.writeVarintField(3,1);
        q.writePackedVarint(4,[9,2*r.x,2*r.y]);
      },row);
      p.writeMessage(4,(value,q)=>typeof value==='string'?q.writeStringField(1,value):q.writeVarintField(5,value),row.year);
    });
  },rows);
  return output.finish();
}
function archive(entries,{sourceLayer='curbs',type=1,maxZoom=16}={}){
  const sorted=entries.map(e=>({...e,id:zxyToTileId(e.z,e.x,e.y)})).sort((a,b)=>a.id-b.id),root=new Pbf();
  root.writeVarint(sorted.length);let prior=0;
  for(const e of sorted){root.writeVarint(e.id-prior);prior=e.id;}
  for(const e of sorted)root.writeVarint(1);
  for(const e of sorted)root.writeVarint(e.data.length);
  sorted.forEach((e,i)=>root.writeVarint(i===0?1:0));
  const directory=root.finish(),meta=new TextEncoder().encode(JSON.stringify({vector_layers:[{id:sourceLayer}]}));
  const tileDataOffset=127+directory.length+meta.length,total=tileDataOffset+sorted.reduce((n,e)=>n+e.data.length,0);
  const bytes=new Uint8Array(total),view=new DataView(bytes.buffer);bytes.set(new TextEncoder().encode('PMTiles'));bytes[7]=3;
  const u64=(offset,value)=>view.setBigUint64(offset,BigInt(value),true);
  u64(8,127);u64(16,directory.length);u64(24,127+directory.length);u64(32,meta.length);
  u64(40,tileDataOffset);u64(48,0);u64(56,tileDataOffset);u64(64,total-tileDataOffset);
  u64(72,sorted.length);u64(80,sorted.length);u64(88,sorted.length);
  bytes[96]=1;bytes[97]=1;bytes[98]=1;bytes[99]=type;bytes[100]=14;bytes[101]=maxZoom;
  [-118.3,34,-118.2,34.1].forEach((n,i)=>view.setInt32(102+i*4,Math.round(n*1e7),true));
  bytes[118]=16;view.setInt32(119,Math.round(-118.255*1e7),true);view.setInt32(123,Math.round(34.045*1e7),true);
  bytes.set(directory,127);bytes.set(meta,127+directory.length);let cursor=tileDataOffset;
  const offsets=[];
  for(const e of sorted){offsets.push({z:e.z,start:cursor,end:cursor+e.data.length-1});bytes.set(e.data,cursor);cursor+=e.data.length;}
  return {bytes,offsets};
}
function archiveFetcher(data,requests){
  return async(_url,{headers})=>{
    const m=/^bytes=(\d+)-(\d+)$/.exec(headers.Range);assert.ok(m);const start=Number(m[1]),end=Math.min(Number(m[2]),data.bytes.length-1);
    requests.push({start,end,requestedEnd:Number(m[2])});assert.ok(start<data.bytes.length);
    return new Response(data.bytes.slice(start,end+1),{status:206,headers:{'content-range':`bytes ${start}-${end}/${data.bytes.length}`,'content-length':String(end-start+1),'etag':'"fixture-v1"'}});
  };
}

test('collection reads highest native zoom from a real PMTiles/MVT fixture and respects year filtering',async()=>{
  const high=vectorTile([{id:1,x:1024,y:1024,year:2026},{id:2,x:2048,y:2048,year:2020},
    {id:3,x:3072,y:3072,year:'unknown'},{id:4,x:3000,y:1000,year:'2023'}]);
  const low=vectorTile([{id:99,x:2048,y:2048,year:2026}]);
  const data=archive([{...tile,data:high},{z:14,x:2810,y:6542,data:low}]),requests=[];
  const progress=[];
  const result=await collectCADLayers([{id:'curbs',name:'Curbs',since:2021,sourceDate:'2026-12-01',tiles:[{url:sourceURL,sourceLayer:'curbs'}]}],bounds,
    {fetcher:archiveFetcher(data,requests),onProgress:message=>progress.push(message)});
  assert.deepEqual(result.layers[0].features.map(f=>f.id),[1,4]);
  assert.equal(result.sources[0].tiles[0].zoom,16);assert.equal(result.sources[0].tiles[0].tiles,1);
  assert.equal(result.transfer.tiles,1);assert.ok(result.transfer.bytes>0);assert.ok(progress.some(p=>p.includes('Curbs')));
  const lowOffset=data.offsets.find(e=>e.z===14),highOffset=data.offsets.find(e=>e.z===16);
  assert.ok(requests.some(r=>r.start===highOffset.start&&r.end===highOffset.end));
  assert.ok(!requests.some(r=>r.start===lowOffset.start&&r.end===lowOffset.end));
});

test('collection rejects raster archives and catalog/source-layer mismatches without a partial result',async()=>{
  const vector=vectorTile([{id:1,x:2048,y:2048,year:2026}]);
  for(const [options,expected] of [[{type:2},/not a vector dataset/],[{sourceLayer:'other'},/does not match its catalog/]]){
    const data=archive([{...tile,data:vector}],options);
    await assert.rejects(collectCADLayers([{id:'curbs',name:'Curbs',tiles:[{url:sourceURL,sourceLayer:'curbs'}]}],bounds,{fetcher:archiveFetcher(data,[])}),expected);
  }
});
