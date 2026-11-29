import { useCallback, useEffect, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { WifiOff, Sun, Repeat, CheckCircle2, Tag, Mail, Receipt, Clock } from "lucide-react";
import { api, ApiError, usingMockBackend } from "../../api";
import { computeTotp } from "../../scanner/totp";
import { saveTicket, savedTicket, forgetTicket, forgetTicketSecret } from "../../lib/offlineTickets";
import { useToast } from "../../components/ui/Toast";
import { useAuth } from "../../context/AuthContext";
import {
  QRDisplay, CountdownRing, Badge, Button, Skeleton, ErrorState, MoneyText,
} from "../../components/ui";
import { formatEventDate } from "../../format";
import EventCover from "../../components/EventCover";
import AddToCalendar from "../../components/AddToCalendar";
import OnChainRecord from "../../components/OnChainRecord";
import GateNotice from "../../components/GateNotice";

const ROTATION_S = 30;
const BRIGHTNESS_DISMISSED_KEY = "chaintix_brightness_prompt_seen";
const MINT_POLL_MS = 5000;

function DetailRow({ label, value }) {
  return (
    <div className="flex items-center justify-between gap-3 py-2 border-b border-line-subtle last:border-b-0">
      <span className="text-caption text-ink-tertiary flex-none">{label}</span>
      <span className="text-body-sm text-ink-primary font-medium tabular-nums text-right min-w-0 truncate">{value}</span>
    </div>
  );
}

function when(iso) {
  return iso ? new Date(iso).toLocaleString("en-KE", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";
}

// The QR code is made on this phone from the ticket's secret (the same
// TOTP the gate checks, scanner/totp.js), so it keeps changing with no
// signal. The secret and the ticket's details are saved on the phone
// (lib/offlineTickets.js) the first time they load.
export default function TicketCredential() {
  const { ticketId } = useParams();
  const navigate = useNavigate();
  const location = useLocation();
  const { roles, user, isAuthed } = useAuth();
  const userId = isAuthed ? user?.id : null;

  const [detail, setDetail] = useState(null);
  const [secret, setSecret] = useState(null);
  // When showing the copy saved on this phone (no connection): when it was saved.
  const [offlineSince, setOfflineSince] = useState(null);
  const [payload, setPayload] = useState(null);
  const [secondsLeft, setSecondsLeft] = useState(ROTATION_S);
  const [error, setError] = useState(null);
  const [codeError, setCodeError] = useState(null);
  const [showBrightness, setShowBrightness] = useState(false);

  const active = detail?.status === "active";
  const offline = offlineSince !== null;

  const showSaved = useCallback(() => {
    const saved = savedTicket(userId, ticketId);
    if (!saved) return false;
    setDetail(saved.detail);
    setSecret((current) => current || saved.secret);
    setOfflineSince(saved.savedAt || "");
    return true;
  }, [userId, ticketId]);

  const loadDetail = useCallback(async () => {
    try {
      const d = await api.getTicketDetail(ticketId);
      setDetail(d);
      setOfflineSince(null);
      setError(null);
      saveTicket(userId, ticketId, { detail: d });
      if (d.status !== "active") setSecret(null);
    } catch (err) {
      if (err instanceof ApiError && err.status === 0) {
        if (!showSaved()) {
          setError("You're offline, and this ticket isn't saved on this phone yet. Open it once with a connection, and it will work offline after that.");
        }
        return;
      }
      if (err instanceof ApiError && err.status === 401 && !isAuthed) {
        navigate(`/login?return=${encodeURIComponent(location.pathname)}`, { replace: true });
        return;
      }
      if (err instanceof ApiError && (err.status === 404 || err.status === 403)) forgetTicket(userId, ticketId);
      setError(err.message);
    }
  }, [ticketId, userId, isAuthed, showSaved, navigate, location.pathname]);

  useEffect(() => {
    loadDetail();
    let seen = false;
    try { seen = Boolean(localStorage.getItem(BRIGHTNESS_DISMISSED_KEY)); } catch { /* private mode */ }
    if (!seen) setShowBrightness(true);
  }, [loadDetail]);

  // Back online: refresh what's shown (and the saved copy).
  useEffect(() => {
    window.addEventListener("online", loadDetail);
    return () => window.removeEventListener("online", loadDetail);
  }, [loadDetail]);

  // Fetch the ticket's secret while online, and save it for offline use.
  useEffect(() => {
    if (!active || offline) return;
    let cancelled = false;
    api.getTicketSeed(ticketId)
      .then((seed) => {
        if (cancelled) return;
        setSecret(seed.totp_secret);
        setCodeError(null);
        saveTicket(userId, ticketId, { secret: seed.totp_secret });
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 0) {
          // The connection dropped between the two calls: use the saved secret.
          setSecret((current) => current || savedTicket(userId, ticketId)?.secret || null);
        } else if (err instanceof ApiError && err.status === 400) {
          // Used, or listed for resale, since the details loaded.
          forgetTicketSecret(userId, ticketId);
          setSecret(null);
          loadDetail();
        } else {
          setCodeError(err.message);
        }
      });
    return () => { cancelled = true; };
  }, [active, offline, ticketId, userId, loadDetail]);

  // Make the code for each 30-second window, on the phone. The countdown
  // follows the real windows the gate checks against.
  useEffect(() => {
    if (!active || !secret) {
      setPayload(null);
      return undefined;
    }
    let cancelled = false;
    let lastWindow = null;
    async function tick() {
      const now = Math.floor(Date.now() / 1000);
      setSecondsLeft(ROTATION_S - (now % ROTATION_S));
      const step = Math.floor(now / ROTATION_S);
      if (step === lastWindow) return;
      lastWindow = step;
      try {
        // Mock mode has no real secrets: show the mock server's own code.
        const next = usingMockBackend
          ? (await api.getTicketSeed(ticketId)).qr_payload
          : `TIKETI:${ticketId}:${await computeTotp(secret, now)}`;
        if (!cancelled) {
          setPayload(next);
          setCodeError(null);
        }
      } catch {
        lastWindow = null; // try again next second
        if (!cancelled) setCodeError("This phone couldn't make the QR code. Update your browser and try again.");
      }
    }
    tick();
    const timer = setInterval(tick, 1000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [active, secret, ticketId]);

  // Picks up the mint (and the on-chain record) without a reload.
  useEffect(() => {
    if (!detail || offline || detail.chain_status === "verified") return undefined;
    const t = setTimeout(loadDetail, MINT_POLL_MS);
    return () => clearTimeout(t);
  }, [detail, offline, loadDetail]);

  function dismissBrightness() {
    try { localStorage.setItem(BRIGHTNESS_DISMISSED_KEY, "1"); } catch { /* private mode */ }
    setShowBrightness(false);
  }

  if (error && !detail) return <ErrorState className="mt-10" description={error} onRetry={() => location.reload()} />;
  if (!detail) {
    return (
      <div className="mx-auto max-w-sm px-4 py-8 flex flex-col items-center gap-4">
        <Skeleton className="h-6 w-40" />
        <Skeleton className="h-72 w-72 rounded-lg" />
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-sm px-4 py-6 flex flex-col gap-5">
      {active && showBrightness && (
        <div className="flex items-center gap-2 rounded-md bg-info-bg text-info-on-tint px-3 py-2 text-caption">
          <Sun size={14} className="flex-none" />
          <span className="flex-1">Turn up your screen brightness so the gate can scan this easily.</span>
          <button onClick={dismissBrightness} className="font-semibold">Got it</button>
        </div>
      )}

      <div className="flex items-start justify-between gap-3">
        <EventCover event={detail} eager className="h-14 w-14 rounded-md flex-none" />
        <div className="flex-1 min-w-0">
          <h1 className="text-h1 text-ink-primary">{detail.event_title}</h1>
          <p className="text-body-sm text-ink-secondary">{detail.venue}</p>
          <p className="text-caption text-ink-tertiary mt-0.5">{formatEventDate(detail.event_date)}</p>
        </div>
        {active && secret && (
          offline
            ? <Badge tone="info" icon={<WifiOff size={11} />} className="flex-none">Offline</Badge>
            : <Badge tone="verified" icon={<WifiOff size={11} />} className="flex-none">Works offline</Badge>
        )}
      </div>

      {offline && (
        <div role="status" className="rounded-md bg-info-bg text-info-on-tint px-3 py-2 text-caption">
          You're offline. {active && secret ? "This code is made on your phone, so it still works at the gate. " : ""}
          {offlineSince ? `Ticket details as of ${when(offlineSince)}.` : ""}
        </div>
      )}

      {(active || detail.status === "resale") && <GateNotice gate={detail.gate_assignment} />}

      {active && !secret && offline ? (
        <div className="py-6 rounded-md bg-surface-inset text-center px-4 flex flex-col gap-1">
          <p className="text-h3 text-ink-primary">QR code not saved on this phone</p>
          <p className="text-body-sm text-ink-secondary">Connect to the internet and open this ticket once. After that, it works with no signal.</p>
        </div>
      ) : active ? (
        <div className="flex flex-col items-center gap-3 py-2">
          <div
            className="rounded-xl p-1"
            style={{ background: `conic-gradient(var(--brand-accent) ${(secondsLeft / ROTATION_S) * 360}deg, var(--border-subtle) 0deg)` }}
          >
            {payload ? <QRDisplay value={payload} size={240} /> : <Skeleton className="h-[264px] w-[264px] rounded-lg" />}
          </div>
          <CountdownRing secondsLeft={secondsLeft} totalSeconds={ROTATION_S} size={40} tone="brand">
            <span className="text-caption font-bold tabular-nums text-ink-primary">{secondsLeft}</span>
          </CountdownRing>
          {codeError
            ? <p role="alert" className="text-caption text-danger text-center">{codeError}</p>
            : <p className="text-caption text-ink-tertiary text-center">Changes every 30 seconds, so screenshots won't work. Works without internet.</p>}
        </div>
      ) : (
        <StatusPanel detail={detail} />
      )}

      <div className="rounded-md border border-line-subtle bg-surface px-4">
        {roles.displayName && <DetailRow label="Ticket holder" value={roles.displayName} />}
        <DetailRow label="Ticket ID" value={`#${detail.ticket_id.slice(0, 8).toUpperCase()}`} />
        <DetailRow label="Tier" value={`${detail.tier_name || "General"}${detail.is_complimentary ? " (complimentary)" : ""}`} />
        <DetailRow label="Seat" value={detail.seat_number || "General admission"} />
        {detail.gate_assignment && <DetailRow label="Gate" value={detail.gate_assignment} />}
      </div>

      {detail.payment && <PaymentCard ticketId={detail.ticket_id} payment={detail.payment} receiptEmail={offline ? null : detail.receipt_email} />}

      {!offline && <OnChainRecord ticketId={detail.ticket_id} detail={detail} />}

      {active && !offline && (
        <div className="flex flex-col gap-2">
          <AddToCalendar event={detail} ticketId={detail.ticket_id} className="w-full" />
          <Button
            variant="secondary"
            iconLeft={<Repeat size={15} />}
            disabled={Boolean(detail.resale_blocked_reason)}
            aria-describedby={detail.resale_blocked_reason ? "resale-blocked" : undefined}
            onClick={() => navigate(`/seller/sell?ticket=${detail.ticket_id}`)}
          >
            Sell this ticket
          </Button>
          {detail.resale_blocked_reason && (
            <p id="resale-blocked" className="flex items-start gap-2 rounded-md bg-surface-inset px-3 py-2.5 text-body-sm text-ink-secondary">
              <Clock size={15} className="mt-0.5 flex-none text-ink-tertiary" aria-hidden="true" />
              <span>{detail.resale_blocked_reason}.</span>
            </p>
          )}
        </div>
      )}
    </div>
  );
}

function StatusPanel({ detail }) {
  if (detail.status === "used") {
    return (
      <div className="flex flex-col items-center gap-2 py-6 rounded-md bg-success-bg text-center">
        <CheckCircle2 size={40} className="text-success" />
        <p className="text-h3 text-ink-primary">Admitted</p>
        <p className="text-body-sm text-ink-secondary">Scanned in on {when(detail.admitted_at)}. Enjoy the event!</p>
      </div>
    );
  }
  if (detail.status === "resale") {
    return (
      <div className="flex flex-col items-center gap-2 py-6 rounded-md bg-info-bg text-center px-4">
        <Tag size={36} className="text-info-on-tint" />
        <p className="text-h3 text-ink-primary">Listed for resale</p>
        <p className="text-body-sm text-ink-secondary">Its QR code is paused while it's on sale. Take it off sale to use it yourself.</p>
        <Link to="/seller/listings" className="text-body-sm font-semibold text-brand-primary-on-tint hover:underline">Manage my listings</Link>
      </div>
    );
  }
  return (
    <div className="py-6 rounded-md bg-surface-inset text-center px-4">
      <p className="text-h3 text-ink-primary">{detail.status === "cancelled" ? "Cancelled" : "Not active yet"}</p>
      <p className="text-body-sm text-ink-secondary">
        {detail.status === "cancelled" ? "This ticket was cancelled and can't be used." : "This ticket is waiting for its payment to complete."}
      </p>
    </div>
  );
}

function PaymentCard({ ticketId, payment, receiptEmail }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);

  async function resend() {
    setBusy(true);
    try {
      const res = await api.resendReceipt(ticketId);
      toast.push(`Receipt sent to ${res.email}.`, { tone: "success" });
    } catch (err) {
      toast.push(err instanceof ApiError ? err.message : "Couldn't send the receipt.", { tone: "danger" });
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="payment-heading" className="rounded-md border border-line-subtle bg-surface px-4 py-3">
      <h2 id="payment-heading" className="text-body font-semibold text-ink-primary flex items-center gap-2 mb-1">
        <Receipt size={16} className="text-ink-tertiary" aria-hidden="true" /> Payment
      </h2>
      <DetailRow label="Paid" value={<MoneyText value={payment.amount_kes} />} />
      {payment.quantity > 1 && <DetailRow label="Order" value={`${payment.quantity} tickets`} />}
      {payment.method === "card"
        ? <DetailRow label="Card" value={payment.paid_with || "Card"} />
        : <DetailRow label="M-Pesa receipt" value={payment.mpesa_receipt || "—"} />}
      <DetailRow label="Date" value={when(payment.paid_at)} />
      {receiptEmail && (
        <button
          type="button"
          onClick={resend}
          disabled={busy}
          className="mt-2 inline-flex items-center gap-1.5 text-body-sm font-semibold text-brand-primary-on-tint hover:underline disabled:opacity-60"
        >
          <Mail size={14} aria-hidden="true" /> {busy ? "Sending…" : `Email the receipt to ${receiptEmail}`}
        </button>
      )}
    </section>
  );
}
