import asyncio
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import app.api as api_module
from app.config import get_settings
from app.db import Repository
from app.models import BusinessClassification, CatalogSummary, EcommerceCheck, PageSnapshot, PlatformInfo, SiteSnapshot
from app.pipeline import niches
from app.pipeline.classification import BusinessClassifier
from app.pipeline.ecommerce import detect_ecommerce
from app.pipeline.input_processor import import_businesses
from tests.test_pipeline import CSV, make_engine


def test_catalog_custom_niches_active_and_groups():
    data = niches.catalog()
    by_domain = {d["domain"]: [n["name"] for n in d["niches"]] for d in data["domains"]}
    assert len(by_domain) == 15 and "Sports Nutrition" in by_domain["Health & Wellness"]
    assert {"Skincare", "Haircare"} <= set(by_domain["Beauty & Personal Care"])
    groups = {g["key"]: g for g in data["groups"]}
    assert groups["trust"]["label"] == "Trust & credibility" and groups["business"]["mode"] == "off"

    assert niches.add_custom("Health & Wellness", "  Kids   Vitamins ") == "Kids Vitamins"
    for domain, name, error in [("Health & Wellness", "kids vitamins", ValueError), ("Health & Wellness", "<x>", ValueError),
                                ("Nope", "Kids Vitamins", KeyError)]:
        with pytest.raises(error):
            niches.add_custom(domain, name)
    assert niches.taxonomy()["Health & Wellness"]["Kids Vitamins"] == ["kids vitamins"]
    assert niches.set_active("Health & Wellness", "Kids Vitamins") == {"domain": "Health & Wellness", "niche": "Kids Vitamins"}
    with pytest.raises(KeyError):
        niches.remove_custom("Health & Wellness", "Sports Nutrition")
    niches.remove_custom("Health & Wellness", "Kids Vitamins")
    assert niches.get_active() is None and "Kids Vitamins" not in niches.taxonomy()["Health & Wellness"]
    with pytest.raises(KeyError):
        niches.set_active("Health & Wellness", "Made Up")

    with pytest.raises(ValueError):
        niches.set_groups({"trust": "sometimes"})
    with pytest.raises(ValueError):
        niches.set_groups({"unknown_group": "off"})
    groups = niches.set_groups({"performance": "off", "business": "recommended"})
    profile = niches.niche_profile({"domain": "Health & Wellness", "niche": "Sports Nutrition"}, groups)
    assert "customer_reviews" in profile.required and "page_speed" not in profile.point_keys
    assert "appointment_booking" in profile.recommended and profile.business_types == ["Sports Nutrition"]


def test_niche_matching():
    active = {"domain": "Health & Wellness", "niche": "Sports Nutrition"}
    hit = BusinessClassification(category="Health & Wellness", niche="sports nutrition", source="ollama")
    assert niches.matches(active, hit) == (True, "")
    assert "Skincare" in niches.matches(active, hit.model_copy(update={"niche": "Skincare"}))[1]
    assert not niches.matches(active, hit.model_copy(update={"category": "Beauty & Personal Care"}))[0]
    assert not niches.matches(active, BusinessClassification(source="unavailable", explanation="timeout"))[0]
    assert not niches.matches(active, None)[0]


def test_multiple_targets_preserve_legacy_selection_and_validate_before_saving():
    first = {"domain": "Beauty & Personal Care", "niche": "Hair Growth & Scalp Care"}
    second = {"domain": "Health & Wellness", "niche": "Sports Nutrition"}
    niches.set_active(first["domain"], first["niche"])
    assert niches.get_targets() == [first]
    assert niches.set_targets([first, second, first]) == [first, second]
    assert niches.catalog()["targets"] == [first, second]
    with pytest.raises(KeyError):
        niches.set_targets([first, {"domain": "Pets", "niche": "Not a niche"}])
    assert niches.get_targets() == [first, second]
    assert niches.matches_any([first, second], BusinessClassification(
        category=second["domain"], niche=second["niche"], source="ollama"))[0]
    assert not niches.matches_any([first, second], BusinessClassification(
        category="Pets", niche="Dog Food & Treats", source="ollama"))[0]
    assert niches.set_targets([]) == []
    assert niches.matches_any([], None)[0]


def test_remove_selected_custom_niche_keeps_other_targets():
    first = {"domain": "Beauty & Personal Care", "niche": "Haircare"}
    niches.add_custom("Pets", "Horse Treats")
    niches.set_targets([first, {"domain": "Pets", "niche": "Horse Treats"}])
    niches.remove_custom("Pets", "Horse Treats")
    assert niches.get_targets() == [first]


def test_ecommerce_filter_combines_with_niches_and_preserves_settings():
    target = {"domain": "Beauty & Personal Care", "niche": "Haircare"}
    niches.set_targets([target])
    assert niches.get_ecommerce_only() is False
    assert niches.set_ecommerce_only(True) is True
    niches.set_groups({"performance": "off"})
    assert niches.catalog()["ecommerce_only"] is True
    hit = BusinessClassification(category=target["domain"], niche=target["niche"], source="ollama")
    store = EcommerceCheck(is_ecommerce=True, signals=["Shopify store", "200 products in catalog"])
    not_store = EcommerceCheck(signals=["cart page"], reason="cart page")
    assert niches.matches_filters([target], True, hit, store)[0]
    assert "not an e-commerce website (cart page)" in niches.matches_filters([target], True, hit, not_store)[1]
    assert not niches.matches_filters([target], True, hit.model_copy(update={"niche": "Skincare"}), store)[0]
    assert niches.matches_filters([], True, None, store)[0]  # AI classification failure no longer blocks a store
    assert not niches.matches_filters([], True, None, None)[0]
    assert niches.matches_filters([], False, None, None)[0]
    niches.set_targets([])
    assert niches.get_ecommerce_only() is True
    assert niches.set_ecommerce_only(False) is False
    assert niches.get_groups()["performance"] == "off"


def test_detect_ecommerce_from_store_signals():
    shop = SiteSnapshot(start_url="https://wyze.com", platform=PlatformInfo(name="shopify"),
                        catalog=CatalogSummary(source="shopify_json", product_count=200),
                        pages=[PageSnapshot(key="cart", url="https://wyze.com/cart", status=200)])
    result = detect_ecommerce(shop)
    assert result.is_ecommerce and result.signals == ["Shopify store", "200 products in catalog", "cart page"]
    custom = SiteSnapshot(start_url="https://shop.com", pages=[PageSnapshot(
        key="product", url="https://shop.com/p/1", status=200,
        html='<script type="application/ld+json">{"@type": "Product"}</script><button>Add to cart</button>')])
    assert detect_ecommerce(custom).is_ecommerce
    clinic = SiteSnapshot(start_url="https://clinic.com", pages=[PageSnapshot(
        key="home", url="https://clinic.com", status=200, html="<h1>Book an appointment</h1>")])
    assert detect_ecommerce(clinic) == EcommerceCheck(is_ecommerce=False, signals=[], reason="no store signals")
    dead = SiteSnapshot(start_url="https://dead.in", errors=["ConnectError: name not resolved"])
    assert detect_ecommerce(dead).reason == "website unreachable (ConnectError: name not resolved)"
    fake_cart = SiteSnapshot(start_url="https://x.com", pages=[PageSnapshot(key="cart", url="https://x.com/products/a", status=200)])
    assert not detect_ecommerce(fake_cart).signals


@pytest.mark.parametrize("niche, expected", [("Sports Nutrition", "Sports Nutrition"), ("Skincare", ""), ("", "")])
def test_classifier_returns_only_niches_of_its_category(niche, expected):
    snap = SiteSnapshot(start_url="https://fuel.com", pages=[PageSnapshot(key="home", url="https://fuel.com", status=200,
                        html="<h1>Whey protein powder for athletes</h1>")])
    answer = {"category": "Health & Wellness", "niche": niche, "business_types": ["Retailer / Reseller"], "confidence": 0.9,
              "explanation": "Sells protein.", "evidence": [{"url": "https://fuel.com", "quote": "Whey protein powder for athletes"}]}

    async def post(client, url, **kwargs):
        if url.endswith("/api/show"):
            return httpx.Response(200, request=httpx.Request("POST", url), json={})
        allowed = json.loads(kwargs["json"]["messages"][1]["content"])["allowed_categories"]
        assert "Sports Nutrition" in allowed["Health & Wellness"]
        return httpx.Response(200, request=httpx.Request("POST", url), json={"message": {"content": json.dumps(answer)}})

    with patch("httpx.AsyncClient.post", post):
        result = asyncio.run(BusinessClassifier({"enabled": True}, niches.taxonomy(), {}).classify(snap, lambda m: None))
    assert result.source == "ollama" and result.niche == expected


def test_rules_classifier_picks_keyword_niche():
    snap = SiteSnapshot(start_url="https://fuel.com", pages=[PageSnapshot(key="home", url="https://fuel.com", status=200,
                        html="<title>Whey protein powder and creatine</title><h1>Pre-workout</h1>")])
    result = asyncio.run(BusinessClassifier({"enabled": False}, niches.taxonomy(), {}).classify(snap, lambda m: None))
    assert (result.category, result.niche) == ("Health & Wellness", "Sports Nutrition")


def _run_job(settings, repo, job_id):
    async def run():
        engine = make_engine(settings, repo)
        try:
            return await engine.run_job(job_id)
        finally:
            await engine.aclose()
    return asyncio.run(run())


@pytest.mark.parametrize("target", ["Sports Nutrition", "Skincare", "multiple", "not_store"])
def test_active_niche_processes_only_matching_websites(settings, monkeypatch, target):
    calls = []

    async def classify(self, snap, log):
        if snap.classification is not None:
            return snap.classification
        calls.append(snap.start_url)
        snap.classification = BusinessClassification(category="Health & Wellness", niche="Sports Nutrition",
                                                     business_types=["Retailer / Reseller"], source="ollama")
        return snap.classification

    monkeypatch.setattr(BusinessClassifier, "classify", classify)
    if target == "not_store":
        niches.set_targets([])
        niches.set_ecommerce_only(True)
    elif target == "multiple":
        niches.set_targets([{"domain": "Beauty & Personal Care", "niche": "Skincare"},
                            {"domain": "Health & Wellness", "niche": "Sports Nutrition"}])
    else:
        niches.set_active("Health & Wellness" if target == "Sports Nutrition" else "Beauty & Personal Care", target)
    niches.set_groups({"performance": "off"})
    repo = Repository(settings.database_url)
    imported = import_businesses(CSV.encode(), "leads.csv")
    job = repo.create_job("leads.csv", imported.columns, imported.column_map, imported.rows,
                          imported.businesses, imported.duplicates)
    assert _run_job(settings, repo, job.id) == "completed"

    rows = {r.business["name"]: r for r in repo.job_businesses(job.id)}
    abc, xyz = rows["ABC Dental"], rows["XYZ Salon"]
    assert xyz.status == "skipped" and "no website found" in xyz.error
    assert repo.job_stats(job.id)["progress"] == 100.0
    if target in ("Sports Nutrition", "multiple"):
        assert abc.status == "completed" and abc.crawl is not None
        assert "category" not in abc.fields  # input already has category "Dentist"
        assert abc.fields["sub_category"] == "Sports Nutrition"
        assert abc.fields["business_type"] == "Retailer / Reseller"
        keys = {p["key"] for p in abc.audit["points"]}
        assert abc.audit["business_type"] == "Sports Nutrition"
        assert "customer_reviews" in keys and "page_speed" not in keys and "appointment_booking" not in keys
    else:
        assert abc.status == "skipped"
        assert ("not an e-commerce website" if target == "not_store" else "Health & Wellness / Sports Nutrition") in abc.error
        assert abc.crawl is None and abc.people is None and abc.audit is None
        niches.set_ecommerce_only(False)
        niches.set_active("Health & Wellness", "Sports Nutrition")
        assert repo.reset_skipped(job.id) == 2
        assert _run_job(settings, repo, job.id) == "completed"
        assert repo.get_business(abc.id).status == "completed"
        assert calls == ["https://abcdental.ca/"]


def test_niche_api(settings, monkeypatch):
    monkeypatch.setattr(api_module, "get_settings", lambda: settings)
    monkeypatch.setattr(api_module, "EnrichmentEngine", lambda s, repo: make_engine(s, repo))
    with TestClient(api_module.app) as client:
        data = client.get("/api/niches").json()
        assert data["active"] is None and len(data["domains"]) == 15 and data["groups"]
        added = client.post("/api/niches/custom", json={"domain": "Pets", "niche": "Horse Treats"})
        assert added.json() == {"niche": "Horse Treats"}
        assert client.post("/api/niches/custom", json={"domain": "Pets", "niche": "Horse Treats"}).status_code == 400
        assert client.post("/api/niches/custom", json={"domain": "Pets"}).status_code == 400
        assert client.post("/api/niches/custom", json={"domain": "Nope", "niche": "X1"}).status_code == 404
        active = client.put("/api/niches/active", json={"domain": "Pets", "niche": "Horse Treats"}).json()
        assert active == {"active": {"domain": "Pets", "niche": "Horse Treats"}}
        assert client.put("/api/niches/active", json={"domain": "Pets", "niche": "Nope"}).status_code == 404
        assert client.put("/api/niches/groups", json={"groups": {"ui": "off"}}).json()["groups"]["ui"] == "off"
        assert client.put("/api/niches/groups", json={"groups": {"ui": "maybe"}}).status_code == 400
        assert client.delete("/api/niches/custom", params={"domain": "Pets", "niche": "Horse Treats"}).status_code == 200
        assert client.get("/api/niches").json()["active"] is None
        assert client.delete("/api/niches/custom", params={"domain": "Pets", "niche": "Dog Food & Treats"}).status_code == 404
        assert client.put("/api/niches/active", json={}).json() == {"active": None}
        targets = [{"domain": "Beauty & Personal Care", "niche": "Haircare"},
               {"domain": "Health & Wellness", "niche": "Sports Nutrition"}]
        assert client.put("/api/niches/active", json={"targets": targets + [targets[0]]}).json() == {"targets": targets}
        assert client.get("/api/niches").json()["targets"] == targets
        assert client.put("/api/niches/active", json={"targets": [{"domain": "Pets"}]}).status_code == 404
        assert client.get("/api/niches").json()["targets"] == targets
        assert client.put("/api/niches/active", json={"targets": []}).json() == {"targets": []}
        url = "/api/niches/ecommerce-only"
        assert client.put(url, json={"enabled": True}).json() == {"ecommerce_only": True}
        assert client.get("/api/niches").json()["ecommerce_only"] is True
        assert client.put(url, json={}).status_code == 422
        assert client.put(url, json={"enabled": False}).json() == {"ecommerce_only": False}
    get_settings.cache_clear()
