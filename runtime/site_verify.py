"""Read-only GitHub-production and live-content adapters.

`resolve` identifies the current main commit ONLY if its committed public issue
matches the frozen review. It does not create PRs, push, merge, or bypass checks.
A human-approved content PR must already be merged before this can succeed.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import gzip
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import math
import re
import sys
import time
import zlib
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

from .orchestrator import RuntimeError, digest, instant
from .tagging import _unique_object
from . import trusted_build


MAX_REQUESTS=2048
DEFAULT_REQUESTS=768
MAX_POLL_REQUESTS=1024
DEFAULT_POLL_REQUESTS=256
MAX_ARTIFACT_ATTEMPTS=3
MAX_PATHS=512
MAX_COMPRESSED_BYTES=32*1024*1024
MAX_ARCHIVE_BYTES=128*1024*1024
ROOT=Path(__file__).resolve().parents[1]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        raise RuntimeError('production readback redirect refused')


# Retain stdlib TLS verification; do not spend uncounted requests following a
# preview/downgrade/other-host redirect before rejecting its final response URL.
urlopen=build_opener(_NoRedirect()).open


def strict_json(raw):
    def invalid_constant(_):
        raise ValueError('nonfinite JSON constant')
    try:
        return json.loads(raw.decode('utf-8'),object_pairs_hook=_unique_object,
                          parse_constant=invalid_constant)
    except (ValueError,UnicodeError,RecursionError) as exc:
        raise RuntimeError('invalid production UTF-8 JSON') from exc


# Execute only the installed, reviewed verifier, NEVER scripts from the fetched
# commit. It independently verifies every local JSON/HTML route against source;
# the manifest is not allowed to authorize its own missing/wrong tag pages.
_LOCAL_EXPECTATIONS=r"""
const {readFile}=await import('node:fs/promises');
const {pathToFileURL}=await import('node:url');
const [root,issueId,maxPaths]=process.argv.slice(1);
const {verifyDist}=await import(pathToFileURL(root+'/scripts/verify-dist.mjs'));
const {expectedData}=await import(pathToFileURL(root+'/scripts/artifacts.mjs'));
console.log=()=>{};
await verifyDist('dist');
const {issues,records,pages}=await expectedData();
const issue=issues.find(issue=>issue.issueId===issueId);
if (!issue) throw Error('missing expected issue');
const selected=records.filter(record=>Object.hasOwn(issue.items,record.id))
    .sort((a,b)=>BigInt(a.id)<BigInt(b.id)?-1:1);
const assignments=Object.fromEntries(selected.map(record=>[record.id,record.tagSlugs]));
const affectedTags=[...new Set(selected.flatMap(record=>record.tagSlugs))].sort();
const paths=new Set(['build-manifest.json',`issues/${issueId}/index.html`,`data/issues/${issueId}.json`,
    'data/tags.json',...selected.map(record=>`data/stories/${record.id}.json`),'tags/index.html']);
const boundaries=[];
const route=page=>page.url.slice(1)+'index.html';
for (const slug of affectedTags) {
    const group=pages.filter(page=>page.tag.slug===slug);
    for (const index of new Set([0,1,group.length-2,group.length-1])) {
        if (group[index]) paths.add(route(group[index]));
    }
    for (const index of new Set([0,group.length-2])) {
        if (group[index] && group[index+1]) boundaries.push({slug,left:route(group[index]),right:route(group[index+1]),
            lastId:group[index].stories.at(-1).item.id,firstId:group[index+1].stories[0].item.id});
    }
}
if (paths.size>Number(maxPaths)) { process.stdout.write(String(paths.size)); process.exit(3); }
const tracked=Object.fromEntries(await Promise.all([...paths].map(async path=>[path,(await readFile('dist/'+path)).toString('base64')])));
process.stdout.write(JSON.stringify({tracked,tagging:{verified:true,expectation:'exact-commit-validated-inventory',
    affectedTags,assignments,boundaries,localTagPageCount:pages.length,localIssueRouteCount:issues.length,
    allExpectedRoutesLocallyVerified:true}}));
"""


@contextmanager
def _bounded_archive(raw,remaining):
    """Bound inflation before tarfile can consume hidden extension payloads.

    The 128 MiB cap covers the WHOLE expanded gzip stream: tar headers, PAX/GNU
    metadata, file padding and bytes after tar EOF, including concatenated gzip
    members. Keep the independent regular-payload cap below as well. Inflation
    uses bounded stdlib gzip reads (not tarfile's unbounded zlib stream path).
    """
    with tempfile.TemporaryFile() as expanded:
        total=0
        with gzip.GzipFile(fileobj=io.BytesIO(raw),mode='rb') as compressed:
            while True:
                remaining()
                chunk=compressed.read(min(64*1024,MAX_ARCHIVE_BYTES-total+1))
                remaining()
                if not chunk:break
                total+=len(chunk)
                if total>MAX_ARCHIVE_BYTES:
                    raise RuntimeError('production archive expanded inventory limit exceeded')
                expanded.write(chunk)
        expanded.seek(0)
        records=0;extensions=0
        def record():
            nonlocal records
            remaining();records+=1
            if records>50000:
                raise RuntimeError('production archive extracted inventory limit exceeded')

        class BudgetTarInfo(tarfile.TarInfo):
            # Extension handlers recurse internally before yielding a member.
            # Hook their common dispatch, not just public fromtarfile/frombuf:
            # CPython security updates can route recursion through private ones.
            def _proc_member(self,archive):
                nonlocal extensions
                record()
                if self.type==tarfile.GNUTYPE_SPARSE:
                    raise RuntimeError('unsupported production archive sparse metadata')
                if self.size<0 or archive.fileobj.tell()+self._block(self.size)>total:
                    raise RuntimeError('production archive extracted inventory limit exceeded')
                if self.type in (tarfile.XGLTYPE,tarfile.XHDTYPE,tarfile.SOLARIS_XHDTYPE,
                                 tarfile.GNUTYPE_LONGNAME,tarfile.GNUTYPE_LONGLINK):
                    extensions+=1
                    # Codeload's commit comment/path/mtime need only small PAX
                    # records. Bound each parser allocation and recursive chain,
                    # rather than permitting a 128 MiB PAX field or deep stack.
                    if self.size>64*1024 or extensions>8:
                        raise RuntimeError('production archive metadata inventory limit exceeded')
                    self._pax_keyword=True
                else:
                    extensions=0
                member=super()._proc_member(archive)
                remaining()
                # PAX may replace the raw header's size. Validate the effective
                # extent before extractfile/read can allocate or seek using it.
                if member.size<0 or (member.isfile() and member.offset_data+self._block(member.size)>total):
                    raise RuntimeError('production archive extracted inventory limit exceeded')
                return member

            def _decode_pax_field(self,value,*args):
                remaining()
                if self._pax_keyword:
                    # Count PAX assignments too, including repeated/hidden keys.
                    # Reject sparse keys before stdlib parses any sparse maps or
                    # consumes sparse continuation records/reinterprets sizes.
                    record()
                    if value.startswith(b'GNU.sparse.'):
                        raise RuntimeError('unsupported production archive sparse metadata')
                self._pax_keyword=not self._pax_keyword
                return super()._decode_pax_field(value,*args)

        class BudgetTarFile(tarfile.TarFile):
            members: list[tarfile.TarInfo]

            def next(self):
                # Python 3.11/3.12 lack stream=True. Discard stdlib's per-member
                # cache after each read, including the constructor's first one:
                # every TarInfo may carry a copy of the growing global PAX map.
                # This is a one-pass reader; extraction uses the yielded object,
                # never member-name lookup or replay of cached archive members.
                member=super().next()
                self.members.clear()
                return member

        with BudgetTarFile.open(fileobj=expanded,mode='r:',tarinfo=BudgetTarInfo) as archive:
            yield archive


def expected_artifacts(settings,context):
    """One capped immutable archive request, then complete *local* validation.

    No lifetime HTTP crawl, npm install, fetched script execution, delivery-state
    writes, or new frozen tagging sidecar is needed for historical read-only repair.
    Codeload is GitHub's public exact-commit archive endpoint; private repos fail
    closed. Both compressed bytes and extracted inventory have hard limits.
    """
    commit=context['commit']
    if not re.fullmatch(r'[0-9a-f]{40,64}',commit):
        raise RuntimeError('invalid exact expected commit')
    repo=repository(settings)
    url=f'https://codeload.github.com/{repo}/tar.gz/{commit}'
    deadline=settings['_deadline']
    def remaining():
        value=deadline-time.monotonic()
        if value<=0:raise _Deadline('production verification deadline exceeded')
        return value
    with urlopen(Request(url,headers={'User-Agent':'TWIHN-runtime-readback/1'}),
                 timeout=min(float(settings.get('timeout',30)),remaining())) as response:
        if response.status!=200 or response.geturl()!=url:
            raise RuntimeError('exact production archive redirected or was not HTTP 200')
        raw=response.read(MAX_COMPRESSED_BYTES+1)
        if len(raw)>MAX_COMPRESSED_BYTES:raise RuntimeError('production archive compressed byte limit exceeded')
    remaining()
    installed=trusted_build.build_inputs(ROOT,remaining)
    with tempfile.TemporaryDirectory(prefix='twihn-readback-') as temporary:
        root=Path(temporary);root.chmod(0o700)
        prefix=repo.split('/')[1]+'-'+commit
        total=0;seen=set();matched=set();files=set();directories=set()
        # Explicit and implicit directories participate in the input inventory;
        # empty extra input directories cannot hide new auto-loaded policy.
        input_dirs={str(parent) for name in installed for parent in Path(name).parents if str(parent)!='.'}
        try:
            with _bounded_archive(raw,remaining) as archive:
                for member in archive:
                    remaining()
                    parts=member.name.rstrip('/').split('/')
                    normalized='/'.join(parts)
                    if (parts[0]!=prefix or len(parts)>128 or len(member.name)>4096 or
                            any(part in ('','.','..') for part in parts) or
                            '\\' in member.name or not (member.isdir() or member.isfile()) or normalized in seen or member.size<0):
                        raise RuntimeError('invalid production archive inventory')
                    parents={'/'.join(parts[:index]) for index in range(1,len(parts))}
                    if (parents & files or (member.isfile() and (normalized in directories or len(parts)==1))):
                        raise RuntimeError('invalid production archive inventory')
                    directories.update(parents)
                    (directories if member.isdir() else files).add(normalized)
                    seen.add(normalized);total+=member.size
                    if len(seen)>50000 or total>MAX_ARCHIVE_BYTES:
                        raise RuntimeError('production archive extracted inventory limit exceeded')
                    relative='/'.join(parts[1:])
                    if not relative:continue
                    if trusted_build.is_build_input(relative):
                        if member.isdir():
                            if relative not in input_dirs:
                                raise RuntimeError('production build input inventory mismatch')
                        else:
                            if relative not in installed:
                                raise RuntimeError('production build input inventory mismatch')
                            source=archive.extractfile(member)
                            if source is None:raise RuntimeError('invalid production archive inventory')
                            with source:
                                if source.read()!=installed[relative]:
                                    raise RuntimeError('production build input bytes differ from installed trusted source')
                            matched.add(relative)
                    elif member.isfile() and relative.startswith('data/'):
                        source=archive.extractfile(member)
                        if source is None:raise RuntimeError('invalid production archive inventory')
                        with source:
                            data=source.read()
                        if relative.endswith('.json'):strict_json(data)
                        trusted_build.write_public(root/relative,data)
                    # Ignore transitional dist, never extract/use fetched output,
                    # code, schema, configuration or public/_headers as authority.
        except (tarfile.TarError,OSError,EOFError,zlib.error) as exc:
            raise RuntimeError('invalid production archive') from exc
        if matched!=set(installed):
            raise RuntimeError('production build input inventory mismatch')
        env=trusted_build.stage(ROOT,root,installed)
        node=settings.get('node',shutil.which('node'))
        if not node or not Path(node).is_absolute():raise RuntimeError('absolute production verifier Node required')
        status,version=trusted_build.run_node(node,['--version'],root,env,remaining,max_output=1024)
        if status or version.decode().strip()!='v'+installed['.node-version'].decode().strip():
            raise RuntimeError('production verifier Node differs from pin')
        status,_=trusted_build.run_node(node,['scripts/build.mjs'],root,env,remaining)
        if status:
            raise RuntimeError('production local artifact/tag inventory verification failed during trusted build')
        status,value=trusted_build.run_node(node,['--input-type=module','-e',_LOCAL_EXPECTATIONS,str(root),context['issueId'],
                                                str(MAX_PATHS)],root,env,remaining)
        if status==3:
            count=value.decode('ascii') if value.isascii() else ''
            if not count.isdecimal():raise RuntimeError('invalid production tagged path inventory count')
            raise RuntimeError(f'production tagged path inventory exceeds limit: required={count} available={MAX_PATHS}')
        if status:
            raise RuntimeError('production local artifact/tag inventory verification failed')
        remaining()
        result=strict_json(value)
        tracked={path:base64.b64decode(raw,validate=True) for path,raw in result['tracked'].items()}
        for path,raw in tracked.items():
            if path.endswith('.json'):strict_json(raw)
        return tracked,result['tagging']


def api(settings, path):
    # Lazy import keeps this module and its api(settings, path) test seam usable
    # before the shared auth adapter is installed. No gh/subprocess dependency.
    from .github_api import GitHub
    client=settings.get('_github_client')
    return (client if client is not None else GitHub(settings,write=False)).request('GET',path)


def repository(settings):
    repo=settings['repository']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repo):
        raise RuntimeError('invalid literal repository')
    return repo


def committed(settings, commit, path):
    response=api(settings,f'repos/{repository(settings)}/contents/{path}?ref={quote(commit)}')
    if response.get('encoding')!='base64' or response.get('type')!='file':
        raise RuntimeError('GitHub must return exact tracked file bytes')
    return base64.b64decode(response['content'],validate=False)


def parity(public,context):
    if public.get('issueId')!=context['issueId'] or public.get('revision')!=context['revision']:
        raise RuntimeError('public issue identity/revision differs from review')
    reviewed=Path(context['reviewed']).read_bytes()
    if digest(reviewed)!=context['reviewedSha256']:
        raise RuntimeError('frozen reviewed digest mismatch')
    legacy=json.loads(reviewed)
    if instant(public['window']['start'])!=instant(context['start']) or instant(public['window']['end'])!=instant(context['end']):
        raise RuntimeError('public window differs from frozen review')
    if [section['id'] for section in public['sections']]!=['votes','comments','ask','show']:
        raise RuntimeError('public section ordering differs')
    for source, target in zip(legacy['sections'],public['sections']):
        if [str(item['id']) for item in source['items']]!=target['itemIds']:
            raise RuntimeError('public ordered IDs differ from review')
        for item in source['items']:
            record=public['items'][str(item['id'])]
            for key in ('title','score','comments','story','discussion'):
                if record[key]!=item[key]:
                    raise RuntimeError(f'public {key} differs from review')
            if instant(record['submittedAt'])!=instant(item['created']) or record.get('sourceUrl','')!=(item.get('url') or ''):
                raise RuntimeError('public item timestamp/source differs from review')
    return public


def resolve(settings,context):
    response=api(settings,f'repos/{repository(settings)}/commits/{quote(settings.get("production_branch","main"))}')
    commit=response['sha']
    if not re.fullmatch(r'[0-9a-f]{40,64}',commit):
        raise RuntimeError('invalid production commit readback')
    raw=committed(settings,commit,f'data/issues/{context["issueId"]}.json')
    parity(strict_json(raw),context)
    return dict(commit=commit)


def live(settings,path):
    url='https://twihn.com/'+path
    with urlopen(Request(url,headers={'Cache-Control':'no-cache','User-Agent':'TWIHN-runtime-readback/1'}),
                 timeout=float(settings.get('timeout',30))) as response:
        # Do not accept a preview, downgraded redirect, or unrelated host.
        if response.geturl()!=url or response.status!=200:
            raise RuntimeError('live readback redirected or was not HTTP 200')
        cache=response.headers.get('Cache-Control','').lower()
        directives={key.strip():value.strip().strip('"') for key,_,value in
                    (part.partition('=') for part in cache.split(','))}
        if 'immutable' in directives or not ('no-cache' in directives or directives.get('max-age')=='0'):
            raise RuntimeError('mutable issue/manifest cache policy not verified')
        raw=response.read(20*1024*1024+1)
        if len(raw)>20*1024*1024:
            raise RuntimeError('live readback exceeds 20 MiB')
        return raw,dict(url=url,cacheControl=cache,sha256=digest(raw))


# Observed on production check-run 133578306759 (2026-11-16), not the
# unrelated GitHub Actions "validate" check. Pin BOTH identity fields.
CLOUDFLARE_APP_ID=85455
CLOUDFLARE_APP_SLUG='cloudflare-workers-and-pages'


class _Pending(RuntimeError):
    """Evidence/live bytes may converge before the verification deadline."""


class _Deadline(RuntimeError):
    pass


def _production(read,repo,branch,commit):
    current=read(f'repos/{repo}/commits/{quote(branch,safe="")}')
    if current.get('sha')!=commit:
        # Conservative repair policy: an ancestor is NOT current production.
        # Manifest sourceRevision describes templates, not a deployed commit.
        raise RuntimeError('production branch no longer equals exact expected commit')


def _cloudflare_app(record):
    app=record.get('app') or {}
    return app.get('id')==CLOUDFLARE_APP_ID and app.get('slug')==CLOUDFLARE_APP_SLUG


def _cloudflare(read,settings,repo,branch,commit):
    query=urlencode(dict(check_name='Cloudflare Pages',filter='latest',per_page=100))
    response=read(f'repos/{repo}/commits/{commit}/check-runs?{query}')
    # Fail closed on truncated evidence instead of picking a stale success.
    if response.get('total_count',0)>100:
        raise RuntimeError('Cloudflare check-run evidence exceeds bounded page')
    runs=[run for run in response.get('check_runs',[]) if
          run.get('name')=='Cloudflare Pages' and _cloudflare_app(run)]
    if not runs:
        raise _Pending('no trusted Cloudflare Pages check-run for exact commit')
    newest=max(runs,key=lambda run:int(run['id']))
    check_id=newest['id']
    if not isinstance(check_id,int) or isinstance(check_id,bool) or check_id<=0:
        raise RuntimeError('invalid Cloudflare check-run identifier')
    # Read the actual run, not merely the commit's summary/list result.
    check=read(f'repos/{repo}/check-runs/{check_id}')
    if (newest.get('head_sha')!=commit or check.get('id')!=check_id or check.get('name')!='Cloudflare Pages' or
            not _cloudflare_app(check) or check.get('head_sha')!=commit):
        raise _Pending('Cloudflare check-run identity/SHA readback mismatch')
    # A pending/failing newer run must never fall back to an older success.
    if newest.get('status')!='completed' or newest.get('conclusion')!='success' or \
            check.get('status')!='completed' or check.get('conclusion')!='success':
        raise _Pending('Cloudflare Pages exact-commit check not completed successfully')
    suite_id=(check.get('check_suite') or {}).get('id')
    if not isinstance(suite_id,int) or isinstance(suite_id,bool) or suite_id<=0:
        raise RuntimeError('missing Cloudflare check-suite identifier')
    suite=read(f'repos/{repo}/check-suites/{suite_id}')
    # A preview check on a feature/PR branch is NOT production evidence,
    # even when the identical commit later appears on main.
    if (suite.get('id')!=suite_id or suite.get('head_branch')!=branch or
            suite.get('head_sha')!=commit or not _cloudflare_app(suite)):
        raise _Pending('Cloudflare check-suite is not exact-commit production branch')
    details=check.get('details_url','')
    url=urlsplit(details)
    target=parse_qs(url.query).get('to',[])
    project=settings.get('cloudflare_project','twihn')
    if not re.fullmatch(r'[a-z0-9-]+',project):
        raise RuntimeError('invalid literal Cloudflare project')
    match=re.fullmatch(r'/([^/]+)/pages/view/'+re.escape(project)+
                       r'/([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})',target[0]) if len(target)==1 else None
    if (url.scheme!='https' or url.netloc!='dash.cloudflare.com' or url.path!='/' or
            url.fragment or match is None):
        raise _Pending('Cloudflare check details do not identify configured Pages project')
    if settings.get('cloudflare_account_id') and match[1]!=settings['cloudflare_account_id']:
        raise _Pending('Cloudflare check details account mismatch')
    # external_id is the REAL Pages deployment UUID, confirmed independently
    # in its dashboard URL. Never label a check-run id as a deployment id.
    deployment_id=check.get('external_id')
    if deployment_id!=match[2]:
        raise _Pending('Cloudflare deployment UUID/details URL mismatch')
    return dict(deploymentEvidence='cloudflare-check-run',deploymentId=deployment_id,
                checkRunId=str(check_id),checkRunDetailsUrl=details,checkSuiteId=str(suite_id),
                cloudflareAppId=CLOUDFLARE_APP_ID,cloudflareAppSlug=CLOUDFLARE_APP_SLUG,
                productionBranch=branch)


def _deployments(read,settings,repo,commit):
    environment=settings.get('environment','Production')
    deployments=read(f'repos/{repo}/deployments?'+urlencode(dict(sha=commit,environment=environment,per_page=100)))
    if not isinstance(deployments,list) or len(deployments)>20:
        raise RuntimeError('production deployment evidence exceeds bounded inventory')
    for deployment in deployments:
        if deployment.get('sha')!=commit or deployment.get('environment')!=environment:
            continue
        statuses=read(f'repos/{repo}/deployments/{deployment["id"]}/statuses?per_page=1')
        if statuses and statuses[0].get('state')=='success':
            return dict(deploymentEvidence='deployments',deploymentId=str(deployment['id']))
    raise _Pending('no exact-commit successful production deployment readback')


_VOID_HTML=frozenset(('area','base','br','col','embed','hr','img','input','link','meta',
                       'param','source','track','wbr'))
_ACTIVE_HTML=frozenset(('script','base','iframe','object','embed','applet','frame','frameset'))
# HTMLParser does not implement the browser's raw-text parsing for these tags.
_RAW_TEXT_HTML=frozenset(('plaintext','xmp','textarea','noscript','noembed','noframes'))
_TEXT_HTML=frozenset(('h1','h3','p','a','style'))

def _text(chunks):
    return ' '.join(''.join(chunks).split())

class _RouteSmoke(HTMLParser):
    """Bounded semantic extraction; retain text once, at its nearest owner."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack=[];self.nodes=0;self.canonical=[];self.mains=0;self.headings=[];self.h1_count=0
        self.html_count=0;self.body_count=0;self.cards=[];self.tag_links=[];self.paging=[]
        self.main_links=[]
        self.resources=[];self.text_size=0

    def _inside(self,tag,kind=None):
        return any(frame['tag']==tag and (kind is None or frame['kind']==kind) for frame in self.stack)

    def _visible(self):
        if any(frame['hidden'] for frame in self.stack):
            raise RuntimeError('hidden HTML smoke landmark')

    def handle_starttag(self,tag,attrs):
        self.nodes+=1
        if self.nodes>100_000:raise RuntimeError('HTML smoke node limit exceeded')
        keys=[key for key,_ in attrs]
        if len(set(keys))!=len(keys):raise RuntimeError('duplicate HTML smoke attribute')
        attrs=dict(attrs)
        if (tag in _ACTIVE_HTML or tag in _RAW_TEXT_HTML or tag=='template' or
                any(key.startswith('on') for key in attrs) or
                tag=='meta' and (attrs.get('http-equiv') or '').lower()=='refresh'):
            raise RuntimeError('unexpected active HTML content')
        if 'data-hn-id' in attrs and tag!='li':
            raise RuntimeError('stray HTML story ID')
        style=''.join((attrs.get('style') or '').lower().split())
        hidden=('hidden' in attrs or (attrs.get('aria-hidden') or '').lower()=='true' or
                'display:none' in style or 'visibility:hidden' in style)
        if tag=='img':self.resources.append(('img',tuple(sorted(attrs.items()))))
        if tag=='link':
            rel=(attrs.get('rel') or '').split()
            if 'canonical' in rel:self.canonical.append(attrs.get('href'))
            else:self.resources.append(('link',tuple(sorted(attrs.items()))))
        if tag in _VOID_HTML:return
        if len(self.stack)>=128:raise RuntimeError('HTML smoke nesting limit exceeded')
        if tag=='html':
            self.html_count+=1
            if self.stack or self.html_count!=1:raise RuntimeError('invalid HTML document root')
        if tag=='body':
            self.body_count+=1
            if not self._inside('html') or self.body_count!=1:raise RuntimeError('invalid HTML body')
        if tag=='main':
            self.mains+=1;self._visible()
            if hidden or not self._inside('body'):raise RuntimeError('hidden or misplaced HTML main')
        if tag=='h1':
            self.h1_count+=1;self._visible()
            if hidden or not self._inside('main'):raise RuntimeError('hidden or misplaced HTML heading')
        if tag in ('h3','p','a') and (self._inside('li',kind='card') or
                                      self._inside('ul',kind='tag-list') or
                                      self._inside('nav',kind='pagination')):
            self._visible()
            if hidden:raise RuntimeError('hidden HTML story or navigation content')
        if tag=='li' and 'data-hn-id' in attrs:
            self._visible()
            if (hidden or not self.stack or self.stack[-1]['tag']!='ol' or
                    not self._inside('main') or self._inside('li',kind='card')):
                raise RuntimeError('hidden or misplaced HTML story card')
        if tag=='ol' and self._inside('main'):
            self._visible()
            if hidden:raise RuntimeError('hidden HTML story list')
        kind=('card' if tag=='li' and 'data-hn-id' in attrs else
              'tag-list' if tag=='ul' and attrs.get('aria-label')=='Tags' else
              'pagination' if tag=='nav' and attrs.get('aria-label')=='Tag archive pagination' else None)
        if kind in ('tag-list','pagination'):
            self._visible()
            if hidden:raise RuntimeError('hidden HTML navigation')
        self.stack.append(dict(tag=tag,attrs=attrs,kind=kind,hidden=hidden,
                               chunks=[],size=0,title=[],title_links=[],discussion_links=[],summaries={}))

    def handle_startendtag(self,tag,attrs):
        if tag not in _VOID_HTML:raise RuntimeError('self-closing non-void HTML element')
        self.handle_starttag(tag,attrs)

    def handle_data(self,data):
        if not self.stack:return
        for frame in reversed(self.stack):
            if frame['tag'] in _TEXT_HTML:
                self.text_size+=len(data)
                if self.text_size>20*1024*1024 or frame['size']+len(data)>1024*1024:
                    raise RuntimeError('HTML smoke text limit exceeded')
                frame['size']+=len(data)
                frame['chunks'].append(data)
                break

    def handle_endtag(self,tag):
        if tag in _VOID_HTML or not self.stack or self.stack[-1]['tag']!=tag:
            raise RuntimeError('unbalanced HTML smoke markup')
        frame=self.stack.pop()
        chunks=frame['chunks']
        if chunks:
            for parent in reversed(self.stack):
                if parent['tag'] in _TEXT_HTML:
                    if parent['size']+frame['size']>1024*1024:
                        raise RuntimeError('HTML smoke text limit exceeded')
                    parent['size']+=frame['size']
                    parent['chunks'].extend(chunks)
                    break
        if tag not in _TEXT_HTML and frame['kind'] is None:return
        value=_text(chunks)
        if tag=='style':self.resources.append(('style',value))
        if tag=='h1' and self._inside('main'):self.headings.append(value)
        if tag=='h3':
            for parent in reversed(self.stack):
                if parent['kind']=='card':parent['title'].append(value);break
        if tag=='p':
            for parent in reversed(self.stack):
                if parent['kind']=='card':
                    match=re.fullmatch(r'(Story|Discussion)\s*[—–-]\s*(.*)',value,re.DOTALL)
                    if match:parent['summaries'].setdefault(match[1],[]).append(match[2])
                    break
        if tag=='a' and self._inside('main'):
            source_title=self._inside('li',kind='card') and self._inside('h3')
            self.main_links.append((frame['attrs'].get('href'),value,'source-title' if source_title else 'other'))
            directions=set((frame['attrs'].get('rel') or '').split()) & {'prev','next'}
            if directions and not self._inside('nav',kind='pagination'):
                raise RuntimeError('HTML pagination outside tag navigation')
            if self._inside('ul',kind='tag-list') and self._inside('li'):
                self.tag_links.append((frame['attrs'].get('href'),value))
            if self._inside('nav',kind='pagination'):
                if len(directions)!=1 or not frame['attrs'].get('href') or value not in ('Previous','Next'):
                    raise RuntimeError('invalid HTML pagination link')
                for direction in ('prev','next'):
                    if direction in directions:self.paging.append((direction,frame['attrs']['href']))
            for parent in reversed(self.stack):
                if parent['kind']=='card':
                    if self._inside('h3'):parent['title_links'].append((frame['attrs'].get('href'),value))
                    elif value=='HN discussion':parent['discussion_links'].append(frame['attrs'].get('href'))
                    break
        if frame['kind']=='card':
            ident=frame['attrs'].get('data-hn-id')
            summaries=frame['summaries'];titles=frame['title']
            if (not ident or len(titles)!=1 or not titles[0] or
                    len(frame['title_links'])!=1 or frame['title_links'][0][1]!=titles[0] or
                    len(frame['discussion_links'])!=1 or not frame['discussion_links'][0] or
                    not frame['title_links'][0][0] or
                    any(len(summaries.get(k,[]))!=1 or not summaries[k][0] for k in ('Story','Discussion'))):
                raise RuntimeError('hollow HTML story card')
            self.cards.append((ident,titles[0],summaries['Story'][0],summaries['Discussion'][0],
                               frame['title_links'][0][0],frame['discussion_links'][0]))

def _html_smoke(raw,path):
    if len(raw)>20*1024*1024:raise RuntimeError('HTML smoke exceeds 20 MiB')
    try:markup=raw.decode('utf-8','strict')
    except UnicodeError as exc:raise RuntimeError('invalid production UTF-8 HTML') from exc
    reader=_RouteSmoke()
    reader.feed(markup);reader.close()
    route='https://twihn.com/'+path.removesuffix('index.html')
    if (reader.stack or reader.html_count!=1 or reader.body_count!=1 or reader.mains!=1 or
            reader.h1_count!=1 or len(reader.headings)!=1 or not reader.headings[0] or
            reader.canonical!=[route]):
        raise RuntimeError('HTML smoke missing or unbalanced route landmarks')
    if path.startswith('issues/') or (path.startswith('tags/') and path!='tags/index.html'):
        if not reader.cards:raise RuntimeError('HTML smoke missing story cards')
    if len({card[0] for card in reader.cards})!=len(reader.cards):
        raise RuntimeError('HTML smoke duplicate story ID')
    if len(reader.tag_links)!=len({link[0] for link in reader.tag_links}):
        raise RuntimeError('HTML smoke duplicate tag link')
    if len(reader.paging)!=len({direction for direction,_ in reader.paging}):
        raise RuntimeError('HTML smoke duplicate pagination')
    return (reader.headings[0],reader.cards,
            frozenset(reader.tag_links),frozenset(reader.paging),tuple(reader.resources),tuple(reader.main_links))


def _html_smoke_matches(expected,served):
    heading,cards,tags,paging,resources,links=expected
    live_heading,live_cards,live_tags,live_paging,live_resources,live_links=served
    if (heading,tags,paging,resources)!=(live_heading,live_tags,live_paging,live_resources):return False
    if len(cards)!=len(live_cards) or len(links)!=len(live_links):return False
    for old,new in zip(links,live_links):
        if old==new:continue
        source=urlsplit(old[0] or '')
        upgraded=(old[2]=='source-title' and old[1:]==new[1:] and
                  source.scheme=='http' and source.netloc and
                  source.hostname not in ('twihn.com','news.ycombinator.com') and
                  new[0]=='https://'+old[0][len('http://'):])
        if not upgraded:return False
    for old,new in zip(cards,live_cards):
        if old[:4]!=new[:4] or old[5]!=new[5]:return False
        source=urlsplit(old[4])
        upgraded=(source.scheme=='http' and source.netloc and
                  source.hostname not in ('twihn.com','news.ycombinator.com') and
                  new[4]=='https://'+old[4][len('http://'):])
        if old[4]!=new[4] and not upgraded:return False
    return True


def verify(settings,context):
    """Bounded, read-only verification; no publication or source-change retry.

    deployment_evidence: deployments (legacy default), cloudflare-check-run.
    verify_timeout/poll_interval: positive finite seconds (defaults 180/5).
    Cloudflare requires the observed trusted app, a production-branch suite,
    current branch SHA and canonical live bytes; a green CI/preview alone fails.
    """
    commit=context['commit']
    if not re.fullmatch(r'[0-9a-f]{40,64}',commit):
        raise RuntimeError('invalid exact expected commit')
    repo=repository(settings)
    branch=settings.get('production_branch','main')
    mode=settings.get('deployment_evidence','deployments')
    if mode not in ('deployments','cloudflare-check-run'):
        raise RuntimeError('unsupported deployment evidence mode')
    timeout=float(settings.get('verify_timeout',180))
    interval=float(settings.get('poll_interval',5))
    request_timeout=float(settings.get('timeout',30))
    if not all(math.isfinite(value) and value>0 for value in (timeout,interval,request_timeout)):
        raise RuntimeError('verification/request timeout and poll interval must be positive finite seconds')
    max_requests=settings.get('verify_max_requests',DEFAULT_REQUESTS)
    poll_cap=settings.get('verify_max_poll_requests',DEFAULT_POLL_REQUESTS)
    attempts=settings.get('verify_artifact_attempts',2)
    if type(max_requests) is not int or not 1<=max_requests<=MAX_REQUESTS:
        raise RuntimeError(f'verification request budget must be an integer from 1 to {MAX_REQUESTS}')
    if type(poll_cap) is not int or not 1<=poll_cap<=MAX_POLL_REQUESTS:
        raise RuntimeError(f'verification poll request budget must be an integer from 1 to {MAX_POLL_REQUESTS}')
    if type(attempts) is not int or not 1<=attempts<=MAX_ARTIFACT_ATTEMPTS:
        raise RuntimeError(f'verification artifact attempts must be an integer from 1 to {MAX_ARTIFACT_ATTEMPTS}')
    if timeout>600:
        raise RuntimeError('verification deadline must not exceed 600 seconds')
    deadline=time.monotonic()+timeout
    # One scoped read-only installation token is cached across all GitHub GETs.
    from .github_api import GitHub
    client=GitHub(dict(settings,timeout=request_timeout,_deadline=deadline),write=False)
    requests=0;poll_used=0;artifact_used=0

    def bounded(phase,cost):
        nonlocal requests,poll_used,artifact_used
        remaining=deadline-time.monotonic()
        if remaining<=0:raise _Deadline('production verification deadline exceeded')
        if requests+cost>max_requests:
            raise RuntimeError(f'production verification request budget exceeded: required={requests+cost} available={max_requests}')
        if phase=='poll' and poll_used+cost>poll_cap:
            raise RuntimeError(f'production verification poll request budget exceeded: required={poll_used+cost} available={poll_cap}')
        requests+=cost
        if phase=='poll':poll_used+=cost
        if phase=='artifact':artifact_used+=cost
        return dict(settings,timeout=min(request_timeout,remaining),_deadline=deadline,_github_client=client)

    def read(phase):
        return lambda path: api(bounded(phase,1),path)

    # Charge the initial auth POST before the first GET, and the archive once.
    bounded('setup',1)
    _production(read('setup'),repo,branch,commit)
    issue=context['issueId']
    tracked,tagging=expected_artifacts(bounded('setup',1),context)
    if (tagging.get('verified') is not True or not tagging.get('assignments') or
            not tagging.get('affectedTags') or 'data/tags.json' not in tracked or 'tags/index.html' not in tracked):
        raise RuntimeError('complete tagging evidence required')
    paths=list(tracked)
    issue_path=f'data/issues/{issue}.json'
    manifest=strict_json(tracked['build-manifest.json'])
    parity(strict_json(tracked[issue_path]),context)
    for path in paths:
        if path=='build-manifest.json':continue
        if manifest['artifacts'].get(path)!=digest(tracked[path]):
            raise RuntimeError('production commit manifest does not match its tracked artifacts')
    if len(paths)>MAX_PATHS:
        raise RuntimeError(f'production tagged path inventory exceeds limit {MAX_PATHS}: required={len(paths)} available={MAX_PATHS}')
    # Validate trusted rebuilt landmarks before spending any live request.
    html_expected={path:_html_smoke(raw,path) for path,raw in tracked.items() if path.endswith('.html')}
    # Reserve worst-case poll reads and complete attempts before any live fetch.
    # Each artifact pass confirms deployment before and *after* CDN reads;
    # legacy Deployments may need 20 status reads per evidence check.
    pass_cost=len(paths)+(8 if mode=='cloudflare-check-run' else 44)
    required=requests+poll_cap+attempts*pass_cost
    if required>max_requests:
        raise RuntimeError(f'complete tagged readback exceeds production verification request budget: required={required} available={max_requests} paths={len(paths)}')

    def wait_pending(exc):
        remaining=deadline-time.monotonic()
        # Never echo transport exception text: it can contain a URL/credential.
        reason=str(exc) if isinstance(exc,_Pending) else 'production read transport failure'
        if remaining<=0:raise RuntimeError(f'production verification timed out: {reason}') from None
        time.sleep(min(interval,remaining))
        if deadline-time.monotonic()<=0:
            raise RuntimeError(f'production verification timed out: {reason}') from None

    # Poll readiness separately; never spend live reads on a pending check.
    while True:
        try:
            _production(read('poll'),repo,branch,commit)
            deployment=(_cloudflare(read('poll'),settings,repo,branch,commit) if mode=='cloudflare-check-run'
                        else _deployments(read('poll'),settings,repo,commit))
            break
        except (_Pending,URLError,TimeoutError) as exc:
            wait_pending(exc)

    for attempt in range(attempts):
        _production(read('artifact'),repo,branch,commit)
        fresh=(_cloudflare(read('artifact'),settings,repo,branch,commit) if mode=='cloudflare-check-run'
               else _deployments(read('artifact'),settings,repo,commit))
        if fresh!=deployment:
            raise RuntimeError('production deployment evidence changed during readback')
        evidence=[];stale=None
        for path in paths:
            request_path=path[:-10] if path.endswith('index.html') else path
            try:
                raw,details=live(bounded('artifact',1),request_path)
            except _Deadline:
                raise
            except (RuntimeError,URLError,TimeoutError):
                if stale is None:stale=f'live artifact unavailable: {path}'
                continue
            if path in html_expected:
                try:matched=_html_smoke_matches(html_expected[path],_html_smoke(raw,path))
                except (RuntimeError,ValueError):matched=False
            else:matched=raw==tracked[path]
            if not matched:
                if stale is None:stale=f'live artifact differs from production commit: {path}'
                continue
            if path in html_expected:
                html_details=dict(details)
                html_details.pop('sha256',None)
                evidence.append(dict(html_details,path=path,expectedRebuildSha256=digest(tracked[path]),
                                     servedRawSha256=digest(raw)))
            else:evidence.append(dict(details,path=path,sha256=digest(raw)))
        try:
            latest=(_cloudflare(read('artifact'),settings,repo,branch,commit) if mode=='cloudflare-check-run'
                    else _deployments(read('artifact'),settings,repo,commit))
            if latest!=fresh and stale is None:
                stale='production deployment evidence changed during live readback'
        except _Pending:
            if stale is None:stale='production deployment evidence pending after live readback'
        _production(read('artifact'),repo,branch,commit)
        parity(strict_json(tracked[issue_path]),context)
        if stale is not None:
            if attempt+1==attempts:
                raise RuntimeError(f'production verification artifact attempts exhausted: required={attempts+1} available={attempts}; {stale}')
            wait_pending(_Pending(stale))
            continue
        bounded('artifact',0)
        return dict(verified=True,production=True,https=True,manifestMatched=True,htmlSmokePassed=True,
                    jsonMatched=True,cacheChecked=True,issueId=issue,reviewedSha256=context['reviewedSha256'],
                    commit=commit,url=f'https://twihn.com/issues/{issue}/',artifacts=evidence,
                    checkedPaths=paths,requestBudgetUsed=requests,requestBudget=max_requests,
                    pollRequestsUsed=poll_used,pollRequestBudget=poll_cap,
                    artifactRequestsUsed=artifact_used,artifactAttempts=attempt+1,
                    tagging=dict(tagging,allHistoricalPagesFetched=False,
                                 inventorySha256=digest(tracked['build-manifest.json'])),**fresh)
    raise RuntimeError('production verification artifact attempts exhausted')


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('resolve','verify'))
    parser.add_argument('--settings',type=Path,required=True)
    parser.add_argument('--context',type=Path,required=True)
    args=parser.parse_args(argv)
    try:
        settings=json.loads(args.settings.read_bytes());context=json.loads(args.context.read_bytes())
        result={'resolve':resolve,'verify':verify}[args.action](settings,context)
        print(json.dumps(result));return 0
    except Exception as exc:
        print(str(exc),file=sys.stderr);return 2


if __name__=='__main__':raise SystemExit(main())
