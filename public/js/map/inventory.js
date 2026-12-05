/* Adapted from fp-sign-inventory 9e506cc444e417c5c68ee252b1920313d13d925f.
   Display groups preserve the producer's confidence/provenance; they are not asset IDs. */
import {safeHTTPURL,featureSelection,signFaceDescriptor,signRecordKey} from './data-utils.js';
export async function createInventory(ctx) {
/* LA County street inventory map.
   Three sign sources (our scanned inventory, Mapillary detections, county records) are merged on screen:
   one symbol per physical sign, drawn as its sign face, with every source that saw it listed on its card. */
const {map, root, maplibre: maplibregl, config: C} = ctx;
const $ = s => root.querySelector(s), V = '?v=' + (C.DATA_V || 1);
const ownedEvents=[];
let destroyed=false;
const listen=(...args)=>{map.on(...args);ownedEvents.push(args);};
const assetURL=p=>p.startsWith('assets/signs/')?ctx.iconURL(p.slice(13)):ctx.dataURL(p);
const SSS = ctx.standardsBase.replace(/\/$/,'');
const standardURL=(code,info)=>info.slug?SSS+'/signs/'+info.slug+'/':SSS+'/signs/mapped-faces/'+(IDX[resolve(famKey(code))||famKey(code)]?'#'+encodeURIComponent(resolve(famKey(code))||famKey(code)):'');
const SRC = {fp: {c: '#1B795A', t: 'Scanned'}, county: {c: '#00242E', t: 'County record'}, mly: {c: '#568CBB', t: 'Mapillary'}};
const ORDER = ['fp', 'county', 'mly'];
const P_COL = ['#00574A', '#1B795A', '#6BD688', '#B9E6B4', '#E4EFE2'];
const Y_BRK = [[0, '#9FB3B8', '2021'], [2022, '#6BD688', '2022'], [2023, '#1B795A', '2023-24'], [2025, '#00242E', '2025+']];
const GUESS = '#C98A00', POST_M = 1.5, MERGE_M = 12, ICON_Z = 15.5, SINCE = Date.UTC(2021, 0, 1), SINCE_ISO = '2021-01-01T00:00:00Z';   // data before 2021 is not shown
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
const day = ms => ms ? new Date(+ms).toISOString().slice(0, 10) : '';
const keyOf = c => String(c || '').toLowerCase().replace(/[() ]/g, '');
const famKey = c => keyOf(String(c || '').split('/')[0].replace(/\s*\(\d+\)\s*$/, ''));
const sv = (lat, lon) => `https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=${lat.toFixed(6)},${lon.toFixed(6)}`;
const mlyAt = (lat, lon) => `https://www.mapillary.com/app/?lat=${lat.toFixed(6)}&lng=${lon.toFixed(6)}&z=19`;
const graph = (path, q = '') => fetch(`https://graph.mapillary.com/${path}${path.includes('?') ? '&' : '?'}${q}&access_token=${encodeURIComponent(C.MLY)}`).then(r => r.json());
const metres = (a, b) => Math.hypot((a[0] - b[0]) * 92300, (a[1] - b[1]) * 110540);

let IDX = {}, CMAP = {}, TRUST = {}, CITIES = [], FP = [], RAW = new Map();
const on = k => root.querySelector(`.chips [data-layer="${k}"]`)?.classList.contains('on');
const vis = (ids, v) => ids.forEach(id => map.getLayer(id) && map.setLayoutProperty(id, 'visibility', v ? 'visible' : 'none'));

/* county object marker codes (TN1, TK1, TQ1, TP1R ...) read as Caltrans object marker types */
let CC = {};
function county(k) {
  const m = String(k || '').match(/^t([nkqrl])-?\d*$/) || String(k || '').match(/^t(p)\d*([rl])$/);
  if (!m) return null; return CC[m[2] ? 'tp' + m[2] : 't' + m[1]] || null;
}
function drawSVG(kind) {
  if (kind === 'q') return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 60"><rect x="6" y="4" width="12" height="54" rx="6" fill="#fff" stroke="#00242E" stroke-width="2"/><rect x="6" y="9" width="12" height="5" fill="#FDBE0F"/><rect x="6" y="17" width="12" height="5" fill="#FDBE0F"/><rect x="6" y="25" width="12" height="5" fill="#FDBE0F"/></svg>`;
  if (kind === 'k') return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 60"><rect x="8" y="4" width="8" height="54" rx="2" fill="#fff" stroke="#00242E" stroke-width="2"/><rect x="6" y="6" width="12" height="16" rx="1" fill="#FDBE0F" stroke="#00242E" stroke-width="1.5"/></svg>`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 28 60"><rect x="6" y="2" width="16" height="56" rx="3" fill="#8a7a66"/><rect x="4" y="14" width="20" height="4" fill="#FDBE0F" stroke="#00242E"/><rect x="4" y="22" width="20" height="4" fill="#FDBE0F" stroke="#00242E"/><rect x="4" y="30" width="20" height="4" fill="#FDBE0F" stroke="#00242E"/></svg>`;
}
/* sign faces */
/* agency codes with suffixes, old Caltrans numbers or removal flags point at their library face (assets/signs/alias.json) */
let ALIAS = {}; const UNDRAWN = new Map(), UNDRAWN_RECORDS = new Map(), FAILED_FACES = new Set();
/* ?code=R1-1 (from a Street Design Studio sign page): only that sign is drawn */
let ONLY = famKey(new URLSearchParams(location.search).get('code') || '') || null;
const resolve = k => { k = String(ALIAS[k] || k).split('@')[0]; return IDX[k]?.icon ? k : IDX[k + 'ca']?.icon ? k + 'ca' : null; };
const NUMERIC = ['r2-1', 'w13-1p'];
const faceKey = (k, v) => NUMERIC.includes(k) ? k + '@' + (/^\d+$/.test(String(v || '')) ? v : '?') : k;
function speedSVG(code, v) {
  if (code === 'w13-1p') return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60"><rect x="2" y="2" width="56" height="56" rx="5" fill="#FDBE0F" stroke="#000" stroke-width="3"/><text x="30" y="34" font-family="Arial,Helvetica,sans-serif" font-weight="700" font-size="26" text-anchor="middle">${v}</text><text x="30" y="51" font-family="Arial,Helvetica,sans-serif" font-weight="700" font-size="12" text-anchor="middle">MPH</text></svg>`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 60"><rect x="1.5" y="1.5" width="45" height="57" rx="3" fill="#fff" stroke="#000" stroke-width="2"/><rect x="4" y="4" width="40" height="52" rx="2" fill="none" stroke="#000" stroke-width="1.5"/><text x="24" y="17" font-family="Arial,Helvetica,sans-serif" font-weight="700" font-size="9" text-anchor="middle">SPEED</text><text x="24" y="27" font-family="Arial,Helvetica,sans-serif" font-weight="700" font-size="9" text-anchor="middle">LIMIT</text><text x="24" y="51" font-family="Arial,Helvetica,sans-serif" font-weight="700" font-size="24" text-anchor="middle">${v}</text></svg>`;
}
function svgImage(svg, h) {
  return new Promise((ok, no) => { const im = new Image(); im.onload = () => { const r = im.width / im.height || 0.8, cv = document.createElement('canvas');
    cv.height = h; cv.width = Math.round(h * r); const x = cv.getContext('2d'); x.drawImage(im, 0, 0, cv.width, cv.height);
    ok({width: cv.width, height: cv.height, data: new Uint8Array(x.getImageData(0, 0, cv.width, cv.height).data.buffer)}); };
    im.onerror = no; im.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg); });
}
const DESC = [[/\bSTOP\b(?!.*AHEAD)/, 'r1-1'], [/YIELD/, 'r1-2'], [/SPEED\s*LIMIT|\bMPH\b/, 'r2-1'], [/DO NOT ENTER/, 'r5-1'], [/WRONG WAY/, 'r5-1a'], [/ONE WAY/, 'r6-1'],
  [/NO (LEFT|L) TURN/, 'r3-2'], [/NO (RIGHT|R) TURN/, 'r3-1'], [/NO U.?TURN/, 'r3-4'], [/NO PARKING ANY ?TIME|NO PARK/, 'r8-3'], [/TOW.?AWAY/, 'r8-3'], [/NO STOPPING/, 'r8-8'],
  [/DISABLED|HANDICAP/, 'r7-8'], [/BIKE LANE/, 'r81'], [/PED(ESTRIAN)? CROSS|CROSSWALK/, 'w11-2'], [/SCHOOL/, 's1-1'], [/STOP AHEAD/, 'w3-1'], [/SIGNAL AHEAD/, 'w3-3'],
  [/DEAD END|NO OUTLET/, 'w14-1'], [/KEEP RIGHT/, 'r4-7'], [/CURVE/, 'w1-2'], [/TURN/, 'w1-1'], [/STREET NAME|ST NAME/, 'd3-1'], [/OBJECT MARKER|MARKER/, 'om1-1']];
const fromDesc = d => { const t = String(d || '').toUpperCase(); const m = DESC.find(([re]) => re.test(t)); return m ? m[1] : null; };
const loading = new Set();
const FACES = new Map(), FACEP = new Map();
function face(k) {
  if (!k) return Promise.resolve(); if (!FACEP.has(k)) FACEP.set(k, face_(k)); return FACEP.get(k);
}
async function face_(k) {
  if (destroyed || loading.has(k)) return; loading.add(k);
  try {
    const put = img => { if(destroyed)return;FACES.set(k, img); if (map.hasImage('sg:' + k)) map.removeImage('sg:' + k); map.addImage('sg:' + k, square(img), {pixelRatio: 2}); };
    const descriptor=signFaceDescriptor(k,IDX,ALIAS,county(k));
    if(!descriptor)throw Error('No published sign face');
    if(descriptor.kind==='numeric')put(await svgImage(speedSVG(descriptor.code,descriptor.value),128));
    else if(descriptor.kind==='county')put(await svgImage(drawSVG(descriptor.draw),128));
    else put((await map.loadImage(ctx.iconURL(`${descriptor.key}.png`))).data);
  } catch { FAILED_FACES.add(k); }
  finally{loading.delete(k);if(!destroyed)merge();}
}
/* every face fits the same square, so it fills the circle whatever its shape */
function square(im, N = 64) {
  const c = document.createElement('canvas'); c.width = im.width; c.height = im.height;
  if (im.data instanceof Uint8Array || im.data instanceof Uint8ClampedArray) c.getContext('2d').putImageData(new ImageData(new Uint8ClampedArray(im.data.buffer, im.data.byteOffset, im.data.length), im.width, im.height), 0, 0); else c.getContext('2d').drawImage(im, 0, 0);
  const o = document.createElement('canvas'); o.width = o.height = N; const x = o.getContext('2d'), sc = Math.min(N / im.width, N / im.height), w = im.width * sc, h = im.height * sc;
  x.imageSmoothingQuality = 'high'; x.drawImage(c, (N - w) / 2, (N - h) / 2, w, h);
  return {width: N, height: N, data: new Uint8Array(x.getImageData(0, 0, N, N).data.buffer)};
}
/* a post: its signs drawn top to bottom on one plate, the way they hang */
const ASM = new Set();
const rank = k => /^r1-/.test(k) ? 0 : /^r2-/.test(k) ? 1 : /^r/.test(k) ? 2 : /^w/.test(k) ? 3 : /^s/.test(k) ? 4 : 5;
async function assembly(id, items, more, ring, near) {
  if (ASM.has(id)) return; ASM.add(id);
  await Promise.all(items.map(it => face(it.k)));
  if(destroyed)return;
  const S = 2, FH = 34 * S, FW = 46 * S, G = 3 * S, P = 4 * S;
  const ims = items.map(it => ({it, im: FACES.get(it.k)})).filter(x => x.im);
  if(!ims.length)return;
  const dims = ims.map(({im}) => { const w = im.width, h = im.height, sc = Math.min(FH / h, FW / w); return [Math.round(w * sc), Math.round(h * sc)]; });
  const xw = ims.some(({it}) => it.n > 1) ? 16 * S : 0, W = Math.max(...dims.map(d => d[0])) + 2 * P + xw, mh = (more || near) ? 13 * S : 0;
  const H = dims.reduce((a, d) => a + d[1], 0) + G * Math.max(0, dims.length - 1) + 2 * P + mh;
  const cv = document.createElement('canvas'); cv.width = W; cv.height = H; const x = cv.getContext('2d');
  x.fillStyle = '#fff'; x.strokeStyle = ring; x.lineWidth = 2.5 * S; x.beginPath(); x.roundRect(1.5 * S, 1.5 * S, W - 3 * S, H - 3 * S, 7 * S); x.fill(); x.stroke();
  let y = P;
  for (let i = 0; i < ims.length; i++) {
    const {it, im} = ims[i], [w, h] = dims[i], c = document.createElement('canvas'); c.width = im.width; c.height = im.height;
    if (im.data instanceof Uint8Array || im.data instanceof Uint8ClampedArray) c.getContext('2d').putImageData(new ImageData(new Uint8ClampedArray(im.data.buffer, im.data.byteOffset, im.data.length), im.width, im.height), 0, 0); else c.getContext('2d').drawImage(im, 0, 0);
    const fx = (W - xw - w) / 2; x.globalAlpha = it.guess ? 0.8 : 1; x.drawImage(c, fx, y, w, h); x.globalAlpha = 1;
    if (it.guess) { x.strokeStyle = '#C98A00'; x.lineWidth = 1.5 * S; x.setLineDash([3 * S, 2 * S]); x.strokeRect(fx - 1.5 * S, y - 1.5 * S, w + 3 * S, h + 3 * S); x.setLineDash([]); }
    if (it.n > 1) { x.fillStyle = '#00242E'; x.font = `700 ${10 * S}px Albert Sans, sans-serif`; x.textAlign = 'left'; x.textBaseline = 'middle'; x.fillText('×' + it.n, fx + w + 2 * S, y + h / 2); }
    y += h + G;
  }
  if (more || near) { x.fillStyle = '#00242E'; x.font = `700 ${9.5 * S}px Albert Sans, sans-serif`; x.textAlign = 'center'; x.textBaseline = 'alphabetic'; x.fillText([more && `+${more}`, near && `+${near} near`].filter(Boolean).join(' · '), W / 2, H - P - 1 * S); }
  if (map.hasImage(id)) map.removeImage(id);
  map.addImage(id, {width: W, height: H, data: new Uint8Array(x.getImageData(0, 0, W, H).data.buffer)}, {pixelRatio: 2});
  merge();
}
listen('styleimagemissing', e => { if ((e.id.startsWith('sg:')||e.id.startsWith('as:'))&&!map.hasImage(e.id))map.addImage(e.id,{width:2,height:2,data:new Uint8Array(16)}); });
const SERIES = {r1: 'Stop or yield', r2: 'Speed limit', r3: 'Lane use or turn', r4: 'Keep right or lane', r5: 'Do not enter or exclusion', r6: 'One way',
  r7: 'Parking', r8: 'Parking', r9: 'Pedestrian', r10: 'Signal', r11: 'Road closed', r26: 'Parking', r28: 'Parking', w: 'Warning', sw: 'Warning', om: 'Object marker', d: 'Guide', sr: 'School', s: 'School', m: 'Route marker', g: 'Guide'};
const seriesOf = k => { const m = String(k).match(/^([a-z]+)(\d*)/) || []; return SERIES[m[1] + m[2]] ? m[1] + m[2] : SERIES[m[1]] ? m[1] : null; };
const trustOf = code => (TRUST[String(code || '').split('/')[0].split('(')[0].trim()] || {trust: 'untested'});

async function init() {
  const get = (u, d) => fetch(assetURL(u) + V,{signal:AbortSignal.timeout(20000)}).then(r => r.ok ? r.json() : d).catch(() => d);
  const [idx, cmap, trust, agency, fp, cc, alias] = await Promise.all([get('assets/signs/index.json', {}),
    get('data/classmap.json', {}), get('data/base/trust.json', {codes: {}}), get('data/base/agency.json', null), get('data/base/fp.geojson', {features: []}), get('assets/signs/county-codes.json', {}), get('assets/signs/alias.json', {})]);
  renderCodeFilter();
  IDX = idx; CMAP = cmap; TRUST = trust.codes || {}; CC = cc; ALIAS = alias;
  FP = fp.features.filter(f => !f.properties.name && (Date.parse(f.properties.seen) || 0) >= SINCE);

  const firstLabel = map.getLayer('sss-overlay-anchor') ? 'sss-overlay-anchor' : undefined;
  // photo years
  const yearX = ['step', ['to-number', ['get', 'captured_at'], 0], Y_BRK[0][1]].concat(Y_BRK.slice(1).flatMap(([y, c]) => [Date.UTC(y, 0, 1), c]));
  map.addSource('mlycov', {type: 'vector', tiles: [`https://tiles.mapillary.com/maps/vtp/mly1_public/2/{z}/{x}/{y}?access_token=${C.MLY}`], minzoom: 6, maxzoom: 14, attribution: 'Photos © Mapillary'});
  map.addLayer({id: 'ph-seq', type: 'line', source: 'mlycov', 'source-layer': 'sequence', minzoom: 11, filter: ['>=', ['to-number', ['get', 'captured_at'], 0], SINCE], layout: {visibility: 'none', 'line-cap': 'round'},
    paint: {'line-color': yearX, 'line-width': ['interpolate', ['linear'], ['zoom'], 11, 1, 17, 4], 'line-opacity': 0.85}}, firstLabel);

  // raw sources: dots when zoomed out; invisible but loaded close in, where the merged layer takes over
  const dot = (id, src, extra, op) => map.addLayer(Object.assign({id: id + '-dot', type: 'circle', source: src, minzoom: 12,
    paint: {'circle-color': SRC[id].c, 'circle-radius': ['interpolate', ['linear'], ['zoom'], 12, 1.8, 15, 3.5],
      'circle-opacity': ['step', ['zoom'], op || 1, ICON_Z, 0], 'circle-stroke-color': '#fff', 'circle-stroke-width': ['step', ['zoom'], 1, ICON_Z, 0]}}, extra));
  const nCounty = agency?.county_signs?.count || 0;
  if (agency) {
    map.addSource('ag', {type: 'vector', url: 'pmtiles://' + ctx.dataURL('data/base/agency.pmtiles')});
    dot('county', 'ag', {'source-layer': 'signs'});
    if ($('#county-dd')) $('#county-dd').textContent = `LA County Public Works sign records, ${nCounty.toLocaleString()} signs in unincorporated areas (downloaded ${agency.county_signs.downloaded}).`;
  }
  if (!nCounty) root.querySelector('[data-layer="county"]').disabled = true;
  const vals = Object.keys(CMAP).filter(v => famKey(CMAP[v].code));
  map.addSource('mlysign', {type: 'vector', tiles: [`https://tiles.mapillary.com/maps/vtp/mly_map_feature_traffic_sign/2/{z}/{x}/{y}?access_token=${C.MLY}`], minzoom: 14, maxzoom: 14});
  dot('mly', 'mlysign', {'source-layer': 'traffic_sign', minzoom: 14, filter: ['all', ['in', ['get', 'value'], ['literal', vals]], ['>=', ['to-number', ['get', 'last_seen_at'], 0], SINCE]]}, 0.8);
  map.addSource('fp', {type: 'geojson', data: {type: 'FeatureCollection', features: FP}});
  dot('fp', 'fp', {});

  // merged signs (one symbol per physical sign)
  map.addSource('signs', {type: 'geojson', data: {type: 'FeatureCollection', features: []}});
  map.addLayer({id: 'signs-halo', type: 'circle', source: 'signs', minzoom: ICON_Z, filter: ['==', ['get', 'asm'], 0], paint: {
    'circle-radius': ['interpolate', ['linear'], ['zoom'], ICON_Z, 13, 19, 25], 'circle-color': '#fff', 'circle-opacity': 0.9,
    'circle-stroke-color': ['get', 'ring'], 'circle-stroke-width': ['case', ['>', ['get', 'n'], 1], 3.5, ['==', ['get', 'guess'], 1], 2.5, 2], 'circle-stroke-opacity': 1}});
  map.addLayer({id: 'signs-face', type: 'symbol', source: 'signs', minzoom: ICON_Z, layout: {'icon-image': ['get', 'icon'],
    'icon-size': ['interpolate', ['linear'], ['zoom'], ICON_Z, ['case', ['==', ['get', 'asm'], 1], 0.75, 0.62], 19, ['case', ['==', ['get', 'asm'], 1], 1.1, 1.15]],
    'icon-allow-overlap': true, 'icon-anchor': 'center',
    'symbol-sort-key': ['get', 'rank']}, paint: {'icon-opacity': ['get', 'op']}});
  map.addLayer({id: 'signs-n', type: 'symbol', source: 'signs', minzoom: ICON_Z, filter: ['all', ['>', ['get', 'more'], 0], ['==', ['get', 'asm'], 0]], layout: {'text-field': ['concat', '+', ['to-string', ['get', 'more']]],
    'text-font': ['Noto Sans Bold'], 'text-size': 11, 'text-offset': [1.5, -1.3], 'text-allow-overlap': true},
    paint: {'text-color': '#fff', 'text-halo-color': '#00242E', 'text-halo-width': 5}});
  map.addLayer({id: 'signs-q', type: 'symbol', source: 'signs', minzoom: ICON_Z, filter: ['==', ['get', 'guess'], 1], layout: {'text-field': '?',
    'text-font': ['Noto Sans Bold'], 'text-size': 11, 'text-offset': [-1.5, -1.3], 'text-allow-overlap': true},
    paint: {'text-color': '#fff', 'text-halo-color': '#C98A00', 'text-halo-width': 5}});

  // legends and search list
  $('#ramp-tiles').innerHTML = P_COL.map((c, i) => `<span style="background:${c}" class="${i > 1 ? 'dk' : ''}">P${i + 1}</span>`).join('');
  $('#ramp-photos').innerHTML = Y_BRK.map(([, c, t], i) => `<span style="background:${c}" class="${i < 3 ? 'dk' : ''}">${t}</span>`).join('');
  // build order tiles and the city list load after the map is up (2 MB)
  let priorityPromise;
  const loadPriority = () => priorityPromise ||= get('data/base/tiles.geojson', {features: []}).then(tiles => {
    map.addSource('tiles', {type: 'geojson', data: tiles});
    map.addLayer({id: 'tiles-fill', type: 'fill', source: 'tiles', maxzoom: 15, layout: {visibility: on('tiles') ? 'visible' : 'none'},
      paint: {'fill-color': ['match', ['get', 'p'], 1, P_COL[0], 2, P_COL[1], 3, P_COL[2], 4, P_COL[3], P_COL[4]],
      'fill-opacity': ['interpolate', ['linear'], ['zoom'], 9, 0.55, 12, 0.28, 14, 0.05]}}, map.getLayer('ph-seq') ? 'ph-seq' : firstLabel);
    const cs = {};
    for (const f of tiles.features) { const p = f.properties; if (p.city === 'Unincorporated') continue;
      const c = cs[p.city] ||= {name: p.city, rank: 1e9, b: [180, 90, -180, -90]}; c.rank = Math.min(c.rank, p.rank);
      for (const [x, y] of f.geometry.coordinates[0]) { c.b[0] = Math.min(c.b[0], x); c.b[1] = Math.min(c.b[1], y); c.b[2] = Math.max(c.b[2], x); c.b[3] = Math.max(c.b[3], y); } }
    CITIES = Object.values(cs).sort((a, b) => a.rank - b.rank);
  });

  // toggles
  const groups = {tiles: ['tiles-fill'], photos: ['ph-seq'], fp: ['fp-dot'], mly: ['mly-dot'], county: ['county-dot']};
  root.querySelectorAll('.chips button[data-layer]').forEach(b => {
    const apply = () => { vis(groups[b.dataset.layer] || [], b.classList.contains('on')); $('#ramp-tiles').hidden = !on('tiles'); $('#ramp-photos').hidden = !on('photos'); hint(); merge(); };
    b.onclick = () => { if (b.disabled) return; b.classList.toggle('on'); if (b.dataset.layer === 'tiles' && b.classList.contains('on')) loadPriority(); apply(); b.setAttribute('aria-pressed', String(b.classList.contains('on'))); };
    if (b.disabled) b.classList.remove('on'); apply();
  });
  listen('moveend', merge); listen('idle', merge); listen('zoomend', hint); hint();
}

/* Mapillary's map tiles round sign positions to a coarse grid (about 5 m); up close, read each sign's own position */
const EXACT = new Map(), EXACT_Z = 17; let exactBusy = false;
async function exact(ids) {
  ids = [...new Set(ids)].filter(id => !EXACT.has(id)).slice(0, 120); if (!ids.length || exactBusy) return; exactBusy = true;
  for (let i = 0; i < ids.length; i += 8) await Promise.all(ids.slice(i, i + 8).map(id => graph(String(id), 'fields=geometry')
    .then(d => EXACT.set(id, d?.geometry?.coordinates || null)).catch(() => EXACT.set(id, null))));
  exactBusy = false; merge();
}

/* photo test for one post: two signs share a post when, in a photo that shows both, their boxes overlap side to side
   and sit one above the other with little gap. Read up close only (each sign's photo boxes are one request). */
const DET = new Map(), DET_Z = 17.5; let detBusy = false;
async function detections(ids) {
  ids = [...new Set(ids)].filter(id => !DET.has(id)).slice(0, 100); if (!ids.length || detBusy) return; detBusy = true;
  for (let i = 0; i < ids.length; i += 8) await Promise.all(ids.slice(i, i + 8).map(id => graph(`${id}/detections`, 'fields=image,geometry&limit=12')
    .then(d => DET.set(id, (d.data || []).map(x => { try { return {img: x.image.id, b: mvtBox(x.geometry)}; } catch (e) { return null; } }).filter(Boolean)))
    .catch(() => DET.set(id, []))));
  detBusy = false; merge();
}
function samePost(a, b) {
  const A = DET.get(a), B = DET.get(b); if (!A || !B) return false;
  let shared = 0, ok = 0;
  for (const x of A) { const y = B.find(y => y.img === x.img); if (!y) continue; shared++;
    const [ax0, ay0, ax1, ay1] = x.b, [bx0, by0, bx1, by1] = y.b, wmin = Math.min(ax1 - ax0, bx1 - bx0), hmax = Math.max(ay1 - ay0, by1 - by0);
    const xo = Math.min(ax1, bx1) - Math.max(ax0, bx0), gap = Math.max(ay0, by0) - Math.min(ay1, by1);
    if (xo > 0.4 * wmin && gap < 1.2 * hmax) ok++; }
  return shared > 0 && ok * 2 >= shared;
}

/* merge the three sources in view: same code family within MERGE_M metres = one sign */
let mergeT, shown = false,lastOutput='';
function merge() {
  if(destroyed)return;
  clearTimeout(mergeT); mergeT = setTimeout(() => {
    if (destroyed||!map.getSource('signs')) return;
    if (map.getZoom() < ICON_Z) { if (shown) { map.getSource('signs').setData({type: 'FeatureCollection', features: []}); shown = false;lastOutput=''; } return; }
    const b = map.getBounds(), pad = 0.002, inView = ([x, y]) => x > b.getWest() - pad && x < b.getEast() + pad && y > b.getSouth() - pad && y < b.getNorth() + pad;
    const recs = [], want = []; UNDRAWN.clear();UNDRAWN_RECORDS.clear();
    if (on('fp')) for (const f of FP) if (inView(f.geometry.coordinates)) { const p = f.properties, k = famKey(p.code);
      recs.push({src: 'fp', ll: f.geometry.coordinates, fam: k, face: faceKey(k, p.val || (String(p.code).match(/\((\d+)\)$/) || [])[1]), p, op: 1}); }
    if (on('county') && map.getSource('ag')) for (const f of map.querySourceFeatures('ag', {sourceLayer: 'signs'})) { const ll = f.geometry.coordinates; if (!inView(ll)) continue;
      const p = f.properties; let v = (String(p.desc || '').match(/(\d{2})\s*MPH|LIMIT\s*(\d{2})/i) || []).slice(1).find(Boolean);
      let k = p.key || keyOf(p.code), gs = false;
      if (ALIAS[k]) { const [a, av] = ALIAS[k].split('@'); k = a; v = av || v; }
      if (!k) { k = fromDesc(p.desc); gs = !!k; if (!k) k = 'nocode'; }       // no code in the record: guess it from the description
      recs.push({src: 'county', ll, fam: k, face: faceKey(k, v), p, op: 1, unsure: gs, guessed: gs ? k : null}); }
    if (on('mly') && map.getSource('mlysign')) for (const f of map.querySourceFeatures('mlysign', {sourceLayer: 'traffic_sign'})) { let ll = f.geometry.coordinates; if (!inView(ll)) continue;
      const id = f.properties.id; if (EXACT.has(id)) ll = EXACT.get(id) || ll; else if (map.getZoom() >= EXACT_Z) want.push(id);
      const m = CMAP[f.properties.value]; if (!m || +f.properties.last_seen_at < SINCE) continue; const k = famKey(m.code); if (!k) continue; const t = trustOf(m.code).trust;
      const sure = t === 'likely' || t === 'mixed';
      recs.push({src: 'mly', ll, fam: k, face: faceKey(k, m.val), unsure: !sure, p: f.properties, op: sure ? (t === 'likely' ? 1 : 0.9) : 0.8}); }
    if (ONLY) { const fam = k => String(ALIAS[k] || k).split('@')[0].replace(/ca$/, ''); const w = fam(ONLY); for (let i = recs.length - 1; i >= 0; i--) if (fam(recs[i].fam) !== w) recs.splice(i, 1); }
    const seen = new Set(), uniq = recs.filter(r => {
      const id=signRecordKey(r);if(seen.has(id))return false;seen.add(id);
      if(!signFaceDescriptor(r.face,IDX,ALIAS,county(r.face))||FAILED_FACES.has(r.face)){
        UNDRAWN.set(r.fam,(UNDRAWN.get(r.fam)||0)+1);UNDRAWN_RECORDS.set(id,{...r,reason:FAILED_FACES.has(r.face)?'Published face unavailable':'No published face'});return false;
      }
      return true;
    });
    uniq.sort((a, b) => ORDER.indexOf(a.src) - ORDER.indexOf(b.src));
    const groups = [];
    for (const r of uniq) {
      const ser = seriesOf(r.fam);
      const g = groups.find(g => (g.fam === r.fam || (r.unsure && ser && seriesOf(g.fam) === ser && g.recs.some(x => !x.unsure))) && !g.recs.some(x => x.src === r.src && r.src !== 'mly') && metres(g.ll, r.ll) < (g.recs.some(x => x.src !== 'mly') || r.src !== 'mly' ? MERGE_M : 4));   // two Mapillary detections of one code 4+ m apart are two signs
      if (g) g.recs.push(r); else groups.push({fam: r.fam, ll: r.ll, recs: [r]});
    }
    for (const g of groups) { const sure = g.recs.filter(r => !r.unsure); g.guess = !sure.length;
      g.best = sure.find(r => r.face.includes('@') && !r.face.endsWith('@?')) || sure[0] || g.recs[0];
      g.score = (g.guess ? 0 : 10) + new Set(g.recs.map(r => r.src)).size * 2 + (2 - ORDER.indexOf(g.best.src)); }
    // 1) a post: signs Mapillary saw stacked on one pole in the same photos (boxes one above the other),
    //    or records at the same spot (within POST_M); nothing else is joined
    const par = groups.map((_, i) => i), find = i => par[i] === i ? i : (par[i] = find(par[i])), join = (a, b) => { par[find(a)] = find(b); };
    const mlyOf = groups.map(g => g.recs.filter(r => r.src === 'mly').map(r => r.p.id));
    for (let a = 0; a < groups.length; a++) for (let b = a + 1; b < groups.length; b++) {
      const d = metres(groups[a].ll, groups[b].ll); if (d > 8) continue;
      if (d < POST_M || mlyOf[a].some(x => mlyOf[b].some(y => samePost(x, y)))) join(a, b);
    }
    const byRoot = new Map(); groups.forEach((g, i) => { const r = find(i); if (!byRoot.has(r)) byRoot.set(r, {ll: g.ll, gs: []}); byRoot.get(r).gs.push(g); });
    const posts = [...byRoot.values()];
    if (map.getZoom() >= DET_Z) detections(mlyOf.flat());
    for (const p of posts) { p.gs.sort((a, c) => (a.guess - c.guess) || rank(a.best.face) - rank(c.best.face)); p.score = Math.max(...p.gs.map(g => g.score)) + p.gs.length; }
    // 2) posts too close to draw apart at this zoom share one symbol; the busiest post is drawn, the rest are counted
    const mpp = 156543 * Math.cos(map.getCenter().lat * Math.PI / 180) / 2 ** map.getZoom(), spots = [];
    posts.sort((a, b) => b.score - a.score);
    for (const p of posts) { const r = (p.gs.length > 1 ? 45 : 26) * mpp, sp = spots.find(q => metres(q.ll, p.ll) < Math.max(r, q.r)); if (sp) sp.posts.push(p); else spots.push({ll: p.ll, r, posts: [p]}); }
    RAW = new Map(); const feats = spots.map((sp, i) => { const p = sp.posts[0]; sp.gs = sp.posts.flatMap(q => q.gs); sp.post = p; RAW.set(i, sp);
      const g = p.gs[0], top = g.best, n = new Set(g.recs.map(r => r.src)).size, others = sp.gs.length - p.gs.length;
      let icon = 'sg:' + top.face;
      if (p.gs.length > 1) {
        const uniq = []; for (const q of p.gs) { const u = uniq.find(x => x.k === q.best.face && x.guess === q.guess); if (u) u.n++; else uniq.push({k: q.best.face, guess: q.guess, n: 1}); }
        const items = uniq.slice(0, 4), more = uniq.slice(4).reduce((a, x) => a + x.n, 0);
        const ring = p.gs.some(q => !q.guess) ? SRC[p.gs.find(q => !q.guess).best.src].c : GUESS;
        icon = 'as:' + items.map(it => it.k + (it.guess ? '?' : '') + 'x' + it.n).join('|') + '|' + more + '|' + others + '|' + ring; assembly(icon, items, more, ring, others);
      } else face(top.face);
      return {type: 'Feature', geometry: {type: 'Point', coordinates: sp.ll}, properties: {gid: i, face: top.face, icon, asm: p.gs.length > 1 ? 1 : 0, ring: g.guess ? GUESS : SRC[top.src].c, n, more: others,
        guess: g.guess && p.gs.length === 1 ? 1 : 0, op: g.guess ? 0.85 : n > 1 ? 1 : top.op, rank: g.guess ? 9 : ORDER.indexOf(top.src)}}; });
    const visible=feats.filter(f=>f.properties.asm?map.hasImage(f.properties.icon):FACES.has(f.properties.face));
    const visibleIds=new Set(visible.map(f=>f.properties.gid));RAW=new Map([...RAW].filter(([id])=>visibleIds.has(id)));
    const output=JSON.stringify(visible);
    if(output!==lastOutput){lastOutput=output;map.getSource('signs').setData({type:'FeatureCollection',features:visible});}
    shown = true;
    exact(want);
  }, 120);
}

function hint() {
  const any = ['fp', 'mly', 'county'].some(on), z = map.getZoom(); $('#hint').hidden = !(any && z < ICON_Z) || !!root.querySelector('[data-dl].on');
  $('#hint').textContent = z < 12 ? 'Zoom in to see signs' : 'Zoom in closer to see sign faces';
}

const narrow = () => innerWidth < 760;
const fold = f => ctx.foldLayers(f);

/* clicks */
function hitTest(e) {
  const box = [[e.point.x - 10, e.point.y - 10], [e.point.x + 10, e.point.y + 10]];
  const g = map.getLayer('signs-face') && map.queryRenderedFeatures(box, {layers: ['signs-face', 'signs-halo']})[0];
  if (g) { openPost(RAW.get(g.properties.gid)); return true; }
  const d = ['fp-dot', 'county-dot', 'mly-dot'].filter(id => map.getLayer(id) && map.getLayoutProperty(id, 'visibility') !== 'none');
  if (map.getZoom() < ICON_Z && d.length && map.queryRenderedFeatures(box, {layers: d}).length) { map.flyTo({center: e.lngLat, zoom: 17.5}); return true; }
  const t = map.getLayer('tiles-fill') && map.getLayoutProperty('tiles-fill', 'visibility') !== 'none' && map.getZoom() < 15 && map.queryRenderedFeatures(e.point, {layers: ['tiles-fill']})[0];
  if (t) { const p = t.properties;
    new maplibregl.Popup({maxWidth: '240px'}).setLngLat(e.lngLat).setHTML(`<b>${esc(p.city)}</b> · P${p.p}<br><small>Build order #${p.rank.toLocaleString()} of 8,717 · ${p.art} km arterials · ${(p.jobs + p.res).toLocaleString()} jobs and residents</small>`).addTo(map); return true; }
  return false;
}
['signs-face', 'signs-halo'].forEach(id => { listen('mouseenter', id, () => map.getCanvas().style.cursor = 'pointer'); listen('mouseleave', id, () => map.getCanvas().style.cursor = ''); });

/* sign card: the sign, its photo, and every source that has it */
function codeOf(r) {
  if (r.src === 'fp') return {code: String(r.p.code || '').replace(/\s*\(\d+\)$/, ''), val: r.p.val || (String(r.p.code).match(/\((\d+)\)$/) || [])[1] || ''};
  if (r.src === 'mly') { const m = CMAP[r.p.value] || {}; return {code: String(m.code || '').split('/')[0], val: m.val || ''}; }
  return {code: r.p.code || (r.guessed ? r.guessed.toUpperCase() : ''), val: r.face.includes('@') ? r.face.split('@')[1].replace('?', '') : ''};
}
function srcRow(r) {
  const {code, val} = codeOf(r), cv = esc(code) + (val ? ` (${esc(val)})` : '');
  if (r.src === 'fp') return [cv, `${r.p.status === 'review' ? 'check in field' : 'high confidence'}${r.p.conf ? ', ' + Math.round(r.p.conf * 100) + '%' : ''} · photo ${esc(r.p.seen)}`];
  if (r.src === 'mly') { const t = trustOf(code); const TT = {likely: 'code usually right', mixed: 'code sometimes wrong', low: 'code often wrong', untested: 'code not yet tested'};
    return [cv, `${TT[t.trust]} · seen ${day(r.p.first_seen_at)}${r.p.last_seen_at && day(r.p.last_seen_at) !== day(r.p.first_seen_at) ? ' to ' + day(r.p.last_seen_at) : ''}`]; }
  return [cv, [r.p.desc, r.p.dir && 'faces ' + r.p.dir, r.p.status && String(r.p.status).toLowerCase(), r.p.date].filter(Boolean).map(esc).join(' · ')];
}
function signInfo(code, val) {
  let k = famKey(code); const al = String(ALIAS[k] || '').split('@'); if (al[0]) { k = al[0]; val = al[1] || val; }
  const cc = county(k);
  const info = cc ? {name: `${cc.name} · county code ${code}`, slug: cc.slug, svg: cc.slug && IDX[cc.slug]?.svg, note: cc.note, draw: cc.face.startsWith('draw:') && cc.face.slice(5)} : Object.assign({}, IDX[resolve(k) || k] || IDX[k] || {});
  info.art = info.draw ? `<img src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(drawSVG(info.draw))}" alt="">` : NUMERIC.includes(k) ? `<img src="data:image/svg+xml;charset=utf-8,${encodeURIComponent(speedSVG(k, val || '?'))}" alt="">`
    : info.svg ? `<img src="${SSS}${info.svg}" alt="">` : resolve(k) ? `<img src="${ctx.iconURL(`${resolve(k)}.png`)}" alt="">` : `<b>${esc(code)}</b>`;
  return info;
}
function openPost(p) {
  if (!p) return; if (p.gs.length === 1) return openCard(p.gs[0]);
  const [lon, lat] = p.ll;
  $('#card-body').innerHTML = `<div class="sc-code">${p.post && p.post.gs.length === p.gs.length ? `${p.gs.length} signs on this post` : `${p.gs.length} signs here`}</div><div class="sc-name">${p.post && p.post.gs.length === p.gs.length ? 'Seen together on one post in the street photos, or recorded at the same spot. Order top to bottom is a best guess' : `On ${p.gs.length - (p.post?.gs.length || 0) > 0 ? 'several posts too close to draw apart at this zoom; zoom in to separate them' : 'this spot'}`}. Confirmed codes first; tap one for its photo and sources.</div>
    <div class="post">${p.gs.map((g, i) => { const {code, val} = codeOf(g.best), inf = signInfo(code, val), srcs = [...new Set(g.recs.map(r => r.src))];
      return `<button data-i="${i}"><span class="sc-art sm${g.guess ? ' gs' : ''}">${inf.art}</span><span><b>${esc(code || 'No code')}${val ? ` (${esc(val)})` : ''}</b>${g.guess ? ' <i class="gtag">BEST GUESS</i>' : ''}<br><small>${esc(inf.name || '')}</small><br>${srcs.map(s => `<em style="--c:${SRC[s].c}">${SRC[s].t}</em>`).join(' ')}</span></button>`; }).join('')}</div>
    <div class="links"><a href="${sv(lat, lon)}" target="_blank" rel="noopener">Street View</a><a href="${mlyAt(lat, lon)}" target="_blank" rel="noopener">Mapillary</a></div>`;
  $('#card-body').querySelectorAll('.post button').forEach(b => b.onclick = () => openCard(p.gs[+b.dataset.i], p));
  ctx.showRecord(); if (narrow()) fold(true);
  selAt(lon, lat);
  ctx.setSelection(featureSelection({type:'Feature',geometry:{type:'Point',coordinates:[lon,lat]},properties:{source_records:p.gs.flatMap(g=>g.recs.map(r=>({id:signRecordKey(r),source:r.src,coordinates:r.ll,properties:r.p}))) }},{kind:'sign display group',position_role:'Grouped display location'}));
}
function selAt(lon, lat) { ctx.selectPoint(lon, lat); }
function openCard(g, post) {
  if (!g) return; const top = g.recs[0], [lon, lat] = top.ll, best = g.best || top, guess = !!g.guess;
  const {code, val} = codeOf(best), k = famKey(code), info = signInfo(code, val);
  const tr = trustOf(code), pct = tr.precision != null ? Math.round(tr.precision * 100) : null;
  const guessNote = !guess ? '' : best.guessed ? `The county record has no sign code; best guess from its description ("${best.p.desc || ''}"). The photo below is the check.` : `Best guess from Mapillary's label. ${pct != null ? `In areas we scanned, this label was right ${pct}% of the time` : 'This label is often wrong for this kind of sign'}; the photo below is the check.`;
  const art = info.art;
  const srcs = [...new Set(g.recs.map(r => r.src))];
  const agree = srcs.length > 1 ? `<span class="badge lt">${srcs.length} SOURCES AGREE</span>` : '';
  const fpRec = g.recs.find(r => r.src === 'fp' && r.p.crop), mRec = g.recs.find(r => r.src === 'mly');
  const photo = fpRec ? `<div class="photo"><img src="${esc(ctx.dataURL(fpRec.p.crop))}" alt="Sign photo"><div class="cap">${age(Date.parse(fpRec.p.seen) || Date.now())}Photo ${esc(fpRec.p.seen)} · read by our sign model</div></div>`
    : `<div class="photo" id="ph"><div class="msg">Loading photo…</div></div>`;
  $('#card-body').innerHTML = `${post ? '<button class="back" id="back">‹ All signs here</button>' : ''}<div class="sc-head"><div class="sc-art${guess ? ' gs' : ''}">${art}</div><div><div class="sc-code">${esc(code || 'No code') + (val ? ` <span style="font-weight:500">(${esc(val)})</span>` : '')}</div>
    <div class="sc-name">${esc(info.name || (top.src === 'county' ? top.p.desc : '') || '')}</div></div></div>${info.note ? `<p class="note-x">${esc(info.note)}</p>` : ''}
    <div class="badges">${srcs.map(s => `<span class="badge" style="--c:${SRC[s].c}">${SRC[s].t.toUpperCase()}</span>`).join('')}${agree}${guess ? '<span class="badge warn">BEST GUESS</span>' : ''}</div>${guess ? `<p class="note-x">${esc(guessNote)}</p>` : ''}${photo}
    ${top.src === 'mly' ? '<p class="note-x">Position estimated by Mapillary from the photos; it can be several meters off.</p>' : ''}
    <table class="facts">${g.recs.map(r => { const [a, b] = srcRow(r); return `<tr><td><b style="color:${SRC[r.src].c}">${SRC[r.src].t}</b><br>${a}</td><td>${b}</td></tr>`; }).join('')}</table>
    <div class="links"><a href="${standardURL(code,info)}">Standard</a><a href="${sv(lat, lon)}" target="_blank" rel="noopener">Street View</a><a href="${mlyAt(lat, lon)}" target="_blank" rel="noopener">Mapillary</a></div>`;
  ctx.showRecord(); if (narrow()) fold(true);
  if (post) $('#back').onclick = () => openPost(post);
  selAt(lon, lat);
  ctx.setSelection(featureSelection({type:'Feature',id:signRecordKey(best),geometry:{type:'Point',coordinates:best.ll},properties:{...best.p,source_records:g.recs.map(r=>({id:signRecordKey(r),source:r.src,coordinates:r.ll,properties:r.p}))}},{kind:'sign',best_source:best.src,guessed:guess,display_grouping:'Proximity and code-family heuristic; not an authoritative asset ID'}));
  if (!fpRec && C.MLY) mRec ? mlyPhoto(mRec.p.id) : nearPhoto(lon, lat); else if (!fpRec && $('#ph')) $('#ph').textContent = 'Street photo unavailable.';
}
const age = ms => { const y = (Date.now() - ms) / 3.156e10; return y >= 4 ? `<b class="old">${Math.floor(y)} years old, may be out of date.</b> ` : ''; };
async function mlyPhoto(id) {
  const box = $('#ph'); if (!box) return;
  try {
    const d = (await graph(`${id}/detections`, 'fields=image,geometry')).data || []; if (!d.length) throw 0;
    const ims = await Promise.all(d.slice(0, 6).map(x => graph(x.image.id, 'fields=thumb_1024_url,captured_at,width,height').then(i => ({i, g: x.geometry}))));
    const pick = ims.filter(x => x.i.thumb_1024_url && x.i.captured_at >= SINCE); if (!pick.length) { box.innerHTML = '<div class="msg">No photo of this sign since 2021</div>'; return; }
    const {i, g} = pick.sort((a, b) => b.i.captured_at - a.i.captured_at)[0];
    const bb = mvtBox(g), iw = 1024, ih = Math.round(1024 * i.height / i.width), W = box.clientWidth || 308, H = 170, pad = 2.2;
    const bw = Math.max(bb[2] - bb[0], 0.01) * iw * pad, bh = Math.max(bb[3] - bb[1], 0.01) * ih * pad;
    const s = Math.min(W / bw, H / bh, 3), cx = (bb[0] + bb[2]) / 2 * iw * s, cy = (bb[1] + bb[3]) / 2 * ih * s;
    const imageURL=safeHTTPURL(i.thumb_1024_url);if(!imageURL)throw Error('Invalid photo URL');
    box.innerHTML = `<a href="${esc(imageURL)}" target="_blank" rel="noopener"><div class="crop" style="background-size:${iw * s}px ${ih * s}px;background-position:${W / 2 - cx}px ${H / 2 - cy}px"></div></a>
      <div class="cap">${age(i.captured_at)}Photo ${day(i.captured_at)} · ${d.length} photo${d.length > 1 ? 's' : ''} saw this sign · tap for the full photo</div>`;
    box.querySelector('.crop').style.backgroundImage='url('+JSON.stringify(imageURL)+')';
  } catch (e) { box.innerHTML = '<div class="msg">No photo available for this detection</div>'; }
}
async function nearPhoto(lon, lat) {
  const box = $('#ph'); if (!box) return; const r = 0.00025;
  try {
    const d = (await graph('images', `fields=thumb_1024_url,captured_at&limit=10&start_captured_at=${SINCE_ISO}&bbox=${lon - r},${lat - r},${lon + r},${lat + r}`)).data || [];
    const i = d.sort((a, b) => b.captured_at - a.captured_at)[0]; if (!i) throw 0;
    const imageURL=safeHTTPURL(i.thumb_1024_url);if(!imageURL)throw Error('Invalid photo URL');
    box.innerHTML = `<a href="${esc(imageURL)}" target="_blank" rel="noopener"><img src="${esc(imageURL)}" alt="Nearest street photo"></a><div class="cap">${age(i.captured_at)}Nearest street photo, ${day(i.captured_at)} (not matched to this sign)</div>`;
  } catch (e) { box.innerHTML = '<div class="msg">No street photo within 25 m since 2021</div>'; }
}
function mvtBox(b64) {
  const u = Uint8Array.from(atob(b64), c => c.charCodeAt(0)); let ext = 4096; const pts = [];
  const rd = (b, o) => { let v = 0, s = 0, c; do { c = b[o.i++]; v += (c & 0x7f) * 2 ** s; s += 7; } while (c & 0x80); return v; };
  const walk = (b, fn) => { const o = {i: 0}; while (o.i < b.length) { const t = rd(b, o), f = t >>> 3, w = t & 7;
    if (w === 2) { const n = rd(b, o); fn(f, b.subarray(o.i, o.i + n)); o.i += n; } else if (w === 0) fn(f, rd(b, o)); else if (w === 5) o.i += 4; else if (w === 1) o.i += 8; } };
  walk(u, (f, layer) => { if (f !== 3) return; walk(layer, (lf, v) => { if (lf === 5) ext = v; if (lf !== 2) return; walk(v, (ff, g) => { if (ff !== 4) return;
    const o = {i: 0}; let x = 0, y = 0; while (o.i < g.length) { const c = rd(g, o), id = c & 7, n = c >>> 3; if (id === 7) continue;
      for (let k = 0; k < n; k++) { const dx = rd(g, o), dy = rd(g, o); x += (dx >>> 1) ^ -(dx & 1); y += (dy >>> 1) ^ -(dy & 1); pts.push([x, y]); } } }); }); });
  if (!pts.length) return [0.4, 0.4, 0.6, 0.6];
  const xs = pts.map(p => p[0] / ext), ys = pts.map(p => p[1] / ext);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}

function renderCodeFilter() {
  const host=$('#only'); host.replaceChildren(); host.hidden=!ONLY;
  if (!ONLY) return;
  const text=document.createElement('span'); text.textContent='Sign filter: '+(new URL(location.href).searchParams.get('code')||ONLY);
  const clear=document.createElement('button'); clear.type='button'; clear.textContent='Clear';
  clear.onclick=()=>setCode(''); host.append(text,clear);
}
function setCode(code, write=true) {
  ONLY=famKey(code)||null;
  $('#sign-code').value=code||'';
  if(write)ctx.setQuery({code:code||null});
  renderCodeFilter();
  for(const id of ['fp-dot','county-dot','mly-dot']) if(map.getLayer(id)) {
    const kind=id.replace('-dot','');
    map.setLayoutProperty(id,'visibility',on(kind)?'visible':'none');
    map.setPaintProperty(id,'circle-opacity',ONLY?0:['step',['zoom'],kind==='mly'?0.8:1,ICON_Z,0]);
    map.setPaintProperty(id,'circle-stroke-width',ONLY?0:['step',['zoom'],1,ICON_Z,0]);
  }
  merge();
}
await init();
setCode(new URL(location.href).searchParams.get('code')||'',false);
return {
  hitTest, hint, setCode, refresh:merge, codeOf,
  get raw(){return RAW;}, get undrawn(){return UNDRAWN;},get undrawnRecords(){return UNDRAWN_RECORDS;},
  destroy(){destroyed=true;clearTimeout(mergeT);for(const args of ownedEvents)map.off(...args);}
};

}
