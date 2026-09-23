"""Core routes - devices, messages, status, dashboard"""

import asyncio
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

import backend.config as _app_config

from .db import get_db, init_db
from .models import Device, DevicePairing, MQTTMessage, TagScan
from .mqtt import init_mqtt, scan_subscribers, shutdown_mqtt

router = APIRouter()


# ── Pydantic Models for Device Pairing ───────────────────────────────────────


class DevicePairingCreate(BaseModel):
    device_id: str
    description: Optional[str] = None
    expires_at: Optional[str] = None  # ISO format datetime string
    client_ip: Optional[str] = None  # Static client IP for IP-based auto-pairing


class DevicePairingResponse(BaseModel):
    id: int
    device_id: str
    pairing_token: str  # Only returned on creation
    paired_by: str
    paired_at: str
    last_used: Optional[str]
    expires_at: Optional[str]
    description: Optional[str]


class TokenValidateRequest(BaseModel):
    pairing_token: str


class TokenValidateResponse(BaseModel):
    valid: bool
    device_id: Optional[str] = None
    expires_at: Optional[str] = None
    error: Optional[str] = None


# ── System Status Check Functions ────────────────────────────────────────────


async def check_docs_status() -> dict:
    """Check if docs server on port 8001 is responding."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            response = await client.get("http://localhost:8001")
            if response.status_code < 500:
                return {"status": "ok", "message": "Online"}
    except Exception:
        pass
    return {"status": "error", "message": "Offline"}


def check_database_status() -> dict:
    """Check Google Drive backup availability."""
    try:
        from backend.gdrive import get_drive_service

        service = get_drive_service()
        if service:
            return {"status": "ok", "message": "Google Drive backup active"}
        else:
            return {"status": "warning", "message": "Google Drive not configured"}
    except Exception as e:
        return {"status": "error", "message": f"Google Drive error: {e}"}


def check_gdrive_status() -> dict:
    """Check if Google Drive authentication is working."""
    try:
        from backend.config import GOOGLE_DRIVE_ROOT_FOLDER_ID
        from backend.gdrive import get_drive_service

        service = get_drive_service()
        if service:
            # Build the Drive URL from the root folder ID
            gdrive_url = (
                f"https://drive.google.com/drive/folders/{GOOGLE_DRIVE_ROOT_FOLDER_ID}"
            )
            return {"status": "ok", "message": "Connected", "url": gdrive_url}
        else:
            return {"status": "error", "message": "Not configured"}
    except Exception as e:
        return {"status": "error", "message": f"Connection failed: {str(e)}"}


# ── Routes ───────────────────────────────────────────────────────────────────


@router.on_event("startup")
async def startup():
    init_db()
    init_mqtt()


@router.on_event("shutdown")
async def shutdown():
    shutdown_mqtt()


# ── Pages ────────────────────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """Show landing page - redirects to member view if logged in"""
    from fastapi.templating import Jinja2Templates

    templates = Jinja2Templates(directory="templates")

    # Unified login: everyone goes to /member first
    if request.session.get("user"):
        return RedirectResponse("/member", status_code=302)

    # Not logged in - show landing page with login options
    return templates.TemplateResponse("landing.html", {"request": request})


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Render main dashboard - requires admin verification"""
    from fastapi.templating import Jinja2Templates

    from backend.auth.dependencies import is_admin_verified

    templates = Jinja2Templates(directory="templates")

    # Must be logged in
    if not request.session.get("user"):
        return RedirectResponse("/", status_code=302)

    # Must have admin verified
    if not is_admin_verified(request):
        return RedirectResponse("/member?admin_required=1", status_code=302)

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "nav_active": "dashboard",
            "current_user": request.session.get("user"),
        },
    )


@router.get("/database", response_class=HTMLResponse)
async def database_page(request: Request):
    """Render database info page"""
    from fastapi.templating import Jinja2Templates

    from backend.auth.dependencies import check_auth

    templates = Jinja2Templates(directory="templates")
    if not check_auth(request):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        "database.html",
        {
            "request": request,
            "nav_active": "devices",
            "current_user": request.session.get("user"),
        },
    )


@router.get("/admin/device-pairings", response_class=HTMLResponse)
async def device_pairings_page(request: Request):
    """Render device pairing management page (admin only)"""
    from fastapi.templating import Jinja2Templates

    from backend.auth.dependencies import is_admin_verified

    templates = Jinja2Templates(directory="templates")
    if not is_admin_verified(request):
        return RedirectResponse("/member?admin_required=1", status_code=302)
    return templates.TemplateResponse(
        "device-pairings.html",
        {
            "request": request,
            "nav_active": "device-pairings",
            "current_user": request.session.get("user"),
        },
    )


@router.get("/devices/{device_id}", response_class=HTMLResponse)
async def device_detail_page(device_id: str, request: Request):
    """Render device detail page"""
    from fastapi.templating import Jinja2Templates

    from backend.auth.dependencies import check_auth

    templates = Jinja2Templates(directory="templates")
    if not check_auth(request):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(
        "device-detail.html",
        {
            "request": request,
            "device_id": device_id,
            "nav_active": "devices",
            "current_user": request.session.get("user"),
        },
    )


# ── API ──────────────────────────────────────────────────────────────────────


@router.get("/api/database/stats")
async def get_database_stats(db: Session = Depends(get_db)):
    """Get database file info and aggregate stats for the database page"""
    db_path = _app_config.DATA_DIR / "core.db"
    try:
        size_bytes = db_path.stat().st_size
        if size_bytes < 1024:
            size_human = f"{size_bytes} B"
        elif size_bytes < 1024**2:
            size_human = f"{size_bytes / 1024:.1f} KB"
        else:
            size_human = f"{size_bytes / 1024**2:.1f} MB"
    except OSError:
        size_bytes = 0
        size_human = "Unknown"

    total_devices = db.query(Device).count()
    nfc_ok = db.query(Device).filter(Device.nfc_ok == 1).count()
    nfc_error = db.query(Device).filter(Device.nfc_ok == 0).count()
    nfc_unknown = total_devices - nfc_ok - nfc_error

    # online/offline based on last_seen within 2 minutes
    cutoff = datetime.utcnow() - timedelta(minutes=2)
    online = db.query(Device).filter(Device.last_seen >= cutoff).count()
    offline = total_devices - online

    oldest_device = db.query(func.min(Device.last_seen)).scalar()
    newest_device = db.query(func.max(Device.last_seen)).scalar()

    total_messages = db.query(MQTTMessage).count()
    topic_count = db.query(MQTTMessage.topic).distinct().count()
    oldest_message = db.query(func.min(MQTTMessage.timestamp)).scalar()
    newest_message = db.query(func.max(MQTTMessage.timestamp)).scalar()

    return {
        "database": {
            "file_path": str(db_path.resolve()),
            "size_human": size_human,
        },
        "devices": {
            "total": total_devices,
            "online": online,
            "offline": offline,
            "nfc_ok": nfc_ok,
            "nfc_error": nfc_error,
            "nfc_unknown": nfc_unknown,
        },
        "messages": {
            "total": total_messages,
            "topics": topic_count,
            "oldest": oldest_message.isoformat() if oldest_message else None,
            "newest": newest_message.isoformat() if newest_message else None,
        },
        "devices_oldest_seen": oldest_device.isoformat() if oldest_device else None,
        "devices_newest_seen": newest_device.isoformat() if newest_device else None,
    }


@router.get("/api/status")
async def get_status(db: Session = Depends(get_db)):
    """Get system status overview"""
    devices = db.query(Device).count()
    online_devices = db.query(Device).filter(Device.status == "online").count()
    messages_24h = (
        db.query(MQTTMessage)
        .filter(MQTTMessage.timestamp >= datetime.utcnow() - timedelta(hours=24))
        .count()
    )
    total_messages = db.query(MQTTMessage).count()

    return {
        "devices_total": devices,
        "devices_online": online_devices,
        "messages_24h": messages_24h,
        "messages_total": total_messages,
        "status": "ok",
    }


@router.get("/api/dashboard/stats")
async def get_dashboard_stats(db: Session = Depends(get_db)):
    """Get dashboard statistics for tiles"""
    # Count open Laufzettel (payment_method is None)
    from backend.buchhaltung.db import SessionLocal as BuchhaltungSession
    from backend.buchhaltung.models import Spende
    from backend.laufzettel.db import get_db as get_laufzettel_db
    from backend.laufzettel.models import Laufzettel

    laufzettel_db = next(get_laufzettel_db())
    try:
        open_laufzettel = (
            laufzettel_db.query(Laufzettel)
            .filter(Laufzettel.payment_method.is_(None))
            .count()
        )

        # Count unique member_id from open Laufzettel created today
        today = datetime.utcnow().date()
        members_today = (
            laufzettel_db.query(func.distinct(Laufzettel.member_id))
            .filter(
                Laufzettel.payment_method.is_(None),
                func.date(Laufzettel.created_at) == today,
                Laufzettel.member_id.isnot(None),
            )
            .count()
        )
    finally:
        laufzettel_db.close()

    # Count offline devices (last_seen > 2 minutes ago)
    cutoff = datetime.utcnow() - timedelta(minutes=2)
    offline_devices = db.query(Device).filter(Device.last_seen < cutoff).count()

    # Calculate Spenden for current month
    buchhaltung_db = BuchhaltungSession()
    try:
        current_month = datetime.utcnow().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        next_month = (
            current_month.replace(month=current_month.month % 12 + 1)
            if current_month.month < 12
            else current_month.replace(year=current_month.year + 1, month=1)
        )
        spenden_current_month = (
            buchhaltung_db.query(func.sum(Spende.amount))
            .filter(Spende.date >= current_month, Spende.date < next_month)
            .scalar()
            or 0.0
        )
    finally:
        buchhaltung_db.close()

    # Get system status
    system_status = {
        "docs": await check_docs_status(),
        "databases": check_database_status(),
        "gdrive": check_gdrive_status(),
    }

    return {
        "open_laufzettel_count": open_laufzettel,
        "offline_devices_count": offline_devices,
        "spenden_current_month": spenden_current_month,
        "members_today": members_today,
        "system_status": system_status,
    }


@router.get("/api/dashboard/db-health")
async def get_db_health():
    """Run quick_check on all SQLite databases and return per-DB health status."""
    import sqlite3

    dbs = [
        ("auth", "auth.db"),
        ("core", "core.db"),
        ("members", "members.db"),
        ("laufzettel", "laufzettel.db"),
        ("catalog", "catalog.db"),
        ("buchhaltung", "buchhaltung.db"),
        ("push", "push.db"),
    ]

    def _human(b: int) -> str:
        if b < 1024:
            return f"{b} B"
        if b < 1024**2:
            return f"{b / 1024:.1f} KB"
        return f"{b / 1024**2:.1f} MB"

    results = []
    for name, filename in dbs:
        path = _app_config.DATA_DIR / filename
        if not path.exists():
            results.append(
                {"name": name, "status": "missing", "message": "not found", "size": "-"}
            )
            continue
        try:
            size = _human(path.stat().st_size)
        except OSError:
            size = "?"
        try:
            con = sqlite3.connect(str(path), timeout=5)
            try:
                rows = con.execute("PRAGMA quick_check").fetchmany(3)
                ok = bool(rows and rows[0][0] == "ok")
            finally:
                con.close()
            if ok:
                results.append(
                    {"name": name, "status": "ok", "message": size, "size": size}
                )
            else:
                issues = "; ".join(r[0] for r in rows)
                results.append(
                    {"name": name, "status": "error", "message": issues, "size": size}
                )
        except Exception as e:
            results.append(
                {"name": name, "status": "error", "message": str(e)[:80], "size": size}
            )

    return {"databases": results}


@router.get("/api/dashboard/active-sessions")
async def get_active_sessions(
    request: Request,
    db: Session = Depends(get_db),
):
    """Get all currently active device sessions across all devices."""
    from backend.auth.dependencies import is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    from backend.laufzettel.db import SessionLocal as LaufzettelSession
    from backend.laufzettel.models import DeviceSession

    lauf_db = LaufzettelSession()
    try:
        active = (
            lauf_db.query(DeviceSession)
            .filter(DeviceSession.is_active == 1)
            .order_by(DeviceSession.start_time.desc())
            .all()
        )
    finally:
        lauf_db.close()

    # Enrich with device names from core DB
    device_ids = {s.device_id for s in active}
    device_names: dict[str, str] = {}
    if device_ids:
        core_devices = db.query(Device).filter(Device.device_id.in_(device_ids)).all()
        for d in core_devices:
            device_names[d.device_id] = d.name or d.device_id

    # Enrich with member names from members DB
    mitglied_ids = {s.mitglied_id for s in active if s.mitglied_id}
    mitglied_names: dict[int, str] = {}
    if mitglied_ids:
        try:
            from backend.members.db import SessionLocal as MembersSession
            from backend.members.models import Mitglied

            members_db = MembersSession()
            try:
                for m in (
                    members_db.query(Mitglied)
                    .filter(Mitglied.id.in_(mitglied_ids))
                    .all()
                ):
                    mitglied_names[m.id] = m.name
            finally:
                members_db.close()
        except Exception:
            pass

    # Enrich with variante pricing info from catalog DB
    variante_ids = {s.variante_id for s in active}
    variante_info: dict[int, dict] = {}
    if variante_ids:
        try:
            from backend.catalog.db import SessionLocal as CatalogSession
            from backend.catalog.models import MaterialVariante

            cat_db = CatalogSession()
            try:
                for v in (
                    cat_db.query(MaterialVariante)
                    .filter(MaterialVariante.id.in_(variante_ids))
                    .all()
                ):
                    variante_info[v.id] = {
                        "name": v.name,
                        "price": v.price,
                        "pricing_model": v.pricing_model,
                    }
            finally:
                cat_db.close()
        except Exception:
            pass

    # Also enrich with laufzettel owner names for guests
    laufzettel_ids = {s.laufzettel_id for s in active}
    lz_owners: dict[int, str] = {}
    if laufzettel_ids:
        lauf_db2 = LaufzettelSession()
        try:
            from backend.laufzettel.models import Laufzettel

            for lz in (
                lauf_db2.query(Laufzettel)
                .filter(Laufzettel.id.in_(laufzettel_ids))
                .all()
            ):
                if lz.owner_name:
                    lz_owners[lz.id] = lz.owner_name
        finally:
            lauf_db2.close()

    sessions = []
    for s in active:
        d = s.to_dict()
        d["device_name"] = device_names.get(s.device_id, s.device_id)
        d["variante_name"] = variante_info.get(s.variante_id, {}).get("name")
        d["unit_price"] = variante_info.get(s.variante_id, {}).get("price")
        d["pricing_model"] = variante_info.get(s.variante_id, {}).get("pricing_model")
        if s.mitglied_id and mitglied_names.get(s.mitglied_id):
            d["owner_name"] = mitglied_names[s.mitglied_id]
        else:
            d["owner_name"] = lz_owners.get(s.laufzettel_id)
        sessions.append(d)

    return {"active_sessions": sessions}


@router.get("/api/devices")
async def get_devices(db: Session = Depends(get_db)):
    """List all known devices"""
    devices = db.query(Device).order_by(Device.last_seen.desc()).all()
    return [d.to_dict() for d in devices]


@router.get("/api/devices/available-for-pairing")
async def get_available_devices(
    request: Request,
    db: Session = Depends(get_db),
):
    """Get devices that don't have an active pairing (admin only)."""
    from backend.auth.dependencies import is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    # Get all devices with active pairings
    paired_device_ids = {p.device_id for p in db.query(DevicePairing).all()}

    # Get all devices
    all_devices = db.query(Device).order_by(Device.last_seen.desc()).all()

    # Filter to unpaired devices
    available = [
        {"id": d.device_id, "name": d.name or d.device_id}
        for d in all_devices
        if d.device_id not in paired_device_ids
    ]

    return {"devices": available}


@router.get("/api/devices/{device_id}")
async def get_device(device_id: str, db: Session = Depends(get_db)):
    """Get single device details with topic counts and recent messages"""
    device = db.query(Device).filter(Device.device_id == device_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    topic_counts = (
        db.query(MQTTMessage.topic, func.count(MQTTMessage.id).label("count"))
        .filter(MQTTMessage.topic.like(f"{device_id}/%"))
        .group_by(MQTTMessage.topic)
        .order_by(func.count(MQTTMessage.id).desc())
        .all()
    )

    recent_messages = (
        db.query(MQTTMessage)
        .filter(MQTTMessage.topic.like(f"{device_id}/%"))
        .order_by(MQTTMessage.timestamp.desc())
        .limit(100)
        .all()
    )

    return {
        "device": device.to_dict(),
        "topic_counts": [{"topic": t.topic, "count": t.count} for t in topic_counts],
        "recent_messages": [m.to_dict() for m in recent_messages],
    }


class DeviceActivationRequest(BaseModel):
    member_id: int
    member_name: str
    allowed: bool


@router.post("/api/devices/{device_id}/activate")
async def activate_device(
    device_id: str, data: DeviceActivationRequest, request: Request
):
    """Send an activation command to a device (admin only)"""
    from backend.auth.dependencies import is_admin_verified

    from .mqtt import send_device_activation_command

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    success = send_device_activation_command(
        device_id, data.member_id, data.member_name, data.allowed
    )

    if success:
        return {"success": True}
    else:
        raise HTTPException(status_code=500, detail="Failed to send activation command")


@router.delete("/api/devices/{device_id}")
async def delete_device(
    device_id: str, request: Request, db: Session = Depends(get_db)
):
    """Delete a device record"""
    from backend.auth.dependencies import is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")
    device = db.query(Device).filter(Device.device_id == device_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    db.delete(device)
    db.commit()
    return {"deleted": device_id}


@router.get("/api/messages")
async def get_messages(
    limit: int = 100, topic: Optional[str] = None, db: Session = Depends(get_db)
):
    """List recent MQTT messages, with pairing status for scan messages"""
    q = db.query(MQTTMessage)
    if topic:
        q = q.filter(MQTTMessage.topic.like(f"%{topic}%"))
    messages = q.order_by(MQTTMessage.timestamp.desc()).limit(limit).all()
    results = [m.to_dict() for m in messages]

    # Enrich scan messages with card pairing status
    uid_to_results: dict[str, list] = {}
    for r in results:
        msg_topic = r.get("topic", "")
        if msg_topic.endswith("/scan") or msg_topic.endswith("/tag"):
            try:
                payload = json.loads(r["payload"])
                uid = payload.get("uid", "").upper()
                if uid:
                    uid_to_results.setdefault(uid, []).append(r)
            except (json.JSONDecodeError, TypeError, KeyError):
                pass

    if uid_to_results:
        uids = set(uid_to_results.keys())
        uid_status: dict[str, dict] = {}
        registered: set[str] = set()

        # Check members.db for registered member cards
        try:
            from backend.members.db import SessionLocal as MembersSession
            from backend.members.models import Mitglied
            from backend.members.models import RFIDTag as MRFIDTag

            members_db = MembersSession()
            try:
                for m in (
                    members_db.query(Mitglied).filter(Mitglied.nfc_uid.in_(uids)).all()
                ):
                    registered.add(m.nfc_uid)
                    uid_status[m.nfc_uid] = {"status": "member", "name": m.name}
                remaining = uids - registered
                if remaining:
                    for tag in (
                        members_db.query(MRFIDTag)
                        .filter(MRFIDTag.uid.in_(remaining), MRFIDTag.active == 1)
                        .all()
                    ):
                        registered.add(tag.uid)
                        uid_status[tag.uid] = {
                            "status": "member",
                            "name": tag.owner_name,
                        }
            finally:
                members_db.close()
        except Exception:
            pass

        # Check laufzettel.db for guest-paired cards (only unregistered UIDs)
        unregistered = uids - registered
        if unregistered:
            try:
                from backend.laufzettel.db import SessionLocal as LaufzettelSession
                from backend.laufzettel.models import Laufzettel

                lauf_db = LaufzettelSession()
                try:
                    for lz in (
                        lauf_db.query(Laufzettel)
                        .filter(
                            Laufzettel.guest_nfc_uid.in_(unregistered),
                            Laufzettel.payment_method.is_(None),
                            Laufzettel.deleted_at.is_(None),
                        )
                        .all()
                    ):
                        uid_status[lz.guest_nfc_uid] = {
                            "status": "guest",
                            "name": lz.owner_name,
                            "laufzettel_id": lz.id,
                        }
                finally:
                    lauf_db.close()
            except Exception:
                pass

        # Apply status to all scan message results
        for uid, info in uid_status.items():
            for r in uid_to_results.get(uid, []):
                r["pairing_status"] = info["status"]
                r["pairing_name"] = info.get("name")
                if "laufzettel_id" in info:
                    r["pairing_laufzettel_id"] = info["laufzettel_id"]
        # Mark remaining unregistered UIDs as unpaired
        for uid in unregistered:
            if uid not in uid_status:
                for r in uid_to_results.get(uid, []):
                    r["pairing_status"] = "unpaired"

    return results


@router.get("/api/messages/stats")
async def get_message_stats(db: Session = Depends(get_db)):
    """Get message statistics by topic prefix"""
    stats = (
        db.query(
            func.substr(
                MQTTMessage.topic, 1, func.instr(MQTTMessage.topic, "/") - 1
            ).label("prefix"),
            func.count(MQTTMessage.id).label("count"),
        )
        .filter(MQTTMessage.topic.like("%/%"))
        .group_by("prefix")
        .all()
    )

    return [{"prefix": s.prefix or "(root)", "count": s.count} for s in stats]


@router.get("/api/topics")
async def get_topics(db: Session = Depends(get_db)):
    """List all known MQTT topics"""
    topics = db.query(MQTTMessage.topic).distinct().all()
    return sorted([t.topic for t in topics])


@router.get("/api/scans")
async def get_scans(
    limit: int = 50, validated: Optional[bool] = None, db: Session = Depends(get_db)
):
    """List recent tag scans, enriched with member info"""
    q = db.query(TagScan)
    if validated is not None:
        q = q.filter(TagScan.validated == (1 if validated else 0))
    scans = q.order_by(TagScan.timestamp.desc()).limit(limit).all()
    results = [s.to_dict() for s in scans]

    # Enrich with member_id and member_name from members.db
    uids = {r["uid"] for r in results if r["uid"]}
    if uids:
        try:
            from backend.members.db import SessionLocal as MembersSession
            from backend.members.models import Mitglied
            from backend.members.models import RFIDTag as MRFIDTag

            members_db = MembersSession()
            try:
                uid_to_member = {}
                for m in (
                    members_db.query(Mitglied).filter(Mitglied.nfc_uid.in_(uids)).all()
                ):
                    uid_to_member[m.nfc_uid] = {
                        "member_id": m.member_id,
                        "member_name": m.name,
                    }
                for tag in (
                    members_db.query(MRFIDTag)
                    .filter(MRFIDTag.uid.in_(uids - uid_to_member.keys()))
                    .all()
                ):
                    if tag.member_id:
                        m = (
                            members_db.query(Mitglied)
                            .filter(Mitglied.member_id == tag.member_id)
                            .first()
                        )
                        uid_to_member[tag.uid] = {
                            "member_id": tag.member_id,
                            "member_name": m.name if m else tag.owner_name,
                        }
            finally:
                members_db.close()
            for r in results:
                info = uid_to_member.get(r["uid"], {})
                r["member_id"] = info.get("member_id")
                r["member_name"] = info.get("member_name")
        except Exception:
            for r in results:
                r["member_id"] = None
                r["member_name"] = None

    return results


@router.get("/api/scans/stats")
async def get_scan_stats(db: Session = Depends(get_db)):
    """Get scan statistics"""
    total = db.query(TagScan).count()
    validated = db.query(TagScan).filter(TagScan.validated == 1).count()
    unknown = total - validated

    return {
        "total": total,
        "validated": validated,
        "unknown": unknown,
        "validation_rate": validated / total if total > 0 else 0,
    }


@router.get("/api/scans/stream")
async def scan_stream(
    request: Request,
    token: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """SSE endpoint: streams NFC scan events to enrolled-reader listeners.
    Sends an initial config event with the current enrollment_reader_id,
    then pushes scan events until the client disconnects or 30 s elapse.

    If a pairing token is provided, validates it and only sends events
    from the paired device.
    """
    import logging

    logger = logging.getLogger(__name__)

    # Validate token if provided
    allowed_device = None
    if token:
        token_hash = _hash_token(token)
        pairing = (
            db.query(DevicePairing)
            .filter(DevicePairing.token_hash == token_hash)
            .first()
        )

        logger.info(
            "[SSE] Pairing token validation: token_hash=%s found=%s",
            token_hash[:16],
            bool(pairing),
        )

        if not pairing:
            logger.warning("[SSE] Invalid pairing token received")
            return StreamingResponse(
                iter(
                    [
                        f"event: error\ndata: {json.dumps({'error': 'Invalid pairing token'})}\n\n"
                    ]
                ),
                media_type="text/event-stream",
            )

        if pairing.expires_at and pairing.expires_at < datetime.now(timezone.utc):
            logger.warning("[SSE] Expired pairing token received")
            return StreamingResponse(
                iter(
                    [
                        f"event: error\ndata: {json.dumps({'error': 'Token expired'})}\n\n"
                    ]
                ),
                media_type="text/event-stream",
            )

        # Update last used
        pairing.last_used = datetime.now(timezone.utc)
        pairing.client_ip = _get_client_ip(request)
        db.commit()

        allowed_device = pairing.device_id
        logger.info("[SSE] Pairing validated for device_id=%s", allowed_device)

    # ── Fallback: IP-based auto-pairing when no token provided ─────────────
    if not allowed_device:
        client_ip = _get_client_ip(request)
        now = datetime.now(timezone.utc)
        ip_pairing = (
            db.query(DevicePairing).filter(DevicePairing.client_ip == client_ip).first()
        )
        if ip_pairing and (not ip_pairing.expires_at or ip_pairing.expires_at >= now):
            allowed_device = ip_pairing.device_id
            ip_pairing.last_used = now
            db.commit()
            logger.info(
                "[SSE] IP-based auto-pairing for device_id=%s ip=%s",
                allowed_device,
                client_ip,
            )

    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_event_loop()
    entry = (queue, loop, allowed_device)  # Include allowed_device for filtering
    scan_subscribers.append(entry)
    logger.info(
        "[SSE] Client connected, subscriber count=%d allowed_device=%s",
        len(scan_subscribers),
        allowed_device,
    )

    async def event_generator():
        try:
            # First event: send configured reader id so the client can filter
            reader_id = (
                allowed_device if allowed_device else _app_config.ENROLLMENT_READER_ID
            )
            logger.info(
                "[SSE] Sending config event: reader_id=%s paired=%s",
                reader_id,
                allowed_device is not None,
            )
            yield f"event: config\ndata: {json.dumps({'enrollment_reader_id': reader_id, 'paired': allowed_device is not None})}\n\n"

            deadline = loop.time() + 30
            while True:
                if await request.is_disconnected():
                    logger.info("[SSE] Client disconnected")
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    logger.info("[SSE] Timeout, closing connection")
                    yield f"event: timeout\ndata: {json.dumps({'message': 'timeout'})}\n\n"
                    break
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=min(remaining, 1.0)
                    )
                    # If paired, only send events from the allowed device
                    if allowed_device and event.get("device_id") != allowed_device:
                        logger.debug(
                            "[SSE] Skipping event from different device: %s (allowed: %s)",
                            event.get("device_id"),
                            allowed_device,
                        )
                        continue
                    logger.debug(
                        "[SSE] Sending scan event: uid=%s device_id=%s",
                        event.get("uid"),
                        event.get("device_id"),
                    )
                    yield f"event: scan\ndata: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    continue
        except Exception as e:
            logger.exception("[SSE] Error in event generator: %s", e)
        finally:
            if entry in scan_subscribers:
                scan_subscribers.remove(entry)
                logger.info(
                    "[SSE] Client removed, subscriber count=%d", len(scan_subscribers)
                )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/write-result")
async def get_write_result(
    device_id: str, request_id: str, db: Session = Depends(get_db)
):
    """Poll for NFC card write result published by PicoW to {device_id}/write_response"""
    topic = f"{device_id}/write_response"
    cutoff = datetime.utcnow() - timedelta(seconds=60)
    messages = (
        db.query(MQTTMessage)
        .filter(MQTTMessage.topic == topic, MQTTMessage.timestamp >= cutoff)
        .order_by(MQTTMessage.timestamp.desc())
        .limit(20)
        .all()
    )
    import json as _json

    for msg in messages:
        try:
            payload = _json.loads(msg.payload)
            if payload.get("request_id") == request_id:
                return {
                    "found": True,
                    "success": payload.get("success"),
                    "error": payload.get("error"),
                    "uid": payload.get("uid"),
                }
        except Exception:
            continue
    return {"found": False}


class EnrollmentReaderUpdate(BaseModel):
    enrollment_reader_id: str


class PaymentReaderUpdate(BaseModel):
    payment_reader_id: str


class CardWriterUpdate(BaseModel):
    card_writer_id: str


@router.get("/api/settings/enrollment-reader")
async def get_enrollment_reader(db: Session = Depends(get_db)):
    """Get the current enrollment reader device ID and list of known devices."""
    devices = db.query(Device).order_by(Device.last_seen.desc()).all()
    device_list = [{"id": d.device_id, "name": d.name or d.device_id} for d in devices]
    current = _app_config.ENROLLMENT_READER_ID
    if current and current not in {d["id"] for d in device_list}:
        device_list.insert(0, {"id": current, "name": current})
    return {
        "enrollment_reader_id": current,
        "devices": device_list,
    }


@router.put("/api/settings/enrollment-reader")
async def set_enrollment_reader(data: EnrollmentReaderUpdate):
    """Update the enrollment reader device ID in memory and persist to config.json."""
    new_id = data.enrollment_reader_id.strip()
    # Update in-memory config
    _app_config.ENROLLMENT_READER_ID = new_id
    # Persist to config/config.json
    cfg_path = Path("config/config.json")
    try:
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        cfg["enrollment_reader_id"] = new_id
        cfg_path.write_text(json.dumps(cfg, indent=4, ensure_ascii=False))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to persist config: {exc}")
    return {"enrollment_reader_id": new_id}


@router.get("/api/settings/payment-reader")
async def get_payment_reader(db: Session = Depends(get_db)):
    """Get the current payment reader device ID and list of known devices."""
    devices = db.query(Device).order_by(Device.last_seen.desc()).all()
    device_list = [{"id": d.device_id, "name": d.name or d.device_id} for d in devices]
    current = _app_config.PAYMENT_READER_ID
    if current and current not in {d["id"] for d in device_list}:
        device_list.insert(0, {"id": current, "name": current})
    return {
        "payment_reader_id": current,
        "devices": device_list,
    }


@router.put("/api/settings/payment-reader")
async def set_payment_reader(data: PaymentReaderUpdate):
    """Update the payment reader device ID in memory and persist to config.json."""
    new_id = data.payment_reader_id.strip()
    _app_config.PAYMENT_READER_ID = new_id
    cfg_path = Path("config/config.json")
    try:
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        cfg["payment_reader_id"] = new_id
        cfg_path.write_text(json.dumps(cfg, indent=4, ensure_ascii=False))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to persist config: {exc}")
    return {"payment_reader_id": new_id}


@router.get("/api/settings/card-writer")
async def get_card_writer(db: Session = Depends(get_db)):
    """Get the current card writer device ID and list of known devices."""
    devices = db.query(Device).order_by(Device.last_seen.desc()).all()
    device_list = [{"id": d.device_id, "name": d.name or d.device_id} for d in devices]
    current = _app_config.CARD_WRITER_ID
    if current and current not in {d["id"] for d in device_list}:
        device_list.insert(0, {"id": current, "name": current})
    return {
        "card_writer_id": current,
        "devices": device_list,
    }


@router.put("/api/settings/card-writer")
async def set_card_writer(data: CardWriterUpdate):
    """Update the card writer device ID in memory and persist to config.json."""
    new_id = data.card_writer_id.strip()
    _app_config.CARD_WRITER_ID = new_id
    cfg_path = Path("config/config.json")
    try:
        cfg = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        cfg["card_writer_id"] = new_id
        cfg_path.write_text(json.dumps(cfg, indent=4, ensure_ascii=False))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to persist config: {exc}")
    return {"card_writer_id": new_id}


@router.get("/api/scans/payment-stream")
async def payment_scan_stream(
    request: Request,
    token: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """SSE endpoint: streams NFC scan events filtered by payment_reader_id.
    Same mechanism as /api/scans/stream but for the payment checkout reader.

    If a pairing token is provided, validates it and only sends events
    from the paired device.
    """
    # Validate token if provided
    allowed_device = None
    if token:
        token_hash = _hash_token(token)
        pairing = (
            db.query(DevicePairing)
            .filter(DevicePairing.token_hash == token_hash)
            .first()
        )

        if not pairing:
            return StreamingResponse(
                iter(
                    [
                        f"event: error\ndata: {json.dumps({'error': 'Invalid pairing token'})}\n\n"
                    ]
                ),
                media_type="text/event-stream",
            )

        if pairing.expires_at and pairing.expires_at < datetime.now(timezone.utc):
            return StreamingResponse(
                iter(
                    [
                        f"event: error\ndata: {json.dumps({'error': 'Token expired'})}\n\n"
                    ]
                ),
                media_type="text/event-stream",
            )

        # Update last used
        pairing.last_used = datetime.now(timezone.utc)
        pairing.client_ip = _get_client_ip(request)
        db.commit()

        allowed_device = pairing.device_id

    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_event_loop()
    entry = (queue, loop, allowed_device)  # Include allowed_device for filtering
    scan_subscribers.append(entry)

    async def event_generator():
        try:
            reader_id = (
                allowed_device if allowed_device else _app_config.PAYMENT_READER_ID
            )
            yield f"event: config\ndata: {json.dumps({'payment_reader_id': reader_id, 'paired': allowed_device is not None})}\n\n"

            deadline = loop.time() + 120
            while True:
                if await request.is_disconnected():
                    break
                remaining = deadline - loop.time()
                if remaining <= 0:
                    yield f"event: timeout\ndata: {json.dumps({'message': 'timeout'})}\n\n"
                    break
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=min(remaining, 1.0)
                    )
                    # If paired, only send events from the allowed device
                    if allowed_device and event.get("device_id") != allowed_device:
                        continue
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    continue
        finally:
            if entry in scan_subscribers:
                scan_subscribers.remove(entry)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# ── Device Pairing API ───────────────────────────────────────────────────────


def _hash_token(token: str) -> str:
    """Generate SHA256 hash of token for storage."""
    return hashlib.sha256(token.encode()).hexdigest()


def _generate_pairing_token() -> str:
    """Generate a new unique pairing token (UUID without dashes)."""
    return uuid.uuid4().hex


def _get_client_ip(request: Request) -> str:
    """Extract client IP from request, considering X-Forwarded-For header."""
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.get("/api/device-pairings")
async def get_device_pairings(
    request: Request,
    db: Session = Depends(get_db),
):
    """List all device pairings (admin only)."""
    from backend.auth.dependencies import is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    pairings = db.query(DevicePairing).order_by(DevicePairing.paired_at.desc()).all()
    return {"pairings": [p.to_dict() for p in pairings]}


@router.post("/api/device-pairings")
async def create_device_pairing(
    request: Request,
    data: DevicePairingCreate,
    db: Session = Depends(get_db),
):
    """Create a new device pairing (admin only).

    Returns the pairing token - this is the ONLY time the token is visible!
    """
    from backend.auth.dependencies import get_current_user, is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    # Verify device exists
    device = db.query(Device).filter(Device.device_id == data.device_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    # Generate token and hash
    token = _generate_pairing_token()
    token_hash = _hash_token(token)

    # Parse expires_at if provided
    expires_at = None
    if data.expires_at:
        try:
            expires_at = datetime.fromisoformat(data.expires_at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid expires_at format")

    # Create pairing
    pairing = DevicePairing(
        device_id=data.device_id,
        token_hash=token_hash,
        paired_by=get_current_user(request) or "unknown",
        expires_at=expires_at,
        description=data.description,
        client_ip=data.client_ip,
    )
    db.add(pairing)
    db.commit()
    db.refresh(pairing)

    # Return response with plaintext token (only shown once!)
    result = pairing.to_dict()
    result["pairing_token"] = token  # Include plaintext token only in response
    return result


@router.delete("/api/device-pairings/{pairing_id}")
async def delete_device_pairing(
    pairing_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Delete a device pairing (admin only)."""
    from backend.auth.dependencies import is_admin_verified

    if not is_admin_verified(request):
        raise HTTPException(status_code=403, detail="Admin verification required")

    pairing = db.query(DevicePairing).filter(DevicePairing.id == pairing_id).first()
    if not pairing:
        raise HTTPException(status_code=404, detail="Pairing not found")

    db.delete(pairing)
    db.commit()
    return {"success": True, "deleted_id": pairing_id}


@router.get("/api/device-pairings/auto")
async def auto_pair_by_ip(
    request: Request,
    db: Session = Depends(get_db),
):
    """Check if the current client IP matches a device pairing.

    Used by the landing page to auto-detect a paired device without needing a
    token in localStorage.  Works across browsers and PWA on the same device.
    """
    client_ip = _get_client_ip(request)
    now = datetime.now(timezone.utc)

    pairing = (
        db.query(DevicePairing).filter(DevicePairing.client_ip == client_ip).first()
    )
    if not pairing:
        return {"paired": False}

    if pairing.expires_at and pairing.expires_at < now:
        return {"paired": False, "error": "expired"}

    # Update last_used
    pairing.last_used = now
    db.commit()

    return {
        "paired": True,
        "device_id": pairing.device_id,
        "description": pairing.description,
        "expires_at": pairing.expires_at.isoformat() if pairing.expires_at else None,
    }


@router.post("/api/device-pairings/validate")
async def validate_pairing_token(
    data: TokenValidateRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Validate a pairing token and return device info if valid."""
    token_hash = _hash_token(data.pairing_token)

    pairing = (
        db.query(DevicePairing).filter(DevicePairing.token_hash == token_hash).first()
    )

    if not pairing:
        return {"valid": False, "error": "Invalid token"}

    # Check expiration
    if pairing.expires_at and pairing.expires_at < datetime.now(timezone.utc):
        return {"valid": False, "error": "Token expired"}

    # Update last_used and client_ip
    pairing.last_used = datetime.now(timezone.utc)
    pairing.client_ip = _get_client_ip(request)
    db.commit()

    return {
        "valid": True,
        "device_id": pairing.device_id,
        "expires_at": pairing.expires_at.isoformat() if pairing.expires_at else None,
    }
