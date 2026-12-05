/** Verified immutable export mirrors for the published 2026-12-05 map snapshot.
 * Evidence: StreetDesignStudio/streetdesign-map-data/data/snapshot-20261205.json.
 * Preserves all 43 prior 2026-11-30 archives plus 6 new SoCal 2021+ traffic count & 85th-percentile speed archives (49 PMTiles, 28 street layers).
 * Only a URL, SHA-256 and byte-size match may opt into this edition; future catalogs stay live.
 */
export const MAP_SNAPSHOT_COMMIT = 'a554845a419f7c529f5c6e1f1825550bf28e3dc0';
const PAGE_ROOT = 'https://streetdesignstudio.github.io/streetdesign-map-data/';
const RAW_ROOT = 'https://raw.githubusercontent.com/StreetDesignStudio/streetdesign-map-data/' + MAP_SNAPSHOT_COMMIT + '/';
export const STREET_CATALOG_SHA256 = 'b4f89be8520f10a5948cd01584c4b16f4cf5ddf24581a52ebcd83687e9c8759d';
const STREET_CATALOG_EDITION = Object.freeze({catalogSha256:STREET_CATALOG_SHA256,commit:MAP_SNAPSHOT_COMMIT,date:'2026-12-05'});
const RECORDS = {
  "data/basemap/2026-11-30/alley_sidewalk_areas.pmtiles": {
    "bytes": 2993599,
    "sha256": "bb25ba676814c99f46bfbed26470a2f0c1f8c3934ae689123d5eed6e3bab3d65",
    "gitBlobSha": "92ed3157bedfba8616a29960241a60aaf9684bd3"
  },
  "data/basemap/2026-11-30/back_sidewalk.pmtiles": {
    "bytes": 43279102,
    "sha256": "aa27ecaa97eef98f24fb5507d246f4e74e87f021eb26baa4e1f1f26807ca08b7",
    "gitBlobSha": "5923708c31dda609b2def3302c787a3b27c344cc"
  },
  "data/basemap/2026-11-30/block_areas.pmtiles": {
    "bytes": 233816,
    "sha256": "f15da3fc7a1c351c61e6f6621126a0735fc07927f3d95538f9a22eb0aed1bd70",
    "gitBlobSha": "c702899774e8d5eea2bb00ced9a0876d118b28c5"
  },
  "data/basemap/2026-11-30/county_street_centerlines_north.pmtiles": {
    "bytes": 62000885,
    "sha256": "263ac8b8eb33e353460eb39fc3f8b3fc555c57247f3156c64e983aa760654dc2",
    "gitBlobSha": "f89b2ce772570d86d9311d031904b1d92c2d9628"
  },
  "data/basemap/2026-11-30/county_street_centerlines_south.pmtiles": {
    "bytes": 57380882,
    "sha256": "f7df04fcf5ef7def60a33e597628c1076c3421ac57302844aeafd6b332b5d5c5",
    "gitBlobSha": "3bb74ebe0f039300a04f8d35c446480890714ca8"
  },
  "data/basemap/2026-11-30/coverage_main_grid.pmtiles": {
    "bytes": 850175,
    "sha256": "b92bd236d7a2b565a3216692cb7a42a57f0275753f491a42e68ff80c9339b5a7",
    "gitBlobSha": "694f1aa64feb1200f7e6466ea3945d04ed87c36a"
  },
  "data/basemap/2026-11-30/culver_freeway_areas.pmtiles": {
    "bytes": 41206,
    "sha256": "ade4cdd960cbd2adcfecbb3afa168badb07fabaf26f2a34e90a35642b6b83a91",
    "gitBlobSha": "7e89e7e65c540a441e4de6f62ba89f1a5f2a48d5"
  },
  "data/basemap/2026-11-30/culver_state_park_areas.pmtiles": {
    "bytes": 2611,
    "sha256": "79ece6893388550f051a4360bc9e3f324b9e2cef32b853a5aa857106d796b540",
    "gitBlobSha": "aafab64e06128b625a28114c046ea4f5271f8d96"
  },
  "data/basemap/2026-11-30/culver_water_areas.pmtiles": {
    "bytes": 9903,
    "sha256": "1fd93ffa37db13f60db7974325a1c65422333bbdfa3631914ebcae3ee2cfd5c1",
    "gitBlobSha": "d5eba902b1bedc12ea89867034064786b8104033"
  },
  "data/basemap/2026-11-30/curb_face.pmtiles": {
    "bytes": 38874781,
    "sha256": "c5f066d0cfe77734f1d857ac2798bdac5801a1791a5d91df271ba4d57d716c52",
    "gitBlobSha": "2d8fce7ccda5bee3d0c2eb3076d5b0fb9cfd9ff5"
  },
  "data/basemap/2026-11-30/driveway_sides.pmtiles": {
    "bytes": 37249809,
    "sha256": "5af891198a430f35edd15786ab9a6b1960b097f73b74a74cee237b59aa7432dd",
    "gitBlobSha": "b981b2c6296383a61b14622801d3fb371498f494"
  },
  "data/basemap/2026-11-30/driveway_x.pmtiles": {
    "bytes": 38569195,
    "sha256": "4575d1b9fffc75f276b6bc3bdfd6af300ef418969b0494cfe5d3fa5e6ed3fb21",
    "gitBlobSha": "d795761f87779836a685a9faafb10e0fa9035937"
  },
  "data/basemap/2026-11-30/noaa_dem_tile_index.pmtiles": {
    "bytes": 2093825,
    "sha256": "65540fffab45cf4e526c00a3e9a04310ccbb7a1eeffec90433e29068cbe54f41",
    "gitBlobSha": "5b85af544e1b86381237aa34bae7cf748eb7c198"
  },
  "data/basemap/2026-11-30/noaa_lidar_tile_index.pmtiles": {
    "bytes": 2952073,
    "sha256": "0a639337e7f1a128c839c799f3cbd85676e6b9ba2100303ae41a645ac5df0aaf",
    "gitBlobSha": "63df3934e8a34d17dbd1b2d11a4d965cefda0975"
  },
  "data/basemap/2026-11-30/osm_kerbs.pmtiles": {
    "bytes": 808340,
    "sha256": "aa8714443d1918e4af5cdb7972b801cc0a4ae63849078caaa8756f39a08bc8fc",
    "gitBlobSha": "464349fac509c8f0d740e762701ed73273801d61"
  },
  "data/basemap/2026-11-30/osm_transport_areas.pmtiles": {
    "bytes": 736530,
    "sha256": "b9c71d3ef0efa4add72a57ab13907c676b5ff0415e1000cf9eaa46c5571da852",
    "gitBlobSha": "0bb52a64bf67a3756408ba82ca108be800476472"
  },
  "data/basemap/2026-11-30/pasadena_curb_markings.pmtiles": {
    "bytes": 82552,
    "sha256": "596883960eaa8aaab0cdb5c484bc91e86b5fbed3e5ea153cfa7696969d7ca9f4",
    "gitBlobSha": "04c4e5d50925fd13b0006268fa37f7efa4ce72e1"
  },
  "data/basemap/2026-11-30/pavement_areas.pmtiles": {
    "bytes": 2662796,
    "sha256": "56647272f47828addd990f33b814ac1a05dfc5ddbb828d1ad9ed7da36ab9f5a3",
    "gitBlobSha": "e4fd91a92e851cb852587dd129e97354edbcf667"
  },
  "data/basemap/2026-11-30/ramp_inventory.pmtiles": {
    "bytes": 4809622,
    "sha256": "cab53adcd1f5c55679630b830476d49d507a9e10a5965d04ed047f4035b36116",
    "gitBlobSha": "67563c6b3cf120310efb8bf8e3ce5cea9dee5e45"
  },
  "data/basemap/2026-11-30/sidewalk_compliance_parcels.pmtiles": {
    "bytes": 1401324,
    "sha256": "942a3bb5d566ccec3da0ffb1e4697df80a65cd022dc4d83e54cd0c44ae21a08b",
    "gitBlobSha": "fc60f368618e49f34c586e6f98a0ecb490566abc"
  },
  "data/basemap/2026-11-30/sidewalk_inventory_areas.pmtiles": {
    "bytes": 328394,
    "sha256": "78449875b28dcc579a39a79b2410cd6927cafbc678ef7976e7612c3779e8ec76",
    "gitBlobSha": "1ee05340babfec7b2854287d0a79388238be1b6c"
  },
  "data/layers/caltrans_aadt.pmtiles": {
    "bytes": 1369751,
    "sha256": "044eccce30519a72e3c35f4e625a596db84dbd1efb1efc70a86973aab19aaf30",
    "gitBlobSha": "98c82eb03fe73b2dc7b950dc17fcf36f69c70e33"
  },
  "data/layers/county_signals.pmtiles": {
    "bytes": 1854348,
    "sha256": "b70acf4bb0ad25b7d0d474b59328ec677deeac9df0232b6a6d1197d58e0a9b4f",
    "gitBlobSha": "6845370f8b78c1a037fb208a92a36101342d83be"
  },
  "data/layers/glendale_adt.pmtiles": {
    "bytes": 308443,
    "sha256": "3f5e71cd84dc9c2377e8cbd1ccda553c164a0bea4cacaa7c8dfe7eb892d352c3",
    "gitBlobSha": "fcf74851e7a2a795ba4928ee989226a868e79f98"
  },
  "data/layers/lacity_adt.pmtiles": {
    "bytes": 1257457,
    "sha256": "dec5067e5fee1744a32aa39cccf9fe6498ea0a3fc55230c03a8b308dcd876bfd",
    "gitBlobSha": "b2bb975cd08c6f601db031ca13e1058b609b01e1"
  },
  "data/layers/lacity_speeds.pmtiles": {
    "bytes": 80571,
    "sha256": "fb7919779ad2aada700b60b019d92c6e1601bcf75be064a23f9ea3a5a0ab85da",
    "gitBlobSha": "558c56e326580e8e0902f4fa4e66e507e1e80088"
  },
  "data/layers/lacity_tmc.pmtiles": {
    "bytes": 1000894,
    "sha256": "91b1798dd1ffe40b58d8a83baa9b91be224cef8731c32d32601bef69d5b93ecf",
    "gitBlobSha": "4042e8c72cfb42cf11f04e947eb3bb076242d324"
  },
  "data/layers/lacounty_adt.pmtiles": {
    "bytes": 1055108,
    "sha256": "b1b1d747b94b3664d2d3ebc608049bd75b4b108bee66e629b3756c7a68961520",
    "gitBlobSha": "5b3706be42a31a6051b18a2eedbcdd123f151453"
  },
  "data/layers/ladot_meters.pmtiles": {
    "bytes": 2721322,
    "sha256": "3a707214143a88769550340e2318f7de31bba1a7aa4df4f77760e71b53adc69b",
    "gitBlobSha": "1a17a2a6b723f7688ac9d58179726f16c59d24d9"
  },
  "data/layers/ladot_signals.pmtiles": {
    "bytes": 2552010,
    "sha256": "0994b89b2f9f4e4acc74b3e8b18421e9d29b60c82dd585d5d4cca288f7bd5221",
    "gitBlobSha": "5733ff6ef0c2c6567ef3a46dd77cf242f5b411d2"
  },
  "data/layers/ladot_stop_yield.pmtiles": {
    "bytes": 9315798,
    "sha256": "a82604ca9c40b7bcca0c6e94cf9e23858d74917ad4c519f13bfe95a7bfe22fc3",
    "gitBlobSha": "1799ecf3cac679fdbf06be07f2b2568538ad0d05"
  },
  "data/layers/ladot_walkbike.pmtiles": {
    "bytes": 204769,
    "sha256": "d25c89cb1ad208a96333a4139a2f94693a5cf2cc91d77f6ade1cccb97dc9bb5d",
    "gitBlobSha": "49f9f318e1effc24a8cbbc4c65e12032ec9f9952"
  },
  "data/layers/osm_control.pmtiles": {
    "bytes": 19652093,
    "sha256": "e64ebb97982a9d159dd35cfed2f8cfd2be53503f53b7c4a22128acd2dc85bea7",
    "gitBlobSha": "b8533898f490577f3d40f73045d31673d6b783bd"
  },
  "data/layers/pasadena_meter_districts.pmtiles": {
    "bytes": 30553,
    "sha256": "a43c15bd47e1db073c6af04834224fe57e3fa87226baa238046e5593181e6c83",
    "gitBlobSha": "92b619e895266a61ad9c437dc1b97917e6c324c9"
  },
  "data/layers/pasadena_meters.pmtiles": {
    "bytes": 72928,
    "sha256": "bd7c0c4a814fcd47e479b900aebf7342d9a91a3d710dcbb2dc7edb09020f9e7b",
    "gitBlobSha": "2f5bdea870078ecc987d29c351837264f573739e"
  },
  "data/layers/sandiego_city_adt.pmtiles": {
    "bytes": 684696,
    "sha256": "4f150eb27bb5aa8ff8002ce91bca5f240014ac7ad4da8dc432d576ed43e9a73e",
    "gitBlobSha": "f50f750914d27c3ac7e7ec5b493006c31abe63b8"
  },
  "data/layers/smgov_meters.pmtiles": {
    "bytes": 374445,
    "sha256": "f8b95936e09fb9003e32a53a0ddbfc95a7028ae3b4296a9c4d8ceef5aa0f081b",
    "gitBlobSha": "e125e567d92c7adfc6e6e303d892b6a65d72e5a2"
  },
  "data/layers/smgov_preferential.pmtiles": {
    "bytes": 534639,
    "sha256": "6b02ecfc5b1ed70403d04003e29d3441ab39929a7ef7a1b9b6f1026d9fb06630",
    "gitBlobSha": "2d5ff2d947c4a3b01843e995605c5cf280823687"
  },
  "data/layers/socal_caltrans_aadt.pmtiles": {
    "bytes": 2688827,
    "sha256": "0eb5206929b7fd29d9ccf3c72152e362e9d07fda5afb782d12177fc0f5e65250",
    "gitBlobSha": "8357e9ab54344fc4b413e892e663e9e0bae64cbb"
  },
  "data/layers/socal_caltrans_ramp_adt.pmtiles": {
    "bytes": 1617418,
    "sha256": "5a863b6064ef23191e726e4c2189961aaa4161c591e5dd999cc04868df57afd8",
    "gitBlobSha": "d460b83805b2665491e9e59e744047a1888c1f3b"
  },
  "data/layers/socal_caltrans_truck_aadt.pmtiles": {
    "bytes": 1182873,
    "sha256": "3066c51039b7863a71a31a77546a8a1a8ffb75a0a77886ee71c6436ed77cda2f",
    "gitBlobSha": "0f4b5b59910cb598610611ee13eb395b234d0d35"
  },
  "data/layers/socal_report_adt.pmtiles": {
    "bytes": 481912,
    "sha256": "f047db61d38bcfe2d885c66abd260503c53bf41310ddf97e7121a3e212deacfd",
    "gitBlobSha": "f1ec787b75767e99e25e9a3d107559503b35d19a"
  },
  "data/layers/socal_report_speeds_85th.pmtiles": {
    "bytes": 688043,
    "sha256": "f87d9e2bca6a5b0e71492cc5d0faf66ba3dcc1c883d9cc49b2cc587aa0093874",
    "gitBlobSha": "7403cc50732817ef142c743c0c957aeb66462a20"
  },
  "data/layers/speed_surveys.pmtiles": {
    "bytes": 80131,
    "sha256": "1e3381d325fbb6434dd402988361a503ab085616386fdc1f76c281da212165d5",
    "gitBlobSha": "a07acf0ebe15edf658ea5c01fc7fb23b7e4ce7cd"
  },
  "data/layers/sweeping_county.pmtiles": {
    "bytes": 7285613,
    "sha256": "7ec677e28b464d837da3197b3b7beee8b9e625dc71bd1fc5c83dd8d9d84c8359",
    "gitBlobSha": "982f05d0de0d262d2a9a56f87210c7e7515fb185"
  },
  "data/layers/sweeping_la.pmtiles": {
    "bytes": 4409986,
    "sha256": "2372f5a36f4dd11fbf9906878de865b7bef062977ffba73a9256908ab29a1d97",
    "gitBlobSha": "89bc6f250badf606da032af4ca79bcd037538f0a"
  },
  "data/layers/sweeping_longbeach.pmtiles": {
    "bytes": 573880,
    "sha256": "6b551f85a10ae8c8b8dd4341a71bfecd2cb1349643c9927a9604f6e84ea25206",
    "gitBlobSha": "29e03dc1d03066e92cc7df2a349b0d4624fe8f8a"
  },
  "data/layers/transit_routes.pmtiles": {
    "bytes": 12620661,
    "sha256": "48d0b5c16a3bc72b26baf1756ea939766550aa2cfe935cb334736ca966298d3d",
    "gitBlobSha": "61f394b5634b2ec89486180b1c1a4e13cc19e305"
  },
  "data/layers/transit_stops.pmtiles": {
    "bytes": 9268412,
    "sha256": "69d6b9a003b2483999f78e15422e8368f5b34aa321d09ba2469ad566ceb268f5",
    "gitBlobSha": "93fe696663b28149f64eefba7629758522c81750"
  }
};

export function resolveExportArchive(tileSpec) {
  const url = new URL(tileSpec.url);
  const unchanged = {url:url.href};
  if (!url.href.startsWith(PAGE_ROOT) || url.search || url.hash) return unchanged;
  const path = url.href.slice(PAGE_ROOT.length), record = RECORDS[path];
  if (!record || tileSpec.sha256 !== record.sha256 || tileSpec.bytes !== record.bytes) return unchanged;
  return {url:RAW_ROOT + path, originalUrl:url.href,
    snapshot:{date:'2026-12-05',commit:MAP_SNAPSHOT_COMMIT,sha256:record.sha256,gitBlobSha:record.gitBlobSha,bytes:record.bytes,
      ...(tileSpec.catalogSha256?{catalogSha256:tileSpec.catalogSha256}:{})}};
}

function canonicalMetadata(value) {
  if(Array.isArray(value))return '['+value.map(canonicalMetadata).join(',')+']';
  if(value!==null&&typeof value==='object')return '{'+Object.keys(value).sort().map(key=>JSON.stringify(key)+':'+canonicalMetadata(value[key])).join(',')+'}';
  return JSON.stringify(value);
}

export async function recognizeStreetCatalog(index) {
  if(!index||typeof index!=='object'||Array.isArray(index)||!globalThis.crypto?.subtle)return null;
  try{
    const bytes=new TextEncoder().encode(canonicalMetadata(index));
    const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),n=>n.toString(16).padStart(2,'0')).join('');
    return hash===STREET_CATALOG_SHA256?STREET_CATALOG_EDITION:null;
  }catch{return null;}
}

export function snapshotStreetTile(tileSpec,edition) {
  if(edition!==STREET_CATALOG_EDITION)return tileSpec;
  const url=new URL(tileSpec.url);
  if(!url.href.startsWith(PAGE_ROOT+'data/layers/')||url.search||url.hash)return tileSpec;
  const record=RECORDS[url.href.slice(PAGE_ROOT.length)];
  if(!record)return tileSpec;
  return {...tileSpec,sha256:record.sha256,bytes:record.bytes,catalogSha256:STREET_CATALOG_SHA256};
}
