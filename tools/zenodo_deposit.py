"""Give a released protocol or guide its own citable DOI on Zenodo (one Zenodo record per protocol; one version per release).

Two steps, run from the repository root. Nothing is ever published by this script: you check the record on Zenodo and press
Publish yourself.

  1. python tools/zenodo_deposit.py reserve protocols/molb/EnGeL-MOLB-MB.qmd
       Creates the Zenodo draft (or a new version of the protocol's existing record), reserves its DOI and writes it
       into the YAML header: protocol-doi (this version), concept-doi (all versions, always the latest) and zenodo-id.
  2. quarto render protocols/molb/EnGeL-MOLB-MB.qmd           (the PDF now carries the DOI)
     python tools/zenodo_deposit.py upload protocols/molb/EnGeL-MOLB-MB.qmd
       Uploads the PDF, the bench sheet (if rendered) and the .qmd source, refreshes the metadata, and prints the link
       of the draft. Check it on Zenodo, press Publish, then commit, open the pull request and run Publish for the site.

  python tools/zenodo_deposit.py status protocols/molb/EnGeL-MOLB-MB.qmd     shows what Zenodo holds for the protocol

Test first with --sandbox (sandbox.zenodo.org: test DOIs, nothing permanent; no community). In sandbox mode the .qmd is NOT changed;
the test record ids are kept in tools/.zenodo_sandbox.json (not committed).

Access token: create it yourself on Zenodo (Account → Applications → Personal access tokens; scopes deposit:write and
deposit:actions; a separate token on sandbox.zenodo.org) and put it in an environment variable, never in a file:
  PowerShell:  $env:ZENODO_TOKEN = "..."        (sandbox: $env:ZENODO_SANDBOX_TOKEN)
  bash:        export ZENODO_TOKEN=...

Rules enforced on zenodo.org (not on the sandbox): status released; no [TO CONFIRM] left except the DOI itself; every
author has an ORCID or no-orcid: true. A DOI cannot be deleted once the record is published.
Names: Zenodo needs family name and given names. The last word is taken as the family name; a name with particles
(de, da, van, den, ...) needs `family:` in data/people.yml, or the script stops; `given:` as well sets the name shown on
Zenodo exactly (for example  family: "Santo"  given: "Fernanda"  gives "Santo, Fernanda").
Only the Python standard library and PyYAML are used."""
import argparse, html, json, os, re, sys, urllib.error, urllib.request
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from prerender import read_qmd, resolve_includes, section, ROOT

SITE = 'https://luiscunhamx.github.io/EnGeL-Repository/'
REPO = 'https://github.com/luiscunhamx/EnGeL-Repository'
COMMUNITY = 'engel'
DEFAULT_AFFIL = 'Environmental Genomics Laboratory (EnGeL-UC), Centre for Functional Ecology, University of Coimbra'
HOSTS = {False: ('https://zenodo.org', 'ZENODO_TOKEN', '10.5281'), True: ('https://sandbox.zenodo.org', 'ZENODO_SANDBOX_TOKEN', '10.5072')}
SANDBOX_STATE = os.path.join(ROOT, 'tools', '.zenodo_sandbox.json')
PARTICLES = {'de', 'da', 'das', 'do', 'dos', 'du', 'del', 'della', 'di', 'van', 'von', 'der', 'den', 'ten', 'ter', 'le', 'la', 'y', 'e'}
DOI_RE = re.compile(r'^10\.\d{4,9}/\S+$')


class Stop(Exception):
    """A problem the user has to fix; printed without a traceback."""


# ---------------------------------------------------------------- Zenodo API (legacy deposit API, still served by Zenodo)
class Zenodo:
    def __init__(self, sandbox):
        self.base, var, self.prefix = HOSTS[sandbox]
        self.token = os.environ.get(var, '').strip()
        if not self.token:
            raise Stop(f'no access token: set the environment variable {var} (see the top of this script)')

    def call(self, method, url, data=None, raw=None, ok=(200, 201, 202, 204)):
        if not url.startswith('http'):
            url = self.base + '/api' + url
        headers = {'Authorization': 'Bearer ' + self.token, 'Accept': 'application/json'}
        body = None
        if raw is not None:
            body, headers['Content-Type'] = raw, 'application/octet-stream'
        elif data is not None:
            body, headers['Content-Type'] = json.dumps(data).encode('utf-8'), 'application/json'
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                txt = r.read().decode('utf-8')
                return json.loads(txt) if txt.strip() else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'replace')[:800]
            raise Stop(f'Zenodo answered {e.code} to {method} {url}:\n{detail}')
        except urllib.error.URLError as e:
            raise Stop(f'cannot reach {self.base}: {e.reason}')

    def get(self, dep_id): return self.call('GET', f'/deposit/depositions/{dep_id}')
    def create(self, metadata): return self.call('POST', '/deposit/depositions', {'metadata': metadata})
    def update(self, dep_id, metadata): return self.call('PUT', f'/deposit/depositions/{dep_id}', {'metadata': metadata})

    def new_version(self, dep_id):
        r = self.call('POST', f'/deposit/depositions/{dep_id}/actions/newversion')
        return self.call('GET', r['links']['latest_draft'])

    # Zenodo's current (InvenioRDM) API: the reservation that the "Get a DOI now!" button makes
    def reserve_doi(self, rec_id): return self.call('POST', f'/records/{rec_id}/draft/pids/doi')
    def draft_doi(self, rec_id):
        return ((self.call('GET', f'/records/{rec_id}/draft').get('pids') or {}).get('doi') or {}).get('identifier')

    def files(self, dep_id): return self.call('GET', f'/deposit/depositions/{dep_id}/files')
    def delete_file(self, dep_id, file_id): self.call('DELETE', f'/deposit/depositions/{dep_id}/files/{file_id}')

    def put_file(self, bucket, path):
        with open(path, 'rb') as fh:
            return self.call('PUT', f'{bucket}/{os.path.basename(path)}', raw=fh.read())


# ---------------------------------------------------------------- protocol → Zenodo metadata
def load(path):
    if not os.path.exists(path):
        raise Stop(f'file not found: {path}')
    meta, body = read_qmd(path)
    pid = meta.get('protocol-id') or meta.get('guide-id')
    if not pid:
        raise Stop(f'{path} has no protocol-id or guide-id')
    return meta, body, str(pid)


def people():
    p = os.path.join(ROOT, 'data', 'people.yml')
    return {x['name']: x for x in (yaml.safe_load(open(p, encoding='utf-8')) or []) if isinstance(x, dict) and x.get('name')}


def creator(a, ppl):
    name = a.get('name') if isinstance(a, dict) else str(a)
    rec = ppl.get(name, {})
    words = name.split()
    family, given = rec.get('family'), rec.get('given')
    if not family:
        if any(w.lower() in PARTICLES for w in words[1:-1]):
            raise Stop(f'"{name}": cannot tell the family name; add  family: "..."  to this person in data/people.yml')
        family = words[-1]
    if given is None:                                               # given names = the rest of the name
        if not name.endswith(family):
            raise Stop(f'"{name}": family name "{family}" in data/people.yml is not the end of the name')
        given = name[:-len(family)].strip()
    affil = rec.get('affiliation') or DEFAULT_AFFIL
    affil = re.sub(r'\s*\([^)]*\)\s*$', '', affil).strip() or DEFAULT_AFFIL     # drop notes such as "(not an EnGeL member)"
    c = {'name': f'{family}, {given}' if given else family, 'affiliation': affil}
    orcid = str(a.get('orcid', '') if isinstance(a, dict) else '').strip()
    if orcid:
        c['orcid'] = orcid
    return c


def page_url(path):
    rel = os.path.relpath(os.path.abspath(path), ROOT).replace(os.sep, '/')
    return SITE + re.sub(r'\.qmd$', '.html', rel)


def md_to_html(text):
    """Enough Markdown for a Zenodo description: paragraphs, `code`, **bold**, *italics*, [links](url)."""
    out = []
    for para in re.split(r'\n\s*\n', text.strip()):
        p = html.escape(' '.join(l.strip() for l in para.splitlines()), quote=False)
        p = re.sub(r'`([^`]+)`', r'<code>\1</code>', p)
        p = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', p)
        p = re.sub(r'(?<!\*)\*([^*]+)\*(?!\*)', r'<em>\1</em>', p)
        p = re.sub(r'\[([^\]]+)\]\((https?://[^)]+)\)', r'<a href="\2">\1</a>', p)
        p = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', p)            # internal links: keep the text only
        out.append(f'<p>{p}</p>')
    return '\n'.join(out)


def metadata(path, meta, body, pid, sandbox=False):
    kind = 'guide' if meta.get('guide-id') else 'protocol'
    full = resolve_includes(body, os.path.dirname(path))
    purpose = section(full, 'Purpose and scope').strip()
    if not purpose:                                                 # guides: first paragraph of the text
        purpose = next((b for b in re.split(r'\n\s*\n', full) if b.strip() and not b.lstrip().startswith(('#', ':::', '{{', '|', '!['))), '')
    url = page_url(path)
    desc = md_to_html(purpose) + (
        f'\n<p>EnGeL-UC {kind} {html.escape(pid)}, version {html.escape(str(meta["version"]))}. '
        f'Web version: <a href="{url}">{url}</a>. Part of the EnGeL-UC Lab Protocols handbook of the Environmental Genomics '
        f'Laboratory, Centre for Functional Ecology, University of Coimbra. Text CC BY 4.0; code MIT.</p>')
    ppl = people()
    area = str(meta.get('area', '')).split(' (')[0]
    keywords = ['standard operating protocol' if kind == 'protocol' else 'laboratory handbook', 'EnGeL-UC', pid]
    if area:
        keywords.append(area)
    md = {
        'upload_type': 'publication',
        'publication_type': 'technicalnote',
        'title': f'{meta["title"]} ({pid})',
        'creators': [creator(a, ppl) for a in (meta.get('author') or [])],
        'description': desc,
        'version': str(meta['version']),
        'publication_date': str(meta['date']),
        'language': 'eng',
        'access_right': 'open',
        'license': 'cc-by-4.0',
        'keywords': keywords,
        'related_identifiers': [
            {'identifier': url, 'relation': 'isVariantFormOf', 'resource_type': 'publication-technicalnote', 'scheme': 'url'},
            {'identifier': REPO, 'relation': 'isPartOf', 'scheme': 'url'},
        ],
    }
    if not sandbox:                                                 # the engel community exists on zenodo.org only
        md['communities'] = [{'identifier': COMMUNITY}]
    return md


def release_checks(path, meta, raw):
    problems = []
    if meta.get('status') != 'released':
        problems.append(f'status is "{meta.get("status")}"; only released protocols get a DOI on zenodo.org')
    text = re.sub(r'^(protocol-doi|concept-doi):.*$', '', raw, flags=re.M)
    n = len(re.findall(r'\[TO CONFIRM', text))
    if n:
        problems.append(f'{n} [TO CONFIRM] left (python tools/check.py lists them)')
    for a in meta.get('author') or []:
        if not isinstance(a, dict):
            continue
        if a.get('orcid-to-confirm') or not (a.get('no-orcid') or re.match(r'^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$', str(a.get('orcid', '')))):
            problems.append(f'author without ORCID (or no-orcid: true): {a.get("name")}')
    if problems:
        raise Stop(f'{path} is not ready for a DOI:\n  - ' + '\n  - '.join(problems))


# ---------------------------------------------------------------- where the record ids are kept
def get_ids(meta, pid, sandbox):
    if sandbox:
        st = json.load(open(SANDBOX_STATE, encoding='utf-8')) if os.path.exists(SANDBOX_STATE) else {}
        return st.get(pid, {})
    return {k: meta.get(k) for k in ('zenodo-id', 'protocol-doi', 'concept-doi') if meta.get(k)}


def set_ids(path, pid, sandbox, ids):
    if sandbox:
        st = json.load(open(SANDBOX_STATE, encoding='utf-8')) if os.path.exists(SANDBOX_STATE) else {}
        st[pid] = ids
        json.dump(st, open(SANDBOX_STATE, 'w', encoding='utf-8'), indent=2)
        return
    write_yaml_fields(path, {'protocol-doi': f'"{ids["protocol-doi"]}"', 'concept-doi': f'"{ids["concept-doi"]}"',
                             'zenodo-id': str(ids['zenodo-id'])})


def write_yaml_fields(path, fields):
    """Set fields in the YAML header by editing lines, so the rest of the header keeps its layout."""
    text = open(path, encoding='utf-8').read()
    m = re.match(r'^---\n(.*?)\n---\n', text, re.S)
    lines = m.group(1).split('\n')
    for key, val in fields.items():
        idx = next((i for i, l in enumerate(lines) if re.match(rf'^{re.escape(key)}:', l)), None)
        if idx is not None:
            lines[idx] = f'{key}: {val}'
            continue
        doi_lines = [i for i, l in enumerate(lines) if re.match(r'^(protocol-doi|concept-doi|zenodo-id):', l)]
        anchor = doi_lines[-1] if doi_lines else None
        if anchor is None:
            anchor = next((i for i, l in enumerate(lines) if re.match(r'^license:', l)), None)
        if anchor is None:
            anchor = next(i for i, l in enumerate(lines) if re.match(r'^date:', l))
        lines.insert(anchor + 1, f'{key}: {val}')
    new = '---\n' + '\n'.join(lines) + '\n---\n' + text[m.end():]
    yaml.safe_load('\n'.join(lines))                                # never leave a broken header behind
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(new)


# ---------------------------------------------------------------- commands
def reserved_doi(z, dep):
    """Reserve the draft's DOI (same as "Get a DOI now!" on the upload form) and return it."""
    doi = z.draft_doi(dep['id'])
    if not doi:
        rec = z.reserve_doi(dep['id'])
        doi = ((rec.get('pids') or {}).get('doi') or {}).get('identifier')
    if not doi:
        raise Stop(f'Zenodo did not reserve a DOI for draft {dep["id"]}; reserve it on the upload form ("Get a DOI now!") and run again')
    if not doi.endswith(f'zenodo.{dep["id"]}'):
        raise Stop(f'reserved DOI {doi} does not match draft {dep["id"]}: check the draft on Zenodo before going on')
    return doi, dep


def cmd_reserve(args):
    path = args.file
    meta, body, pid = load(path)
    raw = open(path, encoding='utf-8').read()
    if not args.sandbox:
        release_checks(path, meta, raw)
    z = Zenodo(args.sandbox)
    md = metadata(path, meta, body, pid, args.sandbox)
    ids = get_ids(meta, pid, args.sandbox)

    if ids.get('zenodo-id'):
        dep = z.get(ids['zenodo-id'])
        if not dep.get('submitted'):
            print(f'{pid}: draft {dep["id"]} already exists and is not published yet; reusing it.')
        else:
            if str((dep.get('metadata') or {}).get('version')) == str(meta['version']):
                raise Stop(f'{pid} {meta["version"]} is already published on Zenodo ({ids.get("protocol-doi")}). '
                           'A new DOI needs a new version (bump the version, add the CHANGELOG entry).')
            print(f'{pid}: creating a new version of record {dep["id"]} …')
            dep = z.new_version(dep['id'])
            for f in z.files(dep['id']):                            # Zenodo copies the old files into the new version
                z.delete_file(dep['id'], f['id'])
        dep = z.update(dep['id'], md)
    else:
        print(f'{pid}: creating a new Zenodo record …')
        dep = z.create(md)

    doi, dep = reserved_doi(z, dep)
    concept = f'{doi.split("/")[0]}/zenodo.{dep["conceptrecid"]}'     # same prefix as the reserved DOI (10.5281; sandbox 10.5072)
    ids = {'zenodo-id': dep['id'], 'protocol-doi': doi, 'concept-doi': concept}
    set_ids(path, pid, args.sandbox, ids)
    where = 'tools/.zenodo_sandbox.json (sandbox: the .qmd is not changed)' if args.sandbox else path
    print(f'\nReserved for {pid} {meta["version"]}:\n  this version  {doi}\n  all versions  {concept}\n  draft         '
          f'{dep["links"].get("html", "")}\nWritten to {where}.\n')
    print(f'Next: quarto render {path}   then   python tools/zenodo_deposit.py upload {path}' + (' --sandbox' if args.sandbox else ''))


def outputs(path, pid):
    rel = os.path.relpath(os.path.abspath(path), ROOT)
    pdf = os.path.join(ROOT, '_site', os.path.splitext(rel)[0] + '.pdf')
    bench = os.path.join(ROOT, '_site', 'bench', f'{pid}-bench.pdf')
    return pdf, (bench if os.path.exists(bench) else None)


def cmd_upload(args):
    path = args.file
    meta, body, pid = load(path)
    raw = open(path, encoding='utf-8').read()
    if not args.sandbox:
        release_checks(path, meta, raw)
    ids = get_ids(meta, pid, args.sandbox)
    if not ids.get('zenodo-id'):
        raise Stop(f'{pid} has no Zenodo draft yet: run  reserve  first')
    if not args.sandbox and not DOI_RE.match(str(meta.get('protocol-doi', ''))):
        raise Stop(f'{path}: protocol-doi is not a DOI; run  reserve  first')
    pdf, bench = outputs(path, pid)
    pdf = args.pdf or pdf
    if not os.path.exists(pdf):
        raise Stop(f'PDF not found: {pdf}\n  render it first:  quarto render {path}   (or give it with --pdf)')
    if os.path.getmtime(pdf) < os.path.getmtime(path):
        raise Stop(f'{pdf} is older than {path}: render again so the PDF carries the DOI and the latest text')
    z = Zenodo(args.sandbox)
    dep = z.get(ids['zenodo-id'])
    if dep.get('submitted'):
        raise Stop(f'record {dep["id"]} is already published; files can no longer be changed (make a new version)')
    md = metadata(path, meta, body, pid, args.sandbox)
    z.update(dep['id'], md)
    doi_now = z.draft_doi(dep['id']) or reserved_doi(z, dep)[0]       # re-reserve if the update dropped it (same number)
    if doi_now != ids['protocol-doi']:
        raise Stop(f'the draft now has DOI {doi_now}, but the protocol says {ids["protocol-doi"]}: check the draft on Zenodo')
    for f in z.files(dep['id']):                                    # replace earlier uploads of the same draft
        z.delete_file(dep['id'], f['id'])
    bucket = dep['links']['bucket']
    for f in [pdf, bench, path]:
        if f:
            z.put_file(bucket, f)
            print(f'  uploaded {os.path.relpath(f, ROOT)}')
    print(f'\n{pid} {meta["version"]}: draft ready, NOT published.\n  Check it here, then press Publish: {dep["links"].get("html", "")}\n'
          f'  DOI after publishing: {ids["protocol-doi"]}  (all versions: {ids["concept-doi"]})')
    if not args.sandbox:
        print('  Then commit the .qmd (DOI fields), open the pull request, merge, and run Publish for the website.')


def cmd_status(args):
    meta, body, pid = load(args.file)
    ids = get_ids(meta, pid, args.sandbox)
    if not ids.get('zenodo-id'):
        print(f'{pid}: no Zenodo record yet.')
        return
    dep = Zenodo(args.sandbox).get(ids['zenodo-id'])
    state = 'published' if dep.get('submitted') else 'draft (not published)'
    print(f'{pid}: record {dep["id"]}, {state}, version {(dep.get("metadata") or {}).get("version")}\n'
          f'  this version {ids.get("protocol-doi")}\n  all versions {ids.get("concept-doi")}\n  {dep["links"].get("html", "")}')
    for f in z_files(dep):
        print(f'  file: {f}')


def z_files(dep):
    return [f.get('filename') or f.get('key') for f in dep.get('files') or []]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('reserve', 'upload', 'status'):
        p = sub.add_parser(name)
        p.add_argument('file', help='protocol or guide (.qmd)')
        p.add_argument('--sandbox', action='store_true', help='use sandbox.zenodo.org (test DOIs; the .qmd is not changed)')
        if name == 'upload':
            p.add_argument('--pdf', help='PDF to upload, if not in _site/')
    args = ap.parse_args(argv)
    try:
        {'reserve': cmd_reserve, 'upload': cmd_upload, 'status': cmd_status}[args.cmd](args)
    except Stop as e:
        print(f'STOP: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
