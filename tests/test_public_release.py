"""Public distribution regression gates; synthetic data only."""
import json
from pathlib import Path

import pytest

from rgw.core.recall import RecallIndex, VentureFirewallError


def test_generic_recall_policy_is_fail_closed(tmp_path, monkeypatch):
    root = tmp_path / 'projects'
    for name in ('public-notes', 'acme-notes', 'unmapped-notes'):
        d = root / name
        d.mkdir(parents=True)
        (d / 'RESEARCH.md').write_text('# Research\n\nSQLite evidence for this project.\n')
    policy = tmp_path / 'recall.json'
    policy.write_text(json.dumps({
        'projects': {'public-notes': 'general', 'acme-notes': 'client_acme'},
        'deny': [{'contexts': ['restricted-workspace'], 'buckets': ['client_acme']}],
    }))
    monkeypatch.setenv('RGW_RECALL_POLICY', str(policy))
    idx = RecallIndex(state_dir=tmp_path / 'state', projects_root=root)
    assert idx.sync_index(rebuild=True)['total_files'] == 3
    assert [x['project'] for x in idx.search('SQLite')['items']] == ['public-notes']
    assert idx.search('SQLite', venture='client_acme')['count'] == 1
    with pytest.raises(VentureFirewallError):
        idx.search('SQLite', venture='client_acme', cwd='/work/restricted-workspace')
    # A policy change takes effect without editing or touching indexed source files.
    policy.write_text(json.dumps({'projects': {'public-notes': 'client_acme'}}))
    assert idx.search('SQLite')['count'] == 0
    # Symlinked files outside the corpus must not be indexed.
    outside = tmp_path / 'private.md'
    outside.write_text('# Private\n\nSECRET OUTSIDE\n')
    (root / 'public-notes' / 'research-link.md').symlink_to(outside)
    assert idx.sync_index()['total_files'] == 3


def test_scholarly_source_is_not_a_peer_review_claim():
    from rgw.core.source_tiers import classify_source_tier
    assert classify_source_tier("research.arxiv", "https://arxiv.org/abs/1706.03762") == "scholarly"


def test_no_implicit_host_credentials_or_ssh(tmp_path, monkeypatch):
    from rgw.adapters.search_providers import load_env_key
    from rgw.adapters.searxng import search_searxng
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / '.hermes').mkdir()
    (tmp_path / '.hermes' / '.env').write_text('EXA_API_KEY=synthetic-private-key\n')
    monkeypatch.delenv('EXA_API_KEY', raising=False)
    monkeypatch.delenv('RGW_ENV_FILE', raising=False)
    monkeypatch.delenv('RGW_SEARXNG_SSH_HOST', raising=False)
    monkeypatch.delenv('SEARXNG_URL', raising=False)
    assert load_env_key('EXA_API_KEY') is None
    def no_ssh(*a, **kw):
        pytest.fail('SSH must be explicitly configured')
    monkeypatch.setattr('rgw.adapters.searxng.subprocess.run', no_ssh)
    assert not search_searxng('example').ok
    monkeypatch.setenv('RGW_ENV_FILE', str(tmp_path / '.hermes' / '.env'))
    assert load_env_key('EXA_API_KEY') == 'synthetic-private-key'


def test_scaffold_does_not_execute_topic_as_shell(tmp_path):
    import os, subprocess, sys
    from rgw.research import init_research_run
    marker = tmp_path / 'executed'
    run = tmp_path / 'run'
    topic = 'Literal $(touch ' + str(marker) + ')'
    assert init_research_run.main(['demo', '--topic', topic, '--out-dir', str(run), '--streams', '1']) == 0
    # Populate one real synthetic quote so finalization reaches its title argument.
    art = run / 'evidence' / 'source.txt'
    art.write_text('The example uses SQLite.\n')
    led = run / 'streams/A/ledger.json'
    subprocess.run([sys.executable, str(Path(init_research_run.__file__).with_name('sources.py')), '--ledger', str(led), 'add', 'https://example.com/spec'], check=True, capture_output=True)
    subprocess.run([sys.executable, str(Path(init_research_run.__file__).with_name('sources.py')), '--ledger', str(led), 'quote', '1', '--text', 'The example uses SQLite.', '--from', str(art)], check=True, capture_output=True)
    (run / 'SYNTHESIS.tokens.md').write_text('# Synthesis\n\nThe example uses SQLite.{A1}\n\n## Sources\n')
    result = subprocess.run(['bash', str(run / 'finalize.sh')], env={**os.environ, 'PYTHON_BIN': sys.executable}, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), 'Topic must be data, not executable shell code'


def test_quickstart_offline_creates_verified_review(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from rgw.cli import app
    import socket
    def blocked(*a, **kw):
        raise AssertionError('offline example attempted network')
    monkeypatch.setattr(socket, 'create_connection', blocked)
    monkeypatch.setattr(socket, 'getaddrinfo', blocked)
    result = CliRunner().invoke(app, ['quickstart', '--example', '--out', str(tmp_path / 'demo'), '--json'])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data['ok'] and data['synthetic']
    assert Path(data['review']).is_file()
    assert 'Synthetic' in Path(data['review']).read_text()
    doctor = CliRunner().invoke(app, ['doctor', '--json'])
    assert doctor.exit_code == 0, doctor.output
    assert json.loads(doctor.output)['ok']


def test_sitemap_gzip_expansion_is_bounded(monkeypatch):
    import gzip
    import rgw.adapters.tier1.tech_security as tech
    monkeypatch.setattr(tech, '_SITEMAP_MAX_BYTES', 128)
    xml = b'<urlset><url><loc>https://docs.example.com/' + b'x'*500 + b'</loc></url></urlset>'
    assert tech._parse_sitemap_xml(gzip.compress(xml), 'docs.example.com', False) == ([], [], 0)


def test_ledger_lock_never_steals_active_lock(tmp_path):
    from rgw.core.ledger_bridge import _LedgerLock
    path = tmp_path / 'ledger.json'
    with _LedgerLock(path):
        with pytest.raises(TimeoutError):
            with _LedgerLock(path, timeout=0.01):
                pass
        assert path.with_suffix('.json.lock').exists()


def test_metadata_and_summaries_are_not_claimed_as_fetched_pages(tmp_path):
    from rgw.core.models import Citation, Envelope
    from rgw.core.ledger_bridge import register_envelope_to_ledger
    for source in ('sec.company_filings', 'research.wikipedia', 'github.issues_prs', 'web.docs_scan'):
        env = Envelope(ok=True, source=source, citations=[Citation(url='https://example.com/' + source)], markdown='A metadata summary')
        assigned = register_envelope_to_ledger(env, tmp_path / 'ledger.json')
        assert assigned[0]['retrieved_body'] is False


def test_citation_cli_lock_never_steals_active_lock(tmp_path):
    from rgw.research.sources import _LedgerLock
    path = tmp_path / 'ledger.json'
    with _LedgerLock(path):
        with pytest.raises(TimeoutError):
            with _LedgerLock(path, timeout=0.01):
                pass


def test_daemon_rejects_browser_origins_and_untrusted_hosts():
    from fastapi.testclient import TestClient
    from rgw.server.daemon import app
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.get('/v1/sources', headers={'Origin': 'https://attacker.example'}).status_code == 403
        assert client.get('/v1/sources', headers={'Host': 'attacker.example'}).status_code == 403
        assert client.get('/v1/sources').status_code == 200


def test_review_disables_script_urls():
    from rgw.research.build_review_html import Inline
    rendered = Inline('demo', set())('[click](javascript:alert%281%29)')
    assert 'href="javascript:' not in rendered


def test_hermes_paid_search_requires_explicit_configuration(monkeypatch):
    from rgw.server.hermes_provider import RgwWebSearchProvider
    calls = []
    def runner(args, **kwargs):
        calls.append(args)
        return {'ok': True, 'data': {'items': []}}, None
    monkeypatch.delenv('RGW_HERMES_ALLOW_PAID', raising=False)
    provider = RgwWebSearchProvider(rgw_bin='/example/rgw', runner=runner)
    provider.search('example')
    assert '--allow-paid' not in calls[-1]
    monkeypatch.setenv('RGW_HERMES_ALLOW_PAID', 'true')
    provider.search('example')
    assert '--allow-paid' in calls[-1]


def test_curl_fallback_disables_proxies_and_bounds_body(monkeypatch):
    from types import SimpleNamespace
    from rgw.extract.pipeline import _curl_cffi_safe_fetch
    from rgw.core.ssrf import ResponseTooLargeError
    monkeypatch.setattr('rgw.extract.pipeline.resolve_and_validate', lambda *a: ['93.184.216.34'])
    def get(self, **kwargs):
        assert self.trust_env is False
        kwargs['content_callback'](b'abc')
        kwargs['content_callback'](b'def')
        return SimpleNamespace(headers={}, status_code=200, content=b'')
    monkeypatch.setattr('rgw.extract.pipeline.cffi_requests.Session._request_once', get)
    with pytest.raises(ResponseTooLargeError):
        _curl_cffi_safe_fetch('https://example.com', max_bytes=4)
    assert _curl_cffi_safe_fetch('https://example.com', max_bytes=6)[3] == b'abcdef'


def test_size_limit_failure_never_escalates(monkeypatch):
    from rgw.extract.pipeline import extract_url
    from rgw.core.ssrf import ResponseTooLargeError
    def large(*a, **kw):
        raise ResponseTooLargeError('too large')
    def forbidden(*a, **kw):
        pytest.fail('Resource limit must not escalate')
    monkeypatch.setattr('rgw.extract.pipeline.safe_fetch', large)
    monkeypatch.setattr('rgw.extract.pipeline._curl_cffi_safe_fetch', forbidden)
    monkeypatch.setattr('rgw.extract.pipeline._firecrawl_cloud_extract', forbidden)
    result = extract_url('https://example.com', allow_paid_fallback=True, firecrawl_api_key='synthetic')
    assert not result.ok and result.stage == 'size_guard'


def test_daemon_execution_requires_configured_bearer(monkeypatch):
    from fastapi.testclient import TestClient
    from rgw.server.daemon import app
    monkeypatch.delenv('RGW_DAEMON_TOKEN', raising=False)
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.get('/v1/read', params={'url':'http://127.0.0.1'}).status_code == 403
        monkeypatch.setenv('RGW_DAEMON_TOKEN', 'synthetic-test-token')
        assert client.get('/v1/read', params={'url':'http://127.0.0.1'}).status_code == 403
        assert client.get('/v1/read', params={'url':'http://127.0.0.1'}, headers={'Authorization':'Bearer synthetic-test-token'}).status_code == 200


def test_tweet_cost_counts_full_upstream_page(monkeypatch):
    from rgw.adapters.tier2.twitterapi_io import x_tweet_search
    monkeypatch.setattr('rgw.adapters.tier2.twitterapi_io._tw_get', lambda *a, **kw: {'tweets':[{'id':str(i),'text':'synthetic'} for i in range(20)]})
    result = x_tweet_search('example', limit=1, api_key='synthetic')
    assert result.cost_usd == 0.003
    assert result.data['count'] == 1


def test_custom_provider_ceiling_reserved_before_request(tmp_path, monkeypatch):
    from rgw.core.router import Gateway, ADAPTER_HANDLERS
    def forbidden(**kwargs):
        pytest.fail('Request exceeded permitted estimate')
    monkeypatch.setitem(ADAPTER_HANDLERS, 'agentapigate.call', forbidden)
    gw = Gateway(state_dir=tmp_path, daemon_url='', run_cap_usd=0.005)
    result = gw.call('agentapigate.call', {'endpoint_path':'/v1/example'}, allow_paid=True)
    assert not result.ok and result.stage == 'budget_guard'


def test_one_gateway_run_shares_recipe_spend_and_keeps_ambiguous_reservation(tmp_path, monkeypatch):
    from rgw.core.router import Gateway
    from rgw.core.models import Envelope
    def failed(query, **kw):
        return Envelope(ok=False, source='search.exa', error='request timed out')
    monkeypatch.setattr('rgw.core.router.search_exa', failed)
    gw = Gateway(state_dir=tmp_path, daemon_url='', run_cap_usd=0.004)
    first = gw.search('one', provider='exa', allow_paid=True, no_cache=True)
    second = gw.search('two', provider='exa', allow_paid=True, no_cache=True)
    assert not first.ok
    assert second.stage == 'budget_guard'
    assert gw.ledger.summary()['daily_spent_usd'] == 0.004


@pytest.mark.parametrize('encoding', ['gzip', 'deflate', 'br', 'gzip, deflate'])
def test_encoded_response_rejected_before_httpx_decoding(monkeypatch, encoding):
    import socket
    import httpx
    from rgw.core.ssrf import safe_fetch, ResponseTooLargeError
    def never_decode(self, *args, **kwargs):
        pytest.fail('Encoded response reached automatic decompression')
    monkeypatch.setattr(httpx.Response, 'iter_bytes', never_decode)
    def handler(request):
        return httpx.Response(200, headers={'Content-Encoding': encoding},
                              stream=httpx.ByteStream(b'compressed-untrusted-input'))
    resolver = lambda host, port, *a: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
    with pytest.raises(ResponseTooLargeError, match='Content-Encoding'):
        safe_fetch('https://example.com', max_bytes=1024, resolver=resolver,
                   transport_factory=lambda *a: httpx.MockTransport(handler))


def test_safe_fetch_requests_identity_even_with_header_override():
    import socket
    import httpx
    from rgw.core.ssrf import safe_fetch
    def handler(request):
        assert request.headers['accept-encoding'] == 'identity'
        return httpx.Response(200, stream=httpx.ByteStream(b'plain'))
    resolver = lambda host, port, *a: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', port))]
    result = safe_fetch('https://example.com', headers={'accept-encoding': 'gzip'},
                        resolver=resolver, transport_factory=lambda *a: httpx.MockTransport(handler))
    assert result.content == b'plain'
