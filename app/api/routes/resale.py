"""
Resale marketplace (Work Order 02).

The central rule this whole module is built around: the resale price cap is
enforced by the smart contract, never by Python. Every endpoint that sets or
changes a listing price calls web3_service.list_for_resale_onchain and lets
whatever it returns — success or a ContractRevertError — decide the outcome.
Nothing here pre-validates a price against the cap and skips that call.

Status vocabulary returned to the frontend is deliberately narrower than the
internal TransferStatus enum — see _FRONTEND_STATUS. The Seller Portal UI
was built against a mock that used a 6-value status vocabulary
(pending_review/active/sold/paused/cancelled/expired); this backend has a
richer internal state machine (notably PENDING_PAYMENT and
SETTLEMENT_FAILED, which the UI has no concept of), so internal states get
mapped down to whichever of the six UI values is the closest honest match.
See the Work Order 02 completion report for the full mapping rationale.
"""
import logging
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, object_session

from app.db.session import get_db
from app.models.models import (
    Ticket, TicketStatus, TierStatus, Transfer, TransferStatus, TransferType,
    Payment, PaymentStatus, WalletTransaction, WalletTransactionType,
    WalletTransactionStatus, User, AuditLog, EventStatus, Payout, PayoutStatus,
)
from app.schemas.schemas import (
    ResaleListingCreate, ResaleRepriceRequest, ResaleBuyRequest, ResaleWithdrawRequest,
)
from app.core.config import get_settings
from app.core.constants import PAYOUT_CHARGE_BANDS
from app.services import mpesa as mpesa_service
from app.services import payouts as payout_service
from app.services import web3_service
from app.core.dependencies import get_current_user
from app.services import organiser_service
from app.services import paystack_service
from app.services.paystack_service import PaystackError
from app.services.platform_settings import current_fees, flag_on, resale_fee_split
from app.api.routes.payments import (
    _CARD_SEAT_HOLD, _after_success, _handle_payment_success, refresh_card_payment,
)

router = APIRouter(prefix="/resale", tags=["Resale"])
logger = logging.getLogger(__name__)

_FRONTEND_STATUS = {
    TransferStatus.LISTED: "active",
    TransferStatus.PAUSED: "paused",
    TransferStatus.PENDING_PAYMENT: "active",
    TransferStatus.PAID: "sold",
    TransferStatus.COMPLETED: "sold",
    TransferStatus.CANCELLED: "cancelled",
    TransferStatus.EXPIRED: "expired",
    TransferStatus.SETTLEMENT_FAILED: "sold",
}

_SETTLED_STATUSES = (TransferStatus.PAID, TransferStatus.COMPLETED, TransferStatus.SETTLEMENT_FAILED)


# ── Buying: what's for sale, and purchases that never completed ──────────────

# A buyer who never finishes paying would otherwise hold the listing in
# PENDING_PAYMENT forever. STK prompts expire on the phone within a couple
# of minutes; this leaves room for a slow callback. A Paystack card page
# stays open longer, so a card buyer gets the same 30 minutes a primary
# card purchase holds its seats for (payments._CARD_SEAT_HOLD).
RESALE_PAYMENT_TIMEOUT = timedelta(minutes=5)
RESALE_CARD_PAYMENT_TIMEOUT = _CARD_SEAT_HOLD
_PUBLIC_EVENT_STATUSES = (EventStatus.PUBLISHED, EventStatus.SOLD_OUT)


def _release_stale_purchases(db: Session) -> None:
    """Put listings whose buyer never paid back on sale. Runs lazily
    whenever listings are read or bought, so no scheduler is needed."""
    now = datetime.utcnow()
    stale = (
        db.query(Transfer)
        .join(Payment, Transfer.payment_id == Payment.id)
        .filter(
            Transfer.status == TransferStatus.PENDING_PAYMENT,
            Payment.status == PaymentStatus.INITIATED,
            or_(
                and_(Payment.method != "card", Payment.initiated_at < now - RESALE_PAYMENT_TIMEOUT),
                and_(Payment.method == "card", Payment.initiated_at < now - RESALE_CARD_PAYMENT_TIMEOUT),
            ),
        )
        .all()
    )
    for transfer in stale:
        transfer.payment.status = PaymentStatus.TIMEOUT
        transfer.payment.failure_reason = (
            "The card payment wasn't completed in time." if transfer.payment.method == "card"
            else "The M-Pesa payment wasn't completed in time."
        )
        transfer.status = TransferStatus.LISTED
        transfer.buyer_id = None
        transfer.payment_id = None
    if stale:
        db.commit()


def _buy_block_reason(transfer: Transfer) -> str | None:
    """Why this listing can't be bought right now (beyond its own status),
    or None. Applies the organiser's resale settings at purchase time too."""
    event = transfer.event
    if not event or event.status not in _PUBLIC_EVENT_STATUSES:
        return "This event isn't on sale right now"
    if organiser_service.organisation_suspended(object_session(transfer), event):
        return "This event isn't on sale right now"
    now = datetime.utcnow()
    if event.event_date <= now:
        return "This event has already started"
    if event.resale_enabled is False:
        return "The organiser has turned off resale for this event"
    if event.resale_window_close_hours and now > event.event_date - timedelta(hours=event.resale_window_close_hours):
        return f"Resale closed {event.resale_window_close_hours} hour(s) before the event"
    # Listed while sold out, then the organiser added stock: primary first again.
    if transfer.ticket and _primary_still_selling(transfer.ticket):
        return _sellout_reason(transfer.ticket)
    return None


def _primary_still_selling(ticket: Ticket) -> bool:
    """With the organiser's "resale after sell-out" rule on: is this ticket's
    tier still on sale from the organiser? Sold out (no tickets left, or
    marked sold out), closed, or past its sales end all count as over. A
    hidden tier isn't on public sale, so it never holds resale back."""
    event, tier = ticket.event, ticket.tier
    if not event or not event.resale_after_sellout or tier is None:
        return False
    if event.status == EventStatus.SOLD_OUT:
        return False
    if tier.status != TierStatus.ACTIVE or tier.tickets_remaining <= 0:
        return False
    if (tier.visibility or "public") != "public":
        return False
    if tier.sales_end and datetime.utcnow() > tier.sales_end:
        return False
    return True


def _sellout_reason(ticket: Ticket) -> str:
    name = ticket.tier.tier_name if ticket.tier else "this category's"
    return f"Resale opens once {name} tickets sell out from the organiser"


# ── Organiser resale rules (Organiser Console → Event Management) ───────────

def _resale_rule_reason(ticket: Ticket) -> str | None:
    """Why the organiser's resale settings block listing this ticket right
    now, or None. Naive-UTC comparisons, same reasoning as _eligible_ticket."""
    event = ticket.event
    if not event:
        return None
    if event.resale_enabled is False:
        return "The organiser has turned off resale for this event"
    now = datetime.utcnow()
    if event.resale_window_open_days and ticket.purchased_at:
        opens_at = ticket.purchased_at.replace(tzinfo=None) + timedelta(days=event.resale_window_open_days)
        if now < opens_at:
            return f"Resale opens {event.resale_window_open_days} day(s) after purchase"
    if event.resale_window_close_hours and event.event_date:
        if now > event.event_date - timedelta(hours=event.resale_window_close_hours):
            return f"Resale closed {event.resale_window_close_hours} hour(s) before the event"
    if _primary_still_selling(ticket):
        return _sellout_reason(ticket)
    return None


def _resale_limits(ticket: Ticket, *, look_up: bool = True) -> dict:
    """This ticket's face value and allowed resale range in KES: the ones
    fixed on its contract at mint, not its tier's current ones, which the
    organiser may have changed since. A ticket minted before these were
    recorded is read from the chain once (look_up) and remembered. The
    first contract has no floor on-chain, so its tickets use the tier's
    (checked in _list_onchain). Unminted tickets: the tier's."""
    tier = ticket.tier
    if look_up and ticket.onchain_cap_kes is None and ticket.nft_token_id:
        try:
            chain = web3_service.read_ticket_onchain(
                ticket.nft_token_id, contract_address=web3_service.ticket_contract_address(ticket)
            )
        except Exception as e:
            logger.warning(f"Couldn't read ticket {ticket.id}'s resale limits from the chain: {e}")
        else:
            face = chain["face_price_kes"]
            ticket.onchain_face_kes = face
            ticket.onchain_cap_kes = face * chain["resale_cap_bps"] // 10000
            if chain["resale_floor_bps"] is not None:
                ticket.onchain_floor_kes = -(-face * chain["resale_floor_bps"] // 10000)
            object_session(ticket).commit()
    tier_floor = tier.resale_floor_price_kes if tier else 0.0
    if ticket.onchain_cap_kes is not None:
        return {
            "face": ticket.onchain_face_kes,
            "floor": ticket.onchain_floor_kes if ticket.onchain_floor_kes is not None else tier_floor,
            "ceiling": ticket.onchain_cap_kes,
        }
    return {
        "face": tier.price_kes if tier else None,
        "floor": tier_floor,
        "ceiling": tier.resale_ceiling_price_kes if tier else 0.0,
    }


def _log_rejected_listing(db: Session, user_id: str, ticket: Ticket, price_kes: float, message: str) -> None:
    """Record a chain-rejected listing price so the organiser's Resale
    Compliance page counts real blocked attempts, not a guess."""
    db.add(AuditLog(
        actor_id=user_id,
        action_type=("resale_rejected_above_cap" if "cap" in message.lower()
                     else "resale_rejected_below_floor" if "floor" in message.lower() else "resale_rejected"),
        target_id=ticket.event_id,
        target_type="event",
        details=f"ticket={ticket.id} price_kes={int(round(price_kes))} reason={message}",
    ))
    db.commit()


def _list_onchain(db: Session, user_id: str, ticket: Ticket, price_kes: float) -> str:
    """List (or re-list) a ticket at this price on its contract; returns the
    tx hash. The contract decides whether the price is allowed — above the
    cap or below the floor it reverts — and its message goes back to the
    seller as a 400. A ticket minted on the older contract has no floor
    on-chain, so only for those is the floor checked here instead."""
    address = web3_service.ticket_contract_address(ticket)
    limits = _resale_limits(ticket)
    floor = limits["floor"]
    if not web3_service.has_onchain_floor(address) and floor and price_kes < floor:
        message = f"Below the organiser's minimum resale price of KES {floor:,.0f}"
        _log_rejected_listing(db, user_id, ticket, price_kes, message)
        raise HTTPException(status_code=400, detail=message)
    try:
        return web3_service.list_for_resale_onchain(ticket.nft_token_id, int(round(price_kes)), address)
    except web3_service.ContractRevertError as e:
        _log_rejected_listing(db, user_id, ticket, price_kes, str(e))
        raise HTTPException(
            status_code=400,
            detail=f"{e}. This ticket can be resold for KES {limits['floor']:,.0f} to KES {limits['ceiling']:,.0f}.",
        )


# ── Serialization helpers ───────────────────────────────────────────────────

_fee_split = resale_fee_split  # see platform_settings.resale_fee_split


def _serialize_listing(transfer: Transfer) -> dict:
    ticket = transfer.ticket
    tier = ticket.tier if ticket else None
    event = transfer.event
    # Recorded when it was listed (create_listing); no chain reads here.
    limits = _resale_limits(ticket, look_up=False) if ticket else {"face": None, "floor": 0.0, "ceiling": 0.0}

    if transfer.status in _SETTLED_STATUSES:
        # Frozen at settlement — the real, final numbers, not a live hint.
        price = transfer.transfer_price_kes or transfer.asking_price_kes
        royalty_kes = transfer.organizer_royalty_kes or 0.0
        platform_fee_kes = transfer.platform_fee_kes or 0.0
        payout_kes = transfer.seller_payout_kes or 0.0
    else:
        # Still just a listing — royalty/fee/payout are a live-computed
        # hint the seller sees before any money has moved, matching the
        # UI's own "guidance, not a gate" framing for the price cap.
        price = transfer.asking_price_kes
        royalty_kes, platform_fee_kes, payout_kes = _fee_split(
            price, tier.organizer_royalty_percent if tier else 0.0,
            current_fees(object_session(transfer)).platform_fee_percent,
        )

    return {
        "id": transfer.id,
        "ticket_id": transfer.ticket_id,
        "status": _FRONTEND_STATUS[transfer.status],
        "price": price,
        "payout_kes": payout_kes,
        "royalty_kes": royalty_kes,
        "platform_fee_kes": platform_fee_kes,
        "views": transfer.views,
        "listed_at": transfer.created_at,
        "sold_at": transfer.transferred_at,
        "pause_reason": transfer.pause_reason,
        "event_id": transfer.event_id,
        "event_title": event.title if event else None,
        "event_date": event.event_date if event else None,
        "venue": event.venue if event else None,
        "category": event.category if event else None,
        "image_url": event.image_url if event else None,
        "tier_name": tier.tier_name if tier else None,
        "face_value_kes": limits["face"],
        "resale_floor_kes": limits["floor"],
        "resale_ceiling_kes": limits["ceiling"],
        "checked_in": ticket.status == TicketStatus.USED if ticket else False,
        # The listing and (once sold) the settlement, as recorded on-chain.
        "listing_tx_hash": transfer.listing_tx_hash,
        "listing_tx_url": web3_service.explorer_url("tx", transfer.listing_tx_hash),
        "settlement_tx_hash": transfer.settlement_tx_hash,
        "settlement_tx_url": web3_service.explorer_url("tx", transfer.settlement_tx_hash),
    }


def _eligible_ticket(ticket: Ticket) -> dict:
    event = ticket.event
    tier = ticket.tier
    reason = None

    if ticket.status == TicketStatus.USED:
        reason = "Already used"
    elif ticket.status == TicketStatus.RESALE:
        reason = "Already listed for resale"
    elif ticket.status != TicketStatus.ACTIVE:
        reason = "Payment not yet confirmed"
    elif event and event.event_date <= datetime.utcnow():
        # Naive comparison deliberately — event_date round-trips through
        # SQLite as naive, and comparing it against an aware "now" raises.
        reason = "Event has ended"
    else:
        reason = _resale_rule_reason(ticket)
    # Only a ticket that can be listed is worth a chain read.
    limits = _resale_limits(ticket, look_up=reason is None)
    fees = current_fees(object_session(ticket))

    return {
        "ticket_id": ticket.id,
        "event_id": ticket.event_id,
        "event_title": event.title if event else None,
        "venue": event.venue if event else None,
        "event_date": event.event_date if event else None,
        "category": (event.category if event and event.category else "general"),
        "image_url": event.image_url if event else None,
        "tier_name": tier.tier_name if tier else None,
        "face_value": limits["face"],
        "floor": limits["floor"],
        "ceiling": limits["ceiling"],
        "royalty_percent": tier.organizer_royalty_percent if tier else 0.0,
        # The admin-set rates, so the seller's preview matches what they'll get.
        "platform_fee_percent": fees.platform_fee_percent,
        "escrow_days": fees.seller_escrow_days,
        "eligible": reason is None,
        "ineligible_reason": reason,
    }


def _wallet_transactions(db: Session, user_id: str) -> list[WalletTransaction]:
    return (
        db.query(WalletTransaction)
        .filter(WalletTransaction.user_id == user_id)
        .order_by(WalletTransaction.created_at.desc())
        .all()
    )


def _compute_wallet(db: Session, user_id: str) -> dict:
    """
    available/pending split by each sale's available_at (event date + 2
    days — see WalletTransaction's docstring). onHold stays permanently 0:
    no dispute system exists in this work order's scope, so nothing ever
    feeds it (the mock's own dispute list is always empty too — see the
    completion report).
    """
    now = datetime.utcnow()  # naive — see _eligible_ticket's note
    available = 0.0
    pending = 0.0
    for t in _wallet_transactions(db, user_id):
        if t.type in (WalletTransactionType.WITHDRAWAL, WalletTransactionType.PURCHASE):
            # Money spent: a withdrawal, or a resale ticket paid from the balance.
            if t.status != WalletTransactionStatus.FAILED:  # a failed withdrawal's money is back
                available += t.amount_kes  # stored negative already
        elif t.available_at and t.available_at <= now:
            available += t.amount_kes
        else:
            pending += t.amount_kes
    return {"available": available, "pending": pending, "onHold": 0.0}


def _serialize_wallet_transaction(t: WalletTransaction, include_available_at: bool,
                                  payouts: dict[str, Payout] | None = None) -> dict:
    row = {
        "id": t.id,
        "type": t.type.value,
        "description": t.description,
        "amount": t.amount_kes,
        "status": t.status.value,
        "created_at": t.created_at,
    }
    if include_available_at:
        row["available_at"] = t.available_at
    payout = (payouts or {}).get(t.id)
    if payout:
        row["payout"] = payout_service.serialize(payout)
    return row


def _withdrawal_payouts(db: Session, user_id: str) -> dict[str, Payout]:
    """Each withdrawal's Payout, by its wallet transaction id."""
    rows = db.query(Payout).filter(Payout.user_id == user_id, Payout.recipient_type == "seller").all()
    return {p.wallet_transaction_id: p for p in rows if p.wallet_transaction_id}


# ── Eligible tickets / listing creation ─────────────────────────────────────

@router.get("/eligible-tickets")
def get_eligible_tickets(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    tickets = db.query(Ticket).filter(Ticket.owner_id == current_user.id).all()
    result = [_eligible_ticket(t) for t in tickets]
    result.sort(key=lambda t: not t["eligible"])
    return result


@router.post("/listings", status_code=status.HTTP_201_CREATED)
def create_listing(
    body: ResaleListingCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    ticket = (
        db.query(Ticket)
        .filter(Ticket.id == body.ticket_id, Ticket.owner_id == current_user.id)
        .first()
    )
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    if not flag_on(db, "resale_marketplace", current_user.id):
        raise HTTPException(status_code=403, detail="Resale isn't available on your account right now.")
    if ticket.status == TicketStatus.USED:
        raise HTTPException(status_code=400, detail="This ticket has already been used")
    if ticket.status == TicketStatus.RESALE:
        raise HTTPException(status_code=400, detail="This ticket is already listed for resale")
    if ticket.status != TicketStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="This ticket isn't active")
    if not ticket.nft_token_id:
        raise HTTPException(status_code=409, detail="This ticket hasn't finished minting yet — try again shortly")
    rule_reason = _resale_rule_reason(ticket)
    if rule_reason:
        raise HTTPException(status_code=400, detail=rule_reason)

    # The chain, not this function, decides whether the price is allowed.
    try:
        tx_hash = _list_onchain(db, current_user.id, ticket, body.price_kes)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))

    ticket.status = TicketStatus.RESALE
    transfer = Transfer(
        ticket_id=ticket.id,
        event_id=ticket.event_id,
        seller_id=current_user.id,
        transfer_type=TransferType.RESALE,
        status=TransferStatus.LISTED,
        asking_price_kes=round(body.price_kes),
        listing_tx_hash=tx_hash,
    )
    db.add(transfer)
    db.commit()
    db.refresh(transfer)
    return _serialize_listing(transfer)


# ── Browse / view ────────────────────────────────────────────────────────────

@router.get("/listings")
def browse_listings(event_id: str | None = None, sort: str = "price", db: Session = Depends(get_db)):
    """Listings a buyer can actually buy right now: on sale, for a public
    event that hasn't started, with resale open. sort: price | newest | date."""
    _release_stale_purchases(db)
    query = db.query(Transfer).filter(Transfer.status == TransferStatus.LISTED)
    if event_id:
        query = query.filter(Transfer.event_id == event_id)
    transfers = [t for t in query.all() if _buy_block_reason(t) is None]
    if sort == "newest":
        transfers.sort(key=lambda t: t.created_at, reverse=True)
    elif sort == "date":
        transfers.sort(key=lambda t: (t.event.event_date, t.asking_price_kes))
    else:
        transfers.sort(key=lambda t: (t.asking_price_kes, t.created_at))
    return [_serialize_listing(t) for t in transfers]


@router.get("/listings/{listing_id}")
def get_listing(listing_id: str, db: Session = Depends(get_db)):
    _release_stale_purchases(db)
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).first()
    if not transfer:
        raise HTTPException(status_code=404, detail="Listing not found")
    transfer.views += 1
    db.commit()
    db.refresh(transfer)
    data = _serialize_listing(transfer)
    reason = _buy_block_reason(transfer) if transfer.status == TransferStatus.LISTED else "This ticket is no longer available"
    data["buyable"] = reason is None
    data["unavailable_reason"] = reason
    return data


@router.get("/listings/{listing_id}/onchain")
def verify_listing_onchain(listing_id: str, db: Session = Depends(get_db)):
    """
    Read this listing straight from the ticket's smart contract, so a buyer
    can see for themselves, before paying, that the price is the one on
    the chain and within the limits the organiser fixed at mint. Public:
    anyone looking at a listing can check it.
    """
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).first()
    if not transfer or not transfer.ticket:
        raise HTTPException(status_code=404, detail="Listing not found")
    ticket = transfer.ticket
    if not ticket.nft_token_id:
        raise HTTPException(status_code=409, detail="This ticket is still being recorded on the blockchain.")
    if not get_settings().BLOCKCHAIN_CONFIGURED:
        raise HTTPException(status_code=503, detail="This server isn't connected to the blockchain.")
    address = web3_service.ticket_contract_address(ticket)
    try:
        chain = web3_service.read_ticket_onchain(ticket.nft_token_id, contract_address=address)
        settlement = (web3_service.read_settlement_onchain(transfer.settlement_tx_hash, address)
                      if transfer.settlement_tx_hash else None)
    except web3_service.ContractRevertError as e:
        raise HTTPException(status_code=502, detail=f"The contract rejected the lookup: {e}")
    except Exception:
        logger.warning("On-chain listing lookup failed for %s", listing_id, exc_info=True)
        raise HTTPException(status_code=503, detail="Couldn't reach the blockchain right now. Try again shortly.")

    face = chain["face_price_kes"]
    cap_kes = face * chain["resale_cap_bps"] // 10000
    floor_kes = -(-face * chain["resale_floor_bps"] // 10000) if chain["resale_floor_bps"] is not None else None
    price = int(round(transfer.transfer_price_kes or transfer.asking_price_kes))
    tier = ticket.tier

    checks = [{"label": f"Face value on the contract is KES {face:,}", "pass": bool(tier) and face == int(tier.price_kes)}]
    limits = f"KES {floor_kes:,} to KES {cap_kes:,}" if floor_kes is not None else f"at most KES {cap_kes:,}"
    checks.append({"label": f"KES {price:,} is within this ticket's on-chain limits ({limits})",
                   "pass": price <= cap_kes and (floor_kes is None or price >= floor_kes)})
    if transfer.status in _SETTLED_STATUSES:
        checks.append({
            "label": f"Sale settled on-chain at KES {price:,}",
            "pass": bool(settlement) and settlement["token_id"] == ticket.nft_token_id and settlement["price_kes"] == price,
            "pending": settlement is None and transfer.status == TransferStatus.PAID,
        })
    elif transfer.status == TransferStatus.LISTED or transfer.status == TransferStatus.PENDING_PAYMENT:
        checks.append({"label": f"Listed on-chain at KES {price:,}", "pass": chain["listed_price_kes"] == price})
    checks.append({"label": "Not used at a gate", "pass": not chain["used"]})

    return {
        "verified_at": datetime.now(timezone.utc),
        "network": get_settings().BLOCKCHAIN_NETWORK_NAME,
        "token_id": ticket.nft_token_id,
        "contract_address": address,
        "contract_url": web3_service.explorer_url("address", address),
        "face_price_kes": face,
        "floor_kes": floor_kes,
        "cap_kes": cap_kes,
        "listed_price_kes": chain["listed_price_kes"] or None,
        "listing_tx_url": web3_service.explorer_url("tx", transfer.listing_tx_hash),
        "settlement_tx_url": web3_service.explorer_url("tx", transfer.settlement_tx_hash),
        "checks": checks,
        "all_passed": all(c["pass"] or c.get("pending") for c in checks),
    }


@router.get("/purchases/{payment_id}")
def get_resale_purchase(payment_id: str, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """
    A buyer's view of their resale purchase, polled after paying. Paying
    isn't the end: the ticket moves to the buyer once the on-chain
    settlement finishes (app/worker.py settle_resale_transfer).

    status: awaiting_payment | failed | transferring | complete | delayed
    """
    _release_stale_purchases(db)
    payment = db.query(Payment).filter(Payment.id == payment_id, Payment.user_id == current_user.id).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Purchase not found")
    # Back from Paystack's page: find out whether the card was charged.
    refresh_card_payment(db, payment)
    transfer = db.query(Transfer).filter(Transfer.payment_id == payment.id).first()

    if payment.status in (PaymentStatus.FAILED, PaymentStatus.TIMEOUT) or (payment.status == PaymentStatus.INITIATED and not transfer):
        status_ = "failed"
    elif payment.status == PaymentStatus.INITIATED:
        status_ = "awaiting_payment"
    elif transfer and transfer.status == TransferStatus.COMPLETED:
        status_ = "complete"
    elif transfer and transfer.status == TransferStatus.SETTLEMENT_FAILED:
        status_ = "delayed"
    else:
        status_ = "transferring"

    return {
        "payment_id": payment.id,
        "status": status_,
        "failure_reason": payment.failure_reason if status_ == "failed" else None,
        "ticket_id": transfer.ticket_id if transfer and status_ == "complete" else None,
        "listing": _serialize_listing(transfer) if transfer else None,
    }


# ── Seller-owned listing management ─────────────────────────────────────────

@router.get("/my-listings")
def my_listings(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    transfers = (
        db.query(Transfer)
        .filter(Transfer.seller_id == current_user.id)
        .order_by(Transfer.created_at.desc())
        .all()
    )
    return [_serialize_listing(t) for t in transfers]


@router.get("/my-sales")
def my_sales(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    transfers = (
        db.query(Transfer)
        .filter(Transfer.seller_id == current_user.id, Transfer.status.in_(_SETTLED_STATUSES))
        .order_by(Transfer.transferred_at.desc())
        .all()
    )
    return [_serialize_listing(t) for t in transfers]


@router.delete("/listings/{listing_id}")
def cancel_listing(
    listing_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).first()
    if not transfer:
        raise HTTPException(status_code=404, detail="Listing not found")
    if transfer.seller_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only cancel your own listings")
    if transfer.status == TransferStatus.PENDING_PAYMENT:
        # Cancellation must lose to an in-flight payment (Work Order 02 §4).
        raise HTTPException(status_code=409, detail="A purchase is already in progress for this listing")
    if transfer.status not in (TransferStatus.LISTED, TransferStatus.PAUSED):
        raise HTTPException(status_code=400, detail=f"Listing is already {transfer.status.value}")

    transfer.status = TransferStatus.CANCELLED
    transfer.cancelled_at = datetime.now(timezone.utc)
    if transfer.ticket and transfer.ticket.status == TicketStatus.RESALE:
        transfer.ticket.status = TicketStatus.ACTIVE
    db.commit()
    db.refresh(transfer)
    return _serialize_listing(transfer)


@router.post("/listings/{listing_id}/pause")
def pause_listing(
    listing_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).first()
    if not transfer:
        raise HTTPException(status_code=404, detail="Listing not found")
    if transfer.seller_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only pause your own listings")
    if transfer.status != TransferStatus.LISTED:
        raise HTTPException(status_code=400, detail=f"Listing is {transfer.status.value}, not active")

    transfer.status = TransferStatus.PAUSED
    transfer.pause_reason = "Paused by you."
    db.commit()
    db.refresh(transfer)
    return _serialize_listing(transfer)


@router.post("/listings/{listing_id}/reprice")
def reprice_listing(
    listing_id: str,
    body: ResaleRepriceRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).first()
    if not transfer:
        raise HTTPException(status_code=404, detail="Listing not found")
    if transfer.seller_id != current_user.id:
        raise HTTPException(status_code=403, detail="You can only reprice your own listings")
    if transfer.status not in (TransferStatus.LISTED, TransferStatus.PAUSED):
        raise HTTPException(status_code=400, detail=f"Listing is {transfer.status.value}, cannot be repriced")

    ticket = transfer.ticket
    if not ticket or not ticket.nft_token_id:
        raise HTTPException(status_code=409, detail="Ticket has no on-chain token")

    # Re-lists at the new price on-chain — re-running the exact same cap
    # and floor checks a fresh listing gets, not just a database update.
    tx_hash = _list_onchain(db, current_user.id, ticket, body.price_kes)

    transfer.asking_price_kes = round(body.price_kes)
    transfer.listing_tx_hash = tx_hash
    if transfer.status == TransferStatus.PAUSED:
        transfer.pause_reason = None
    transfer.status = TransferStatus.LISTED
    db.commit()
    db.refresh(transfer)
    return _serialize_listing(transfer)


# ── Buying a resale listing ──────────────────────────────────────────────────

@router.post("/listings/{listing_id}/buy", status_code=status.HTTP_201_CREATED)
async def buy_listing(
    listing_id: str,
    body: ResaleBuyRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Buys a listed resale ticket, three ways (body.method):

    - mpesa: an STK push. Same ordering as the primary purchase: create the
      pending records, send the push, return; the callback (payments.py's
      mpesa_callback / dev-confirm) does the rest.
    - card: a Paystack Checkout page. The buyer comes back to the resale
      checkout, whose poll (get_resale_purchase) or Paystack's webhook
      confirms it, through the same success path as M-Pesa.
    - wallet: paid from the buyer's available ChainTix balance, at once.
      No outside provider, so the purchase is confirmed in this request.

    Every way ends in _handle_payment_success, which marks the transfer
    PAID and queues the on-chain settlement.
    """
    if not flag_on(db, "resale_marketplace"):
        raise HTTPException(status_code=403, detail="Resale purchases are paused right now.")
    _release_stale_purchases(db)
    # Buyers of one listing take turns from here to the commit (Postgres;
    # SQLite runs one writer at a time), so two can't both take it.
    transfer = db.query(Transfer).filter(Transfer.id == listing_id).with_for_update().first()
    if not transfer:
        raise HTTPException(status_code=404, detail="Listing not found")
    # The same buyer retrying (their M-Pesa prompt timed out, they tapped
    # Resend) replaces their own unfinished attempt rather than being
    # locked out of a listing they're holding.
    previous = transfer.payment
    if (
        transfer.status == TransferStatus.PENDING_PAYMENT
        and transfer.buyer_id == current_user.id
        and previous is not None
        and previous.status == PaymentStatus.INITIATED
    ):
        previous.status = PaymentStatus.TIMEOUT
        previous.failure_reason = "Replaced by a new payment attempt."
        transfer.status = TransferStatus.LISTED
        transfer.buyer_id = None
        transfer.payment_id = None
        db.flush()
    if transfer.status != TransferStatus.LISTED:
        # Covers both "someone else is already mid-purchase" and any other
        # non-buyable state — the second buyer is rejected, not queued.
        raise HTTPException(status_code=409, detail="This listing is no longer available")
    if transfer.seller_id == current_user.id:
        raise HTTPException(status_code=400, detail="You cannot buy your own listing")
    reason = _buy_block_reason(transfer)
    if reason:
        raise HTTPException(status_code=400, detail=reason)

    price = transfer.asking_price_kes
    if body.method == "card":
        if not get_settings().PAYSTACK_CONFIGURED:
            raise HTTPException(status_code=400, detail="Card payments aren't available yet. Pay with M-Pesa instead.")
        if not current_user.email:
            # Paystack sends its own card receipt, so it requires one.
            raise HTTPException(status_code=400, detail="Add an email address to your profile to pay by card.")
    if body.method == "wallet":
        # Lock the buyer's row, as a withdrawal does, so two spends at once
        # can't both pass the balance check.
        db.query(User).filter(User.id == current_user.id).with_for_update().one()
        available = _compute_wallet(db, current_user.id)["available"]
        if price > available + 1e-9:
            raise HTTPException(
                status_code=400,
                detail=f"Your available wallet balance is KES {available:,.0f}. Pay with M-Pesa or card instead.",
            )

    payment = Payment(
        ticket_id=transfer.ticket_id,
        tier_id=transfer.ticket.tier_id if transfer.ticket else None,
        user_id=current_user.id,
        amount_kes=price,
        # The number charged for M-Pesa; otherwise the buyer's own, as for a card purchase.
        phone_number=body.phone_number or current_user.phone_number,
        method=body.method,
        status=PaymentStatus.INITIATED,
    )
    db.add(payment)
    db.flush()

    transfer.buyer_id = current_user.id
    transfer.payment_id = payment.id
    transfer.status = TransferStatus.PENDING_PAYMENT

    event_title = transfer.event.title[:13] if transfer.event else "Ticket"

    if body.method == "wallet":
        db.add(WalletTransaction(
            user_id=current_user.id,
            transfer_id=transfer.id,
            type=WalletTransactionType.PURCHASE,
            description=f"Bought resale ticket · {transfer.event.title if transfer.event else 'ticket'}",
            amount_kes=-price,
            status=WalletTransactionStatus.SUCCESS,
        ))
        # The success path finds this transfer by its payment_id; the
        # session doesn't autoflush, so write the link first. Without it, the
        # payment looks like a primary purchase and re-counts the ticket as sold.
        db.flush()
        tickets, paid_transfer = _handle_payment_success(db, payment, receipt_number=None)
        db.commit()
        db.refresh(payment)
        _after_success(payment, tickets, paid_transfer)
        return {
            "payment_id": payment.id,
            "method": "wallet",
            "message": "Paid from your wallet. Moving the ticket into your name.",
        }

    if body.method == "card":
        # Paystack sends the buyer back to this listing's checkout either
        # way; it then polls the purchase (paid) or cancels it (Cancel).
        back = f"{get_settings().SITE_URL.rstrip('/')}/resale/{transfer.id}?payment={payment.id}"
        try:
            txn = await run_in_threadpool(
                paystack_service.initialize_transaction,
                reference=payment.id,
                amount_kes=price,
                email=current_user.email,
                description=f"Resale ticket · {transfer.event.title if transfer.event else 'ticket'}",
                callback_url=f"{back}&card=done",
                cancel_url=f"{back}&card=cancelled",
            )
        except PaystackError as e:
            db.rollback()
            raise HTTPException(status_code=502, detail=f"Card payment couldn't start: {e}")
        payment.provider_reference = txn.get("reference") or payment.id
        db.commit()
        return {
            "payment_id": payment.id,
            "method": "card",
            "checkout_url": txn["authorization_url"],
            "message": "Continue to the secure card payment page.",
        }
    try:
        daraja_response = await mpesa_service.stk_push(
            phone_number=body.phone_number,
            amount=int(transfer.asking_price_kes),
            account_reference=transfer.id[:12],
            transaction_desc=f"Resale: {event_title}",
            callback_url=mpesa_service.stk_callback_url(payment.id),
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Resale STK push failed: {e}")
        raise HTTPException(status_code=502, detail=f"M-Pesa request failed: {str(e)}")

    payment.merchant_request_id = daraja_response.get("MerchantRequestID")
    payment.checkout_request_id = daraja_response.get("CheckoutRequestID")
    db.commit()
    db.refresh(payment)

    return {
        "payment_id": payment.id,
        "method": "mpesa",
        "checkout_request_id": payment.checkout_request_id,
        "message": "STK push sent. Confirm payment on your phone.",
    }


# ── Wallet / payouts ─────────────────────────────────────────────────────────

@router.get("/dashboard")
def seller_dashboard(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    transfers = db.query(Transfer).filter(Transfer.seller_id == current_user.id).all()
    wallet = _compute_wallet(db, current_user.id)
    recent = _wallet_transactions(db, current_user.id)[:6]

    return {
        "stats": {
            "totalListings": len(transfers),
            # No moderation/review step exists in the real backend — the
            # on-chain listForResale call IS the validation, so nothing
            # ever sits "pending review". See the completion report.
            "pendingReview": 0,
            "liveListings": sum(1 for t in transfers if t.status in (TransferStatus.LISTED, TransferStatus.PAUSED)),
            "soldTickets": sum(1 for t in transfers if t.status in _SETTLED_STATUSES),
        },
        "wallet": {
            "available": wallet["available"],
            "pending": wallet["pending"],
            "onHold": wallet["onHold"],
        },
        "recentTransactions": [_serialize_wallet_transaction(t, include_available_at=False) for t in recent],
    }


@router.get("/wallet")
def get_wallet(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    wallet = _compute_wallet(db, current_user.id)
    transactions = _wallet_transactions(db, current_user.id)
    payouts = _withdrawal_payouts(db, current_user.id)
    return {
        "available": wallet["available"],
        "pending": wallet["pending"],
        "onHold": wallet["onHold"],
        "minWithdrawalKes": current_fees(db).min_payout_kes,
        # Withdrawals go to the account's own M-Pesa number.
        "withdrawalPhone": current_user.phone_number,
        # True: sent by M-Pesa straight away. False: an admin pays it by hand.
        "instantWithdrawals": get_settings().MPESA_PAYOUTS_CONFIGURED,
        # M-Pesa's charge per withdrawal, taken off the amount: [[up to KES, charge], ...].
        "transferCharges": [list(band) for band in PAYOUT_CHARGE_BANDS],
        "transactions": [_serialize_wallet_transaction(t, include_available_at=True, payouts=payouts) for t in transactions],
    }


@router.post("/withdraw")
async def withdraw_to_mpesa(
    body: ResaleWithdrawRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Withdraw any amount of the available balance to the seller's own M-Pesa
    number. With M-Pesa payouts set up, it goes out by B2C straight away;
    otherwise an admin pays it (app/services/payouts.py). The money leaves
    the balance now and comes back if the payout fails.
    """
    # Lock the seller's row so two withdrawals at once can't both pass the
    # balance check (Postgres; SQLite has no row locks and runs one writer).
    user = db.query(User).filter(User.id == current_user.id).with_for_update().one()
    wallet = _compute_wallet(db, user.id)
    try:
        payout_service.check_amount(body.amount_kes, wallet["available"], current_fees(db).min_payout_kes)
    except payout_service.PayoutError as e:
        raise HTTPException(status_code=400, detail=str(e))

    payout = payout_service.create_seller_withdrawal(db, user, body.amount_kes)
    db.commit()
    if payout.status == PayoutStatus.PROCESSING:
        await payout_service.send(db, payout)
    db.refresh(payout)
    return payout_service.serialize(payout)


@router.get("/disputes")
def get_disputes():
    """
    No dispute system exists in this schema or this work order's scope.
    Returns an empty list unconditionally — an honest match, not a stub:
    the mock this replaces never populates a real dispute either.
    """
    return []
