"""Tests for the service booking API (/api/service/booking)."""

from datetime import date, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import backend.config as config
from backend.catalog.db import get_db as get_catalog_db
from backend.catalog.models import Base as CatalogBase
from backend.catalog.models import MaterialUnterkategorie, MaterialVariante
from backend.laufzettel.db import get_db as get_laufzettel_db
from backend.laufzettel.models import Base as LaufzettelBase
from backend.laufzettel.models import Laufzettel, LaufzettelMaterial
from backend.members.db import get_db as get_members_db
from backend.members.models import Base as MembersBase
from backend.members.models import Mitglied, RFIDTag

TOKEN = "test-service-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _session(base):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    base.metadata.create_all(engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


@pytest.fixture
def dbs(monkeypatch):
    monkeypatch.setattr(config, "SERVICE_API_TOKENS", [TOKEN])
    lauf, members, catalog = (
        _session(LaufzettelBase),
        _session(MembersBase),
        _session(CatalogBase),
    )

    members.add(Mitglied(id=1, member_id="M-001", name="Anna Ton", nfc_uid="04AABBCC"))
    members.add(
        RFIDTag(uid="LEGACY01", owner_name="Bert Alt", member_id="M-001", active=1)
    )
    members.commit()

    catalog.add(MaterialUnterkategorie(id=5, kategorie_id=1, name="Ton"))
    catalog.add(
        MaterialVariante(
            id=12,
            unterkategorie_id=5,
            name="Steinzeug weiß",
            price=0.004,
            pricing_model="per_gram",
            tax_rate=19.0,
        )
    )
    catalog.add(
        MaterialVariante(id=13, name="Glasur", price=2.0, pricing_model="per_unit")
    )
    catalog.commit()
    yield {"lauf": lauf, "members": members, "catalog": catalog}
    for s in (lauf, members, catalog):
        s.close()


@pytest.fixture
def client(dbs):
    from backend.service.routes import router

    app = FastAPI()
    app.include_router(router)
    for dep, key in [
        (get_laufzettel_db, "lauf"),
        (get_members_db, "members"),
        (get_catalog_db, "catalog"),
    ]:
        app.dependency_overrides[dep] = lambda key=key: dbs[key]
    with TestClient(app) as c:
        yield c


def _book(client, **overrides):
    body = {
        "uid": "04aabbcc",
        "variante_id": 12,
        "menge": 512.3,
        "external_ref": "keramik-1",
    }
    body.update(overrides)
    return client.post("/api/service/booking", json=body, headers=AUTH)


def test_requires_token(client):
    r = client.post("/api/service/booking", json={})
    assert r.status_code == 401
    r = client.post(
        "/api/service/booking", json={}, headers={"Authorization": "Bearer wrong"}
    )
    assert r.status_code == 401


def test_disabled_without_configured_tokens(client, monkeypatch):
    monkeypatch.setattr(config, "SERVICE_API_TOKENS", [])
    assert _book(client).status_code == 503


def test_creates_laufzettel_and_books_with_server_price(client, dbs):
    r = _book(client, source="keramik")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["created_laufzettel"] is True
    assert data["owner_name"] == "Anna Ton"
    mat = data["material"]
    assert mat["name"] == "Ton – Steinzeug weiß"
    assert mat["menge"] == 512.3
    assert mat["unit"] == "g"
    assert mat["calculated_price"] == pytest.approx(2.0492)
    assert mat["tax_rate"] == 19.0

    lz = dbs["lauf"].get(Laufzettel, data["laufzettel_id"])
    assert lz.uid == "04AABBCC" and lz.mitglied_id == 1 and lz.date == date.today()
    assert lz.nodes == '["keramik"]'


def test_reuses_open_laufzettel(client):
    first = _book(client).json()
    second = _book(client, external_ref="keramik-2").json()
    assert second["created_laufzettel"] is False
    assert second["laufzettel_id"] == first["laufzettel_id"]


def test_paid_laufzettel_gets_a_new_one(client, dbs):
    first = _book(client).json()
    lz = dbs["lauf"].get(Laufzettel, first["laufzettel_id"])
    lz.payment_method = "bar"
    dbs["lauf"].commit()
    second = _book(client, external_ref="keramik-2").json()
    assert second["created_laufzettel"] is True
    assert second["laufzettel_id"] != first["laufzettel_id"]


def test_idempotent_on_external_ref(client, dbs):
    first = _book(client).json()
    again = _book(client, menge=999).json()
    assert again["duplicate"] is True
    assert again["material"]["id"] == first["material"]["id"]
    assert again["material"]["menge"] == 512.3
    assert dbs["lauf"].query(LaufzettelMaterial).count() == 1


def test_carries_over_stale_laufzettel(client, dbs):
    old = Laufzettel(
        uid="04AABBCC", date=date.today() - timedelta(days=1), mitglied_id=1, nodes="[]"
    )
    dbs["lauf"].add(old)
    dbs["lauf"].flush()
    dbs["lauf"].add(
        LaufzettelMaterial(
            laufzettel_id=old.id, name="Kaffee", menge=1, calculated_price=0
        )
    )
    dbs["lauf"].commit()

    data = _book(client).json()
    names = {
        m.name
        for m in dbs["lauf"]
        .query(LaufzettelMaterial)
        .filter_by(laufzettel_id=data["laufzettel_id"])
    }
    assert names == {"Kaffee", "Ton – Steinzeug weiß"}


def test_legacy_rfid_tag(client):
    data = _book(client, uid="legacy01").json()
    assert data["owner_name"] == "Bert Alt"


def test_guest_with_open_laufzettel(client, dbs):
    dbs["lauf"].add(
        Laufzettel(
            uid=None,
            guest_nfc_uid="GUEST01",
            date=date.today(),
            owner_name="Gast",
            nodes="[]",
        )
    )
    dbs["lauf"].commit()
    data = _book(client, uid="guest01").json()
    assert data["owner_name"] == "Gast"
    assert data["created_laufzettel"] is False


def test_unknown_card(client, dbs):
    r = _book(client, uid="DEADBEEF")
    assert r.status_code == 404
    assert dbs["lauf"].query(Laufzettel).count() == 0


def test_rejects_non_weight_catalog_entry(client):
    assert _book(client, variante_id=13).status_code == 422
    assert _book(client, variante_id=999).status_code == 404


def test_rejects_non_positive_weight(client):
    assert _book(client, menge=0).status_code == 422
