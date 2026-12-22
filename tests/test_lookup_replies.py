"""Offline provider reply contracts for the knowledge and health/legal lookups."""
from functools import partial

import httpx
import pytest

from rgw.adapters.tier1 import health_legal as hl, knowledge_google as kg


@pytest.fixture
def reply(monkeypatch):
    for module in (kg, hl):
        monkeypatch.setattr(module, "load_env_key", lambda name: "test-only-key")

    def send(payload, status=200):
        def respond(url, **kwargs):
            return httpx.Response(status, json=payload, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "get", respond)
        monkeypatch.setattr(httpx, "post", respond)

    return send


@pytest.mark.parametrize("lookup, key, row", [
    (kg.research_wikidata, "search", {"id": "Q17", "label": "Japan"}),
    (kg.books_openlibrary, "docs", {"key": "/works/OL1W", "title": "Book"}),
    (partial(kg.books_openlibrary, mode="authors"), "docs", {"key": "OL1A", "name": "Author"}),
    (partial(kg.web_google_intel, mode="books"), "items", {"volumeInfo": {"title": "Book"}}),
    (partial(kg.web_google_intel, mode="kg"), "itemListElement", {"result": {"name": "Japan"}}),
    (partial(kg.web_google_intel, mode="factcheck"), "claims", {"text": "Claim"}),
    (hl.health_fda_trials, "studies", {"protocolSection": {"identificationModule": {"nctId": "NCT123"}}}),
    (partial(hl.health_fda_trials, dataset="openfda_recalls"), "results", {"event_id": "123"}),
    (partial(hl.health_fda_trials, dataset="openfda_events"), "results", {"safetyreportid": "123"}),
    (partial(hl.health_fda_trials, dataset="openfda_labels"), "results", {"id": "123"}),
    (hl.gov_census_legal, "results", {"case_name": "Doe v. Roe"}),
    (partial(hl.gov_census_legal, dataset="uk_companies_house"), "items", {"company_number": "01", "title": "Ltd"}),
])
def test_lookup_lists(reply, lookup, key, row):
    for bad in ({}, {key: None}, {key: {}}, {key: [None]}, {key: [{}]},
                {key: [], "error": "test-only-key"}, {key: [row], "errors": ["denied"]}):
        reply(bad)
        env = lookup(query="example")
        assert not env.ok and env.error, bad
        assert "test-only-key" not in env.error

    reply({key: [row, None]})
    mixed = lookup(query="example")
    if key in {"docs", "itemListElement", "claims"} or "volumeInfo" in row or "case_name" in row:
        assert mixed.ok and mixed.data["count"] == 1 and mixed.data["coverage"] == "partial"
    else:
        assert not mixed.ok

    for rows in ([], [row]):
        reply({key: rows})
        env = lookup(query="example")
        assert env.ok and env.data["count"] == len(rows), env.error


@pytest.mark.parametrize("mode, payload", [
    ("books", {"items": [{"volumeInfo": {"authors": ["Author"]}}]}),
    ("kg", {"itemListElement": [{"result": {"description": "no name"}}]}),
    ("books", {"totalItems": 1}),
    ("books", {"totalItems": False}),
    ("books", {"totalItems": 0, "items": None}),
    ("books", {"totalItems": 0, "error": "denied"}),
    ("pagespeed", {"lighthouseResult": {"categories": {}}}),
    ("crux", {"record": {"metrics": {}}}),
])
def test_google_incomplete(reply, mode, payload):
    reply(payload)
    assert not kg.web_google_intel(query="example", url="https://example.org", mode=mode).ok


@pytest.mark.parametrize("mode", ["books", "kg", "factcheck"])
def test_google_omitted_empty_list(reply, mode):
    reply({"totalItems": 0})
    env = kg.web_google_intel(query="example", mode=mode)
    assert env.ok and env.data["items"] == []


def test_google_zero_measurements(reply):
    reply({"lighthouseResult": {"categories": {"performance": {"score": 0}}}})
    assert kg.web_google_intel(url="https://example.org").data["scores"]["performance"] == 0
    reply({"record": {"metrics": {"cls": {"percentiles": {"p75": 0}}}}})
    assert kg.web_google_intel(url="https://example.org", mode="crux").data["metrics"]["cls"]["p75"] == 0


def test_fda_no_matches_is_not_a_trials_success(reply):
    reply({"error": {"code": "NOT_FOUND", "message": "No matches found!"}}, 404)
    env = hl.health_fda_trials(query="example", dataset="openfda_recalls")
    assert env.ok and env.data["items"] == []
    assert not hl.health_fda_trials(query="example").ok


@pytest.mark.parametrize("payload", [{}, {"error": {"code": "NOT_FOUND", "message": "Unknown endpoint"}}])
def test_unrecognized_fda_404_is_not_an_empty_search(reply, payload):
    reply(payload, 404)
    assert not hl.health_fda_trials(query="example", dataset="openfda_recalls").ok


def test_trials_require_study_identifier(reply):
    reply({"studies": [{"protocolSection": {"identificationModule": {"briefTitle": "Study"}}}]})
    assert not hl.health_fda_trials(query="example").ok


def test_census_table(reply):
    header = ["NAME", "B19013_001E", "state"]
    for bad in ({"error": "invalid"}, ["error"], [header, "abc"], [header, ["California"]]):
        reply(bad)
        assert not hl.gov_census_legal(dataset="census_acs").ok, bad
    for rows in ([], [header], [header, ["California", None, "06"]]):
        reply(rows)
        env = hl.gov_census_legal(dataset="census_acs")
        assert env.ok and env.data["count"] == max(0, len(rows) - 1)
