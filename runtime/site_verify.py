"""Read-only exact-main/deployment gate and two-page live HTML smoke."""
from __future__ import annotations
import argparse
import base64
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re
import sys
import time
from urllib.error import URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener
from .orchestrator import Issue, RuntimeError, digest, instant
from .tagging import _unique_object

MAX_REQUESTS=2048
DEFAULT_REQUESTS=768
MAX_POLL_REQUESTS=1024
DEFAULT_POLL_REQUESTS=256
MAX_ARTIFACT_ATTEMPTS=3
MAX_HTML_BYTES=2*1024*1024

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        raise RuntimeError('production readback redirect refused')

urlopen=build_opener(_NoRedirect()).open

def strict_json(raw):
    def invalid_constant(_):
        raise ValueError('nonfinite JSON constant')
    try:
        return json.loads(raw.decode('utf-8'),object_pairs_hook=_unique_object,
                          parse_constant=invalid_constant)
    except (ValueError,UnicodeError,RecursionError) as exc:
        raise RuntimeError('invalid production UTF-8 JSON') from exc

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


def _main_branch(settings):
    if settings.get('production_branch','main') != 'main':
        raise RuntimeError('production verification is restricted to production main')
    return 'main'


def resolve(settings,context):
    branch=_main_branch(settings)
    response=api(settings,f'repos/{repository(settings)}/commits/{quote(branch)}')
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
        content_type=response.headers.get('Content-Type')
        if not isinstance(content_type,str) or content_type.split(';',1)[0].strip().lower()!='text/html':
            raise RuntimeError('live readback Content-Type is not HTML')
        raw=response.read(MAX_HTML_BYTES+1)
        if len(raw)>MAX_HTML_BYTES:
            raise RuntimeError('live HTML exceeds byte limit')
        return raw,dict(url=url)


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



_VOID=frozenset(('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'))
_INERT=frozenset(('template','script','style','noscript','textarea','xmp','plaintext','iframe','object','noembed','noframes'))
_SECTIONS=frozenset(('section-votes','section-comments','section-ask','section-show'))

def _visible(attrs, parent_hidden):
    style=''.join((attrs.get('style') or '').lower().split())
    return not (parent_hidden or 'hidden' in attrs or (attrs.get('aria-hidden') or '').lower()=='true'
                or 'display:none' in style or 'visibility:hidden' in style)

class _Page(HTMLParser):
    """Retain only main heading, issue link and four named visible sections."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack=[];self.nodes=0;self.headings=[];self.links=[];self.sections=[]
        self.html=0;self.body=0;self.mains=0

    def _inside(self, tag):
        return any(node['tag']==tag for node in self.stack)

    def handle_starttag(self,tag,attrs):
        self.nodes+=1
        if self.nodes>20000 or len(self.stack)>64:raise RuntimeError('HTML smoke resource limit exceeded')
        keys=[key for key,_ in attrs]
        if len(keys)!=len(set(keys)):raise RuntimeError('duplicate HTML attribute')
        attrs=dict(attrs)
        visible=_visible(attrs,any(not node['visible'] for node in self.stack) or
                         tag in _INERT or (tag in ('dialog','details') and 'open' not in attrs))
        if tag=='html':
            self.html+=1
            if self.stack or self.html!=1:raise RuntimeError('invalid HTML root')
        if tag=='body':
            self.body+=1
            if self.body!=1 or not self._inside('html'):raise RuntimeError('invalid HTML body')
        if tag=='main':
            self.mains+=1
            if not visible or not self._inside('body'):raise RuntimeError('hidden or misplaced main')
        if tag=='h1' and (not visible or not self._inside('main')):
            raise RuntimeError('hidden or misplaced HTML heading')
        if tag=='section' and attrs.get('aria-labelledby') in _SECTIONS and (not visible or not self._inside('main')):
            raise RuntimeError('hidden or misplaced issue section')
        if tag in _VOID:return
        self.stack.append(dict(tag=tag,attrs=attrs,visible=visible,text=[],heading=None))

    def handle_startendtag(self,tag,attrs):
        if tag not in _VOID:raise RuntimeError('self-closing non-void HTML element')
        self.handle_starttag(tag,attrs)

    def handle_data(self,data):
        if any(not node['visible'] for node in self.stack):return
        for node in reversed(self.stack):
            if node['tag'] in ('h1','h2','a'):
                if sum(map(len,node['text']))+len(data)>8192:
                    raise RuntimeError('HTML landmark text limit exceeded')
                node['text'].append(data)
                break

    def handle_endtag(self,tag):
        if tag in _VOID or not self.stack or self.stack[-1]['tag']!=tag:
            raise RuntimeError('unbalanced HTML smoke markup')
        node=self.stack.pop()
        text=' '.join(''.join(node['text']).split())
        for parent in reversed(self.stack):
            if parent['tag'] in ('h1','h2','a'):
                parent['text'].extend(node['text'])
                break
        if tag=='h1' and node['visible'] and self._inside('main'):
            self.headings.append(text)
        if tag=='a' and node['visible'] and self._inside('main'):
            self.links.append((node['attrs'].get('href'),text))
        if tag=='h2' and node['visible'] and node['attrs'].get('id') in _SECTIONS:
            for parent in reversed(self.stack):
                if parent['tag']=='section':
                    if parent['attrs'].get('aria-labelledby')==node['attrs']['id'] and text:
                        parent['heading']=node['attrs']['id']
                    break
        if tag=='section' and node['attrs'].get('aria-labelledby') in _SECTIONS:
            if node['visible'] and node['heading']==node['attrs']['aria-labelledby']:
                self.sections.append(node['heading'])
            else:raise RuntimeError('hollow issue section')

def _smoke(raw,issue,*,homepage):
    if len(raw)>MAX_HTML_BYTES:raise RuntimeError('HTML smoke exceeds byte limit')
    try:markup=raw.decode('utf-8','strict')
    except UnicodeError as exc:raise RuntimeError('invalid production UTF-8 HTML') from exc
    reader=_Page();reader.feed(markup);reader.close()
    if (reader.stack or reader.html!=1 or reader.body!=1 or reader.mains!=1 or
            reader.headings!=['Week of '+issue]):
        raise RuntimeError('HTML smoke missing or incorrect issue heading')
    if homepage:
        if (f'/issues/{issue}/',issue) not in reader.links:
            raise RuntimeError('homepage latest issue link missing')
    elif len(reader.sections)!=4 or set(reader.sections)!=_SECTIONS:
        raise RuntimeError('issue sections missing or duplicate')

def _committed_latest(read,repo,commit,issue):
    # data/latest.json is generated into dist and is NOT tracked at this SHA.
    # Use its exact-commit source of truth: the canonical issue filename inventory.
    tree=read(f'repos/{repo}/git/trees/{commit}?recursive=1')
    records=tree.get('tree')
    if tree.get('truncated') is not False or not isinstance(records,list) or len(records)>100000:
        raise RuntimeError('exact commit issue inventory incomplete')
    ids=[]
    for item in records:
        path=item.get('path','')
        if path.startswith('data/issues/') and path.endswith('.json'):
            name=path[len('data/issues/'):-5]
            if item.get('type')!='blob' or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',name):
                raise RuntimeError('invalid committed issue inventory')
            try:Issue.resolve(name)
            except ValueError as exc:raise RuntimeError('invalid committed issue date') from exc
            ids.append(name)
    if len(ids)!=len(set(ids)) or issue not in ids:
        raise RuntimeError('frozen issue absent from exact commit')
    latest=max(ids)
    if latest<issue:raise RuntimeError('committed latest precedes frozen issue')
    return latest

def verify(settings,context):
    """Exact deployment identity gate, then only homepage and issue HTML GETs."""
    commit=context['commit']
    if not re.fullmatch(r'[0-9a-f]{40,64}',commit):
        raise RuntimeError('invalid exact expected commit')
    repo=repository(settings)
    branch=_main_branch(settings)
    mode=settings.get('deployment_evidence','deployments')
    if mode not in ('deployments','cloudflare-check-run'):
        raise RuntimeError('unsupported deployment evidence mode')
    timeout=float(settings.get('verify_timeout',180))
    interval=float(settings.get('poll_interval',5))
    request_timeout=float(settings.get('timeout',30))
    if not all(math.isfinite(value) and value>0 for value in (timeout,interval,request_timeout)) or timeout>600:
        raise RuntimeError('verification/request timeout and poll interval must be positive finite seconds, deadline <= 600')
    max_requests=settings.get('verify_max_requests',DEFAULT_REQUESTS)
    poll_cap=settings.get('verify_max_poll_requests',DEFAULT_POLL_REQUESTS)
    attempts=settings.get('verify_artifact_attempts',2)
    if type(max_requests) is not int or not 1<=max_requests<=MAX_REQUESTS:
        raise RuntimeError(f'verification request budget must be an integer from 1 to {MAX_REQUESTS}')
    if type(poll_cap) is not int or not 1<=poll_cap<=MAX_POLL_REQUESTS:
        raise RuntimeError(f'verification poll request budget must be an integer from 1 to {MAX_POLL_REQUESTS}')
    if type(attempts) is not int or not 1<=attempts<=MAX_ARTIFACT_ATTEMPTS:
        raise RuntimeError(f'verification artifact attempts must be an integer from 1 to {MAX_ARTIFACT_ATTEMPTS}')
    deadline=time.monotonic()+timeout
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
    bounded('setup',1) # installation auth POST
    _production(read('setup'),repo,branch,commit)
    issue=context['issueId']
    latest=_committed_latest(read('setup'),repo,commit,issue)
    public=strict_json(committed(bounded('setup',1),commit,f'data/issues/{issue}.json'))
    parity(public,context)
    # Reserve all possible readiness polls and full HTML passes before any live GET.
    pass_cost=11 if mode=='cloudflare-check-run' else 46
    required=requests+poll_cap+attempts*pass_cost
    if required>max_requests:
        raise RuntimeError(f'two-page readback exceeds production verification request budget: required={required} available={max_requests}')
    def wait_pending(exc):
        remaining=deadline-time.monotonic()
        reason=str(exc) if isinstance(exc,_Pending) else 'production read transport failure'
        if remaining<=0:raise RuntimeError(f'production verification timed out: {reason}') from None
        time.sleep(min(interval,remaining))
        if deadline-time.monotonic()<=0:
            raise RuntimeError(f'production verification timed out: {reason}') from None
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
        if fresh!=deployment:raise RuntimeError('production deployment evidence changed during readback')
        stale=None
        for path,expected,homepage in (('',latest,True),(f'issues/{issue}/',issue,False)):
            try:
                raw,_=live(bounded('artifact',1),path)
                _smoke(raw,expected,homepage=homepage)
            except _Deadline:raise
            except (RuntimeError,URLError,TimeoutError):
                if stale is None:stale='live HTML smoke failed: '+(path or '/')
        try:
            current=(_cloudflare(read('artifact'),settings,repo,branch,commit) if mode=='cloudflare-check-run'
                     else _deployments(read('artifact'),settings,repo,commit))
            if current!=fresh and stale is None:stale='production deployment evidence changed during live readback'
        except _Pending:
            if stale is None:stale='production deployment evidence pending after live readback'
        _production(read('artifact'),repo,branch,commit)
        if stale:
            if attempt+1==attempts:
                raise RuntimeError(f'production verification artifact attempts exhausted: required={attempts+1} available={attempts}; {stale}')
            wait_pending(_Pending(stale));continue
        bounded('artifact',0)
        parity(public,context)
        return dict(verified=True,production=True,https=True,homepageLatestIssue=latest,
                    issueSectionsPresent=True,issueId=issue,reviewedSha256=context['reviewedSha256'],
                    commit=commit,url=f'https://twihn.com/issues/{issue}/',
                    requestBudgetUsed=requests,requestBudget=max_requests,pollRequestsUsed=poll_used,
                    pollRequestBudget=poll_cap,artifactRequestsUsed=artifact_used,artifactAttempts=attempt+1,**fresh)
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