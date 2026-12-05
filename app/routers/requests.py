import logging
import math
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import admin_required, get_current_user
from app.models import Factory, Payment, PurchaseRequest, User, UserPresence, Vendor
from app.utils.audit import log_change
from app.utils.email_notify import notify_bill_upload, notify_new_request
from app.utils.storage import delete_upload, save_upload
from app.utils.telegram_notify import (
    telegram_bill_upload,
    telegram_new_request,
    telegram_request_approved,
    telegram_request_rejected,
    telegram_request_hold,
)

router = APIRouter(tags=["requests"])

logger = logging.getLogger(__name__)


def _compute_amounts(qty: float, rate: float, gst_percent: float) -> tuple[float, float]:
    amount = qty * rate
    final_amount = amount + (amount * gst_percent / 100)
    return round(amount, 2), round(final_amount, 2)


def _entry_type(req: PurchaseRequest) -> str:
    # Explicitly classify rows so admin UI can separate tabs reliably.
    if (req.item_category or "").strip().lower() == "bill upload":
        return "simple_bill_upload"
    return "purchase_request"

def _as_dict(req: PurchaseRequest) -> dict:
    display_vendor = (req.vendor_mobile or "").strip() or (req.vendor.name if req.vendor else "")
    # Keep bill visibility backward-compatible for records that stored
    # the primary document in completion_bill_path.
    effective_bill_path = (req.bill_image_path or req.completion_bill_path or "")
    return {
        "id": req.id,
        "request_date": str(req.request_date),
        "factory_id": req.factory_id,
        "vendor": display_vendor,
        "vendor_id": req.vendor_id,
        "item_category": req.item_category,
        "item_name": req.item_name,
        "qty": req.qty,
        "unit": req.unit,
        "rate": req.rate,
        "amount": req.amount,
        "gst_percent": req.gst_percent,
        "final_amount": req.final_amount,
        "reason": req.reason,
        "urgent_flag": req.urgent_flag,
        "requested_by": req.requested_by,
        "geo_latitude": req.geo_latitude,
        "geo_longitude": req.geo_longitude,
        "geo_accuracy_m": req.geo_accuracy_m,
        "geo_captured_at": str(req.geo_captured_at) if req.geo_captured_at else None,
        "is_in_factory": req.is_in_factory,
        "distance_from_factory_m": req.distance_from_factory_m,
        "bill_image_path": effective_bill_path,
        "notes": req.notes,
        # Factory workflow v2 fields
        "request_type": req.request_type,
        "purpose": req.purpose,
        "completion_status": req.completion_status,
        "completion_remark": req.completion_remark,
        "completion_bill_path": req.completion_bill_path,
        "vendor_bill_path": req.vendor_bill_path,
        "company_voucher_path": req.company_voucher_path,
        "completion_submitted_by_name": req.completion_submitted_by_name,
        "completion_submitted_at": str(req.completion_submitted_at) if req.completion_submitted_at else None,
        # Admin verification
        "verified_by": req.verified_by,
        "verified_at": str(req.verified_at) if req.verified_at else None,
        "verified_remark": req.verified_remark,
        "closed_by": req.closed_by,
        "reopen_reason": req.reopen_reason,
        #
        "approval_status": req.approval_status,
        "approved_amount": req.approved_amount,
        "approval_remark": req.approval_remark,
        "entry_type": _entry_type(req),
        "priority": req.priority,
        "expected_payment_date": str(req.expected_payment_date) if req.expected_payment_date else None,
        "approved_by": req.approved_by,
        "approved_at": str(req.approved_at) if req.approved_at else None,
        "payment_status": req.payment_status,
        "is_unread_admin": req.is_unread_admin,
        "created_at": str(req.created_at),
        "updated_at": str(req.updated_at),
    }


def _save_file(upload: UploadFile | None) -> str | None:
    return save_upload(upload)


def _delete_file(path: str | None) -> bool:
    return delete_upload(path)


def _parse_factory_geo(location_text: str | None) -> tuple[float, float, float] | None:
    if not location_text:
        return None
    parts = [x.strip() for x in location_text.split(",") if x.strip()]
    if len(parts) < 2:
        return None
    try:
        lat = float(parts[0])
        lon = float(parts[1])
        radius = float(parts[2]) if len(parts) >= 3 else 250.0
    except ValueError:
        return None
    return (lat, lon, max(radius, 10.0))


def _distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _compute_presence(factory: Factory | None, latitude: float | None, longitude: float | None) -> tuple[bool | None, float | None]:
    if latitude is None or longitude is None or not factory:
        return (None, None)
    geo = _parse_factory_geo(factory.location)
    if not geo:
        return (None, None)
    f_lat, f_lon, radius = geo
    distance = _distance_meters(latitude, longitude, f_lat, f_lon)
    return (distance <= radius, round(distance, 1))


def _upsert_presence(
    db: Session,
    *,
    user_id: int,
    factory_id: int | None,
    latitude: float | None,
    longitude: float | None,
    accuracy_m: float | None,
    captured_at: datetime | None,
    is_in_factory: bool | None,
    distance_from_factory_m: float | None,
) -> None:
    if latitude is None or longitude is None:
        return
    row = db.scalar(select(UserPresence).where(UserPresence.user_id == user_id))
    last_seen = captured_at or datetime.utcnow()
    if row:
        row.factory_id = factory_id
        row.latitude = latitude
        row.longitude = longitude
        row.accuracy_m = accuracy_m
        row.is_in_factory = is_in_factory
        row.distance_from_factory_m = distance_from_factory_m
        row.last_seen_at = last_seen
        return
    db.add(
        UserPresence(
            user_id=user_id,
            factory_id=factory_id,
            latitude=latitude,
            longitude=longitude,
            accuracy_m=accuracy_m,
            is_in_factory=is_in_factory,
            distance_from_factory_m=distance_from_factory_m,
            last_seen_at=last_seen,
        )
    )


def _resolve_factory_for_simple_bill(db: Session, factory_id: int | None) -> Factory:
    if factory_id is not None:
        factory_obj = db.scalar(
            select(Factory).where(and_(Factory.id == factory_id, Factory.is_deleted.is_(False)))
        )
        if not factory_obj:
            raise HTTPException(400, "Invalid factory")
        return factory_obj

    factory_obj = db.scalar(
        select(Factory).where(Factory.is_deleted.is_(False)).order_by(Factory.id.asc())
    )
    if not factory_obj:
        raise HTTPException(400, "No active factory found in masters")
    return factory_obj


def _resolve_vendor_for_simple_bill(db: Session, vendor_name: str) -> Vendor:
    vendor_obj = db.scalar(
        select(Vendor).where(
            and_(
                Vendor.is_deleted.is_(False),
                func.lower(Vendor.name) == vendor_name.lower(),
            )
        )
    )
    if vendor_obj:
        return vendor_obj

    vendor_obj = Vendor(name=vendor_name)
    db.add(vendor_obj)
    db.flush()
    return vendor_obj


def _notify_request_submission(
    db: Session,
    req: PurchaseRequest,
    factory_id: int,
    vendor_id: int,
    vendor_mobile: str | None,
    item_name: str,
    requested_by: str,
    urgent_flag: bool,
) -> bool:
    factory_obj = db.get(Factory, factory_id)
    factory_name = factory_obj.name if factory_obj else str(factory_id)
    vendor_display = (vendor_mobile or "").strip()
    if not vendor_display:
        vendor_obj = db.get(Vendor, vendor_id)
        vendor_display = vendor_obj.name if vendor_obj else str(vendor_id)

    notify_new_request(
        req_id=req.id,
        factory_name=factory_name,
        item_name=item_name,
        vendor=vendor_display,
        final_amount=req.final_amount,
        requested_by=requested_by,
        urgent=urgent_flag,
    )
    return telegram_new_request(
        req_id=req.id,
        factory_name=factory_name,
        item_name=item_name,
        vendor=vendor_display,
        final_amount=req.final_amount,
        requested_by=requested_by,
        urgent=urgent_flag,
    )


def _collect_approval_telegram_data(db: Session, req: PurchaseRequest, approved_by: User) -> dict:
    """Collect all data needed for approval Telegram message BEFORE db.commit() expires attributes."""
    factory_obj = db.get(Factory, req.factory_id)
    factory_name = (factory_obj.name if factory_obj and factory_obj.name else str(req.factory_id or ""))

    vendor_display = (req.vendor_mobile or "").strip()
    if not vendor_display:
        vendor_obj = db.get(Vendor, req.vendor_id)
        vendor_display = (vendor_obj.name if vendor_obj and vendor_obj.name else str(req.vendor_id or ""))

    amount = float(req.approved_amount if req.approved_amount is not None else (req.final_amount or 0))
    approver_name = (
        (approved_by.name or "").strip()
        or (approved_by.username or "").strip()
        or f"user#{approved_by.id}"
    )
    item_name = (req.item_name or "").strip() or "(No item name)"

    return dict(
        req_id=req.id,
        factory_name=factory_name,
        item_name=item_name,
        vendor=vendor_display or "(No vendor)",
        approved_amount=amount,
        approved_by=approver_name,
    )


def _send_request_approval_notification(request_id: int, tg_data: dict) -> bool:
    if not tg_data:
        return False

    try:
        telegram_sent = telegram_request_approved(**tg_data)
        if not telegram_sent:
            telegram_sent = telegram_new_request(
                req_id=tg_data["req_id"],
                factory_name=tg_data["factory_name"],
                item_name=tg_data["item_name"],
                vendor=tg_data["vendor"],
                final_amount=tg_data["approved_amount"],
                requested_by=f"Approved by {tg_data['approved_by']}",
                urgent=False,
            )
        if not telegram_sent:
            logger.warning("Approval Telegram notification was not delivered for request %s", request_id)
        return telegram_sent
    except Exception:
        logger.exception("Exception sending approval Telegram for request %s", request_id)
        return False


@router.post("/requests")
def create_request(
    request_date: date = Form(...),
    factory_id: int = Form(...),
    vendor_id: int = Form(...),
    vendor_mobile: str | None = Form(None),
    item_category: str = Form(...),
    item_name: str = Form(...),
    qty: float = Form(...),
    unit: str = Form(...),
    rate: float = Form(...),
    amount: float = Form(...),
    gst_percent: float = Form(0),
    final_amount: float = Form(...),
    reason: str = Form(...),
    urgent_flag: bool = Form(False),
    requested_by: str = Form(...),
    geo_latitude: float | None = Form(None),
    geo_longitude: float | None = Form(None),
    geo_accuracy_m: float | None = Form(None),
    notes: str | None = Form(None),
    save_as_draft: bool = Form(False),
    bill_image: UploadFile | None = File(None),
    # Factory workflow v2 simplified fields (optional, take precedence when provided)
    request_type: str | None = Form(None),
    purpose: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != "admin" and user.role != "factory":
        raise HTTPException(403, "Invalid role")
    if qty <= 0 or rate <= 0:
        raise HTTPException(400, "Quantity and rate must be greater than zero")
    if gst_percent < 0:
        raise HTTPException(400, "GST percent cannot be negative")

    computed_amount, computed_final_amount = _compute_amounts(qty, rate, gst_percent)

    factory_obj = db.get(Factory, factory_id)
    is_in_factory, distance_from_factory_m = _compute_presence(factory_obj, geo_latitude, geo_longitude)

    uploaded_bill_path = _save_file(bill_image)

    req = PurchaseRequest(
        request_date=request_date,
        factory_id=factory_id,
        vendor_id=vendor_id,
        vendor_mobile=vendor_mobile,
        item_category=item_category,
        item_name=item_name,
        qty=qty,
        unit=unit,
        rate=rate,
        amount=computed_amount,
        gst_percent=gst_percent,
        final_amount=computed_final_amount,
        reason=reason,
        urgent_flag=urgent_flag,
        requested_by=requested_by,
        requested_by_user_id=user.id,
        geo_latitude=geo_latitude,
        geo_longitude=geo_longitude,
        geo_accuracy_m=geo_accuracy_m,
        geo_captured_at=datetime.utcnow() if geo_latitude is not None and geo_longitude is not None else None,
        is_in_factory=is_in_factory,
        distance_from_factory_m=distance_from_factory_m,
        bill_image_path=uploaded_bill_path,
        notes=notes,
        request_type=request_type,
        purpose=purpose,
        completion_status="Pending",
        approval_status="Draft" if save_as_draft else "Pending",
        payment_status="Unpaid",
        is_unread_admin=user.role == "factory",
    )
    try:
        db.add(req)
        _upsert_presence(
            db,
            user_id=user.id,
            factory_id=factory_id,
            latitude=geo_latitude,
            longitude=geo_longitude,
            accuracy_m=geo_accuracy_m,
            captured_at=req.geo_captured_at,
            is_in_factory=is_in_factory,
            distance_from_factory_m=distance_from_factory_m,
        )
        db.flush()
        log_change(db, entity="purchase_request", entity_id=req.id, action="CREATE", new_value=_as_dict(req), changed_by=user.id)
        db.commit()
    except Exception as exc:
        db.rollback()
        if uploaded_bill_path:
            _delete_file(uploaded_bill_path)
        raise HTTPException(500, f"Failed to save request: {exc}") from exc

    telegram_sent = True
    if req.approval_status != "Draft":
        telegram_sent = _notify_request_submission(
            db=db,
            req=req,
            factory_id=factory_id,
            vendor_id=vendor_id,
            vendor_mobile=vendor_mobile,
            item_name=item_name,
            requested_by=requested_by,
            urgent_flag=urgent_flag,
        )

    message = "Request saved"
    if req.approval_status != "Draft" and not telegram_sent:
        message = "Request saved, but Telegram notification failed"
    return {"message": message, "id": req.id}


VALID_REQUEST_TYPES = {"Material", "Labour", "Transport", "Service", "Utility", "Emergency"}


@router.post("/requests/factory")
def create_factory_request(
    factory_id: int = Form(...),
    request_type: str = Form(...),
    purpose: str = Form(...),
    amount: float = Form(...),
    remarks: str | None = Form(None),
    geo_latitude: float | None = Form(None),
    geo_longitude: float | None = Form(None),
    geo_accuracy_m: float | None = Form(None),
    quotation: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Simplified factory request creation — Request Type, Purpose, Amount, Remarks, Quotation."""
    if user.role != "factory":
        raise HTTPException(403, "Only factory users can use this endpoint")
    if request_type not in VALID_REQUEST_TYPES:
        raise HTTPException(400, f"Invalid request type. Must be one of: {', '.join(sorted(VALID_REQUEST_TYPES))}")
    purpose = (purpose or "").strip()
    if not purpose:
        raise HTTPException(400, "Purpose is required")
    if amount <= 0:
        raise HTTPException(400, "Amount must be greater than zero")
    if not quotation or not quotation.filename:
        raise HTTPException(400, "Quotation document is required")

    factory_obj = db.get(Factory, factory_id)
    if not factory_obj or factory_obj.is_deleted:
        raise HTTPException(400, "Invalid factory")

    # Use a placeholder vendor (first active vendor)
    default_vendor = db.scalar(select(Vendor).where(Vendor.is_deleted.is_(False)).order_by(Vendor.id.asc()))
    if not default_vendor:
        raise HTTPException(400, "No active vendor found in masters")

    is_in_factory, distance_from_factory_m = _compute_presence(factory_obj, geo_latitude, geo_longitude)
    geo_captured_at = datetime.utcnow() if geo_latitude is not None and geo_longitude is not None else None

    quotation_path = save_upload(quotation)

    req = PurchaseRequest(
        request_date=date.today(),
        factory_id=factory_id,
        vendor_id=default_vendor.id,
        vendor_mobile=None,
        item_category=request_type,
        item_name=purpose[:150],
        qty=1,
        unit="Nos",
        rate=round(amount, 2),
        amount=round(amount, 2),
        gst_percent=0,
        final_amount=round(amount, 2),
        reason=purpose,
        urgent_flag=False,
        requested_by=user.name,
        requested_by_user_id=user.id,
        geo_latitude=geo_latitude,
        geo_longitude=geo_longitude,
        geo_accuracy_m=geo_accuracy_m,
        geo_captured_at=geo_captured_at,
        is_in_factory=is_in_factory,
        distance_from_factory_m=distance_from_factory_m,
        notes=remarks,
        request_type=request_type,
        purpose=purpose,
        completion_status="Pending",
        approval_status="Pending",
        payment_status="Unpaid",
        is_unread_admin=True,
        bill_image_path=quotation_path,
    )
    try:
        db.add(req)
        _upsert_presence(
            db,
            user_id=user.id,
            factory_id=factory_id,
            latitude=geo_latitude,
            longitude=geo_longitude,
            accuracy_m=geo_accuracy_m,
            captured_at=geo_captured_at,
            is_in_factory=is_in_factory,
            distance_from_factory_m=distance_from_factory_m,
        )
        db.flush()
        log_change(db, entity="purchase_request", entity_id=req.id, action="CREATE_FACTORY", new_value=_as_dict(req), changed_by=user.id)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(500, f"Failed to save request: {exc}") from exc

    telegram_sent = _notify_request_submission(
        db=db,
        req=req,
        factory_id=factory_id,
        vendor_id=default_vendor.id,
        vendor_mobile=None,
        item_name=purpose[:150],
        requested_by=user.name,
        urgent_flag=False,
    )

    message = "Request submitted" if telegram_sent else "Request submitted, but Telegram notification failed"
    return {"message": message, "id": req.id}


@router.get("/requests/{request_id}/detail")
def get_request_detail(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Return full request details for factory completion autofill or admin review."""
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if user.role != "admin" and req.requested_by_user_id != user.id:
        raise HTTPException(403, "Not authorized")
    # Payment summary
    total_paid = sum(p.paid_amount for p in req.payments)
    return {
        **_as_dict(req),
        "total_paid": round(total_paid, 2),
        "balance": round((req.final_amount or 0) - total_paid, 2),
    }


@router.post("/requests/{request_id}/complete")
def submit_completion(
    request_id: int,
    completion_remark: str = Form(...),
    vendor_bill: UploadFile | None = File(None),
    company_voucher: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Factory user submits completion details after admin has fully paid.
    At least one of vendor_bill or company_voucher must be uploaded."""
    if user.role != "factory":
        raise HTTPException(403, "Only factory users can submit completion")

    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if req.requested_by_user_id != user.id:
        raise HTTPException(403, "Not authorized")
    if req.completion_status != "Awaiting Completion":
        raise HTTPException(400, "This request is not awaiting completion")

    remark = (completion_remark or "").strip()
    if not remark:
        raise HTTPException(400, "Completion remark is required")

    # At least one document must be provided
    has_vendor_bill = vendor_bill and vendor_bill.filename
    has_voucher = company_voucher and company_voucher.filename
    if not has_vendor_bill and not has_voucher:
        raise HTTPException(400, "Please upload Vendor Bill or Company Voucher before submitting completion")

    vendor_bill_path = _save_file(vendor_bill) if has_vendor_bill else None
    company_voucher_path = _save_file(company_voucher) if has_voucher else None

    old = _as_dict(req)
    req.completion_status = "Completion Submitted"
    req.completion_remark = remark
    req.completion_submitted_at = datetime.utcnow()
    req.completion_submitted_by_name = user.name
    if vendor_bill_path:
        req.vendor_bill_path = vendor_bill_path
    if company_voucher_path:
        req.company_voucher_path = company_voucher_path

    log_change(db, entity="purchase_request", entity_id=req.id, action="COMPLETION_SUBMIT", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        if vendor_bill_path:
            _delete_file(vendor_bill_path)
        if company_voucher_path:
            _delete_file(company_voucher_path)
        raise HTTPException(500, f"Failed to submit completion: {exc}") from exc

    return {"message": "Completion submitted successfully", "id": req.id}


@router.post("/requests/simple-bill")
def create_simple_bill_upload(
    vendor_name: str = Form(...),
    factory_id: int | None = Form(None),
    bill_amount: float | None = Form(None),
    bill_date: date | None = Form(None),
    bill_description: str | None = Form(None),
    geo_latitude: float | None = Form(None),
    geo_longitude: float | None = Form(None),
    geo_accuracy_m: float | None = Form(None),
    bill_image: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != "factory":
        raise HTTPException(403, "Only factory users can upload from this tab")

    clean_vendor_name = (vendor_name or "").strip()
    if not clean_vendor_name:
        raise HTTPException(400, "Vendor name is required")

    if bill_amount is not None and bill_amount <= 0:
        raise HTTPException(400, "Bill amount must be greater than zero")

    selected_factory = _resolve_factory_for_simple_bill(db, factory_id)

    bill_path = _save_file(bill_image)
    if not bill_path:
        raise HTTPException(400, "Actual bill image is required")

    is_in_factory, distance_from_factory_m = _compute_presence(selected_factory, geo_latitude, geo_longitude)

    req = PurchaseRequest(
        request_date=bill_date or date.today(),
        factory_id=selected_factory.id,
        vendor_id=0,
        vendor_mobile=clean_vendor_name,
        item_category="Bill Upload",
        item_name="Standalone Bill Upload",
        qty=1,
        unit="Nos",
        rate=round(float(bill_amount), 2) if bill_amount is not None else 1,
        amount=round(float(bill_amount), 2) if bill_amount is not None else 1,
        gst_percent=0,
        final_amount=round(float(bill_amount), 2) if bill_amount is not None else 1,
        reason=(bill_description or "Bill uploaded via standalone panel").strip() or "Bill uploaded via standalone panel",
        urgent_flag=False,
        requested_by=user.name,
        requested_by_user_id=user.id,
        geo_latitude=geo_latitude,
        geo_longitude=geo_longitude,
        geo_accuracy_m=geo_accuracy_m,
        geo_captured_at=datetime.utcnow() if geo_latitude is not None and geo_longitude is not None else None,
        is_in_factory=is_in_factory,
        distance_from_factory_m=distance_from_factory_m,
        bill_image_path=bill_path,
        notes=(bill_description or "").strip() or "Standalone bill upload",
        approval_status="Pending",
        payment_status="Unpaid",
        is_unread_admin=True,
    )
    try:
        resolved_vendor = _resolve_vendor_for_simple_bill(db, clean_vendor_name)
        req.vendor_id = resolved_vendor.id
        db.add(req)
        _upsert_presence(
            db,
            user_id=user.id,
            factory_id=selected_factory.id,
            latitude=geo_latitude,
            longitude=geo_longitude,
            accuracy_m=geo_accuracy_m,
            captured_at=req.geo_captured_at,
            is_in_factory=is_in_factory,
            distance_from_factory_m=distance_from_factory_m,
        )
        db.flush()
        log_change(
            db,
            entity="purchase_request",
            entity_id=req.id,
            action="CREATE_SIMPLE_BILL",
            new_value=_as_dict(req),
            changed_by=user.id,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        _delete_file(bill_path)
        raise HTTPException(500, f"Failed to save bill upload: {exc}") from exc

    notify_bill_upload(
        req_id=req.id,
        vendor_name=clean_vendor_name,
        uploaded_by=user.name,
    )
    telegram_sent = telegram_bill_upload(
        req_id=req.id,
        vendor_name=clean_vendor_name,
        uploaded_by=user.name,
    )

    message = "Bill uploaded" if telegram_sent else "Bill uploaded, but Telegram notification failed"
    return {"message": message, "id": req.id}


@router.get("/requests")
def list_requests(
    from_date: date | None = Query(None),
    to_date: date | None = Query(None),
    vendor: str | None = Query(None),
    factory_id: int | None = Query(None),
    status: str | None = Query(None),
    payment_status: str | None = Query(None),
    completion_status: str | None = Query(None),
    request_type: str | None = Query(None),
    item_category: str | None = Query(None),
    search: str | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = select(PurchaseRequest).where(PurchaseRequest.is_deleted.is_(False))

    if user.role != "admin":
        query = query.where(PurchaseRequest.requested_by_user_id == user.id)

    if from_date:
        query = query.where(PurchaseRequest.request_date >= from_date)
    if to_date:
        query = query.where(PurchaseRequest.request_date <= to_date)
    if factory_id:
        query = query.where(PurchaseRequest.factory_id == factory_id)
    if status:
        query = query.where(PurchaseRequest.approval_status == status)
    if payment_status:
        query = query.where(PurchaseRequest.payment_status == payment_status)
    if completion_status:
        query = query.where(PurchaseRequest.completion_status == completion_status)
    if request_type:
        query = query.where(PurchaseRequest.request_type == request_type)
    if item_category:
        query = query.where(PurchaseRequest.item_category == item_category)
    if vendor:
        query = query.join(Vendor, Vendor.id == PurchaseRequest.vendor_id).where(Vendor.name.ilike(f"%{vendor}%"))
    if search:
        query = query.where(
            or_(
                PurchaseRequest.item_name.ilike(f"%{search}%"),
                PurchaseRequest.requested_by.ilike(f"%{search}%"),
                PurchaseRequest.reason.ilike(f"%{search}%"),
            )
        )

    rows = db.scalars(query.order_by(desc(PurchaseRequest.id))).all()
    items = [_as_dict(r) for r in rows]

    # Enrich each item with total_paid and balance_amount from the payments table
    if items:
        req_ids = [it["id"] for it in items]
        paid_rows = db.execute(
            select(Payment.request_id, func.coalesce(func.sum(Payment.paid_amount), 0).label("total_paid"))
            .where(Payment.request_id.in_(req_ids))
            .group_by(Payment.request_id)
        ).all()
        paid_map = {r.request_id: float(r.total_paid) for r in paid_rows}
        for it in items:
            total_paid = paid_map.get(it["id"], 0.0)
            approved = float(it.get("approved_amount") or it.get("final_amount") or 0)
            it["total_paid"] = total_paid
            it["balance_amount"] = max(approved - total_paid, 0)

    return {"items": items}


@router.put("/requests/{request_id}")
def update_request(
    request_id: int,
    request_date: date = Form(...),
    factory_id: int = Form(...),
    vendor_id: int = Form(...),
    vendor_mobile: str | None = Form(None),
    item_category: str = Form(...),
    item_name: str = Form(...),
    qty: float = Form(...),
    unit: str = Form(...),
    rate: float = Form(...),
    amount: float = Form(...),
    gst_percent: float = Form(0),
    final_amount: float = Form(...),
    reason: str = Form(...),
    urgent_flag: bool = Form(False),
    requested_by: str = Form(...),
    geo_latitude: float | None = Form(None),
    geo_longitude: float | None = Form(None),
    geo_accuracy_m: float | None = Form(None),
    notes: str | None = Form(None),
    save_as_draft: bool = Form(False),
    bill_image: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    if user.role != "admin":
        if req.requested_by_user_id != user.id or req.approval_status not in ["Pending", "Draft", "Hold", "Partial Approved"]:
            raise HTTPException(403, "Edit not permitted")

    if qty <= 0 or rate <= 0:
        raise HTTPException(400, "Quantity and rate must be greater than zero")
    if gst_percent < 0:
        raise HTTPException(400, "GST percent cannot be negative")

    old = _as_dict(req)
    old_status = req.approval_status
    computed_amount, computed_final_amount = _compute_amounts(qty, rate, gst_percent)
    req.request_date = request_date
    req.factory_id = factory_id
    req.vendor_id = vendor_id
    req.vendor_mobile = vendor_mobile
    req.item_category = item_category
    req.item_name = item_name
    req.qty = qty
    req.unit = unit
    req.rate = rate
    req.amount = computed_amount
    req.gst_percent = gst_percent
    req.final_amount = computed_final_amount
    req.reason = reason
    req.urgent_flag = urgent_flag
    req.requested_by = requested_by
    req.notes = notes

    if geo_latitude is not None and geo_longitude is not None:
        req.geo_latitude = geo_latitude
        req.geo_longitude = geo_longitude
        req.geo_accuracy_m = geo_accuracy_m
        req.geo_captured_at = datetime.utcnow()
        factory_obj = db.get(Factory, factory_id)
        req.is_in_factory, req.distance_from_factory_m = _compute_presence(factory_obj, geo_latitude, geo_longitude)

        _upsert_presence(
            db,
            user_id=user.id,
            factory_id=factory_id,
            latitude=geo_latitude,
            longitude=geo_longitude,
            accuracy_m=geo_accuracy_m,
            captured_at=req.geo_captured_at,
            is_in_factory=req.is_in_factory,
            distance_from_factory_m=req.distance_from_factory_m,
        )

    old_bill_path = req.bill_image_path
    new_bill_path: str | None = None
    if bill_image:
        new_bill_path = _save_file(bill_image)
        req.bill_image_path = new_bill_path

    if user.role == "factory":
        req.approval_status = "Draft" if save_as_draft else "Pending"
        req.is_unread_admin = not save_as_draft

    log_change(db, entity="purchase_request", entity_id=req.id, action="UPDATE", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        if new_bill_path:
            _delete_file(new_bill_path)
        raise HTTPException(500, f"Failed to update request: {exc}") from exc

    if new_bill_path and old_bill_path and old_bill_path != new_bill_path:
        _delete_file(old_bill_path)

    telegram_sent = True
    if user.role == "factory" and req.approval_status == "Pending" and old_status != "Pending":
        telegram_sent = _notify_request_submission(
            db=db,
            req=req,
            factory_id=factory_id,
            vendor_id=vendor_id,
            vendor_mobile=vendor_mobile,
            item_name=item_name,
            requested_by=requested_by,
            urgent_flag=urgent_flag,
        )

    message = "Updated"
    if user.role == "factory" and req.approval_status == "Pending" and old_status != "Pending" and not telegram_sent:
        message = "Updated, but Telegram notification failed"
    return {"message": message}


@router.post("/presence/ping")
def presence_ping(
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy_m: float | None = Form(None),
    factory_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.role != "factory":
        raise HTTPException(403, "Only factory users can update location")

    selected_factory_id = factory_id
    if not selected_factory_id:
        selected_factory_id = db.scalar(
            select(Factory.id).where(Factory.is_deleted.is_(False)).order_by(Factory.id.asc())
        )

    factory_obj = db.get(Factory, selected_factory_id) if selected_factory_id else None
    is_in_factory, distance_from_factory_m = _compute_presence(factory_obj, latitude, longitude)
    captured_at = datetime.utcnow()

    _upsert_presence(
        db,
        user_id=user.id,
        factory_id=selected_factory_id,
        latitude=latitude,
        longitude=longitude,
        accuracy_m=accuracy_m,
        captured_at=captured_at,
        is_in_factory=is_in_factory,
        distance_from_factory_m=distance_from_factory_m,
    )
    db.commit()

    return {
        "message": "Location updated",
        "is_in_factory": is_in_factory,
        "distance_from_factory_m": distance_from_factory_m,
        "last_seen_at": str(captured_at),
    }


@router.get("/presence/users")
def list_presence_users(
    db: Session = Depends(get_db),
    _user: User = Depends(admin_required),
):
    stale_before = datetime.utcnow() - timedelta(minutes=10)
    rows = db.execute(
        select(UserPresence, User, Factory)
        .join(User, User.id == UserPresence.user_id)
        .join(Factory, Factory.id == UserPresence.factory_id, isouter=True)
        .where(User.role == "factory")
        .order_by(User.name.asc())
    ).all()

    items = []
    for presence, usr, fac in rows:
        is_stale = presence.last_seen_at < stale_before
        if is_stale:
            status = "Offline"
        elif presence.is_in_factory is True:
            status = "In Factory"
        elif presence.is_in_factory is False:
            status = "Outside"
        else:
            status = "Unknown"

        items.append(
            {
                "user_id": usr.id,
                "user_name": usr.name,
                "username": usr.username,
                "factory": fac.name if fac else "",
                "status": status,
                "is_in_factory": presence.is_in_factory,
                "distance_from_factory_m": presence.distance_from_factory_m,
                "accuracy_m": presence.accuracy_m,
                "last_seen_at": str(presence.last_seen_at),
                "latitude": presence.latitude,
                "longitude": presence.longitude,
            }
        )

    return {"items": items}


@router.get("/requests/{request_id}/bill")
def view_bill(
    request_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Redirect to the bill image. Redirects to /login for browsers if not authenticated."""
    from fastapi.responses import RedirectResponse, FileResponse
    import os
    from pathlib import Path

    # Manual auth: redirect to /login for browsers instead of returning JSON 401
    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = db.get(User, user_id)
    if not user or not user.is_active:
        return RedirectResponse(url="/login", status_code=302)

    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if user.role != "admin" and req.requested_by_user_id != user.id:
        raise HTTPException(403, "Not authorized")

    path = (req.bill_image_path or req.completion_bill_path or "").strip()
    if not path:
        raise HTTPException(404, "No bill attached to this request")

    # R2 / S3 — full public URL → redirect the browser directly
    if path.startswith("http://") or path.startswith("https://"):
        return RedirectResponse(url=path, status_code=302)

    # Local storage — serve the file from disk
    local_path = Path(path.lstrip("/"))
    if not local_path.exists():
        upload_dir = Path(os.getenv("UPLOAD_DIR", "uploads"))
        local_path = upload_dir / local_path.name
    if local_path.exists():
        return FileResponse(str(local_path))

    raise HTTPException(
        404,
        "This bill was uploaded to local storage before cloud storage was enabled "
        "and is no longer accessible. Please ask the factory to re-upload the bill.",
    )


def _serve_request_file(request_id: int, path_attr: str, label: str, request: Request, db: Session):
    """Generic file-server for completion documents (vendor bill, company voucher)."""
    from fastapi.responses import RedirectResponse, FileResponse
    import os
    from pathlib import Path

    user_id = request.session.get("user_id")
    if not user_id:
        return RedirectResponse(url="/login", status_code=302)
    user = db.get(User, user_id)
    if not user or not user.is_active:
        return RedirectResponse(url="/login", status_code=302)

    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if user.role != "admin" and req.requested_by_user_id != user.id:
        raise HTTPException(403, "Not authorized")

    path = (getattr(req, path_attr, None) or "").strip()
    if not path:
        raise HTTPException(404, f"No {label} attached to this request")

    if path.startswith("http://") or path.startswith("https://"):
        return RedirectResponse(url=path, status_code=302)

    local_path = Path(path.lstrip("/"))
    if not local_path.exists():
        upload_dir = Path(os.getenv("UPLOAD_DIR", "uploads"))
        local_path = upload_dir / local_path.name
    if local_path.exists():
        return FileResponse(str(local_path))
    raise HTTPException(404, f"{label} file not found on disk")


@router.get("/requests/{request_id}/vendor-bill")
def view_vendor_bill(request_id: int, request: Request, db: Session = Depends(get_db)):
    return _serve_request_file(request_id, "vendor_bill_path", "Vendor Bill", request, db)


@router.get("/requests/{request_id}/company-voucher")
def view_company_voucher(request_id: int, request: Request, db: Session = Depends(get_db)):
    return _serve_request_file(request_id, "company_voucher_path", "Company Voucher", request, db)


@router.delete("/requests/{request_id}")

def delete_request(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    if user.role != "admin":
        if req.requested_by_user_id != user.id or req.approval_status not in ["Pending", "Draft", "Hold", "Partial Approved"]:
            raise HTTPException(403, "Delete not permitted")

    req.is_deleted = True
    log_change(db, entity="purchase_request", entity_id=req.id, action="SOFT_DELETE", old_value=_as_dict(req), changed_by=user.id)
    db.commit()
    return {"message": "Deleted"}


@router.post("/requests/{request_id}/approve")
def approve_request(
    request_id: int,
    approved_amount: float = Form(...),
    remarks: str | None = Form(None),
    priority: str | None = Form("Medium"),
    expected_payment_date: date | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    if approved_amount <= 0:
        raise HTTPException(400, "Approved amount must be greater than zero")

    old = _as_dict(req)
    req.approval_status = "Approved"
    req.payment_status = "Paid"
    req.completion_status = "Awaiting Completion"
    req.approved_amount = approved_amount
    req.approval_remark = remarks
    req.priority = priority
    req.expected_payment_date = expected_payment_date
    req.approved_by = user.id
    req.approved_at = datetime.utcnow()
    req.is_unread_admin = False

    log_change(db, entity="purchase_request", entity_id=req.id, action="APPROVE", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    try:
        tg_data = _collect_approval_telegram_data(db, req, user)
    except Exception:
        logger.exception("Failed to collect approval Telegram data for request %s", req.id)
        tg_data = None
    db.commit()
    telegram_sent = _send_request_approval_notification(request_id, tg_data)
    message = "Approved" if telegram_sent else "Approved, but Telegram notification failed"
    return {"message": message}


@router.post("/requests/{request_id}/reject")
def reject_request(
    request_id: int,
    reason: str = Form(...),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    old = _as_dict(req)
    req.approval_status = "Rejected"
    req.approval_remark = reason
    req.approved_by = user.id
    req.approved_at = datetime.utcnow()
    req.is_unread_admin = False

    log_change(db, entity="purchase_request", entity_id=req.id, action="REJECT", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    try:
        tg_data = _collect_approval_telegram_data(db, req, user)
    except Exception:
        logger.exception("Failed to collect rejection Telegram data for request %s", req.id)
        tg_data = None
    db.commit()
    telegram_sent = True
    if tg_data:
        try:
            telegram_sent = telegram_request_rejected(
                req_id=tg_data["req_id"],
                factory_name=tg_data["factory_name"],
                item_name=tg_data["item_name"],
                vendor=tg_data["vendor"],
                reason=reason,
                rejected_by=tg_data["approved_by"],
            )
        except Exception:
            logger.exception("Exception sending rejection Telegram for request %s", req.id)
            telegram_sent = False
    message = "Rejected" if telegram_sent else "Rejected, but Telegram notification failed"
    return {"message": message}


@router.get("/requests/{request_id}/payment-summary")
def payment_summary(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    payments = db.scalars(
        select(Payment).where(Payment.request_id == request_id).order_by(Payment.id)
    ).all()

    total_paid = sum(p.paid_amount for p in payments)
    approved_amount = float(req.approved_amount or req.final_amount or 0)
    balance = max(approved_amount - total_paid, 0)

    return {
        "request_id": request_id,
        "total_amount": req.final_amount,
        "approved_amount": approved_amount,
        "total_paid": total_paid,
        "balance": balance,
        "payment_status": req.payment_status,
        "approval_status": req.approval_status,
        "history": [
            {
                "id": p.id,
                "payment_date": str(p.payment_date),
                "payment_mode": p.payment_mode,
                "paid_amount": p.paid_amount,
                "balance_amount": p.balance_amount,
                "remark": p.remark or "",
                "created_at": str(p.created_at),
            }
            for p in payments
        ],
    }


@router.post("/requests/{request_id}/partial-approve")
def partial_approve_request(
    request_id: int,
    paid_amount: float = Form(...),
    payment_mode: str = Form("Cash"),
    remarks: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if paid_amount <= 0:
        raise HTTPException(400, "Payment amount must be greater than zero")

    # Use final_amount as approved_amount if not already set
    if not req.approved_amount:
        req.approved_amount = req.final_amount
    approved_amount = float(req.approved_amount or 0)

    total_paid = db.scalar(
        select(func.coalesce(func.sum(Payment.paid_amount), 0)).where(Payment.request_id == request_id)
    ) or 0.0
    remaining = max(approved_amount - total_paid, 0)

    if paid_amount > remaining + 0.001:  # small epsilon for float tolerance
        raise HTTPException(400, f"Payment ₹{paid_amount:.2f} exceeds remaining balance ₹{remaining:.2f}")

    new_total_paid = total_paid + paid_amount
    balance = max(approved_amount - new_total_paid, 0)

    old = _as_dict(req)

    payment = Payment(
        request_id=request_id,
        payment_date=date.today(),
        payment_mode=payment_mode,
        paid_amount=paid_amount,
        balance_amount=balance,
        remark=remarks,
        created_by=user.id,
    )
    db.add(payment)

    if balance <= 0.001:
        req.payment_status = "Paid"
        req.approval_status = "Approved"
        req.completion_status = "Awaiting Completion"
    else:
        req.payment_status = "Partially Paid"
        req.approval_status = "Partial Approved"

    req.approved_by = req.approved_by or user.id
    req.approved_at = req.approved_at or datetime.utcnow()
    req.is_unread_admin = False

    try:
        tg_data = _collect_approval_telegram_data(db, req, user)
    except Exception:
        logger.exception("Failed to collect partial-approve Telegram data for request %s", req.id)
        tg_data = None

    log_change(
        db,
        entity="purchase_request",
        entity_id=req.id,
        action="PARTIAL_APPROVE",
        old_value=old,
        new_value=_as_dict(req),
        changed_by=user.id,
    )
    db.commit()

    telegram_sent = True
    if tg_data:
        try:
            if balance <= 0.001:
                telegram_sent = telegram_request_approved(
                    req_id=tg_data["req_id"],
                    factory_name=tg_data["factory_name"],
                    item_name=tg_data["item_name"],
                    vendor=tg_data["vendor"],
                    approved_amount=tg_data["approved_amount"],
                    approved_by=tg_data["approved_by"],
                )
            else:
                telegram_sent = telegram_request_hold(
                    req_id=tg_data["req_id"],
                    factory_name=tg_data["factory_name"],
                    item_name=tg_data["item_name"],
                    vendor=tg_data["vendor"],
                    remarks=remarks or f"Partial payment: INR {paid_amount:.2f}",
                    held_by=tg_data["approved_by"],
                )
        except Exception:
            logger.exception("Exception sending partial-approve Telegram for request %s", req.id)
            telegram_sent = False

    message = "Partial payment recorded" if balance > 0 else "Fully paid - moved to Approved"
    if not telegram_sent:
        message = f"{message}, but Telegram notification failed"

    return {
        "message": message,
        "total_paid": new_total_paid,
        "balance": balance,
        "approval_status": req.approval_status,
        "payment_status": req.payment_status,
    }


@router.post("/requests/{request_id}/hold")
def hold_request(
    request_id: int,
    remarks: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")

    old = _as_dict(req)
    req.approval_status = "Partial Approved"
    req.approval_remark = remarks
    req.is_unread_admin = False

    log_change(db, entity="purchase_request", entity_id=req.id, action="PARTIAL_APPROVED", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    try:
        tg_data = _collect_approval_telegram_data(db, req, user)
    except Exception:
        logger.exception("Failed to collect hold Telegram data for request %s", req.id)
        tg_data = None
    db.commit()
    if tg_data:
        try:
            telegram_request_hold(
                req_id=tg_data["req_id"],
                factory_name=tg_data["factory_name"],
                item_name=tg_data["item_name"],
                vendor=tg_data["vendor"],
                remarks=remarks or "",
                held_by=tg_data["approved_by"],
            )
        except Exception:
            logger.exception("Exception sending hold Telegram for request %s", req.id)
    return {"message": "Moved to Partial Approved"}


@router.post("/requests/{request_id}/receive")
def receive_bill(
    request_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if req.approval_status == "Received":
        return {"message": "Already received"}
    old = _as_dict(req)
    req.approval_status = "Received"
    req.is_unread_admin = False
    log_change(db, entity="purchase_request", entity_id=req.id, action="RECEIVE", old_value=old, new_value=_as_dict(req), changed_by=user.id)
    db.commit()
    return {"message": "Marked as received"}


@router.post("/requests/{request_id}/pay")
def mark_paid(
    request_id: int,
    payment_date: date = Form(...),
    payment_mode: str = Form(...),
    transaction_ref: str | None = Form(None),
    paid_amount: float = Form(...),
    partial_payment: bool = Form(False),
    remarks: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if req.approval_status not in ("Approved", "Partial Approved"):
        raise HTTPException(400, "Cannot mark paid unless approved or partial approved")
    if paid_amount <= 0:
        raise HTTPException(400, "Paid amount must be greater than zero")

    approved_amount = req.approved_amount or req.final_amount
    total_paid = db.scalar(
        select(func.coalesce(func.sum(Payment.paid_amount), 0)).where(Payment.request_id == request_id)
    )
    if paid_amount > max(approved_amount - total_paid, 0):
        raise HTTPException(400, "Paid amount exceeds remaining balance")

    new_total_paid = total_paid + paid_amount
    balance = max(approved_amount - new_total_paid, 0)

    payment = Payment(
        request_id=request_id,
        payment_date=payment_date,
        payment_mode=payment_mode,
        transaction_ref=transaction_ref,
        paid_amount=paid_amount,
        balance_amount=balance,
        remark=remarks,
        created_by=user.id,
    )
    db.add(payment)

    if balance == 0:
        req.payment_status = "Paid"
        req.completion_status = "Awaiting Completion"
        if req.approval_status == "Partial Approved":
            req.approval_status = "Approved"
    elif new_total_paid > 0:
        req.payment_status = "Partially Paid"
    else:
        req.payment_status = "Unpaid"

    log_change(
        db,
        entity="payment",
        entity_id=request_id,
        action="PAY",
        new_value={
            "paid_amount": paid_amount,
            "new_total_paid": new_total_paid,
            "balance": balance,
            "status": req.payment_status,
        },
        changed_by=user.id,
    )
    db.commit()
    return {"message": "Payment recorded", "balance": balance, "payment_status": req.payment_status}


@router.get("/notifications/unread-count")
def unread_count(db: Session = Depends(get_db), user: User = Depends(admin_required)):
    count = db.scalar(
        select(func.count(PurchaseRequest.id)).where(
            and_(PurchaseRequest.is_deleted.is_(False), PurchaseRequest.is_unread_admin.is_(True))
        )
    )
    return {"count": count, "user": user.username}


@router.post("/notifications/mark-read")
def mark_notifications_read(db: Session = Depends(get_db), user: User = Depends(admin_required)):
    rows = db.scalars(
        select(PurchaseRequest).where(
            and_(PurchaseRequest.is_deleted.is_(False), PurchaseRequest.is_unread_admin.is_(True))
        )
    ).all()
    for row in rows:
        row.is_unread_admin = False
    db.commit()
    return {"message": "Notifications marked as read"}


@router.post("/requests/{request_id}/verify")
def verify_request(
    request_id: int,
    closing_remarks: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if req.completion_status != "Completion Submitted":
        raise HTTPException(400, "Request must be in 'Completion Submitted' state to verify")

    old = _as_dict(req)
    req.completion_status = "Closed"
    req.verified_by = user.id
    req.verified_at = datetime.utcnow()
    req.verified_remark = closing_remarks
    req.closed_by = user.id

    log_change(
        db,
        entity="purchase_request",
        entity_id=req.id,
        action="VERIFY_CLOSE",
        old_value=old,
        new_value=_as_dict(req),
        changed_by=user.id,
    )
    db.commit()
    return {"message": "Request verified and closed"}


@router.post("/requests/{request_id}/reopen")
def reopen_completion(
    request_id: int,
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(admin_required),
):
    req = db.get(PurchaseRequest, request_id)
    if not req or req.is_deleted:
        raise HTTPException(404, "Request not found")
    if req.completion_status not in ("Completion Submitted", "Closed"):
        raise HTTPException(400, "Nothing to reopen")

    old = _as_dict(req)
    req.completion_status = "Awaiting Completion"
    req.reopen_reason = (reason or "").strip() or None
    # Clear previous completion data so factory must resubmit fresh
    req.completion_remark = None
    req.vendor_bill_path = None
    req.company_voucher_path = None
    req.completion_submitted_at = None
    req.completion_submitted_by_name = None
    req.verified_by = None
    req.verified_at = None
    req.verified_remark = None
    req.closed_by = None

    log_change(
        db,
        entity="purchase_request",
        entity_id=req.id,
        action="REOPEN_COMPLETION",
        old_value=old,
        new_value=_as_dict(req),
        changed_by=user.id,
    )
    db.commit()
    return {"message": "Completion reopened for factory resubmission"}
