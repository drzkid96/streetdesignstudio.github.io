"""Reproduce the four reviewed SHS pages and their three published sign records.

Usage: python pipeline/repair_shs_duplicates.py VERIFIED_RELEASES_1_4.pdf
Only these source pages, records, artwork, chart cards and lookup entries change.
Public runtime indexes/previews are derived separately during preparation.
"""
from copy import deepcopy
from html import escape
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

import pymupdf
from shs_bookmarks import REVIEWED_SHA256, code_pages, source_digest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = 'https://mutcd.fhwa.dot.gov/kno-shs_2024-release-status/pdf/2024_SHS_Releases_1-4-Regulatory_Warning_TTC_School_Signs.pdf'
PAGES = {'R3-12':[122], 'R3-12e':[127], 'R6-1':[241,242]}
LEGENDS = {'R3-12':'HOV 2+ LANE AHEAD', 'R3-12e':'LEFT LANE · HOV 2+ ONLY · 1/2 MILE', 'R6-1':'ONE WAY'}


def load(path):
    return json.loads((ROOT/path).read_text())


def save(path, value):
    (ROOT/path).write_text(json.dumps(value, indent=1))


def dimensions(page):
    rows = []
    for table in sorted(page.find_tables().tables, key=lambda item:item.bbox[1]):
        words = page.get_text('words', clip=pymupdf.Rect(table.bbox)+(-2,-2,2,2))
        bands = {}
        for word in words:
            bands.setdefault(round(word[1]/4),[]).append(word)
        for y in sorted(bands):
            cells, last = [], None
            for word in sorted(bands[y], key=lambda item:item[0]):
                if last is not None and word[0]-last[2] < 1.2:
                    cells[-1] += word[4]
                else:
                    cells.append(word[4])
                last = word
            rows.append(cells)
    return rows


def mentions(code):
    pattern = re.compile(r'(?<![A-Za-z0-9-])'+re.escape(code)+r'(?![A-Za-z0-9-])')
    result = []
    for manual,label in [('ca-mutcd','CA MUTCD 2026'),('mutcd','MUTCD 11E R1')]:
        sections = {(s['chapter'].lower(),s['anchor']):s for s in load(f'data/{manual}/sections.json')}
        for path in sorted((ROOT/'src/content/docs'/manual).glob('*.md')):
            parts = re.split(r'<span id="([a-z0-9]+)" class="anchor"></span>',path.read_text())
            for index in range(1,len(parts),2):
                section = sections.get((path.stem,parts[index]))
                if section and pattern.search(re.sub('<[^>]+>',' ',parts[index+1])):
                    result.append(dict(manual=label,num=section['num'],title=section['title'],url=section['url']))
    return result


def dimension_table(rows):
    if not rows:
        return ''
    blocks, current = [], []
    for row in rows:
        if current and all(re.fullmatch('[A-Z]{1,2}',cell or '') for cell in row):
            blocks.append(current)
            current = []
        current.append(row)
    if current:
        blocks.append(current)
    output = []
    for block in blocks:
        header = ''.join('<th>'+escape(str(cell))+'</th>' for cell in block[0])
        body = ''.join('<tr>'+''.join('<td>'+escape(str(cell))+'</td>' for cell in row)+'</tr>' for row in block[1:])
        output.append('<table class="dims"><thead><tr>'+header+'</tr></thead><tbody>'+body+'</tbody></table>')
    return '\n'.join(output)


def page_body(rec, sheets):
    existing = ROOT/'src/content/docs/signs'/(rec['slug']+'.md')
    tail = ''
    if existing.exists():
        match = re.search(r'\n<!-- (?:rel-sign|ladot) -->',existing.read_text())
        if match:
            tail = existing.read_text()[match.start():]
    art = []
    for index,sheet in enumerate(sheets):
        printed = sheet.get('printed_code') or rec['code']
        anchor = printed.lower()
        extra = ' class="sheet"' if index else ''
        art.append(f'<span id="{anchor}"></span><img{extra} src="{sheet["svg"]}" alt="{escape(printed)} · {escape(LEGENDS[rec["code"]])}">')
        if len(sheets)>1:
            hand = 'Right arrow' if printed.endswith('R') else 'Left arrow'
            art.append(f'<p>{escape(printed)} · {hand}</p>')
    source_links = ' · '.join(f'<a href="{SOURCE}#page={s["pdf_page"]}">Sheet {escape(s["page_label"])} (PDF page {s["pdf_page"]})</a>' for s in sheets)
    ca = load('data/signs/ca_sizes.json').get(rec['code'])
    if ca:
        sizes = dimension_table([list(ca['cols']),list(ca['cols'].values())])
        sizes += f'<p class="note">From CA MUTCD 2026 {escape(ca["table"])}. Sizes in inches, width × height.</p>'
    else:
        sizes = '<p>See the linked official layout and governing MUTCD sections for required sizes.</p>'
    governing = ''.join(f'<li><a href="{m["url"]}">{escape(m["manual"])} &sect;{escape(m["num"])}</a> {escape(m["title"])}</li>' for m in rec['mentions'])
    return f'''---
title: {json.dumps(rec['code']+' '+rec['descriptor'])}
description: {json.dumps(rec['code']+' '+rec['name']+'. '+LEGENDS[rec['code']]+'. Official artwork, sizes and governing MUTCD sections.')}
tableOfContents: false
---

<div class="sdetail">
<div class="sdetail-img">{''.join(art)}</div>
<div class="sdetail-info">
<p class="scode-big">{escape(rec['code'])}</p>
<p><span class="badge ca-same">Used in CA MUTCD 2026</span></p>
<dl>
<dt>Descriptor</dt><dd>{escape(rec['descriptor'])}</dd>
<dt>Legend</dt><dd>{escape(LEGENDS[rec['code']])}</dd>
<dt>Type</dt><dd><a href="/signs/#regulatory">Regulatory Signs</a></dd>
<dt>Series</dt><dd><a href="/signs/#series-{rec['series'].lower()}">{escape(rec['series'])} &middot; {escape(rec['series_name'])}</a></dd>
<dt>Colors</dt><dd>{escape(rec['colors'].split(rec['code'])[0].strip())}</dd>
<dt>Source</dt><dd>FHWA SHS 2024, Releases 1-4 · {source_links}</dd>
<dt>On the map</dt><dd><a href="/map/?code={rec['code']}">LA County street map</a></dd>
</dl>
</div>
</div>

## Required sizes in California

{sizes}

## Sizes and layout dimensions (inches)

{dimension_table(rec['dims'])}

## Governing sections

<ul class="ments">{governing}</ul>
{tail}'''


def card(rec):
    names = ' '.join([rec['descriptor'],*rec['keywords']]).lower()
    return (f'<a class="scard" href="/signs/{rec["slug"]}/" data-code="{rec["code"]}" '
            f'data-name="{escape(names,quote=True)}" data-cat="regulatory" data-ca="{rec["ca_status"]}">'
            f'<span class="simg"><img loading="lazy" src="{rec["svg"]}" alt="{escape(rec["code"])} {escape(rec["name"])}"></span>'
            f'<span class="scode">{rec["code"]}</span><span class="sname">{escape(rec["descriptor"])}</span></a>')


def repair(pdf):
    digest = source_digest(pdf)
    if digest != REVIEWED_SHA256:
        raise ValueError('Unexpected SHS edition; reviewed duplicate repair requires the pinned PDF')
    with pymupdf.open(pdf) as source:
        code_pages(source,digest)
    subprocess.run([sys.executable,str(ROOT/'pipeline/extract_shs.py'),str(pdf),str(ROOT),
                    'FHWA SHS 2024, Releases 1-4','--pages','122,127,241,242'],check=True)
    raw = {row['pdf_page']:row for row in load('data/signs/shs.json') if row.get('source')=='FHWA SHS 2024, Releases 1-4'}
    records = load('data/signs/signs.json')
    prior = {row['code']:deepcopy(row) for row in records}
    restored = {}
    with pymupdf.open(pdf) as source:
        for code,pages in PAGES.items():
            sheets = [raw[p] for p in pages]
            base = prior.get(code,prior['R3-12'] if code=='R3-12e' else {})
            rec = {**base,**sheets[0], 'code':code,'slug':code.lower(),
                   'sheets':[sheet['svg'] for sheet in sheets[1:]],'pdf_pages':pages,
                   'sheet_codes':[sheet.get('printed_code') or code for sheet in sheets],
                   'sheet_page_labels':[sheet['page_label'] for sheet in sheets],
                   'sourceUrl':SOURCE+'#page='+str(pages[0]),'faceLegend':LEGENDS[code]}
            rec['name'] = 'One way' if code=='R6-1' else sheets[0]['name']
            rec['category'] = 'Regulatory Signs'
            rec['descriptor'] = rec['name']+' regulatory sign'
            rec['dims'] = dimensions(source[pages[0]-1])
            rec['mentions'] = prior[code]['mentions'] if code in prior else mentions(code)
            rec['keywords'] = list(dict.fromkeys([code.lower(),rec['name'].lower(),LEGENDS[code].lower(),
                *[key.lower() for key in rec['sheet_codes']], 'regulatory sign',rec['series_name'].lower(),'white','black']))
            restored[code] = rec
            (ROOT/'src/content/docs/signs'/(rec['slug']+'.md')).write_text(page_body(rec,sheets))
    result = []
    for rec in records:
        result.append(restored.get(rec['code'],rec))
        if rec['code']=='R3-12' and 'R3-12e' not in prior:
            result.append(restored['R3-12e'])
    save('data/signs/signs.json',result)
    chart_path = ROOT/'src/content/docs/signs/index.md'
    chart = chart_path.read_text()
    for code,rec in restored.items():
        pattern = re.compile(r'<a class="scard"[^>]*\bdata-code="'+re.escape(code)+r'"[^>]*>.*?</a>',re.S)
        if pattern.search(chart):
            chart = pattern.sub(lambda _:card(rec),chart,count=1)
        elif code=='R3-12e':
            anchor = re.search(r'<a class="scard"[^>]*\bdata-code="R3-12f"',chart)
            if not anchor:
                raise ValueError('R3 chart insertion anchor is missing')
            chart = chart[:anchor.start()]+card(rec)+chart[anchor.start():]
        else:
            raise ValueError('Reviewed sign chart card missing: '+code)
    chart = re.sub(r'\b\d+ signs; ',str(len(result))+' signs; ',chart,count=1)
    regulatory_count = sum(row['category']=='Regulatory Signs' for row in result)
    chart = re.sub(r'(<h2 id="regulatory"[^>]*>.*?<span class="count">)\d+',lambda m:m[1]+str(regulatory_count),chart,count=1)
    chart_path.write_text(chart)
    lookup = load('data/catalog/lookup.json')
    for code,rec in restored.items():
        url = '/signs/'+rec['slug']+'/'
        key = code.upper()
        lookup[key] = [['Sign '+code+' '+rec['descriptor'],url]]+[pair for pair in lookup.get(key,[]) if pair[1]!=url]
    for code,hand in [('R6-1R','right'),('R6-1L','left')]:
        pair = ['Sign '+code+' One way · '+hand+' arrow','/signs/r6-1/#'+code.lower()]
        lookup[code] = [pair]+[old for old in lookup.get(code,[]) if old[1]!=pair[1]]
    (ROOT/'data/catalog/lookup.json').write_text(json.dumps(lookup))
    print('Restored',', '.join(restored),'·',len(raw),'raw SHS pages ·',len(result),'merged sign records')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pdf',type=Path)
    repair(parser.parse_args().pdf)
