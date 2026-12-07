"""Qiymət təklifi agenti söndürüləndə (offer_routes.AGENT_ENABLED = False): forma yoxdur, yeni təklif yaranmır,
tarixçə qalır."""
import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import offer_client as agent
from app import offer_routes, web
from app.auth import security
from app.db.migrate import upgrade_to_head
from app.db.models import OfferRecord


@pytest.fixture
def app_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'o.db'}")
    upgrade_to_head(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(security, "SessionLocal", factory)
    monkeypatch.setattr(web, "SessionLocal", factory)
    web.app.dependency_overrides[offer_routes.verify_csrf_header] = lambda: None
    monkeypatch.setattr(offer_routes, "AGENT_ENABLED", False)
    yield factory
    web.app.dependency_overrides.pop(offer_routes.verify_csrf_header, None)
    engine.dispose()


def test_agent_off_hides_the_form_and_creates_nothing(app_db, monkeypatch):
    called = []
    monkeypatch.setattr(agent, "create_offer", lambda body, client=None: called.append(body))
    with app_db() as s:
        s.add(OfferRecord(offer_id="SP-20261201-001", brand="seaport", customer_name="Köhnə müştəri",
                          created_at=datetime.datetime(2026, 12, 1)))
        s.commit()
    c = TestClient(web.app)
    page = c.get("/tools/offers").text
    assert "müvəqqəti söndürülüb" in page
    assert 'id="of-form"' not in page and 'id="of-message"' not in page and "PDF yarat" not in page
    assert "Köhnə müştəri" in page and "/api/offers/SP-20261201-001/pdf" in page   # tarixçə qalır
    r = c.post("/api/offers", json=dict(brand="seaport", message="Azersun 120 nəfər", package_id="standart"))
    assert r.status_code == 503 and "söndürülüb" in r.json()["error"]
    assert called == []                                                              # agentə heç nə getmir


def test_pdf_link_shows_a_page_when_the_agent_lost_the_offer(app_db, monkeypatch):
    def gone(offer_id, client=None):
        raise agent.error_for_status(404)
    monkeypatch.setattr(agent, "get_offer", gone)
    with app_db() as s:
        s.add(OfferRecord(offer_id="SP-20261128-001", brand="seaport", customer_name="FMTP"))
        s.commit()
    c = TestClient(web.app)
    page = c.get("/api/offers/SP-20261128-001/pdf", headers={"accept": "text/html"})
    assert page.status_code == 404 and page.headers["content-type"].startswith("text/html")
    assert "agentində artıq yoxdur" in page.text and "/tools/offers" in page.text
    api = c.get("/api/offers/SP-20261128-001/pdf", headers={"accept": "application/json"})
    assert api.json() == {"error": "Belə brend və ya təklif tapılmadı."}           # API cavabı dəyişmir

    def down(offer_id, client=None):
        raise agent.error_for_status(502)
    monkeypatch.setattr(agent, "get_offer", down)
    monkeypatch.setattr(agent, "get_offer_pdf", down)
    page = c.get("/api/offers/SP-20261128-001/pdf", headers={"accept": "text/html"})
    assert page.status_code == 502 and "Agent cavab verə bilmədi" in page.text
