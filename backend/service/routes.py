"""Service API for other apps on the network (e.g. KeramikWebApp).

Authenticated with a static Bearer token from ``SERVICE_API_TOKENS`` instead of a
session cookie. Callers send an NFC UID; GroundControl resolves the member/guest,
finds or creates today's open Laufzettel and books the material with a price
computed server-side from the catalog.
"""

import hmac
import json
import logging
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import backend.config as config
from backend.catalog.db import get_db as get_catalog_db
from backend.catalog.models import (
    MaterialKategorie,
    MaterialUnterkategorie,
    MaterialVariante,
)
from backend.laufzettel.db import get_db as get_laufzettel_db
from backend.laufzettel.models import Laufzettel, LaufzettelMaterial
from backend.laufzettel.utils import handle_stale_laufzettel
from backend.members.db import get_db as get_members_db
from backend.members.models import Mitglied, RFIDTag

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/service", tags=["service"])

# Pricing models where ``menge`` is a weight in grams.
_WEIGHT_MODELS = {"per_gram": 1.0, "per_kilogram": 0.001}


def require_service_token(authorization: str | None = Header(default=None)) -> None:
    tokens = [t for t in (config.SERVICE_API_TOKENS or []) if t]
    if not tokens:
        raise HTTPException(status_code=503, detail="Service API is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Bearer token required")
    if not any(hmac.compare_digest(token.encode(), t.encode()) for t in tokens):
        raise HTTPException(status_code=401, detail="Invalid token")


class BookingIn(BaseModel):
    uid: str = Field(min_length=1, max_length=64)
    variante_id: int
    menge: float = Field(gt=0, description="Amount in grams")
    external_ref: str = Field(min_length=1, max_length=128)
    source: str | None = Field(
        default=None, max_length=64, description="Added to Laufzettel nodes"
    )

    @field_validator("uid")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


def _resolve_member(uid: str, members_db: Session) -> dict | None:
    """Same lookup order as the MQTT scan handler: Mitglied.nfc_uid, then legacy RFIDTag."""
    m = members_db.query(Mitglied).filter(Mitglied.nfc_uid == uid).first()
    if m:
        return {"mitglied_id": m.id, "member_id": m.member_id, "name": m.name}
    tag = (
        members_db.query(RFIDTag)
        .filter(RFIDTag.uid == uid, RFIDTag.active == 1)
        .first()
    )
    if not tag:
        return None
    m = (
        members_db.query(Mitglied).filter(Mitglied.member_id == tag.member_id).first()
        if tag.member_id
        else None
    )
    return {
        "mitglied_id": m.id if m else None,
        "member_id": m.member_id if m else tag.member_id,
        "name": tag.owner_name or (m.name if m else None),
    }


def _open_laufzettel(
    uid: str, member: dict | None, db: Session
) -> tuple[Laufzettel | None, bool]:
    """Find today's open Laufzettel for the card, creating one for members.

    Returns (laufzettel, created). Guests only match an existing guest Laufzettel.
    """
    today = date.today()
    if member is None:
        lz = (
            db.query(Laufzettel)
            .filter(
                Laufzettel.guest_nfc_uid == uid,
                Laufzettel.date == today,
                Laufzettel.payment_method.is_(None),
                Laufzettel.deleted_at.is_(None),
            )
            .order_by(Laufzettel.created_at.desc())
            .first()
        )
        return lz, False

    if member["mitglied_id"]:
        handle_stale_laufzettel(member["mitglied_id"], db, today)

    lz = (
        db.query(Laufzettel)
        .filter(
            Laufzettel.uid == uid,
            Laufzettel.date == today,
            Laufzettel.payment_method.is_(None),
            Laufzettel.deleted_at.is_(None),
        )
        .order_by(Laufzettel.created_at.desc())
        .first()
    )
    if lz:
        return lz, False
    lz = Laufzettel(
        uid=uid,
        date=today,
        start=datetime.now(timezone.utc),
        owner_name=member["name"],
        member_id=member["member_id"],
        mitglied_id=member["mitglied_id"],
        nodes="[]",
    )
    db.add(lz)
    db.flush()
    return lz, True


def _material_name(variante: MaterialVariante, catalog_db: Session) -> str:
    parent = None
    if variante.unterkategorie_id:
        parent = catalog_db.get(MaterialUnterkategorie, variante.unterkategorie_id)
    if parent is None and variante.kategorie_id:
        parent = catalog_db.get(MaterialKategorie, variante.kategorie_id)
    return f"{parent.name} – {variante.name}" if parent else variante.name


def _response(
    mat: LaufzettelMaterial, lz: Laufzettel, created: bool, duplicate: bool
) -> dict:
    return {
        "laufzettel_id": lz.id,
        "owner_name": lz.owner_name,
        "created_laufzettel": created,
        "duplicate": duplicate,
        "material": mat.to_dict(),
    }


@router.post("/booking", dependencies=[Depends(require_service_token)])
def create_booking(
    body: BookingIn,
    lauf_db: Session = Depends(get_laufzettel_db),
    members_db: Session = Depends(get_members_db),
    catalog_db: Session = Depends(get_catalog_db),
):
    """Book a weighed catalog material onto the card holder's open Laufzettel.

    Idempotent on ``external_ref``: repeating a request returns the original booking.
    """
    existing = (
        lauf_db.query(LaufzettelMaterial)
        .filter(LaufzettelMaterial.external_ref == body.external_ref)
        .first()
    )
    if existing:
        lz = lauf_db.get(Laufzettel, existing.laufzettel_id)
        return _response(existing, lz, created=False, duplicate=True)

    variante = catalog_db.get(MaterialVariante, body.variante_id)
    if variante is None:
        raise HTTPException(status_code=404, detail="Catalog entry not found")
    factor = _WEIGHT_MODELS.get(variante.pricing_model or "per_unit")
    if factor is None:
        raise HTTPException(
            status_code=422,
            detail=f"Catalog entry is priced '{variante.pricing_model}', expected per_gram",
        )

    member = _resolve_member(body.uid, members_db)
    lz, created = _open_laufzettel(body.uid, member, lauf_db)
    if lz is None:
        raise HTTPException(status_code=404, detail="Unknown card")

    if body.source:
        nodes = json.loads(lz.nodes or "[]")
        if body.source not in nodes:
            nodes.append(body.source)
            lz.nodes = json.dumps(nodes)

    mat = LaufzettelMaterial(
        laufzettel_id=lz.id,
        name=_material_name(variante, catalog_db),
        menge=round(body.menge, 1),
        variante_id=variante.id,
        unit="g",
        calculated_price=round(body.menge * factor * (variante.price or 0.0), 4),
        tax_rate=variante.tax_rate if variante.tax_rate is not None else 19.0,
        is_spende=bool(variante.is_spende),
        external_ref=body.external_ref,
    )
    lauf_db.add(mat)
    try:
        lauf_db.commit()
    except IntegrityError:
        # Concurrent retry with the same external_ref won the race.
        lauf_db.rollback()
        existing = (
            lauf_db.query(LaufzettelMaterial)
            .filter(LaufzettelMaterial.external_ref == body.external_ref)
            .one()
        )
        return _response(
            existing, lauf_db.get(Laufzettel, existing.laufzettel_id), False, True
        )
    lauf_db.refresh(mat)
    lauf_db.refresh(lz)
    logger.info(
        "[SERVICE] Booked %s g of variante %s on Laufzettel %s (uid=%s, ref=%s)",
        mat.menge,
        variante.id,
        lz.id,
        body.uid,
        body.external_ref,
    )
    return _response(mat, lz, created, duplicate=False)
