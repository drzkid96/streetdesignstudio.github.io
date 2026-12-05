"""Prepare the native street map and its source catalog.

Sign inventory display is deferred. Its source archive and preparation function
are retained for a later integration, but are not loaded into the active site.
"""
import hashlib
import json
from html import escape
from pathlib import Path
import shutil
import zipfile

from current_catalog import BASE
REFERENCE = Path('data/reference/map')
PUBLIC = Path('public/data')
PRODUCER = 'https://streetdesignstudio.github.io/streetdesign-map-data/'


def read(path):
    return json.loads(Path(path).read_text())


def link(url, label):
    return '<a href="' + escape(str(url), quote=True) + '">' + escape(str(label)) + '</a>'


def active_street_layers(snapshot):
    """The display policy defers sign layers without changing the source archive."""
    policy = read(Path('public/js/map/display-policy.json'))
    deferred = set(policy['sign_inventory']['deferred_layer_ids'])
    return [layer for layer in snapshot['registry']['layers'] if layer['id'] not in deferred]


def prepare(root, lookup):
    vendor = Path('public/vendor/map')
    vendor.mkdir(parents=True, exist_ok=True)
    for package, source, name in [
        ('maplibre-gl', 'dist/maplibre-gl.js', 'maplibre-gl.js'),
        ('maplibre-gl', 'dist/maplibre-gl.css', 'maplibre-gl.css'),
        ('maplibre-gl', 'LICENSE.txt', 'maplibre-LICENSE.txt'),
        ('pmtiles', 'dist/pmtiles.js', 'pmtiles.js'),
    ]:
        src = Path('node_modules') / package / source
        if not src.exists() and package == 'maplibre-gl':
            src = Path('node_modules') / package / 'dist' / source
        shutil.copyfile(src, vendor / name)
    shutil.copyfile(REFERENCE / 'pmtiles-LICENSE.txt', vendor / 'pmtiles-LICENSE.txt')
    PUBLIC.mkdir(parents=True, exist_ok=True)
    for source, name in [
        ('engineering-downloads-20261130.json', 'engineering-downloads.json'),
        ('engineering-layers-20261130.json', 'engineering-layers.json'),
        ('street-layer-snapshot-20261205.json', 'street-layer-snapshot.json'),
        ('basemap-layers-20261130.json', 'basemap-layers.json'),
    ]:
        shutil.copyfile(REFERENCE / source, PUBLIC / name)
    snapshot = read(PUBLIC / 'street-layer-snapshot.json')
    for row in active_street_layers(snapshot):
        lookup.setdefault(row['title'], []).append([row['title']+' · map layer', BASE+'/map/?l='+row['id']])
    for row in read(PUBLIC / 'basemap-layers.json')['layers']:
        lookup.setdefault(row['name'], []).append([row['name']+' · reference geometry', BASE+'/map/?r='+row['id']])
    for term in ('street map', 'traffic counts map', 'curb basemap', 'countywide basemap'):
        lookup[term] = [['Street map · geometry, street data and standards', BASE+'/map/']]


def prepare_sign_inventory_reference(root, lookup):
    """Preserved for a future sign inventory integration; not called by the build."""
    from regional_reader import write
    manifest = read(REFERENCE / 'sign-map-icons-20261130.json')
    archive = REFERENCE / manifest['archive']
    with archive.open('rb') as f:
        assert hashlib.file_digest(f, 'sha256').hexdigest() == manifest['sha256'], 'Sign-art archive hash mismatch'
    dest = Path('public') / manifest['path']
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            assert Path(name).name == name and name.endswith(('.png', '.json')), 'Unexpected sign-art member'
            output = dest / name
            data = z.read(name)
            if output.exists():
                assert output.read_bytes() == data, 'Immutable sign-art snapshot conflict: ' + name
            else:
                output.write_bytes(data)
    # Existing generated sign pages and all future generation lead into the same map.
    for path in (root / 'signs').rglob('*.md'):
        old = path.read_text()
        new = old.replace('https://drzkid96.github.io/fp-sign-inventory/?code=', BASE + '/map/?code=')
        if new != old:
            path.write_text(new)
    supplement = read(dest / 'extra.json')
    rows = [
        'Additional published and archival faces used to interpret agency inventories. '
        'Each face retains its source edition; an archived face does not establish current approval.',
        'Use the '+link(BASE+'/signs/', 'sign library')+' for current indexed sign standards and CAD.',
        '<div class="mapped-sign-faces">',
    ]
    for key, value in sorted(supplement.items()):
        rows.append('<section id="'+escape(key, quote=True)+'"><h2>'+escape(value['code'])+'</h2>'
                    '<img loading="lazy" width="96" height="96" style="object-fit:contain" src="'+BASE+'/'+manifest['path']+'/'+key+'.png" alt="'+escape(value['name'],quote=True)+'">'
                    '<p>'+escape(value['name'])+'</p><p>'+escape(value.get('source','Published source'))+'</p>'
                    +link(BASE+'/map/?code='+value['code'], 'Find inventory records')+'</section>')
        lookup.setdefault(value['code'], []).append([value['name']+' · inventory face', BASE+'/signs/mapped-faces/#'+key])
    rows.append('</div>')
    write(root, 'signs/mapped-faces', 'Mapped sign faces', '\n\n'.join(rows))


def engineering_download_catalog(archive):
    """Expose current verified products while retaining the complete archive ledger."""
    files = {item['name']: item for item in archive['files']}
    stamp = archive['snapshot']

    def current(name):
        # Prefer the corrected v2 package where it exists; never hide or rewrite
        # earlier files in the source inventory. The ramp POINT kit remains v1.
        choices = [name[:-4] + '_v2.zip', name] if name.endswith('.zip') else [name]
        for candidate in choices:
            if candidate in files:
                return files[candidate]
        raise ValueError('Verified engineering download is missing: ' + name)

    cad = [(label, current(f'la_{slug}_cad_epsg2229_{stamp}.zip')) for label, slug in [
        ('Curb faces', 'curb_faces'),
        ('Back of sidewalk', 'back_of_sidewalk'),
        ('Driveway symbols', 'driveway_symbols'),
        ('Parkway boundaries', 'parkway_boundaries'),
        ('Alley sidewalk boundaries', 'alley_sidewalk_boundaries'),
        ('Pavement boundaries', 'pavement_boundaries'),
        ('County street centerlines', 'county_street_centerlines'),
        ('OSM mapped kerbs', 'osm_kerbs'),
        ('Pasadena curb markings', 'pasadena_curb_markings'),
        ('Access-ramp inventory points', 'access_ramp_inventory'),
    ]]
    support = [(label, current(name)) for label, name in [
        ('QA and source documentation', f'LA_BASEMAP_README_QA_{stamp}.zip'),
        ('CAD and shapefile export toolkit', f'cad_shp_export_toolkit_{stamp}.zip'),
        ('Integration tools', f'LA_BASEMAP_INTEGRATION_TOOLS_{stamp}_v1.zip'),
        ('Transport restore instructions', 'TRANSPORT_README_v2.txt'),
        ('Delivery file ledger', f'DELIVERY_FILE_LEDGER_{stamp}_v012.json'),
    ]]

    def table(identifier, caption, entries):
        rows = ['<div class="table-wrapper"><table id="'+identifier+'"><caption>'+escape(caption)+'</caption>'
                '<thead><tr><th scope="col">Package</th><th scope="col">Download</th><th scope="col">Size</th></tr></thead><tbody>']
        for label, item in entries:
            size = item['bytes']
            size_text = f'{size / 1048576:.2f} MiB' if size >= 1048576 else f'{size / 1024:.1f} KiB'
            rows.append('<tr><td>'+escape(label)+'</td><td>'+link(item['url'], item['name'])+'</td>'
                        '<td>'+size_text+'</td></tr>')
        return ''.join(rows)+'</tbody></table></div>'

    return '\n\n'.join([
        '### Current CAD packages',
        'These links select the current v2 bundles where available. The access-ramp package is the separately verified POINT export; '
        'its inventory includes records that report no ramp. Earlier versions, original source snapshots and all checksums remain in the '
        +link(BASE+'/data/engineering-downloads.json', 'complete file manifest')+'.',
        table('engineering-cad-downloads', 'Current CAD packages · EPSG:2229, US survey feet', cad),
        '### QA, source records and tools',
        table('engineering-support-downloads', 'Documentation and tools for the engineering archive', support),
    ])


def data_catalog():
    snapshot = read(REFERENCE / 'street-layer-snapshot-20261205.json')
    archive = read(REFERENCE / 'engineering-downloads-20261130.json')
    engineering = read(REFERENCE / 'engineering-layers-20261130.json')
    web = read(REFERENCE / 'basemap-layers-20261130.json')['layers']
    active = active_street_layers(snapshot)
    archived_count = len(snapshot['registry']['layers'])
    publication = snapshot.get('publication', {})
    combined = publication.get('combined', {})
    if combined.get('status') in ('complete', 'complete_with_retained') and combined.get('url'):
        combined_text = link(combined['url'], 'Combined GeoPackage · EPSG:2229') + ' — ' + \
            str(combined['layer_count']) + ' layers, ' + format(combined['count'], ',') + \
            ' records. Verified 30 November 2026; original source dates retained. ' + \
            link(publication['report_url'], 'Completeness report')
    else:
        combined_text = 'Use individual verified layer downloads until a complete combined snapshot is published.'
    rows = [
        'One map combines mapped reference geometry, street inventories, measured traffic data and municipal standards. '
        'The source date describes the observation or inventory; a retrieval date describes when a copy was obtained.',
        link(BASE+'/map/', 'Open the street map')+' · '+link(BASE+'/map/concept/', 'Export a concept sketch')+' · '+link(BASE+'/cad/base-map/', 'Existing-conditions CAD kit'),
        '## Street data',
        str(len(active))+' street-data sources are available in the active map. The published source archive retains all '
        +str(archived_count)+' sources, including the deferred sign and mixed traffic-control layers. '
        'Those deferred records remain available in the complete archive and are not displayed on the map.',
        'The street-data tiles are public. Full layer exports and the combined GeoPackage in the project GitHub release require repository access.',
        '<p id="street-catalog-status" role="status">Saved inventory: 30 November 2026. Checking published updates…</p>',
        '<p>Measurements are limited to 2021 onward. Inventories retain the publisher’s update or retrieval date. '
        'Transit feeds are retrieved schedules; their published service periods can already have ended. '
        'An unsuccessful refresh retains the last verified layer with its original date.</p>',
        '<div class="table-wrapper"><table id="street-data-catalog"><thead><tr><th>Layer</th><th>Records</th><th>Source / state</th><th>Downloads</th></tr></thead><tbody>',
    ]
    for layer in active:
        item = snapshot['index'].get(layer['id'], {})
        downloads = ' · '.join(link(url, name) for name, url in item.get('files', {}).items())
        source = layer['source']
        source_url = source['url'] if source['url'].startswith('http') else PRODUCER + source['url']
        state = 'Retained after failed refresh' if item.get('error') else 'Saved source snapshot'
        source_date = item.get('as_of') or ', '.join(sorted(item.get('years', {}))) or 'Unreported'
        date_note = ' · '+item['as_of_note'] if item.get('as_of_note') else ''
        processing = '<br>Processed '+escape(item['built']) if item.get('built') else ''
        rows.append('<tr id="'+layer['id']+'"><td>'+link(BASE+'/map/?l='+layer['id'],layer['title'])+'</td>'
                    '<td>'+format(item.get('count',0),',')+'</td><td>'+link(source_url,source['name'])+'<br>Source date: '
                    +escape(source_date+date_note)+processing+'<br>'+state+'</td><td>'+downloads+'</td></tr>')
    rows += ['</tbody></table></div>',
        '<p id="combined-download-status">'+combined_text+'</p>',
        '## LA basemap geometry and engineering downloads',
        'The 30 November 2026 package combines available source coverage across Los Angeles County. '
        'Detailed curb, sidewalk and driveway coverage is principally the City of Los Angeles: '
        '2014 imagery digitized in 2017, with no maintained countywide physical-curb inventory established. '
        'Culver City / West LA pavement data, County roads, Pasadena curb markings, OSM and NOAA tile indexes add context.',
        link('https://services5.arcgis.com/7nsPwEMP38bSkCjy/arcgis/rest/services/Sidewalks_Mapped_Areas/FeatureServer','LA BOE source and vintage')+' · '+
        link(archive['archive'],'Engineering archive (Drive)')+' · '+link(BASE+'/data/engineering-downloads.json','File manifest and checksums'),
        'The archive contains 10 current CAD DXF packages, 29 logical shapefile packages and one 35-layer GeoPackage '
        'in EPSG:2229, US survey feet. Drive permissions apply to the project archive. '
        'Large ZIPs are split into numbered transport parts; the included restore tool verifies their checksums. '
        'The web tiles are display geometry. Use the original CAD/SHP for drafting and the GeoPackage for analysis.',
        'The web subset has '+str(len({name for layer in web for name in layer['sourceLayers']}))+' logical source layers in '
        +str(len(web))+' display themes and '+str(sum(len(layer['tiles']) for layer in web))+' PMTiles archives. '
        'These counts describe the display subset, separately from the 35-layer GIS master. The two driveway geometry roles share one display theme.',
        'Joined curb and back-of-sidewalk lines preserve the source within documented tolerances. '
        'Accepted arcs have bounded fit and tangent error; driveway X symbols represent simple footprints or flagged oriented-box approximations. '
        'Review fragments and complex driveways remain separate. Topology checks do not establish survey accuracy or new field conditions.',
        engineering_download_catalog(archive),
        '### GIS master layers',
        '| Dataset | Geometry | Rows | Role / source |', '|---|---|---:|---|',
    ]
    for layer in engineering['layers']:
        rows.append('| '+escape(layer['layer'])+' | '+escape(layer['geometry_type'])+' | '+format(layer['features'],',')+' | '+escape(layer['stage']+' · '+layer['source'])+' |')
    rows += ['', 'The 5,787,745 master rows include source, derived and QA records; they are not distinct physical assets. '
        'Coverage-grid counts indicate source presence, not a percentage of real assets mapped. NOAA indexes link to source tiles; the full LiDAR/DEM collections are not bundled.',
        '<script type="module" src="'+BASE+'/js/map/catalog.js"></script>',
        '## Regional municipal atlas',
    ]
    body = ''
    previous = ''
    for row in rows:
        separator = '\n' if row.startswith('|') and previous.startswith('|') else '\n\n'
        body += (separator if body else '') + row
        previous = row
    return body
