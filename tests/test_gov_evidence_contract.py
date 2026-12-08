"""Regression probes from the independent Phase 2 evidence review."""
import httpx
import pytest
from rgw.adapters.tier1 import gov_public as gov

CASES = [
    (gov.gov_federal_register, {"query": "test"}),
    (gov.gov_federal_register, {"document_number": "2026-00001"}),
    (gov.gov_ecfr, {"query": "hours"}),
    (gov.gov_ecfr, {"mode": "titles"}),
    (gov.gov_usaspending, {"query": "cloud"}),
    (gov.org_nonprofit_990, {"query": "test"}),
    (gov.org_nonprofit_990, {"ein": "530196605"}),
    (gov.macro_bls, {}),
    (gov.macro_treasury_fiscal, {}),
]

@pytest.mark.parametrize("fn,params", CASES)
@pytest.mark.parametrize("payload", [{"error": "unavailable"}, {}, {"status": "REQUEST_SUCCEEDED"}])
def test_missing_schema_is_not_success(monkeypatch, fn, params, payload):
    monkeypatch.setattr(gov, "_ECFR_TITLES_CACHE", {"fetched_at": 0.0, "titles": []})
    def response(url, **kwargs):
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))
    monkeypatch.setattr(gov.httpx, "get", response)
    monkeypatch.setattr(gov.httpx, "post", response)
    env = fn(**params)
    assert not env.ok
    assert not env.citations

@pytest.mark.parametrize("fn,params,payload", [
    (gov.gov_federal_register, {"query": "test"}, {"results": []}),
    (gov.gov_ecfr, {"query": "test"}, {"results": []}),
    (gov.gov_usaspending, {"query": "test"}, {"results": []}),
    (gov.org_nonprofit_990, {"query": "test"}, {"organizations": []}),
    (gov.macro_treasury_fiscal, {}, {"data": []}),
])
def test_explicit_empty_result_is_valid(monkeypatch, fn, params, payload):
    def response(url, **kwargs):
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))
    monkeypatch.setattr(gov.httpx, "get", response)
    monkeypatch.setattr(gov.httpx, "post", response)
    assert fn(**params).ok


@pytest.mark.parametrize("xml", [
    '<html><body><p>Access denied</p></body></html>', '<error/>',
    '<DIV8 TYPE="SECTION" N="999.9"><P>Wrong section</P></DIV8>',
    '<DIV8 TYPE="SECTION" N="395.3"><HEAD>Heading only</HEAD></DIV8>',
])
def test_ecfr_requires_requested_regulation(monkeypatch, xml):
    monkeypatch.setattr(gov.httpx, "get", lambda url, **kw: httpx.Response(
        200, text=xml, request=httpx.Request("GET", url)))
    env = gov.gov_ecfr(title=49, section="395.3", date="2020-01-01")
    assert not env.ok
    assert not env.citations


@pytest.mark.parametrize('params', [
    {'query': 'hours'}, {'mode': 'search', 'query': 'hours'},
    {'mode': 'titles'}, {},
])
def test_ecfr_rejects_unsupported_historical_modes(monkeypatch, params):
    calls = []
    def response(url, **kw):
        calls.append(url)
        return httpx.Response(200, json={'results': [], 'titles': [
            {'number': 49, 'name': 'Transportation'}]}, request=httpx.Request('GET', url))
    monkeypatch.setattr(gov, '_ECFR_TITLES_CACHE', {'fetched_at': 0.0, 'titles': []})
    monkeypatch.setattr(gov.httpx, 'get', response)
    env = gov.gov_ecfr(date='2020-01-01', **params)
    assert not env.ok
    assert not env.citations
    assert calls == []
    assert 'date' in (env.error or '')


def test_ecfr_historical_citation(monkeypatch):
    xml = '<DIV8 TYPE="SECTION" N="395.3"><HEAD>Driving</HEAD><P>Historical rule text.</P></DIV8>'
    monkeypatch.setattr(gov.httpx, "get", lambda url, **kw: httpx.Response(
        200, text=xml, request=httpx.Request("GET", url)))
    env = gov.gov_ecfr(title=49, section="395.3", date="2020-01-01")
    assert env.ok
    assert '/on/2020-01-01/' in env.citations[0].url
    assert '/current/' not in env.citations[0].url


def test_ecfr_local_filter_discloses_incomplete_coverage(monkeypatch):
    payload = {'results': [{'hierarchy': {'title': '29', 'section': '785.7'}}], 'meta': {'total_count': 100}}
    monkeypatch.setattr(gov.httpx, 'get', lambda url, **kw: httpx.Response(
        200, json=payload, request=httpx.Request('GET', url)))
    env = gov.gov_ecfr('hours', title=49, limit=1)
    assert env.ok
    assert env.data['coverage'] == 'partial'
    assert 'incomplete' in env.markdown.lower()


@pytest.mark.parametrize('sid,params', [
    ('gov.federal_register', {'query': 123}),
    ('macro.bls', {'start_year': 'bad'}),
    ('macro.bls', {'soc': 'junk53-3032suffix'}),
    ('org.nonprofit_990', {'ein': 'garbage53-0196605suffix'}),
    ('macro.bls', {'start_year': 2026, 'end_year': 2020}),
    ('gov.ecfr', {'title': 49, 'section': '395.3', 'date': '../../wrong'}),
])
def test_invalid_inputs_return_failure_without_network(monkeypatch, tmp_path, sid, params):
    from rgw.core.router import Gateway
    calls = []
    def response(url, **kw):
        calls.append(url)
        return httpx.Response(200, json={}, request=httpx.Request('GET', url))
    monkeypatch.setattr(gov.httpx, 'get', response)
    monkeypatch.setattr(gov.httpx, 'post', response)
    env = Gateway(state_dir=tmp_path, daemon_url='').call(sid, params, no_cache=True)
    assert not env.ok
    assert calls == []


@pytest.mark.parametrize('messages', [[], ['Series does not exist']])
def test_bls_empty_observations_are_not_evidence(monkeypatch, messages):
    payload = {'status': 'REQUEST_SUCCEEDED', 'message': messages, 'Results': {'series': [
        {'seriesID': 'CUUR0000SA0', 'data': []}
    ]}}
    monkeypatch.setattr(gov.httpx, 'post', lambda url, **kw: httpx.Response(
        200, json=payload, request=httpx.Request('POST', url)))
    env = gov.macro_bls()
    assert not env.ok
    assert not env.citations
    assert 'no observations' in env.error.lower()
    for message in messages:
        assert message in env.error


def test_bls_sanitizes_all_output_and_hash(monkeypatch):
    from rgw.core.models import sha256_text
    payload = {'status': 'REQUEST_SUCCEEDED', 'Results': {'series': [
        {'seriesID': 'CUUR0000SA0', 'data': [{'year':'2025', 'period':'M01', 'periodName':'Jan\u202e<!--hidden-->', 'value':'300'}]}
    ]}}
    monkeypatch.setattr(gov.httpx, 'post', lambda url, **kw: httpx.Response(200, json=payload, request=httpx.Request('POST', url)))
    env = gov.macro_bls()
    assert env.ok
    assert '\u202e' not in env.model_dump_json()
    assert '<!--' not in env.model_dump_json()
    assert env.content_hash == sha256_text(env.markdown)


def test_treasury_sanitizes_external_strings(monkeypatch):
    payload = {'data': [{'record_date':'2025-01-01', 'security_desc':'Bonds\u202e<!--hidden-->'}]}
    monkeypatch.setattr(gov.httpx, 'get', lambda url, **kw: httpx.Response(200, json=payload, request=httpx.Request('GET', url)))
    env = gov.macro_treasury_fiscal('rates')
    assert env.ok
    assert '\u202e' not in env.model_dump_json()
    assert '<!--' not in env.model_dump_json()
