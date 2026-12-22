"""Only explicit evidence can establish zero results. Keep usable neighbors."""
from functools import partial

import httpx
import pytest

from rgw.adapters.tier1 import community_media as cm, health_legal as hl, knowledge_google as kg, news_social as ns
from rgw.core.coverage import build_envelope_coverage
from rgw.core.router import Gateway


@pytest.fixture
def replies(monkeypatch):
    for mod in (hl, kg):
        monkeypatch.setattr(mod, 'load_env_key', lambda *_: 'synthetic')
    queue = []

    def get(url, **kwargs):
        if not queue:
            pytest.fail('Unexpected fallback or retry')
        payload = queue.pop(0)
        return httpx.Response(200, json=payload, request=httpx.Request('GET', url))

    monkeypatch.setattr(httpx, 'get', get)
    return queue


@pytest.mark.parametrize('source,params,key', [
    ('news.gdelt', {'timespan': '3m'}, 'articles'),
    ('news.gdelt', {'timespan': '1d'}, 'articles'),
    ('web.google_intel', {'mode': 'factcheck'}, 'claims'),
])
def test_ambiguous_object_is_not_an_outage_or_a_zero(replies, tmp_path, source, params, key):
    gw = Gateway(state_dir=tmp_path, daemon_url='')
    params = dict(params, query='example')
    replies.append({})
    ambiguous = gw.call(source, params)
    assert not ambiguous.ok and ambiguous.stage == 'ambiguous_response'
    assert ambiguous.coverage['availability'] == 'unavailable' and 'unknown' in (ambiguous.error or '')
    replies.append({key: []})
    empty = gw.call(source, params)
    assert empty.ok and not empty.cached and empty.coverage['availability'] == 'empty'
    assert gw.call(source, params).cached


@pytest.mark.parametrize('body,missing', [
    ({'error': {'code': 'no-such-entity'}}, True),
    ({'entities': {'Q17': {'missing': ''}}}, True),
    ({'error': {'code': 'busy'}}, False), ({}, False), ({'entities': {}}, False),
])
def test_entity_absence_requires_a_specific_signal(replies, body, missing):
    replies.append(body)
    result = kg.research_wikidata(mode='entity', qid='Q17')
    assert not result.ok and (result.stage == 'not_found') == missing


CASES = [
    (hl.gov_census_legal, 'results', {'caseName': 'One', 'absolute_url': '/opinion/1/'}, {'absolute_url': '/opinion/2/'}),
    (cm.media_podcasts, 'results', {'collectionName': 'One', 'feedUrl': 'https://a.example/rss'}, {'feedUrl': 'https://b.example/rss'}),
    (kg.books_openlibrary, 'docs', {'key': '/works/OL1W', 'title': 'One'}, {'key': '/works/OL2W'}),
    (partial(kg.books_openlibrary, mode='authors'), 'docs', {'key': 'OL1A', 'name': 'One'}, {'key': 'OL2A'}),
    (partial(kg.web_google_intel, mode='kg'), 'itemListElement', {'result': {'name': 'One', 'url': 'https://a.example/'}}, {'result': {'url': 'https://b.example/'}}),
    (partial(kg.web_google_intel, mode='books'), 'items', {'volumeInfo': {'title': 'One', 'infoLink': 'https://a.example/'}}, {'volumeInfo': {'infoLink': 'https://b.example/'}}),
    (ns.news_gdelt, 'articles', {'title': 'One', 'url': 'https://a.example/'}, {'title': ' ', 'url': 'https://b.example/'}),
]


@pytest.mark.parametrize('lookup,key,good,unnamed', CASES)
def test_mixed_page_retains_identifiable_records(replies, lookup, key, good, unnamed):
    replies.append({key: [good, unnamed, {}, None]})
    env = lookup(query='example')
    assert env.ok and env.data['count'] == 2 and len(env.citations) == 2
    assert env.citations[1].title.strip() and 'One' in env.citations[0].title
    assert build_envelope_coverage(env)['availability'] == 'partial'
    assert env.data['skipped_records'] == 2 and 'Partial' in (env.markdown or '')
    assert env.data['missing_labels'] == 1


@pytest.mark.parametrize('lookup,key,good,unnamed', CASES)
def test_unrequested_tail_cannot_erase_the_first_item(replies, lookup, key, good, unnamed):
    replies.append({key: [good, None]})
    env = lookup(query='example', limit=1)
    assert env.ok and env.data['count'] == 1 and len(env.citations) == 1
    assert build_envelope_coverage(env)['availability'] == 'partial'
    assert 'Partial' in (env.markdown or '')


@pytest.mark.parametrize('lookup,payload', [
    (kg.books_openlibrary, {'numFound': 2, 'docs': []}),
    (kg.books_openlibrary, {'docs': [{'key': ' ', 'title': ' '}]}),
    (hl.gov_census_legal, {'count': 3, 'results': []}),
    (partial(kg.web_google_intel, mode='books'), {'totalItems': 2, 'items': []}),
])
def test_no_credible_zero_or_identity(replies, lookup, payload):
    replies.append(payload)
    assert not lookup(query='example').ok


def test_census_clipping_is_visible(replies):
    replies.append([['NAME', 'state'], ['First', '01'], ['short']])
    env = hl.gov_census_legal(dataset='census_acs', variables='NAME', limit=1)
    assert env.ok and env.data['count'] == 1
    assert 'Showing 1 of 2' in (env.markdown or '') and build_envelope_coverage(env)['availability'] == 'partial'


@pytest.mark.parametrize("mode,payload", [
    ("factcheck", {"claims": [], "nextPageToken": "more"}),
    ("factcheck", {"claims": [], "error": {}}),
    ("books", {"items": [], "error": {}}),
])
def test_false_empty_signals_are_not_cached_evidence(replies, mode, payload):
    replies.append(payload)
    assert not kg.web_google_intel(mode=mode, query="example").ok


def test_openlibrary_uses_record_link_not_homepage(replies):
    replies.append({"docs": [{"key": "OL23W"}, {"key": "/works/OL24W", "title": "Good"}]})
    env = kg.books_openlibrary("example")
    assert env.ok and env.citations[0].url == "https://openlibrary.org/works/OL23W"


def test_factcheck_next_page_is_not_complete(replies):
    replies.append({"claims": [{"text": "first"}], "nextPageToken": "more"})
    env = kg.web_google_intel(mode="factcheck", query="example")
    assert env.ok and env.data["has_more"] and "Partial" in (env.markdown or "")
    assert build_envelope_coverage(env)["availability"] == "partial"


@pytest.mark.parametrize('total', [1, '2', False, -1])
def test_bad_total_keeps_the_records_but_not_the_total(replies, total):
    docs = [{'key': f'/works/OL{i}W', 'title': str(i)} for i in (1, 2)]
    replies.append({'docs': docs, 'numFound': total})
    env = kg.books_openlibrary('example')
    assert env.ok and len(env.citations) == 2 and env.data.get('total') is None
    cov = build_envelope_coverage(env)
    assert cov['availability'] == 'partial' and cov['pagination']['has_more'] is None
    assert 'total unknown' in (env.markdown or '')


def test_null_error_does_not_trigger_news_fallback(replies):
    replies.append({'articles': [{'url': 'https://n.example/a', 'title': 'One'}], 'error': None})
    env = ns.news_gdelt('example')
    assert env.ok and env.stage == 'gdelt_doc' and len(env.citations) == 1


def test_podcast_return_count_is_not_a_match_total(replies):
    replies.append({'resultCount': 1, 'results': [{'collectionName': 'One', 'feedUrl': 'https://a.example/rss'}]})
    env = cm.media_podcasts('example', limit=1)
    pagination = build_envelope_coverage(env)['pagination']
    assert env.ok and pagination == {'returned': 1, 'total': None, 'total_relation': None, 'has_more': None}
    replies.append({'resultCount': 1, 'results': []})
    assert not cm.media_podcasts('example').ok


def test_skipped_census_row_is_not_another_page(replies):
    replies.append([['NAME', 'state'], ['First', '01'], ['short']])
    env = hl.gov_census_legal(dataset='census_acs', variables='NAME', limit=10)
    assert env.ok and env.data['skipped_records'] == 1 and env.data['coverage'] == 'partial'
    cov = build_envelope_coverage(env)
    assert cov['availability'] == 'partial' and cov['pagination']['has_more'] is False


def test_ledger_upgrades_placeholder_but_keeps_real_title(replies, tmp_path):
    from rgw.core.ledger_bridge import register_envelope_to_ledger
    from rgw.core.models import Citation, Envelope
    ledger = tmp_path / 'ledger.json'
    url = 'https://n.example/story'
    replies.append({'articles': [{'url': url, 'domain': 'n.example'}]})
    first = register_envelope_to_ledger(ns.news_gdelt('rain'), ledger)[0]
    assert first['title'].startswith('[untitled]')
    for title in ('Real story', 'Other title', '[untitled]'):
        read = Envelope(ok=True, source='web.read', citations=[Citation(url=url, title=title)])
        result = register_envelope_to_ledger(read, ledger, retrieved_body=True)[0]
        assert result['id'] == first['id'] and result['title'] == 'Real story'
