"""Laufzettel models - work orders and material entries"""

import json
from datetime import datetime, timezone

from sqlalchemy import Boolean, Column, Date, DateTime, Float, Integer, String, Text
from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()


def _utcnow():
    return datetime.now(timezone.utc)


def _naive_to_utc(dt):
    if dt and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class Laufzettel(Base):
    __tablename__ = "laufzettel"

    id = Column(Integer, primary_key=True, index=True)
    uid = Column(String, index=True)
    date = Column(Date, index=True)
    start = Column(DateTime(timezone=True), nullable=True)
    owner_name = Column(String, nullable=True)
    member_id = Column(String, nullable=True)
    mitglied_id = Column(
        Integer, nullable=True, index=True
    )  # soft ref to members.mitglieder.id
    guest_id = Column(String, nullable=True, index=True)  # UUID for guest sessions
    guest_email = Column(String, nullable=True)  # Optional email for guests
    guest_address = Column(String, nullable=True)  # Full address for guests
    guest_nfc_uid = Column(
        String, nullable=True, index=True
    )  # NFC tag linked to guest session
    nodes = Column(Text, default="[]")  # JSON array of device_ids
    payment_method = Column(
        String, nullable=True
    )  # 'bar' | 'paypal' | 'karte' | 'wero'
    paid_at = Column(DateTime(timezone=True), nullable=True)
    payment_transaction_id = Column(String, nullable=True)  # SumUp transaction ID
    payment_notes = Column(
        String, nullable=True
    )  # free-text note (e.g. for cash payments)
    deleted_at = Column(DateTime(timezone=True), nullable=True)  # soft-delete timestamp
    created_at = Column(DateTime(timezone=True), default=_utcnow)

    def to_dict(self):
        start_ts = _naive_to_utc(self.start) if self.start else None
        paid_ts = _naive_to_utc(self.paid_at) if self.paid_at else None
        return {
            "id": self.id,
            "uid": self.uid,
            "date": self.date.isoformat() if self.date else None,
            "start": start_ts.isoformat() if start_ts else None,
            "owner_name": self.owner_name,
            "member_id": self.member_id,
            "mitglied_id": self.mitglied_id,
            "guest_id": self.guest_id,
            "guest_email": self.guest_email,
            "guest_address": self.guest_address,
            "guest_nfc_uid": self.guest_nfc_uid,
            "nodes": json.loads(self.nodes) if self.nodes else [],
            "payment_method": self.payment_method,
            "paid_at": paid_ts.isoformat() if paid_ts else None,
            "payment_transaction_id": self.payment_transaction_id,
            "payment_notes": self.payment_notes,
            "deleted_at": _naive_to_utc(self.deleted_at).isoformat()
            if self.deleted_at
            else None,
            "created_at": _naive_to_utc(self.created_at).isoformat()
            if self.created_at
            else None,
        }


class LaufzettelMaterial(Base):
    __tablename__ = "laufzettel_material"

    id = Column(Integer, primary_key=True, index=True)
    laufzettel_id = Column(Integer, index=True)
    name = Column(String)
    menge = Column(Float, nullable=True)
    # Catalog link (optional) - soft ref to catalog.MaterialVariante
    variante_id = Column(Integer, nullable=True, index=True)
    unit = Column(String, nullable=True)
    # Dimensions for per_volume_cm3 pricing
    laenge_cm = Column(Float, nullable=True)
    breite_cm = Column(Float, nullable=True)
    hoehe_cm = Column(Float, nullable=True)
    calculated_price = Column(Float, nullable=True)
    tax_rate = Column(
        Float, nullable=True
    )  # snapshotted from MaterialKategorie; None treated as 19.0
    is_spende = Column(Boolean, default=False)
    # Idempotency key for bookings made by other apps via /api/service/booking
    external_ref = Column(String, nullable=True, unique=True, index=True)

    def to_dict(self):
        return {
            "id": self.id,
            "laufzettel_id": self.laufzettel_id,
            "name": self.name,
            "menge": self.menge,
            "variante_id": self.variante_id,
            "unit": self.unit,
            "laenge_cm": self.laenge_cm,
            "breite_cm": self.breite_cm,
            "hoehe_cm": self.hoehe_cm,
            "calculated_price": self.calculated_price,
            "tax_rate": 0.0
            if self.tax_rate is not None and self.tax_rate == 0
            else self.tax_rate,
            "is_spende": bool(self.is_spende) if self.is_spende is not None else False,
        }


class DevicePricing(Base):
    """Links a device to a catalog MaterialVariante for time-based billing."""

    __tablename__ = "device_pricing"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String, unique=True, index=True)
    variante_id = Column(
        Integer, index=True, nullable=False
    )  # ref catalog.MaterialVariante
    requires_permission = Column(
        Integer, default=0
    )  # 1 = require DevicePermission, 0 = open
    is_active = Column(Integer, default=1)  # enable/disable time billing
    created_at = Column(DateTime(timezone=True), default=_utcnow)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "device_id": self.device_id,
            "variante_id": self.variante_id,
            "requires_permission": bool(self.requires_permission)
            if self.requires_permission is not None
            else False,
            "is_active": bool(self.is_active) if self.is_active is not None else True,
            "created_at": _naive_to_utc(self.created_at).isoformat()
            if self.created_at
            else None,
            "updated_at": _naive_to_utc(self.updated_at).isoformat()
            if self.updated_at
            else None,
        }


class DeviceSession(Base):
    """Active or historical device usage session for time-based billing."""

    __tablename__ = "device_sessions"

    id = Column(Integer, primary_key=True, index=True)
    laufzettel_id = Column(Integer, index=True, nullable=False)  # link to Laufzettel
    device_id = Column(String, index=True, nullable=False)
    uid = Column(String, index=True, nullable=False)
    mitglied_id = Column(Integer, index=True, nullable=True)  # member (if identified)
    guest_id = Column(String, index=True, nullable=True)  # guest (if not member)
    variante_id = Column(Integer, nullable=False)  # pricing snapshot
    start_time = Column(DateTime(timezone=True), default=_utcnow)
    end_time = Column(DateTime(timezone=True), nullable=True)
    duration_seconds = Column(Integer, nullable=True)  # calculated on end
    calculated_price = Column(Float, nullable=True)  # duration * unit price
    tax_rate = Column(Float, nullable=True)  # snapshot from variante
    is_active = Column(Integer, default=1)  # 1 = active, 0 = ended
    ended_by = Column(
        String, nullable=True
    )  # "scan" | "member" | "admin" | "auto_2100"
    created_at = Column(DateTime(timezone=True), default=_utcnow)

    def to_dict(self):
        return {
            "id": self.id,
            "laufzettel_id": self.laufzettel_id,
            "device_id": self.device_id,
            "uid": self.uid,
            "mitglied_id": self.mitglied_id,
            "guest_id": self.guest_id,
            "variante_id": self.variante_id,
            "start_time": _naive_to_utc(self.start_time).isoformat()
            if self.start_time
            else None,
            "end_time": _naive_to_utc(self.end_time).isoformat()
            if self.end_time
            else None,
            "duration_seconds": self.duration_seconds,
            "calculated_price": self.calculated_price,
            "tax_rate": self.tax_rate,
            "is_active": bool(self.is_active) if self.is_active is not None else True,
            "ended_by": self.ended_by,
            "created_at": _naive_to_utc(self.created_at).isoformat()
            if self.created_at
            else None,
        }


class LaufzettelGutschein(Base):
    __tablename__ = "laufzettel_gutschein"

    id = Column(Integer, primary_key=True, index=True)
    laufzettel_id = Column(Integer, index=True)
    shopify_gift_card_id = Column(String)  # Shopify numeric ID as string
    last_chars = Column(String)  # last 4 chars of the GC code for display
    amount_debited = Column(Float)  # EUR amount taken from the card
    transaction_id = Column(String, nullable=True)  # Shopify transaction GID
    applied_at = Column(DateTime(timezone=True), default=_utcnow)
    applied_by = Column(String, nullable=True)  # username or "member"
    note = Column(String, nullable=True)

    def to_dict(self):
        applied_ts = _naive_to_utc(self.applied_at) if self.applied_at else None
        return {
            "id": self.id,
            "laufzettel_id": self.laufzettel_id,
            "shopify_gift_card_id": self.shopify_gift_card_id,
            "last_chars": self.last_chars,
            "amount_debited": self.amount_debited,
            "transaction_id": self.transaction_id,
            "applied_at": applied_ts.isoformat() if applied_ts else None,
            "applied_by": self.applied_by,
            "note": self.note,
        }
