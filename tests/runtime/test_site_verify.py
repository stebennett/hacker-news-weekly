"""The two-page production smoke and its separate exact-deployment gate."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime import site_verify as site
from runtime.orchestrator import Issue, RuntimeError, digest
from test_runtime import reviewed


class SmokeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        issue = Issue.resolve('2026-11-13')
        review = Path(self.temp.name) / 'review.json'
        data = reviewed(issue)
        review.write_text(json.dumps(data))
        self.context = dict(issueId=issue.issue_id, revision=1, start=issue.start, end=issue.end,
                            reviewed=str(review), reviewedSha256=digest(review.read_bytes()), commit='a'*40)
        self.public = dict(issueId=issue.issue_id, revision=1,
                           window=dict(start=issue.start, end=issue.end), sections=[], items={})
        for section, name in zip(data['sections'], ('votes', 'comments', 'ask', 'show')):
            self.public['sections'].append(dict(id=name, itemIds=[str(x['id']) for x in section['items']]))
            for x in section['items']:
                self.public['items'][x['id']] = dict(title=x['title'], score=x['score'], comments=x['comments'],
                    story=x['story'], discussion=x['discussion'], submittedAt=x['created'], sourceUrl=x['url'])
        self.settings = dict(repository='owner/repo', deployment_evidence='cloudflare-check-run',
                             verify_timeout=0.2, poll_interval=0.001)
        app = dict(id=site.CLOUDFLARE_APP_ID, slug=site.CLOUDFLARE_APP_SLUG)
        self.check = dict(id=123, name='Cloudflare Pages', head_sha='a'*40, status='completed',
                          conclusion='success', app=app, check_suite=dict(id=456),
                          external_id='8396c9cb-b6d2-4e59-a20d-66fc811fbc23',
                          details_url='https://dash.cloudflare.com/?to=/account/pages/view/twihn/8396c9cb-b6d2-4e59-a20d-66fc811fbc23')
        self.suite = dict(id=456, head_branch='main', head_sha='a'*40, app=app)
        self.records = [self.check]
        self.latest = '2026-11-13'
        self.reads = []
        self.http = []

    def page(self, issue, *, homepage=False):
        sections = ''.join(f'<section aria-labelledby="section-{name}"><h2 id="section-{name}">{name}</h2></section>'
                           for name in ('votes', 'comments', 'ask', 'show'))
        link = f'<a href="/issues/{issue}/">{issue}</a>' if homepage else ''
        return (f'<!doctype html><html><body><main><article><h1>Week of {issue}</h1>'
                f'{sections}{link}</article></main></body></html>').encode()

    def api(self, settings, path):
        self.reads.append(path)
        if '/contents/' in path:
            return dict(type='file', encoding='base64', content=base64.b64encode(json.dumps(self.public).encode()).decode())
        if '/git/trees/' in path:
            return dict(truncated=False, tree=[dict(path=f'data/issues/{name}.json', type='blob')
                                               for name in set(('2026-11-13', self.latest))])
        if '/check-runs?' in path:return dict(total_count=len(self.records), check_runs=self.records)
        if '/check-runs/' in path:return self.check
        if '/check-suites/' in path:return self.suite
        if '/commits/' in path:return dict(sha='a'*40)
        raise AssertionError(path)

    def live(self, settings, path):
        self.http.append(path)
        if path == '':return self.page(self.latest, homepage=True), dict(url='https://twihn.com/')
        if path == 'issues/2026-11-13/':return self.page('2026-11-13'), dict(url='https://twihn.com/'+path)
        raise AssertionError('third HTTP route: '+path)

    def verify(self, live=None):
        with patch.object(site, 'api', self.api), patch.object(site, 'live', live or self.live):
            return site.verify(self.settings, self.context)

    def test_two_html_gets_only_and_minimal_evidence(self):
        result=self.verify()
        self.assertEqual(self.http, ['', 'issues/2026-11-13/'])
        self.assertEqual(result['homepageLatestIssue'], self.latest)
        self.assertIs(result['issueSectionsPresent'], True)
        self.assertEqual(result['deploymentId'], self.check['external_id'])
        self.assertEqual(result['commit'], self.context['commit'])
        self.assertEqual(result['url'], 'https://twihn.com/issues/2026-11-13/')
        self.assertFalse({'artifacts','tagging','checkedPaths','manifestMatched','jsonMatched','htmlMatched','cacheChecked'} & result.keys())
        self.assertEqual(result['requestBudgetUsed'], len(self.reads)+1+len(self.http))
        self.assertTrue(all('/contents/data/issues/' in path or '/git/trees/' in path or
                            '/commits/' in path or '/check-runs/' in path or '/check-suites/' in path
                            for path in self.reads))

    def test_historical_issue_on_newer_homepage(self):
        self.latest='2026-12-11'
        self.assertEqual(self.verify()['homepageLatestIssue'], '2026-12-11')
        self.assertEqual(self.http, ['', 'issues/2026-11-13/'])

    def test_stale_homepage_and_wrong_or_hidden_latest_link_fail(self):
        self.latest='2026-12-11'
        for change in ('old-heading','wrong-link','hidden-link','template-link','missing-link'):
            with self.subTest(change=change):
                self.http=[]
                def live(settings,path):
                    raw,details=self.live(settings,path)
                    if path!='':return raw,details
                    if change=='old-heading':raw=raw.replace(b'Week of 2026-12-11',b'Week of 2026-11-13')
                    elif change=='wrong-link':raw=raw.replace(b'/issues/2026-12-11/',b'/issues/2026-11-13/')
                    elif change=='hidden-link':raw=raw.replace(b'<a href=',b'<a hidden href=')
                    elif change=='template-link':raw=raw.replace(b'<a href=',b'<template><a href=').replace(b'</a>',b'</a></template>')
                    else:raw=raw.replace(b'<a href="/issues/2026-12-11/">2026-12-11</a>',b'')
                    return raw,details
                with self.assertRaises(RuntimeError):self.verify(live)

    def test_missing_hidden_duplicate_or_hollow_issue_sections_fail(self):
        for change in ('missing','hidden','template','duplicate','outside-main','hollow'):
            with self.subTest(change=change):
                def live(settings,path):
                    raw,details=self.live(settings,path)
                    if path=='':return raw,details
                    section=b'<section aria-labelledby="section-votes"><h2 id="section-votes">votes</h2></section>'
                    if change=='missing':raw=raw.replace(section,b'')
                    elif change=='hidden':raw=raw.replace(section,section.replace(b'<section ',b'<section hidden '))
                    elif change=='template':raw=raw.replace(section,b'<template>'+section+b'</template>')
                    elif change=='duplicate':raw=raw.replace(section,section+section)
                    elif change=='outside-main':raw=raw.replace(section,b'').replace(b'</main>',b'</main>'+section)
                    else:raw=raw.replace(section,b'<span id="section-votes">votes</span>')
                    return raw,details
                with self.assertRaises(RuntimeError):self.verify(live)

    def test_interstitial_and_unbalanced_markup_fail(self):
        for bad in (b'<html><body>Just a moment</body></html>', b'<h1>Week of 2026-11-13</h1>',
                    self.page('2026-11-13')[:-14], self.page('2026-11-13').replace(b'<h1>',b'<h1 hidden>')):
            with self.subTest(bad=bad[:30]):
                def live(settings,path):
                    raw,details=self.live(settings,path)
                    return (bad if path.startswith('issues/') else raw),details
                with self.assertRaises(RuntimeError):self.verify(live)

    def test_source_parity_and_latest_tree_fail_closed(self):
        self.latest='2026-11-06'
        with self.assertRaises(RuntimeError):self.verify()
        self.latest='2026-11-13'
        self.public['items']['1']['story']='wrong'
        with self.assertRaises(RuntimeError):self.verify()
        self.public['items']['1']['story']=reviewed(Issue.resolve('2026-11-13'))['sections'][0]['items'][0]['story']
        def api(settings,path):
            response=self.api(settings,path)
            if '/git/trees/' in path:response['truncated']=True
            return response
        with patch.object(site,'api',api),patch.object(site,'live',self.live),self.assertRaises(RuntimeError):
            site.verify(self.settings,self.context)

    def test_budget_reserves_both_routes_before_http(self):
        self.settings['verify_max_requests']=8
        with self.assertRaisesRegex(RuntimeError,'request budget'):self.verify()
        self.assertEqual(self.http,[])

    def test_trusted_cloudflare_identity_and_latest_check_after_html(self):
        for field,value in (('conclusion','failure'),('head_sha','b'*40),('app',dict(id=1,slug='fake'))):
            with self.subTest(field=field),patch.dict(self.check,{field:value}),self.assertRaises(RuntimeError):
                self.verify()
        with patch.dict(self.suite,head_branch='preview'),self.assertRaises(RuntimeError):self.verify()
        def live(settings,path):
            raw,details=self.live(settings,path)
            self.records=[dict(self.check,id=124,conclusion='failure')]
            return raw,details
        with self.assertRaises(RuntimeError):self.verify(live)

    def test_frozen_review_mutation_during_html_read_fails(self):
        def live(settings,path):
            if path=='':Path(str(self.context['reviewed'])).write_text('{}')
            return self.live(settings,path)
        with self.assertRaisesRegex(RuntimeError,'digest'):
            self.verify(live)

    def test_main_move_after_live_html_fails(self):
        def api(settings,path):
            response=self.api(settings,path)
            if path.endswith('/commits/main') and self.http: return dict(sha='b'*40)
            return response
        with patch.object(site,'api',api),patch.object(site,'live',self.live),self.assertRaises(RuntimeError):
            site.verify(self.settings,self.context)

    def test_resolve_remains_frozen_review_parity(self):
        with patch.object(site,'api',self.api):self.assertEqual(site.resolve(self.settings,self.context),dict(commit='a'*40))
        self.public['items']['1']['story']='tampered'
        with patch.object(site,'api',self.api),self.assertRaises(RuntimeError):site.resolve(self.settings,self.context)

    def test_resolve_and_verify_refuse_configured_preview_branch(self):
        self.settings['production_branch']='preview'
        self.suite['head_branch']='preview'
        with patch.object(site,'api',self.api),patch.object(site,'live',self.live):
            for action in (site.resolve,site.verify):
                with self.subTest(action=action.__name__),self.assertRaisesRegex(RuntimeError,'restricted to production main'):
                    action(self.settings,self.context)
        self.assertEqual(self.reads,[])
        self.assertEqual(self.http,[])
        self.settings['production_branch']='main'
        self.suite['head_branch']='main'
        with patch.object(site,'api',self.api),patch.object(site,'live',self.live):
            self.assertEqual(site.resolve(self.settings,self.context),dict(commit='a'*40))
            self.assertTrue(site.verify(self.settings,self.context)['verified'])

    def test_stale_homepage_retries_two_pages_without_extra_routes(self):
        self.settings.update(verify_timeout=2,poll_interval=0.001)
        calls=[]
        def live(settings,path):
            calls.append(path)
            raw,details=self.live(settings,path)
            if len(calls)==1:raw=raw.replace(b'Week of 2026-11-13',b'Week of 2026-11-06')
            return raw,details
        result=self.verify(live)
        self.assertEqual(result['artifactAttempts'],2)
        self.assertEqual(calls,['','issues/2026-11-13/','','issues/2026-11-13/'])

    def test_no_redirect_opener(self):
        opener=getattr(site.urlopen,'__self__',None)
        assert opener is not None
        redirects=[handler for handler in opener.handlers if hasattr(handler,'redirect_request')]
        self.assertEqual(len(redirects),1)
        with self.assertRaisesRegex(RuntimeError,'redirect refused'):
            redirects[0].redirect_request(site.Request('https://twihn.com/'),None,302,'Found',{},
                                          'https://preview.example/')

    def test_hidden_nested_heading_text_does_not_count(self):
        raw=self.page('2026-11-13').replace(b'Week of 2026-11-13',
                                               b'<span hidden>Week of 2026-11-13</span>')
        with self.assertRaises(RuntimeError):site._smoke(raw,'2026-11-13',homepage=False)

    def test_landmarks_inside_inert_fallbacks_or_closed_dialog_do_not_count(self):
        issue='2026-11-13'
        for tag in ('noembed','noframes','dialog'):
            for homepage in (True,False):
                with self.subTest(tag=tag,homepage=homepage):
                    raw=self.page(issue,homepage=homepage)
                    raw=raw.replace(b'<main>',f'<main><{tag}>'.encode(),1)
                    raw=raw.replace(b'</main>',f'</{tag}></main>'.encode(),1)
                    with self.assertRaisesRegex(RuntimeError,'HTML smoke missing or incorrect issue heading|hidden or misplaced HTML heading'):
                        site._smoke(raw,issue,homepage=homepage)
        # The open attribute makes a dialog's contents renderable at the HTML level.
        raw=self.page(issue,homepage=True).replace(b'<main>',b'<main><dialog open>')
        raw=raw.replace(b'</main>',b'</dialog></main>')
        site._smoke(raw,issue,homepage=True)

    def test_inert_or_closed_landmarks_cannot_supply_missing_link_or_section(self):
        issue='2026-11-13'
        for tag in ('noembed','noframes','dialog'):
            with self.subTest(tag=tag):
                link=f'<a href="/issues/{issue}/">{issue}</a>'.encode()
                homepage=self.page(issue,homepage=True).replace(link,f'<{tag}>'.encode()+link+f'</{tag}>'.encode())
                with self.assertRaisesRegex(RuntimeError,'homepage latest issue link missing'):
                    site._smoke(homepage,issue,homepage=True)
                section=b'<section aria-labelledby="section-votes"><h2 id="section-votes">votes</h2></section>'
                page=self.page(issue).replace(section,f'<{tag}>'.encode()+section+f'</{tag}>'.encode())
                with self.assertRaisesRegex(RuntimeError,'hollow issue section|issue sections missing|hidden or misplaced issue section'):
                    site._smoke(page,issue,homepage=False)

    def test_closed_details_landmarks_cannot_supply_heading_link_or_sections(self):
        issue='2026-11-13'
        heading=f'<h1>Week of {issue}</h1>'.encode()
        link=f'<a href="/issues/{issue}/">{issue}</a>'.encode()
        section=b'<section aria-labelledby="section-votes"><h2 id="section-votes">votes</h2></section>'
        cases=(('heading',self.page(issue),heading,False,'HTML heading'),
               ('link',self.page(issue,homepage=True),link,True,'homepage latest issue link missing'),
               ('section',self.page(issue),section,False,'issue section'),
               ('summary-link',self.page(issue,homepage=True),link,True,'homepage latest issue link missing'))
        for name,page,landmark,homepage,error in cases:
            with self.subTest(name=name):
                if name=='summary-link':
                    closed=page.replace(landmark,b'<details><summary>'+landmark+b'</summary></details>')
                    opened=page.replace(landmark,b'<details open><summary>'+landmark+b'</summary></details>')
                else:
                    closed=page.replace(landmark,b'<details><summary>More</summary>'+landmark+b'</details>')
                    opened=page.replace(landmark,b'<details open><summary>More</summary>'+landmark+b'</details>')
                with self.assertRaisesRegex(RuntimeError,error):site._smoke(closed,issue,homepage=homepage)
                site._smoke(opened,issue,homepage=homepage)

    def test_legacy_deployment_identity_remains_available(self):
        self.settings['deployment_evidence']='deployments'
        def api(settings,path):
            self.reads.append(path)
            if '/deployments?' in path:return [dict(id=7,sha='a'*40,environment='Production')]
            if '/statuses?' in path:return [dict(state='success')]
            return self.api(settings,path)
        with patch.object(site,'api',api),patch.object(site,'live',self.live):
            self.assertEqual(site.verify(self.settings,self.context)['deploymentId'],'7')
        self.assertEqual(self.http,['','issues/2026-11-13/'])

    def test_live_http_200_no_redirect_and_size_limit(self):
        class Response:
            status=200
            headers={'Content-Type':'text/html; charset=utf-8'}
            def geturl(self):return 'https://twihn.com/'
            def read(self,size):return b'<!doctype html>'
            def __enter__(self):return self
            def __exit__(self,*args):pass
        response=Response()
        with patch.object(site,'urlopen',return_value=response):
            self.assertEqual(site.live(dict(timeout=1),'')[0],b'<!doctype html>')
            response.status=503
            with self.assertRaises(RuntimeError):site.live(dict(timeout=1),'')
            response.status=200
            response.geturl=lambda:'https://preview.example/'
            with self.assertRaises(RuntimeError):site.live(dict(timeout=1),'')
            response.geturl=lambda:'https://twihn.com/'
            response.read=lambda size:b'x'* (size+1)
            with self.assertRaises(RuntimeError):site.live(dict(timeout=1),'')

    def test_live_rejects_non_html_content_type_even_with_html_bytes(self):
        page=self.page('2026-11-13',homepage=True)
        class Response:
            status=200
            def __init__(self, content_type):self.headers={'Content-Type':content_type,'X-Content-Type-Options':'nosniff'}
            def geturl(self):return 'https://twihn.com/'
            def read(self,size):return page[:size]
            def __enter__(self):return self
            def __exit__(self,*args):pass
        for content_type in ('text/plain; charset=utf-8','application/octet-stream',None):
            with self.subTest(content_type=content_type),patch.object(site,'urlopen',return_value=Response(content_type)):
                with self.assertRaisesRegex(RuntimeError,'Content-Type'):
                    site.live(dict(timeout=1),'')
        with patch.object(site,'urlopen',return_value=Response('text/html; charset=utf-8')):
            self.assertEqual(site.live(dict(timeout=1),'')[0],page)


if __name__=='__main__':unittest.main()
