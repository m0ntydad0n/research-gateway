"""Offline regressions from the final public-package review."""
import json
from types import SimpleNamespace

import pytest


def test_curl_uses_installed_request_contract(monkeypatch):
    from curl_cffi import CurlOpt
    from curl_cffi.requests import Session
    from rgw.extract import pipeline
    monkeypatch.setattr(pipeline, 'resolve_and_validate', lambda *a: ['93.184.216.34'])
    def transport(self, **kwargs):
        assert self.trust_env is False
        assert self.curl_options[CurlOpt.PROXY] == b''
        assert self.curl_options[CurlOpt.RESOLVE] == ['example.com:443:93.184.216.34']
        assert kwargs['allow_redirects'] is False
        kwargs['content_callback'](b'body')
        return SimpleNamespace(headers={}, status_code=200)
    # Keep real Session construction and public request argument dispatch.
    monkeypatch.setattr(Session, '_request_once', transport)
    assert pipeline._curl_cffi_safe_fetch('https://example.com')[3] == b'body'


@pytest.mark.parametrize('meta', [{}, {'cost_usd': None}, {'cost_usd': -1}, {'cost_usd': 'NaN'}, {'cost_usd': 'Infinity'}, {'cost_usd': True}, {'cost_usd': {}}, {'cost_usd': []}])
def test_unknown_billing_keeps_reservation(tmp_path, monkeypatch, meta):
    import httpx
    from rgw.adapters.tier2.agentapigate import agentapigate_call
    from rgw.core.router import Gateway, ADAPTER_HANDLERS
    calls = []
    def transport(request):
        calls.append(request)
        return httpx.Response(200, json={'ok': True, 'data': {'markdown': 'synthetic'}, 'meta': meta})
    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        def adapter(endpoint_path, max_cost_usd=0.01):
            return agentapigate_call(endpoint_path, max_cost_usd=max_cost_usd, api_key='synthetic', client=client)
        monkeypatch.setitem(ADAPTER_HANDLERS, 'agentapigate.call', adapter)
        gw = Gateway(state_dir=tmp_path, daemon_url='', run_cap_usd=0.01)
        first = gw.call('agentapigate.call', {'endpoint_path': '/v1/example'}, allow_paid=True, no_cache=True)
        second = gw.call('agentapigate.call', {'endpoint_path': '/v1/example'}, allow_paid=True, no_cache=True)
    assert not first.ok
    assert second.stage == 'budget_guard'
    assert len(calls) == 1
    assert gw.ledger.summary()['daily_spent_usd'] == 0.01


def test_explicit_zero_billing_is_valid():
    import httpx
    from rgw.adapters.tier2.agentapigate import agentapigate_call
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'meta': {'cost_usd': 0}, 'data': {'markdown': 'synthetic'}}))) as client:
        result = agentapigate_call('/v1/example', api_key='synthetic', client=client)
    assert result.ok and result.cost_usd == 0


def test_daemon_generic_call_routes_and_preserves_run(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from rgw.core import router
    from rgw.core.models import Envelope
    from rgw.server import daemon
    server = router.Gateway(state_dir=tmp_path / 'server', daemon_url='', run_cap_usd=0.00018)
    remote = router.Gateway(state_dir=tmp_path / 'client', daemon_url='http://127.0.0.1:8787')
    monkeypatch.setattr(daemon, '_gw', server)
    monkeypatch.setenv('RGW_DAEMON_TOKEN', 'synthetic')
    hits = []
    def adapter(username):
        hits.append(username)
        return Envelope(ok=True, source='x.user.info', cost_usd=0.00018)
    monkeypatch.setitem(router.ADAPTER_HANDLERS, 'x.user.info', adapter)
    with TestClient(daemon.app) as client:
        monkeypatch.setattr(router.httpx, 'get', lambda url, **kw: client.get(url, **{k: v for k, v in kw.items() if k != 'timeout'}))
        for run_id in ('first', 'second'):
            result = remote.call('x.user.info', {'username': 'example'}, allow_paid=True, no_cache=True, run_id=run_id)
            assert result.ok
        refused = remote.call('x.user.info', {'username': 'example'}, allow_paid=True, no_cache=True, run_id='first')
    assert refused.stage == 'budget_guard'
    assert len(hits) == 2
    assert remote.ledger.summary()['daily_spent_usd'] == 0
    assert server.ledger.summary(run_id='first')['run_spent_usd'] == 0.00018
    assert server.ledger.summary(run_id='second')['run_spent_usd'] == 0.00018


def test_daemon_recipe_run_is_request_scoped(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from rgw.core import router
    from rgw.core.models import Envelope
    from rgw.server import daemon
    server = router.Gateway(state_dir=tmp_path / 'server', daemon_url='')
    original_id = server.run_id
    remote = router.Gateway(state_dir=tmp_path / 'client', daemon_url='http://127.0.0.1:8787')
    monkeypatch.setattr(daemon, '_gw', server)
    monkeypatch.setenv('RGW_DAEMON_TOKEN', 'synthetic')
    observed = []
    def read(gw, url, **kwargs):
        observed.append((kwargs.get('run_id'), gw.daemon_url, [url], gw.ledger is server.ledger))
        return Envelope(ok=True, source='web.read', markdown='synthetic')
    monkeypatch.setattr(router.Gateway, 'read', read)
    with TestClient(daemon.app) as client:
        monkeypatch.setattr(router.httpx, 'get', lambda url, **kw: client.get(url, **{k: v for k, v in kw.items() if k != 'timeout'}))
        assert remote.recipe('read_urls', {'urls': ['https://example.com']}, run_id='recipe-run').ok
    assert observed == [('recipe-run', None, ['https://example.com'], True)]
    assert server.run_id == original_id


def test_merge_preserves_distinct_hosts(tmp_path):
    from rgw.research.merge_ledgers import main
    urls = ['https://example.com/page', 'https://www.example.com/page', 'https://example.com/page/#part', 'https://example.com/page?q=2']
    source = tmp_path / 'source.json'
    source.write_text(json.dumps({'sources': [{'id': i, 'url': u} for i, u in enumerate(urls, 1)]}))
    out, ids = tmp_path / 'out.json', tmp_path / 'ids.json'
    main(['merge', str(out), str(ids), 'A=' + str(source)])
    mapping = json.loads(ids.read_text())
    assert mapping['A1'] != mapping['A2']
    assert mapping['A1'] == mapping['A3']
    assert mapping['A1'] != mapping['A4']


@pytest.mark.parametrize('reverse', [False, True])
def test_merge_preserves_body_capture_pair(tmp_path, reverse):
    from rgw.research.merge_ledgers import main
    records = [
        {'id': 1, 'url': 'https://example.com', 'retrieved_body': False, 'artifact_path': 'snippet.json', 'content_hash': 'snippet'},
        {'id': 2, 'url': 'https://example.com', 'retrieved_body': True, 'artifact_path': 'body.md', 'content_hash': 'body', 'quotes': [{'text': 'evidence'}]},
    ]
    if reverse:
        records.reverse()
    records.append({'id': 3, 'url': 'https://example.com', 'retrieved_body': True, 'artifact_path': 'later.md', 'content_hash': 'later'})
    source, out, ids = [tmp_path / p for p in ('source.json', 'out.json', 'ids.json')]
    source.write_text(json.dumps({'sources': records}))
    main(['merge', str(out), str(ids), 'A=' + str(source)])
    merged = json.loads(out.read_text())['sources'][0]
    assert merged['id'] == 1 and merged['retrieved_body'] is True
    assert (merged['artifact_path'], merged['content_hash']) == ('body.md', 'body')
    assert merged['quotes'] == [{'text': 'evidence'}]


def test_finalizer_accepts_plan_only_source(tmp_path):
    import os, subprocess, sys
    from rgw.research import init_research_run
    run = tmp_path / 'run'
    init_research_run.main(['example', '--out-dir', str(run), '--streams', '1'])
    records = [{'id': i, 'url': f'https://example.com/{i}', 'quotes': [{'text': f'Fact {i}.'}]} for i in (1, 2)]
    (run / 'streams/A/ledger.json').write_text(json.dumps({'sources': records}))
    (run / 'SYNTHESIS.tokens.md').write_text('# Synthesis\n\nFact 1.{A1}\n\n## Sources\n')
    (run / 'PLAN.md').write_text('# Plan\n\nFact 2.[2]\n')
    def finalize():
        return subprocess.run(['bash', str(run / 'finalize.sh')], env={**os.environ, 'PYTHON_BIN': sys.executable}, capture_output=True, text=True)
    result = finalize()
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'https://example.com/2' in (run / 'review.html').read_text()
    (run / 'PLAN.md').write_text('# Plan\n\nMissing.[99]\n')
    assert finalize().returncode != 0


@pytest.mark.parametrize('payload', ['null', '[]', '3', '"text"', '{'])
@pytest.mark.parametrize('command', ['call', 'recipe'])
def test_invalid_json_is_usage_error_without_state(monkeypatch, payload, command):
    from typer.testing import CliRunner
    from rgw import cli
    def forbidden():
        pytest.fail('Invalid input must be rejected before gateway initialization')
    monkeypatch.setattr(cli, 'Gateway', forbidden)
    result = CliRunner().invoke(cli.app, [command, 'example', '--json-params', payload])
    assert result.exit_code == 2, result.output
    from rich.text import Text
    output = Text.from_ansi(result.output).plain
    assert 'json-params' in output and 'Traceback' not in output


@pytest.mark.parametrize('payload', ['null', '[]', '3', '{'])
def test_daemon_invalid_json_is_bad_request(monkeypatch, payload):
    from fastapi.testclient import TestClient
    from rgw.server import daemon
    monkeypatch.setenv('RGW_DAEMON_TOKEN', 'synthetic')
    with TestClient(daemon.app) as client:
        for route in ('call/web.read', 'recipe/read_urls'):
            response = client.get('/v1/' + route, params={'params_json': payload}, headers={'Authorization': 'Bearer synthetic'})
            assert response.status_code == 400


def test_json_object_preserves_param_override():
    from rgw.cli import _parse_params
    assert _parse_params(['limit=2'], '{"limit": 1, "query": "example"}') == {'limit': '2', 'query': 'example'}


def test_recipe_http_preserves_text_limit_and_control_authority(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from rgw.core import router
    from rgw.core.models import Envelope
    from rgw.server import daemon
    server = router.Gateway(state_dir=tmp_path / 'server', daemon_url='')
    remote = router.Gateway(state_dir=tmp_path / 'client', daemon_url='http://127.0.0.1')
    monkeypatch.setattr(daemon, '_gw', server)
    monkeypatch.setenv('RGW_DAEMON_TOKEN', 'synthetic')
    observed = []
    def read(self, url, **kwargs):
        observed.append(kwargs)
        return Envelope(ok=True, source='web.read', markdown='synthetic')
    monkeypatch.setattr(router.Gateway, 'read', read)
    with TestClient(daemon.app) as client:
        response = client.get('/v1/recipe/read_urls', params={'urls': 'https://example.com', 'max_chars': 4000}, headers={'Authorization': 'Bearer synthetic'})
        assert response.status_code == 200
        assert observed[-1]['max_chars'] == 4000
        monkeypatch.setattr(router.httpx, 'get', lambda url, **kw: client.get(url, **{k: v for k, v in kw.items() if k != 'timeout'}))
        assert remote.recipe('read_urls', {'urls': ['https://example.com']}).ok
        assert observed[-1]['max_chars'] == 8000
        assert remote.recipe('read_urls', {'urls': ['https://example.com'], 'max_chars': 3000, 'allow_paid': True, 'no_cache': True, 'gw': 'untrusted'}).ok
        assert observed[-1]['max_chars'] == 3000
        assert observed[-1]['allow_paid'] is False and observed[-1]['no_cache'] is False


def test_unknown_recipe_never_dispatches(tmp_path, monkeypatch):
    from rgw.core import router
    gw = router.Gateway(state_dir=tmp_path, daemon_url='http://127.0.0.1')
    monkeypatch.setattr(router.httpx, 'get', lambda *a, **kw: pytest.fail('unknown recipe dispatched'))
    result = gw.recipe('../call/web.read?url=example')
    assert not result.ok and 'Unknown recipe' in result.error


def test_empty_json_preserves_legacy_noop():
    from rgw.cli import _parse_params
    assert _parse_params(None, '') == {}
