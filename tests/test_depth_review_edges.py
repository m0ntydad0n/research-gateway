"""Boundary regressions from the independent depth review."""
import httpx
import pytest

from rgw.adapters.tier1 import academic as acad
from rgw.adapters.tier1 import company_finance as cf
from rgw.adapters.tier1 import gov_public as gov


def test_xml_rejects_utf16_entity_declarations():
    xml = '<!DOCTYPE root [<!ENTITY demo "expanded">]><root>&demo;</root>'
    response = httpx.Response(200, content=xml.encode('utf-16'))
    with pytest.raises(ValueError, match='XXE|encoding'):
        acad._parse_xml_strict(response, 'test')


def test_qcew_rejects_unsupported_size_before_network(monkeypatch):
    monkeypatch.setattr(gov.httpx, 'get', lambda *a, **k: pytest.fail('unexpected network'))
    env = gov.macro_bls(dataset='qcew', area_fips='06073', size_code='3', year=2025)
    assert not env.ok and 'size' in env.error.lower()


def test_qcew_malformed_number_is_not_missing():
    with pytest.raises(ValueError, match='avg_wkly_wage'):
        gov._parse_qcew_num({'avg_wkly_wage': 'broken'}, 'avg_wkly_wage', int, False)


def test_smartrecruiters_continuation_does_not_skip_unshown_matches(monkeypatch):
    jobs = [{'id': str(i), 'name': f'Engineer {i}'} for i in range(100)]
    def get(url, params=None, **kwargs):
        off = params['offset']
        return httpx.Response(200, json={'content': jobs[off:off + 100], 'totalFound': 100}, request=httpx.Request('GET', url))
    monkeypatch.setattr(cf.httpx, 'get', get)
    first = cf.jobs_ats_board('smartrecruiters', 'example', limit=2)
    assert first.ok and first.data['next_offset'] == 2 and first.data['has_more'] is True
    second = cf.jobs_ats_board('smartrecruiters', 'example', limit=2, offset=first.data['next_offset'])
    assert second.data['items'][0]['title'] == 'Engineer 2'


def test_smartrecruiters_unknown_total_is_not_page_count(monkeypatch):
    jobs = [{'id': str(i), 'name': f'Engineer {i}'} for i in range(100)]
    monkeypatch.setattr(cf.httpx, 'get', lambda url, **kw: httpx.Response(200, json={'content': jobs}, request=httpx.Request('GET', url)))
    env = cf.jobs_ats_board('smartrecruiters', 'example', limit=100)
    assert env.ok and env.data['total_open'] is None
    assert env.data['has_more'] is None and env.data['next_offset'] == 100
    assert 'unknown' in env.markdown.lower()


def test_qcew_ranged_industry_uses_documented_filename(monkeypatch):
    from test_depth_coverage import _SAMPLE_QCEW_CSV
    seen = []
    def get(url, **kwargs):
        seen.append(url)
        return httpx.Response(200, text=_SAMPLE_QCEW_CSV.replace(',484,', ',31-33,'), request=httpx.Request('GET', url))
    monkeypatch.setattr(gov.httpx, 'get', get)
    env = gov.macro_bls(dataset='qcew', industry_code='31-33', year=2025)
    assert env.ok and seen[0].endswith('/industry/31_33.csv')
    assert env.data['rows'][0]['industry_code'] == '31-33'


def test_pubmed_inferred_pmc_rejects_conflicting_pmid(monkeypatch):
    def get(url, params=None, **kwargs):
        if params['db'] == 'pubmed':
            xml = '<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>1</PMID></MedlineCitation><PubmedData><ArticleIdList><ArticleId IdType="pmc">PMC2</ArticleId></ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>'
        else:
            xml = '<pmc-articleset><article><front><article-meta><article-id pub-id-type="pmcid">PMC2</article-id><article-id pub-id-type="pmid">3</article-id></article-meta></front><body><p>Other paper.</p></body></article></pmc-articleset>'
        return httpx.Response(200, text=xml, request=httpx.Request('GET', url))
    monkeypatch.setattr(acad.httpx, 'get', get)
    env = acad.research_pubmed(pmid='1')
    assert not env.ok and 'mismatch' in env.error.lower()


def test_pmc_mixed_body_retains_direct_paragraphs(monkeypatch):
    xml = '<pmc-articleset><article><front><article-meta><article-id pub-id-type="pmcid">PMC2</article-id></article-meta></front><body><p>Unheaded introduction.</p><sec><title>Methods</title><p>Protocol.</p></sec><p>Final note.</p></body></article></pmc-articleset>'
    monkeypatch.setattr(acad.httpx, 'get', lambda url, **kw: httpx.Response(200, text=xml, request=httpx.Request('GET', url)))
    env = acad.research_pubmed(pmcid='PMC2')
    assert env.ok
    assert 'Unheaded introduction.' in env.markdown and 'Final note.' in env.markdown
    assert env.markdown.index('Unheaded introduction.') < env.markdown.index('Protocol.') < env.markdown.index('Final note.')


def test_qcew_annual_rejected_before_network(monkeypatch):
    calls = []
    def get(url, **kw):
        calls.append(url)
        return httpx.Response(200, text='area_fips,annual_avg_estabs\n06073,10\n', request=httpx.Request('GET', url))
    monkeypatch.setattr(gov.httpx, 'get', get)
    env = gov.macro_bls(dataset='qcew', area_fips='06073', year=2025, quarter='a')
    assert not env.ok and not calls and 'quarter' in env.error.lower()


def test_tga_missing_unit_metadata_does_not_invent_millions(monkeypatch):
    payload = {'data': [{'record_date': '2025-01-02', 'account_type': 'Closing', 'open_today_bal': '100', 'close_today_bal': 'null'}]}
    monkeypatch.setattr(gov.httpx, 'get', lambda url, **kw: httpx.Response(200, json=payload, request=httpx.Request('GET', url)))
    env = gov.macro_treasury_fiscal(dataset='tga')
    assert env.ok and env.data['units'] is None
    assert 'unspecified' in env.markdown.lower() and 'millions' not in env.markdown.lower()
