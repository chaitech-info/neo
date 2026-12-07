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
