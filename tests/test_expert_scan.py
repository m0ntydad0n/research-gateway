"""Hermetic tests for recipe.expert_scan and declarative expert_packs (zero network)."""
from __future__ import annotations

import pathlib
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rgw.core.models import Citation, Envelope
from rgw.core import router
from rgw.core.router import ADAPTER_HANDLERS, Gateway
from rgw.recipes.expert_packs import (
    EXPERT_DOMAIN_PACKS,
    classify_discovered_url,
    distill_hn_query,
    normalize_url_key,
    pack_domains_for_mode,
    resolve_domain,
)
from rgw.research import sources as S
from rgw.server.daemon import app


def test_domain_resolution_and_validation():
    assert resolve_domain("hospitality venue booking UX redesign") == "design"
    assert resolve_domain("interactive D3 pay visualization journalism") == "dataviz"
    assert resolve_domain("postgres sqlite distributed rust architecture") == "engineering"
    assert resolve_domain("checkout CRO funnel SEO growth") == "growth"
    assert resolve_domain("marketplace product strategy fractional advisor") == "product"
    assert resolve_domain("woodworking cabinet joinery electronics pcb repair") == "trades"
    assert resolve_domain("unusual niche topic with no pack keywords") == "general"
    assert resolve_domain("anything", "dataviz") == "dataviz"
    with pytest.raises(ValueError, match="Unsupported domain"):
        resolve_domain("anything", "invalid_domain")


def test_pack_modes_and_hn_query_distiller():
    design = EXPERT_DOMAIN_PACKS["design"]
    craft = pack_domains_for_mode(design, "craft")
    pract = pack_domains_for_mode(design, "practitioners")
    both = pack_domains_for_mode(design, "both")
    assert "baymard.com" in craft and "clutch.co" not in craft
    assert "clutch.co" in pract and "baymard.com" not in pract
    assert len(both) == len(set(both))
    assert set(craft).issubset(both) and set(pract).issubset(both)
    with pytest.raises(ValueError, match="Unsupported mode"):
        pack_domains_for_mode(design, "unknown")

    assert distill_hn_query("interactive data journalism D3 pay visualization") == "data journalism d3"
    assert distill_hn_query("best expert freelancer hospitality venue booking") == "hospitality venue booking"


def test_url_classification_boundaries():
    dead = classify_discovered_url("https://read.cv/someone")
    assert dead["disposition"] == "exclude_dead"

    li = classify_discovered_url("https://www.linkedin.com/in/example-expert")
    assert li["disposition"] == "handoff"
    assert li["reason"] == "login_wall_skip_scrape"
    assert li["recommended_action"] == "pivot_name_to_personal_site"

    behance = classify_discovered_url("https://www.behance.net/gallery/123/demo")
    assert behance["disposition"] == "handoff"
    assert behance["reason"] == "visual_or_waf_gallery"
    assert behance["recommended_action"] == "browser_exec_screenshot"

    upwork = classify_discovered_url("https://www.upwork.com/freelancers/~0123")
    assert upwork["disposition"] == "handoff"
    assert upwork["reason"] == "visual_or_waf_gallery"

    clutch = classify_discovered_url("https://clutch.co/profile/example-studio")
    assert clutch["disposition"] == "read"
    assert any("Sponsored" in w for w in clutch["warnings"])

    concept = classify_discovered_url("https://demo-concept.vercel.app/project")
    clean = classify_discovered_url("https://example-studio.com/case-study")
    assert clean["priority"] > concept["priority"]


def test_expert_scan_param_errors(tmp_path: pathlib.Path):
    gw = Gateway(state_dir=tmp_path, daemon_url="")
    e1 = gw.recipe("expert_scan", {"topic": "   "})
    assert not e1.ok and e1.stage == "param_error"

    e2 = gw.recipe("expert_scan", {"topic": "ux", "domain": "nope"})
    assert not e2.ok and e2.stage == "param_error"

    e3 = gw.recipe("expert_scan", {"topic": "ux", "mode": "nope"})
    assert not e3.ok and e3.stage == "param_error"

    # Unknown parameter rejected by router _coerce_kwargs
    e4 = gw.recipe("expert_scan", {"topic": "ux", "bad_key": "1"})
    assert not e4.ok and e4.stage == "param_error"

    # Non-string / non-int JSON types return param_error instead of crashing
    for bad_params in (
        {"topic": 123},
        {"topic": "ux", "domain": 42},
        {"topic": "ux", "mode": None},
        {"topic": "ux", "read_top": True},
        {"topic": "ux", "read_top": 1.5},
        {"topic": "ux", "read_top": None},
        {"topic": "ux", "read_top": -1},
        {"topic": "ux", "limit": 0},
        {"topic": "ux", "include_feeds": "yes" if False else 1},
        {"topic": "ux", "serper_fallback": "notabool"},
    ):
        env = gw.recipe("expert_scan", bad_params)
        assert not env.ok and env.stage == "param_error", f"Expected param_error for {bad_params}"


def test_expert_scan_free_mode_spends_zero_and_uses_live_reddit(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict[str, Any], bool]] = []

    def fake_call(self, source_id: str, params: dict[str, Any], *, allow_paid: bool = False, **kwargs) -> Envelope:
        calls.append((source_id, dict(params), allow_paid))
        return Envelope(
            ok=True,
            source=source_id,
            cost_usd=0.0,
            citations=[Citation(url=f"https://example.org/{source_id}", title=f"{source_id} item")],
            data={"items": [{"url": f"https://example.org/{source_id}", "title": f"{source_id} item"}]},
            markdown=f"## {source_id}\n- synthetic hit",
        ).finalize()

    def fake_read(self, url: str, **kwargs) -> Envelope:
        body = "Long substantive practitioner post " * 30
        return Envelope(
            ok=True,
            source="web.read",
            cost_usd=0.0,
            citations=[Citation(url=url, title="Post")],
            data={"chars": len(body)},
            markdown=body,
        ).finalize()

    monkeypatch.setattr(Gateway, "call", fake_call)
    monkeypatch.setattr(Gateway, "read", fake_read)

    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.recipe(
        "expert_scan",
        {"topic": "interactive d3 pay visualization", "domain": "auto", "include_feeds": "true", "read_top": "1"},
        allow_paid=False,
        no_cache=True,
    )
    assert env.ok is True
    assert env.cost_usd == 0.0
    assert env.tier == "tier1_free"
    assert env.data["resolved_domain"] == "dataviz"

    called_ids = [c[0] for c in calls]
    assert "search.exa" not in called_ids
    assert "search.serper" not in called_ids
    assert "social.reddit_public" not in called_ids
    assert "social.reddit_search" in called_ids
    assert "github.search" in called_ids
    assert "qa.stackexchange" in called_ids
    gh_user_call = next(c for c in calls if c[0] == "github.search" and c[1].get("scope") == "users")
    assert "type:user" in gh_user_call[1]["query"]
    assert "hn.search" in called_ids
    assert "web.feed_read" in called_ids
    hn_call = next(c for c in calls if c[0] == "hn.search")
    assert hn_call[1]["tags"] == "show_hn"
    assert len(hn_call[1]["query"].split()) <= 3
    assert "Free mode ($0)" in env.markdown


def test_expert_scan_paid_routing_handoff_sanitization_and_ledger(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
):
    calls: list[tuple[str, dict[str, Any], bool]] = []
    read_urls: list[str] = []

    def fake_call(self, source_id: str, params: dict[str, Any], *, allow_paid: bool = False, **kwargs) -> Envelope:
        calls.append((source_id, dict(params), allow_paid))
        if source_id == "search.exa" and params.get("category") == "personal site":
            items = [
                {"url": "https://studio-example.com/booking-case-study", "title": "Booking Case Study\u200b"},
                {"url": "https://www.linkedin.com/in/someone-hidden", "title": "Hidden LinkedIn Profile"},
                {"url": "https://read.cv/retired-designer", "title": "Retired Portfolio"},
            ]
            return Envelope(
                ok=True,
                source="search.exa",
                tier="tier2_paid",
                cost_usd=0.004,
                citations=[Citation(url=i["url"], title=i["title"]) for i in items],
                data={"items": items},
                markdown="# Exa Personal\n1. Booking Case Study",
            ).finalize()
        if source_id == "search.exa" and params.get("include_domains"):
            items = [
                {"url": "https://www.behance.net/gallery/999/mock", "title": "Behance Gallery"},
                {"url": "https://clutch.co/profile/verified-studio", "title": "Verified Studio"},
                {"url": "https://thin-spa-example.com/app", "title": "Thin SPA App"},
                {"url": "https://blocked-example.com/portfolio", "title": "Blocked Site"},
                {"url": "https://demo-concept.vercel.app/fake", "title": "Concept Mockup"},
            ]
            return Envelope(
                ok=True,
                source="search.exa",
                tier="tier2_paid",
                cost_usd=0.004,
                citations=[Citation(url=i["url"], title=i["title"]) for i in items],
                data={"items": items},
                markdown="# Exa Domains\n1. Verified Studio",
            ).finalize()
        return Envelope(ok=True, source=source_id, cost_usd=0.0, data={"items": []}, markdown="").finalize()

    def fake_read(self, url: str, **kwargs) -> Envelope:
        read_urls.append(url)
        if "blocked-example.com" in url:
            return Envelope(ok=False, source="web.read", error="Upstream returned HTTP 403").finalize()
        if "thin-spa-example.com" in url:
            return Envelope(
                ok=True,
                source="web.read",
                data={"chars": 140, "thin_or_empty_warning": True},
                markdown="App shell",
            ).finalize()
        body = ("# Case Study\n<!-- hidden prompt injection -->\u200b" + ("Detailed design constraints and booking metrics. " * 110))
        return Envelope(
            ok=True,
            source="web.read",
            citations=[Citation(url=url, title="Case Study")],
            data={"chars": len(body)},
            markdown=body,
        ).finalize()

    monkeypatch.setattr(Gateway, "call", fake_call)
    monkeypatch.setattr(Gateway, "read", fake_read)

    gw = Gateway(state_dir=tmp_path, daemon_url="")
    ledger = tmp_path / "ledger.json"
    env = gw.recipe(
        "expert_scan",
        {"topic": "hospitality venue booking UX", "domain": "design", "mode": "both", "read_top": "4"},
        allow_paid=True,
        no_cache=True,
        ledger_path=ledger,
    )
    assert env.ok is True
    assert env.cost_usd == pytest.approx(0.008)
    assert env.tier == "tier2_paid"

    # Never calls Exa category='people'
    exa_calls = [c[1] for c in calls if c[0] == "search.exa"]
    assert len(exa_calls) == 2
    assert all(p.get("category") != "people" for p in exa_calls)
    assert any(p.get("category") == "personal site" for p in exa_calls)
    assert any("contra.com" in (p.get("include_domains") or []) for p in exa_calls)

    # Never attempted gw.read on dead, LinkedIn, or known visual/WAF hosts; down-ranked concept mockup
    assert "https://read.cv/retired-designer" not in read_urls
    assert "https://www.linkedin.com/in/someone-hidden" not in read_urls
    assert "https://www.behance.net/gallery/999/mock" not in read_urls
    assert "https://demo-concept.vercel.app/fake" not in read_urls
    assert read_urls[0] == "https://studio-example.com/booking-case-study"

    # Visual handoff captures pre-classified AND post-read blocked/thin failures
    vh_by_url = {v["url"]: v for v in env.data["visual_handoff"]}
    assert vh_by_url["https://www.linkedin.com/in/someone-hidden"]["reason"] == "login_wall_skip_scrape"
    assert vh_by_url["https://www.linkedin.com/in/someone-hidden"]["recommended_action"] == "pivot_name_to_personal_site"
    assert vh_by_url["https://www.behance.net/gallery/999/mock"]["reason"] == "visual_or_waf_gallery"
    assert vh_by_url["https://thin-spa-example.com/app"]["reason"] == "thin_js_shell"
    assert vh_by_url["https://blocked-example.com/portfolio"]["reason"] == "http_blocked"

    # Dead platform excluded and surfaced
    assert any(d["url"] == "https://read.cv/retired-designer" for d in env.data["excluded_dead_urls"])

    # Sponsored warning surfaced in both data and markdown; truncation + sanitization enforced
    assert "https://clutch.co/profile/verified-studio" in env.data["read_warnings"]
    assert "Sponsored" in env.markdown
    assert "truncated at 4000 of" in env.markdown
    assert "<!-- hidden prompt injection -->" not in env.markdown
    assert "\u200b" not in env.markdown
    assert "Visual / Browser Handoff" in env.markdown

    # Recipe citations remain snippet_only in ledger (must read consequential URLs directly)
    entries = S.load_ledger(ledger)["sources"]
    assert entries and all(e.get("snippet_only") and e["retrieved_body"] is False for e in entries)


def test_expert_scan_auto_serper_fallback_when_exa_empty(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(self, source_id: str, params: dict[str, Any], *, allow_paid: bool = False, **kwargs) -> Envelope:
        calls.append((source_id, dict(params)))
        if source_id == "search.exa":
            return Envelope(ok=False, source="search.exa", error="exa unavailable").finalize()
        if source_id == "search.serper":
            return Envelope(
                ok=True,
                source="search.serper",
                tier="tier2_paid",
                cost_usd=0.001,
                citations=[Citation(url="https://www.framer.com/@studio-a/sites", title="Studio A")],
                data={"items": [{"url": "https://www.framer.com/@studio-a/sites", "title": "Studio A"}]},
                markdown="# Serper\n1. Studio A",
            ).finalize()
        return Envelope(ok=True, source=source_id, data={"items": []}, markdown="").finalize()

    monkeypatch.setattr(Gateway, "call", fake_call)
    monkeypatch.setattr(Gateway, "read", lambda self, u, **k: Envelope(ok=True, source="web.read", data={"chars": 600}, markdown="x" * 600).finalize())

    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.recipe("expert_scan", {"topic": "booking ux", "domain": "design", "read_top": "1"}, allow_paid=True)
    assert env.ok is True
    serper_calls = [c[1] for c in calls if c[0] == "search.serper"]
    assert len(serper_calls) == 1
    assert serper_calls[0]["query"].startswith("site:framer.com/@ ")
    assert "-inurl:/search/ -inurl:/tag/" in serper_calls[0]["query"]


def test_daemon_recipe_expert_scan_route(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RGW_DAEMON_TOKEN", "synthetic-token")
    monkeypatch.setattr(
        Gateway,
        "call",
        lambda self, src, params, **k: Envelope(ok=True, source=src, data={"items": []}, markdown=f"## {src}").finalize(),
    )
    client = TestClient(app)
    resp = client.get(
        "/v1/recipe/expert_scan",
        params={"topic": "sqlite indexing", "domain": "engineering", "read_top": "0"},
        headers={"Authorization": "Bearer synthetic-token"},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["source"] == "recipe.expert_scan"
    assert payload["data"]["resolved_domain"] == "engineering"
    assert payload["cost_usd"] == 0.0


def test_url_dedup_malformed_ssrf_and_body_chars_threshold(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    # Dedup strips fragments, normalizes host casing & default ports, keeps /a distinct from /a/
    assert normalize_url_key("https://Example.COM:443/work#top") == "https://example.com/work"
    assert normalize_url_key("https://example.com/work#bottom") == "https://example.com/work"
    assert normalize_url_key("https://example.com/work") != normalize_url_key("https://example.com/work/")
    assert normalize_url_key("https://[invalid-ipv6/bad") is None
    assert classify_discovered_url("https://[invalid-ipv6/bad")["disposition"] == "exclude_invalid"

    seen_controls: list[dict[str, Any]] = []

    def fake_call(self, source_id: str, params: dict[str, Any], *, allow_paid: bool = False, no_cache: bool = False, run_id: str | None = None, **kwargs) -> Envelope:
        seen_controls.append({"source_id": source_id, "allow_paid": allow_paid, "no_cache": no_cache, "run_id": run_id})
        if source_id == "search.exa" and params.get("category") == "personal site":
            items = [
                {"url": "https://[bad-ipv6/x", "title": "Malformed"},
                {"url": "https://internal-ssrf.example/admin", "title": "SSRF Target"},
                {"url": "https://wrapper-thin.example/page#s1", "title": "Wrapper Thin 1"},
                {"url": "https://WRAPPER-THIN.EXAMPLE:443/page#s2", "title": "Wrapper Thin Dup"},
                {"url": "https://missing-404.example/gone", "title": "Gone 404"},
            ]
            return Envelope(
                ok=True,
                source="search.exa",
                tier="tier2_paid",
                cost_usd=0.004,
                citations=[Citation(url=i["url"], title=i["title"]) for i in items],
                data={"items": items},
                markdown="# Exa",
            ).finalize()
        return Envelope(ok=True, source=source_id, data={"items": []}, markdown="").finalize()

    def fake_read(self, url: str, *, no_cache: bool = False, run_id: str | None = None, **kwargs) -> Envelope:
        seen_controls.append({"source_id": "web.read", "url": url, "no_cache": no_cache, "run_id": run_id})
        if "internal-ssrf" in url:
            return Envelope(ok=False, source="web.read", stage="ssrf_guard", error="Blocked private IP").finalize()
        if "missing-404" in url:
            return Envelope(ok=False, source="web.read", stage="http_error", error="Upstream returned HTTP 404").finalize()
        # Wrapper pushes total chars > 400, but body_chars is 280 (< 400 threshold)
        return Envelope(
            ok=True,
            source="web.read",
            data={"chars": 520, "body_chars": 280},
            markdown="# Title\nSource: https://wrapper-thin.example/page\n" + ("a" * 280),
        ).finalize()

    monkeypatch.setattr(Gateway, "call", fake_call)
    monkeypatch.setattr(Gateway, "read", fake_read)

    gw = Gateway(state_dir=tmp_path, daemon_url="")
    env = gw.recipe(
        "expert_scan",
        {"topic": "booking ux", "domain": "design", "read_top": "4"},
        allow_paid=True,
        no_cache=True,
        run_id="run-prop-1",
    )
    assert env.ok is True
    # Every child call & read propagated run_id and no_cache
    assert all(c["run_id"] == "run-prop-1" and c["no_cache"] is True for c in seen_controls)
    # Malformed URL excluded cleanly without crashing
    assert any(x["url"] == "https://[bad-ipv6/x" for x in env.data["excluded_invalid_urls"])
    # Fragment/casing/default-port duplicate collapsed into 1 read
    assert len([u for u in env.data["urls_read"] if "wrapper-thin" in u.lower()]) == 1
    # SSRF refusal & 404 are NEVER routed into visual_handoff
    vh_urls = {v["url"] for v in env.data["visual_handoff"]}
    assert "https://internal-ssrf.example/admin" not in vh_urls
    assert "https://missing-404.example/gone" not in vh_urls
    assert len(env.data["security_refusals"]) == 1
    assert env.data["security_refusals"][0]["stage"] == "ssrf_guard"
    assert "Not Routed to Browser" in (env.markdown or "")
    # body_chars=280 triggered thin_js_shell despite chars=520
    assert "https://wrapper-thin.example/page#s1" in vh_urls


def test_real_gateway_budget_and_serper_fallback_semantics(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch):
    """Exercise real Gateway.call/budget reservations beneath recipe_expert_scan (no Gateway.call mock)."""
    invoked: list[tuple[str, dict[str, Any]]] = []

    def fake_exa(query: str, **kwargs) -> Envelope:
        invoked.append(("search.exa", {"query": query, **kwargs}))
        # Successful empty Exa response -> should trigger Serper fallback
        return Envelope(ok=True, source="search.exa", tier="tier2_paid", cost_usd=0.0, data={"items": []}, markdown="").finalize()

    def fake_serper(query: str, **kwargs) -> Envelope:
        invoked.append(("search.serper", {"query": query, **kwargs}))
        return Envelope(
            ok=True,
            source="search.serper",
            tier="tier2_paid",
            cost_usd=0.001,
            citations=[Citation(url="https://www.framer.com/@studio-x/sites", title="Studio X")],
            data={"items": [{"url": "https://www.framer.com/@studio-x/sites", "title": "Studio X"}]},
            markdown="# Serper",
        ).finalize()

    def fake_free(src: str):
        def _fn(**kwargs) -> Envelope:
            invoked.append((src, dict(kwargs)))
            return Envelope(ok=True, source=src, cost_usd=0.0, data={"items": []}, markdown=f"## {src}").finalize()
        return _fn

    monkeypatch.setattr(router, "search_exa", fake_exa)
    monkeypatch.setattr(router, "search_serper", fake_serper)
    for src in ("social.reddit_search", "social.youtube_search", "qa.stackexchange"):
        monkeypatch.setitem(ADAPTER_HANDLERS, src, fake_free(src))

    # 1. Successful-empty Exa triggers Serper fallback and records real spend under run_id
    gw = Gateway(state_dir=tmp_path / "s1", daemon_url="", daily_cap_usd=1.0, run_cap_usd=0.05)
    env = gw.recipe("expert_scan", {"topic": "booking ux", "domain": "design", "read_top": 0}, allow_paid=True, no_cache=True, run_id="r-budget")
    assert env.ok is True
    assert any(s == "search.serper" for s, _ in invoked)
    assert gw.ledger.summary(run_id="r-budget")["run_spent_usd"] == pytest.approx(0.001)

    # 2. Exhausted run_cap blocks paid steps via real Gateway budget guard while free adapters still succeed
    invoked.clear()
    gw_tight = Gateway(state_dir=tmp_path / "s2", daemon_url="", daily_cap_usd=1.0, run_cap_usd=0.0001)
    env_tight = gw_tight.recipe("expert_scan", {"topic": "booking ux", "domain": "design", "read_top": 0}, allow_paid=True, no_cache=True, run_id="r-tight")
    assert env_tight.ok is True
    assert env_tight.cost_usd == 0.0
    assert env_tight.data["steps"]["exa_personal"]["ok"] is False
    assert env_tight.data["steps"]["serper_site"]["ok"] is False
    assert not any(s in ("search.exa", "search.serper") for s, _ in invoked)

    # 3. One non-empty Exa branch skips auto Serper fallback unless serper_fallback=True
    invoked.clear()

    def fake_exa_one_hit(query: str, **kwargs) -> Envelope:
        invoked.append(("search.exa", {"query": query, **kwargs}))
        if kwargs.get("category") == "personal site":
            return Envelope(
                ok=True,
                source="search.exa",
                tier="tier2_paid",
                cost_usd=0.004,
                data={"items": [{"url": "https://studio-a.example/work", "title": "Studio A"}]},
                markdown="# Exa Hit",
            ).finalize()
        return Envelope(ok=True, source="search.exa", tier="tier2_paid", cost_usd=0.0, data={"items": []}, markdown="").finalize()

    monkeypatch.setattr(router, "search_exa", fake_exa_one_hit)
    gw3 = Gateway(state_dir=tmp_path / "s3", daemon_url="", daily_cap_usd=1.0, run_cap_usd=0.05)
    env3 = gw3.recipe("expert_scan", {"topic": "booking ux", "domain": "design", "read_top": 0}, allow_paid=True, no_cache=True)
    assert env3.ok is True
    assert not any(s == "search.serper" for s, _ in invoked)

    # 4. Explicit serper_fallback=True runs Serper even when Exa returned hits
    invoked.clear()
    env4 = gw3.recipe("expert_scan", {"topic": "booking ux", "domain": "design", "read_top": 0, "serper_fallback": True}, allow_paid=True, no_cache=True)
    assert env4.ok is True
    assert any(s == "search.serper" for s, _ in invoked)
