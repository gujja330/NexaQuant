"""Command Center Telegram sender · both markets · single message each.

Consumes the enriched recommendations.json produced by
backend.recommendation.ssot.run + backend.certification.institutional_optimization_run
(cycle 3-4). Sends ONE message per market · replaces the legacy multi-
message duplicate-message flow.

Usage:
    python scripts/telegram_command_center_send.py --market india
    python scripts/telegram_command_center_send.py --market usa
    python scripts/telegram_command_center_send.py --market both

Env:
    TELEGRAM_BOT_TOKEN
    TELEGRAM_CHAT_ID   (single chat serves both markets · UX030 pattern)

Exit codes:
    0 = all requested markets delivered successfully
    1 = at least one market failed
    2 = missing tokens (skipped without failing CI)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
# CEO 2026-12-03 · the workbook stage spent most of its 7-12 minutes
# re-reading unchanged price files and workbooks; cache them per exact file
# state for this process (installed before the checks are imported).
from backend.shared.read_cache import install as _install_read_cache  # noqa: E402
_install_read_cache()

from backend.delivery.telegram.command_center import (  # noqa: E402
    load_and_render, render_research_platform_message,
    render_intraday_platform_message,
    ENGINE_ID, SCHEMA_FINGERPRINT,
)
from backend.research import opportunity_registry as _oreg_ro  # noqa: E402
from backend.delivery.telegram.detail_xlsx import (  # noqa: E402
    build_unified_history, build_and_stamp_all,
    maybe_sync_google_sheet,
)
from backend.portfolio.position_store.mark_to_market import (  # noqa: E402
    mark_to_market as _mark_to_market,
    validate_position_freshness as _validate_freshness,
    validate_payload_asof_matches_today as _validate_payload_asof,
)


def _plain_exit_reason(raw: object) -> str:
    """A18 · plain-English exit reason · no '→ TK.NS · Xpp alpha' jargon.

    Shared sanitizer for BOTH the keep_rows path AND the Registry-sync
    path in the Exit History (90d) sheet builder. Every reason string
    that reaches the operator MUST pass through here.
    """
    _s = str(raw or "").strip()
    if not _s:
        return "Closed (no reason recorded)"
    _u = _s.upper()
    if "STOP_LOSS_HIT" in _u or "STOP LOSS" in _u:
        return "Stop loss hit"
    if "TIME_STOP" in _u or "TIME STOP" in _u:
        return "Time stop reached"
    if "TRAILING" in _u and "STOP" in _u:
        return "Trailing stop hit"
    if "PROFIT_TAKE" in _u or "PROFIT TAKE" in _u:
        return "Profit target hit"
    if "→" in _s:
        _m = re.search(
            r"→\s*([A-Z][A-Z0-9\-&]+)(?:\.NS|\.BO)?\b[^\d\-\+]*"
            r"([\-\+][\d\.]+\s*pp)?", _s)
        if _m:
            _new_tk = _m.group(1)
            _delta = _m.group(2) or ""
            return (f"Rotated to {_new_tk} · better setup ({_delta})"
                    if _delta else f"Rotated to {_new_tk}")
        # arrow but no ticker · strip everything after arrow
        return _s.split("→")[0].strip() or "Rotated to a better opportunity"
    # Also strip stray "alpha" / "pp" jargon from otherwise plain reasons
    if " alpha" in _s.lower() or "Xpp" in _s or "xpp" in _s:
        _cleaned = _s.replace("Xpp", "").replace("xpp", "")
        _cleaned = re.sub(r"\s*·\s*\d+pp\s*alpha", "", _cleaned)
        _cleaned = re.sub(r"\s+alpha", "", _cleaned, flags=re.IGNORECASE)
        return _cleaned.strip() or "Closed"
    return _s


def _load_env() -> None:
    for name in (".env.telegram", ".env"):
        p = _ROOT / name
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip(); v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)
    # Aliases (mirror UX030 sender)
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        for a in ("TOKEN", "BOT_TOKEN", "TELEGRAM_TOKEN"):
            if os.environ.get(a):
                os.environ["TELEGRAM_BOT_TOKEN"] = os.environ[a]; break
    if not os.environ.get("TELEGRAM_CHAT_ID"):
        for a in ("CHAT_ID", "CHAT", "TELEGRAM_CHAT"):
            if os.environ.get(a):
                os.environ["TELEGRAM_CHAT_ID"] = os.environ[a]; break
    m = re.search(r"\d{6,}:[A-Za-z0-9_-]{20,}", os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    if m:
        os.environ["TELEGRAM_BOT_TOKEN"] = m.group(0)


def _send_document(token: str, chat_id: str, file_path: Path,
                       caption: str = "") -> tuple[bool, str]:
    """Upload a file to Telegram via sendDocument · used for detail reports."""
    if not file_path.exists():
        return False, f"file missing: {file_path}"
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    boundary = "----AEGISFormBoundary" + os.urandom(8).hex()
    body = []
    def _p(field, value):
        body.append(f"--{boundary}\r\n"
                       f'Content-Disposition: form-data; name="{field}"\r\n\r\n'
                       f"{value}\r\n")
    _p("chat_id", chat_id)
    if caption:
        _p("caption", caption[:1024])
        # No parse_mode · plain text · avoids Markdown-parse errors from
        # underscores in field names (Run_Type) or dashes in tickers.
    file_bytes = file_path.read_bytes()
    content_type = ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    if file_path.suffix.lower() == ".xlsx" else "text/markdown")
    body.append(f"--{boundary}\r\n"
                   f'Content-Disposition: form-data; name="document"; '
                   f'filename="{file_path.name}"\r\n'
                   f"Content-Type: {content_type}\r\n\r\n")
    # Build multipart payload as bytes
    prefix = "".join(body).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("utf-8")
    payload = prefix + file_bytes + suffix
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    # CEO 2026-11-04 · the API response carries the receipt (message_id)
    # and the HTTP status. Both used to be truncated to 120 characters
    # and then dropped entirely by the ledger, so a delivery record
    # asserted `ok: true` with nothing behind it. They are now captured
    # in _LAST_SEND for the ledger to read back.
    global _LAST_SEND
    _LAST_SEND = {"http_status": None, "telegram_ok": None,
                  "message_id": None, "error_code": None, "raw": None}
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            resp = r.read().decode("utf-8", errors="replace")
            _LAST_SEND["http_status"] = getattr(r, "status", None) or r.getcode()
        _LAST_SEND["raw"] = resp[:400]
        try:
            parsed = json.loads(resp)
            _LAST_SEND["telegram_ok"] = bool(parsed.get("ok"))
            result = parsed.get("result") or {}
            document = result.get("document") or {}
            _LAST_SEND.update(message_id=result.get("message_id"),
                              document_filename=document.get("file_name"),
                              document_bytes=document.get("file_size"))
        except Exception:
            pass
        return True, resp[:120]
    except urllib.error.HTTPError as e:
        try:
            err = e.read().decode("utf-8", errors="replace")
        except Exception:
            err = str(e)
        _LAST_SEND.update({"http_status": e.code, "telegram_ok": False,
                           "raw": err[:400]})
        try:
            _LAST_SEND["error_code"] = json.loads(err).get("error_code")
        except Exception:
            _LAST_SEND["error_code"] = e.code
        return False, f"HTTP {e.code}: {err[:200]}"
    except Exception as e:
        _LAST_SEND.update({"telegram_ok": False,
                           "error_code": type(e).__name__,
                           "raw": str(e)[:400]})
        return False, f"{type(e).__name__}: {e}"


def _telegram_accepted(body: str) -> tuple[bool, "int | None", str]:
    """Telegram's acceptance contract, in one place · CEO 2026-11-07.

    HTTP 200 alone is not delivery. The API answers 200 with
    {"ok": false, "description": ...} for a wrong chat id, a blocked
    bot and other refusals, so a status-only check reports success for a
    message nobody received. That is what let the failure-alert path
    print "sent" through five silent days, and the XLSX success path
    carried the same hole one layer over.

    Accepted means all three: status 200, body ok == true, and a
    message_id to point at afterwards. Anything else is a failure with
    the reason preserved.
    """
    try:
        payload = json.loads(body or "")
    except Exception:
        return False, None, "unparseable response: %s" % str(body)[:120]
    if not isinstance(payload, dict):
        return False, None, "unexpected response shape: %s" % str(body)[:120]
    if not payload.get("ok"):
        return False, None, "telegram ok=false: %s" % str(
            payload.get("description") or body)[:140]
    mid = (payload.get("result") or {}).get("message_id")
    if mid is None:
        return False, None, "no message_id in response: %s" % str(body)[:120]
    return True, int(mid), "message_id=%s" % mid


def _send_markdown(token: str, chat_id: str, text: str) -> tuple[bool, str]:
    if not text:
        return True, "empty"
    # Telegram hard cap 4096 · trim only if actually over
    if len(text) > 4096:
        text = text[:4080] + "\n\n...truncated"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id":                  chat_id,
        "text":                     text,
        "parse_mode":               "Markdown",
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8", errors="replace")
        _ok, _mid, _why = _telegram_accepted(body)
        if not _ok:
            return False, "not accepted by telegram: %s" % _why
        return True, _why
    except urllib.error.HTTPError as e:
        # Retry without Markdown parse if the parser trips (defense against
        # any accidental `_` / `*` in tickers or narrative).
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = str(e)
        if e.code == 400 and "parse" in err_body.lower():
            plain = urllib.parse.urlencode({
                "chat_id":                  chat_id,
                "text":                     text,
                "disable_web_page_preview": "true",
            }).encode("utf-8")
            try:
                req2 = urllib.request.Request(url, data=plain, method="POST")
                with urllib.request.urlopen(req2, timeout=30) as r:
                    body = r.read().decode("utf-8", errors="replace")
                _ok2, _mid2, _why2 = _telegram_accepted(body)
                if not _ok2:
                    return False, ("plain fallback not accepted by "
                                   "telegram: %s" % _why2)
                return True, "markdown-failed-plain-delivered: %s" % _why2
            except Exception as e2:
                return False, f"plain-fallback failed: {e2}"
        return False, f"HTTP {e.code}: {err_body[:200]}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _market_reports(market: str) -> Path:
    return _ROOT / ("usa/reports" if market == "usa" else "reports")


#: Receipt fields from the most recent _send_document call.
_LAST_SEND: dict = {}

#: Ledger schema. v2 records the receipt; v1 recorded a boolean.
DELIVERY_LEDGER_SCHEMA = "aegis.delivery.ledger.v2"


def _chat_fingerprint(chat_id: str) -> str:
    """A stable, non-reversible handle for the destination.

    The chat id identifies a private destination and must not be written
    to a tracked artifact, but an auditor still needs to tell two
    destinations apart. A truncated digest does both.
    """
    import hashlib
    if not chat_id:
        return "absent"
    return "sha256:" + hashlib.sha256(
        str(chat_id).encode("utf-8")).hexdigest()[:16]


def _file_sha256(p: "Path | None") -> "str | None":
    import hashlib
    try:
        if p is None or not p.exists():
            return None
        h = hashlib.sha256()
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def record_attachment_delivery(market: str, attachment: "Path | None",
                                sent_ok: bool, chat_id: str = "",
                                detail: str = "") -> dict:
    """Ledger v2 · one record per per-market attachment actually sent.

    WHY · CEO 2026-11-04
    --------------------
    The v1 record for the 2026-11-04 India run was, in full:

        {"kind": "unified_xlsx",
         "file": "reports/telegram/aegis_history.xlsx",
         "ok": true, "gsheets": false}

    Three things wrong with it as evidence. It names the UNIFIED
    workbook, which the delivery contract forbids sending
    (AEGIS_MASTER_PROMPT.md:318) - the sends are per-market, so the
    ledger contradicted the behaviour it recorded. It carries no market,
    so an auditor cannot tell which attachments went. And `ok` is the
    sender's own boolean: `_send_document` receives a Telegram response
    containing `message_id`, and the ledger threw it away.

    This records what was sent, to where, and what Telegram answered.
    """
    rec = {
        "ts_utc":              datetime.now(timezone.utc).isoformat(),
        "engine":              "aegis.delivery.telegram.xlsx.v2",
        "schema":              DELIVERY_LEDGER_SCHEMA,
        "kind":                "per_market_xlsx",
        "market":              str(market).lower(),
        "attachment_filename": attachment.name if attachment else None,
        "attachment_path":     (str(attachment.relative_to(_ROOT)).replace("\\", "/")
                                if attachment and _ROOT in attachment.parents
                                else (str(attachment) if attachment else None)),
        "attachment_sha256":   _file_sha256(attachment),
        "attachment_bytes":    (attachment.stat().st_size
                                if attachment and attachment.exists() else None),
        "telegram_chat_id":    _chat_fingerprint(chat_id),
        "message_id":          _LAST_SEND.get("message_id"),
        "http_status":         _LAST_SEND.get("http_status"),
        "telegram_ok":         _LAST_SEND.get("telegram_ok"),
        "telegram_filename":   _LAST_SEND.get("document_filename"),
        "telegram_bytes":      _LAST_SEND.get("document_bytes"),
        "delivered_at_utc":    (datetime.now(timezone.utc).isoformat()
                                if sent_ok else None),
        "error_code":          _LAST_SEND.get("error_code"),
        "sender_ok":           bool(sent_ok),
        "detail":              (detail or "")[:200] or None,
    }
    # A record that claims delivery must carry a receipt. Saying so in
    # the record itself is what lets an auditor spot the gap without
    # having to know this module.
    rec["receipt_verified"] = bool(sent_ok and rec["telegram_ok"]
                                    and rec["message_id"] is not None)
    _append_delivery_ledger(rec)
    return rec


def send_certified_workbook(market: str, asof: str, attachment: Path,
                            sha256: str, runtime: Path) -> dict:
    """Send the already validated bytes once, under the caller's execution lock."""
    from backend.shared.atomic_io import write_text_atomic

    expected = _ROOT / "reports" / "telegram" / f"aegis_{market}_{asof}.xlsx"
    if attachment.resolve() != expected.resolve() or _file_sha256(attachment) != sha256:
        raise RuntimeError(f"published workbook does not match certified bytes: {attachment}")
    _load_env()
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        raise RuntimeError("Telegram bot token or destination is missing in the project environment")

    def verified_receipt():
        for ledger in sorted((_ROOT / "reports").glob("telegram_command_center_*.jsonl"), reverse=True):
            # newest entry first: after a deliberate re-send the latest
            # receipt is the one that describes what the operator holds
            for line in reversed(ledger.read_text(encoding="utf-8-sig").splitlines()):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (record.get("market") == market and record.get("receipt_verified") is True
                        and record.get("telegram_ok") is True and isinstance(record.get("message_id"), int)
                        and record.get("telegram_chat_id") == _chat_fingerprint(chat)
                        and record.get("attachment_filename") == attachment.name):
                    return record
        return None

    existing = verified_receipt()
    if existing:
        if existing.get("attachment_sha256") == sha256:
            return existing
        # CEO 2026-12-04 · a corrected same-day workbook is sent only when the
        # operator asks for it explicitly (aegis_run_all.py --resend); an
        # accidental second send stays refused.
        if os.environ.get("AEGIS_TELEGRAM_RESEND") != "1":
            raise RuntimeError(f"today's workbook already delivered as message {existing['message_id']} "
                               f"with different bytes · rerun with --resend to deliver the corrected one")
        print(f"  Telegram {market}: --resend · replacing message {existing['message_id']} "
              f"with the corrected workbook")
    intent = runtime / f"telegram-{market}-{asof}.pending.json"
    if intent.exists():
        raise RuntimeError(f"prior Telegram outcome is unresolved; reconcile the destination and {intent}")
    write_text_atomic(intent, json.dumps({"attachment": str(attachment), "sha256": sha256,
                                         "destination": _chat_fingerprint(chat)}) + "\n")
    ok, _ = _send_document(token, chat, attachment, f"AEGIS {market.upper()} · {asof}")
    accepted = bool(ok and _LAST_SEND.get("telegram_ok") is True
                    and isinstance(_LAST_SEND.get("message_id"), int)
                    and _LAST_SEND.get("document_filename") == attachment.name
                    and _LAST_SEND.get("document_bytes") == attachment.stat().st_size)
    record = record_attachment_delivery(market, attachment, accepted, chat_id=chat,
                                        detail="certified daily workbook")
    if not accepted:
        status = record.get("http_status")
        if isinstance(status, int) and 400 <= status < 500:
            intent.unlink()
        raise RuntimeError(f"Telegram delivery unverified (HTTP {status}, error {record.get('error_code')}); "
                           f"certified workbook retained at {attachment}")
    verified = verified_receipt()
    if not verified or verified.get("message_id") != record["message_id"]:
        raise RuntimeError(f"Telegram receipt could not be read back from the ledger; reconcile {intent}")
    intent.unlink()
    _record_heartbeat(market, asof)
    return verified


def _record_heartbeat(market: str, asof: str) -> None:
    """CEO 2026-12-03 · Guard 9 said "missed 82 trading days, last run
    2026-08-11" while India had run daily. The heartbeat was recorded only by
    the legacy send path; local runs build with --build-only and deliver
    through send_certified_workbook, which never wrote it. A verified
    certified delivery is the strongest proof the pipeline ran."""
    try:
        from backend.context.pipeline_heartbeat import record_run
        record_run(_ROOT, market, asof)
    except Exception as e:                       # the heartbeat must never block delivery
        print(f"[heartbeat] record failed · {type(e).__name__}: {e}")


def _append_delivery_ledger(record: dict) -> None:
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    p = _ROOT / "reports" / f"telegram_command_center_{date}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, default=str) + "\n")


def _send_one_market(market: str, token: str, chat_id: str) -> tuple[bool, dict]:
    reports_dir = _market_reports(market)

    # ── GUARD 6 · payload asof-freshness (post-mortem 2026-08-01) ──
    # Refuse to send if recommendations.json's asof is NOT today.
    # This closes the "restored-from-git stale payload got sent" gap.
    try:
        vpa = _validate_payload_asof(_ROOT, market)
        if vpa["verdict"] == "STALE_PAYLOAD":
            print(f"[payload_asof:{market}] REFUSED · asof={vpa['asof']} "
                    f"today={vpa['today']} ({vpa['days_stale']}d stale)")
            print(f"  · Fix: run daily pipeline "
                    f"'python -m backend.recommendation.ssot.run --market {market}' "
                    f"(may need --force if snapshot exists)")
            print(f"  · Or override with SEND_FORCE_STALE=1 env var (destructive).")
            if not os.environ.get("SEND_FORCE_STALE"):
                return False, {"market": market, "refused": "stale_payload_asof", **vpa}
        elif vpa["verdict"] == "OK":
            print(f"[payload_asof:{market}] OK · asof={vpa['asof']} (today)")
        else:
            print(f"[payload_asof:{market}] {vpa['verdict']} · continuing anyway")
    except Exception as e:
        print(f"[payload_asof:{market}] check failed · {type(e).__name__}: {e} · continuing")

    # ── PRECAUTION 1 · mark-to-market before render (post-mortem 2026-07-31) ──
    # Ensures every active position has today's actual close price · so
    # Max Gain / Max DD reflect reality (not stale 0.00% from entry-price)
    try:
        mtm = _mark_to_market(_ROOT, market)
        print(f"[mtm:{market}] repriced={mtm['n_repriced']}/{mtm['n_positions']} "
                f"missing={mtm['n_missing_price']}")
    except Exception as e:
        print(f"[mtm:{market}] failed · {type(e).__name__}: {e} · continuing anyway")

    # ── PRECAUTION 2 · freshness check · REFUSE to send if positions stale ──
    # Prevents the "0.00% Max Gain everywhere" incident from ever recurring
    try:
        v = _validate_freshness(_ROOT, market, max_stale_days=2)
        if v["verdict"] == "STALE" and v["n_stale"] > 0:
            print(f"[freshness:{market}] REFUSED · {v['n_stale']} stale positions "
                    f"(last_seen > 2 days behind asof)")
            for s in v["stale_tickers"][:5]:
                print(f"  · {s['ticker']}: last_seen={s['last_seen']} "
                        f"({s['days_behind']}d behind)")
            print(f"  · Fix: run 'python scripts/mark_to_market.py --market {market}' "
                    f"or wait for tomorrow's daily pipeline.")
            print(f"  · Or override with SEND_FORCE_STALE=1 env var (destructive).")
            if not os.environ.get("SEND_FORCE_STALE"):
                return False, {"market": market, "refused": "stale_positions", **v}
        else:
            print(f"[freshness:{market}] OK · {v['n_active']} active positions all fresh")
    except Exception as e:
        print(f"[freshness:{market}] check failed · {type(e).__name__}: {e} · continuing")

    msg, meta = load_and_render(reports_dir, market)
    if meta.get("n_recs") == 0:
        print(f"[command_center:{market}] no recs · skipping")
        return True, {"market": market, "skipped": True, **meta}
    ok, detail = _send_markdown(token, chat_id, msg)
    print(f"[command_center:{market}] chars={meta['message_chars']} "
          f"recs={meta['n_recs']} rotations={meta['n_rotations']} "
          f"actionable={meta['n_actionable']} · sent={ok}")
    if not ok:
        print(f"  detail: {detail[:180]}")
    _append_delivery_ledger({
        "ts_utc": datetime.now(timezone.utc).isoformat(),
        "engine": ENGINE_ID,
        "schema_fingerprint": SCHEMA_FINGERPRINT,
        "market": market,
        "ok": ok,
        "detail_head": detail[:200],
        **meta,
    })

    # Research Platform second message DISABLED 2026-07-30 per operator:
    # "ensure single message for india and single message for usa."
    research_ok = True

    # Detail MD per-market REMOVED 2026-08-01 · replaced by ONE unified
    # XLSX file attached once at end of main() with Date + Country + Run_Type
    # columns · appended daily to reports/telegram/aegis_history.xlsx.

    return (ok and research_ok), {
        "market":        market,
        "ok":            ok,
        "research_ok":   research_ok,
        **meta,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", choices=["india", "usa", "both"], default="both")
    # 2026-08-25 · --build-only · runs the full sheet-building pipeline
    # (Portfolio + Exit History + AEGIS History) WITHOUT posting to
    # Telegram. Used by scripts/verify_delivery.py to test A17-A24
    # checks against a fresh XLSX built with the latest code.
    ap.add_argument("--build-only", action="store_true",
                     help="build the XLSX but skip Telegram POST (verifier mode)")
    ap.add_argument("--dry-run", action="store_true",
                       help="Render + print message but do not send")
    # Operator directive 2026-08-04: "i should get on xlsx output plz, no
    # need of messages again". XLSX-only mode suppresses the compact per-
    # market Command Center message · daily delivery is the XLSX attachment
    # (+ optional caption) alone. Default ON to match new operator preference.
    ap.add_argument("--with-message", action="store_true",
                       help="Also send the compact Command Center message "
                            "(default: OFF · XLSX attachment only)")
    args = ap.parse_args()

    _load_env()
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    markets = ["india", "usa"] if args.market == "both" else [args.market]

    if args.dry_run:
        if args.with_message:
            for m in markets:
                msg, meta = load_and_render(_market_reports(m), m)
                print(f"===== DRY RUN · {m} · {meta['message_chars']} chars =====")
                print(msg)
                print()
        else:
            print(f"===== DRY RUN · XLSX-only mode · markets={markets} =====")
            print("(compact message suppressed · pass --with-message to render)")
        return 0

    # 2026-08-25 · --build-only skips Telegram token requirement · lets
    # verify_delivery.py exercise the full XLSX build + gate checks
    # locally without needing real bot credentials.
    if args.build_only:
        token = token or "BUILD_ONLY_NO_TOKEN"
        chat_id = chat_id or "0"
    if not token or not chat_id:
        print(f"[command_center] MISSING TELEGRAM tokens · skipping "
              f"(sender remains optional in CI). Requested markets: {markets}")
        return 2   # non-fatal · matches optional-step convention

    all_ok = True
    if args.with_message and not args.build_only:
        for m in markets:
            ok, _ = _send_one_market(m, token, chat_id)
            all_ok = all_ok and ok
    else:
        print(f"[command_center] XLSX-only mode · compact message skipped · "
              f"markets={markets} (pass --with-message to re-enable)")

    # ── UNIFIED XLSX · one file across all markets · attached ONCE ──
    # Operator directive 2026-08-01: "better send me that xlsx into telegram
    # daily thats it. simple format of xlsx" · "runner 1, runner 2 u can mix
    # into a column called Run_type" · "add country too" · "everyday we
    # can update same sheet".
    xlsx_ok = True
    try:
        from datetime import date as _date
        asof = _date.today().isoformat()
        # v5 · stamp regime + rank + profit-protection · then build XLSX
        # CEO 2026-11-05 · THE RENDERER COMPUTES NOTHING.
        #
        # build_and_stamp_all -> _collect_rows_for_market -> _rec_to_row
        # held the only registry mutations in this step: two
        # get_or_create sites and one close(). On 2026-11-04 that close
        # fired on PLD at 23:01:34, five minutes and twenty-six seconds
        # AFTER canonical_lifecycle_usa.json was generated at 22:56:08.
        # The sheet it rendered therefore showed a position the registry
        # had just closed, I6 refused the send, and USA delivered nothing.
        #
        # Those transitions now happen in the contract runner, before the
        # lifecycle. Here they are refused outright rather than merely
        # omitted: read_only() makes get_or_create return the existing
        # episode (or None) and close() a no-op, and anything that
        # reaches the write funnel raises RegistryWriteBlocked. A future
        # mutation added to a rendering path fails loudly instead of
        # silently re-opening this defect.
        with _oreg_ro.read_only():
            xlsx_path = build_and_stamp_all(_ROOT, asof, markets=markets)
        # Sprint H · attach operator guide to Monday caption (weekly refresher)
        try:
            from backend.delivery.telegram.operator_guide import append_to_caption as _guide
            from datetime import date as _dt
            _dow = _dt.today().isoweekday()   # 1=Mon .. 7=Sun
            _CAPTION_APPEND_GUIDE = _guide
        except Exception:
            _CAPTION_APPEND_GUIDE = None
        # Guard 7 · Context Health Monitor · every report is a guard
        # (operator directive 2026-08-05)
        try:
            from backend.context.health_monitor import (
                run_health_check as _hc, emit as _hc_emit, render_summary as _hc_render)
            # CEO 2026-10-28 · PASS THE MARKET. This was _hc(_ROOT) with no
            # market, so a USA send was graded against India's artifacts and
            # blocked on cil_run_india / health_scores_india / fii_dii_flow -
            # all 49.5 days stale on the USA runner because nothing there
            # regenerates them. That is why USA delivery has never landed.
            # India was unaffected: its own run rewrites those files first.
            _hc_market = markets[0] if len(markets) == 1 else None
            health = _hc(_ROOT, _hc_market)
            _hc_emit(_ROOT, health)
            print(f"[guard7:health] {_hc_render(health)}")
            if health.get("overall_verdict") == "RED" \
               and os.environ.get("SEND_FORCE_STALE") != "1":
                print(f"[guard7:health] BLOCKING send · {health['n_critical_fails']} "
                      f"critical engines failed. Override with SEND_FORCE_STALE=1")
                for r in health.get("critical_fails", [])[:5]:
                    print(f"    ✗ {r['path']}: {r['verdict']} · {r['reason']}")
                return 2
        except Exception as e:
            print(f"[guard7:health] check failed · {type(e).__name__}: {e} · proceeding")
        # Guard 8 · Price Integrity · superseded by Sprint M · price_integrity
        # runs INSIDE _split_and_send at line ~2900+ using the modern
        # compute()/emit()/summary_line() API. The old check_all import
        # signature no longer exists · this block is now a no-op that just
        # notes the guard runs later in the flow.
        try:
            print(f"[guard8:price] price_integrity now runs INSIDE _split_and_send · "
                  f"see reports/context/price_integrity_{{market}}.json")
        except Exception:
            pass
        # 2026-08-08 · Guard 9 · Pipeline heartbeat (operator directive after
        # silent Aug-3 pipeline miss: "pages you if a trading day passes with
        # no pipeline execution"). Emit gap alert prepended to caption so
        # operator sees it BEFORE the XLSX arrives.
        heartbeat_banner = ""
        try:
            from backend.context.pipeline_heartbeat import (
                check as _hb_check, render as _hb_render)
            for _m in markets:
                _hb = _hb_check(_ROOT, _m, asof)
                print(f"[guard9:heartbeat:{_m}] {_hb_render(_hb)}")
                if _hb["status"] in ("CRITICAL", "WARNING"):
                    heartbeat_banner += _hb["message"] + "\n"
        except Exception as e:
            print(f"[guard9:heartbeat] check failed · {type(e).__name__}: {e} · proceeding")
        # 2026-08-08 · Two-file delivery per operator directive: "send me both
        # xlsx in different timezones · usa separate, india separate."
        # Split unified aegis_history.xlsx into two market-specific files,
        # each attached as its own Telegram message with market-specific
        # timezone caption (India: IST · USA: CST + IST).
        from openpyxl import load_workbook as _lwb
        from openpyxl.styles import PatternFill as _PF
        _now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        _now_cst = datetime.now(timezone(timedelta(hours=-6)))
        _delivered_ist = _now_ist.strftime("%Y-%m-%d %H:%M IST")
        _delivered_cst = _now_cst.strftime("%Y-%m-%d %H:%M CST")
        _STATUS_FILLS_LOCAL = {
            "STRONG BUY":       _PF(start_color="70AD47", end_color="70AD47", fill_type="solid"),
            "BUY":              _PF(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid"),
            "HOLD":             _PF(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"),
            "EXIT":             _PF(start_color="F8CBAD", end_color="F8CBAD", fill_type="solid"),
            "ROTATED_SAMEDAY":  _PF(start_color="E7E6E6", end_color="E7E6E6", fill_type="solid"),
        }

        # 2026-08-08 · Config-driven largecap seed (was hardcoded)
        _INDIA_LARGECAP = set()
        try:
            import yaml as _yaml
            _tiers_path = _ROOT / "configs" / "india_universe_tiers.yaml"
            if _tiers_path.exists():
                _tiers = _yaml.safe_load(_tiers_path.read_text(encoding="utf-8")) or {}
                _INDIA_LARGECAP = set(_tiers.get("largecap_tickers") or [])
        except Exception as _e:
            print(f"[config:india_universe_tiers] load failed · {_e}")

        def _cap_size(ticker: str, market: str) -> str:
            """Return LargeCap / MidCap tag for the ticker."""
            short = str(ticker or "").replace(".NS", "").replace(".BO", "").upper()
            if market.upper() == "USA":
                return "LargeCap (S&P 500)"
            # India: NIFTY 50 = LargeCap · anything else in NIFTY 200 = MidCap
            return "LargeCap" if short in _INDIA_LARGECAP else "MidCap"

        # Sector cache (operator directive: "sector in output xlsx mandatory")
        # Populated from yfinance · persisted at reports/sector_cache.json
        _sector_cache_path = _ROOT / "reports" / "sector_cache.json"
        _sector_cache = json.loads(_sector_cache_path.read_text(encoding="utf-8")) \
                                if _sector_cache_path.exists() else {"india": {}, "usa": {}}

        _official_sectors: dict = {}

        def _sector_for(ticker: str, market: str) -> str:
            """Look up sector · cached · auto-fetch from yfinance on miss ·
            persist for next run. Operator "sector missing" · guaranteed
            self-healing: any unknown ticker gets fetched once then cached."""
            short = str(ticker or "").replace(".NS", "") \
                                     .replace(".BO", "").upper()
            mkt = market.lower()
            # CEO 2026-12-04 · official classification first (NSE industry
            # / GICS) - the same source as the canonical lifecycle.
            try:
                if mkt not in _official_sectors:
                    from backend.shared.official_sectors import classification
                    _official_sectors[mkt] = classification(_ROOT, mkt)
                from backend.shared.official_sectors import display_sector
                _off, _src = display_sector(_ROOT, mkt, short, _official_sectors[mkt])
                if _off:
                    return _off
            except Exception:
                pass
            bucket = _sector_cache.setdefault(mkt, {})
            cached = bucket.get(short) or bucket.get(str(ticker).upper())
            if cached: return cached
            # AUTO-FETCH · one-shot yfinance call · cache result (even
            # if it fails · so we don't retry every send for delisted).
            try:
                import yfinance as _yf
                from backend.ingest.ticker_health import yahoo_symbol
                _sym = yahoo_symbol(_ROOT, mkt, short)
                _info = _yf.Ticker(_sym).info or {}
                _sec = str(_info.get("sector") or "").strip()
                if _sec:
                    bucket[short] = _sec
                    try:
                        _sector_cache_path.write_text(
                            json.dumps(_sector_cache, indent=2,
                                       ensure_ascii=False),
                            encoding="utf-8")
                    except Exception:
                        pass
                    return _sec
            except Exception:
                pass
            # Miss stays missing this run · next-day seeding job can fix
            return "—"

        # Action explanations for the Action column (operator: "actions needed
        # short explanation · enter buy zone means to buy on that days?")
        _ACTIONS = {
            "STRONG BUY":      "Enter today · top pick · high conviction",
            "BUY":             "Enter or add · in buy zone",
            "HOLD":            "Hold · no action needed today",
            "EXIT":            "Sell/rotate today · closed position",
            "ROTATED_SAMEDAY": "Not held · same-day rotation artifact",
        }

        # 2026-08-25 · lru_cache · same (ticker, date) called dozens of times
        # per sender run · caching cuts 50 file opens to N (one per ticker).
        from functools import lru_cache as _lru_cache
        @_lru_cache(maxsize=2048)
        def _parquet_close(ticker: str, market: str, target_date: str) -> float | None:
            """Latest parquet close on or before target_date · source of truth."""
            import pandas as _pd
            short = str(ticker or "").replace(".NS", "").replace(".BO", "").upper()
            base = "usa/data/raw/us" if market.upper() == "USA" else "data/raw/india"
            p = _ROOT / base / f"{short}_D1.parquet"
            if not p.exists(): return None
            try:
                d = _pd.read_parquet(p)
                col = "close" if "close" in d.columns else "Close"
                d.index = _pd.to_datetime(d.index).strftime("%Y-%m-%d")
                if target_date in d.index: return float(d.loc[target_date, col])
                earlier = [dt for dt in d.index if dt <= target_date]
                return float(d.loc[earlier[-1], col]) if earlier else None
            except Exception:
                return None

        def _parquet_prev_close(ticker: str, market: str, target_date: str) -> float | None:
            """Trading day close STRICTLY BEFORE target_date · fixes Today Move
            lag bug where Prev Close was stamped when row was written and
            never re-derived for the observation date. CEO audit fix 2026-08-10."""
            import pandas as _pd
            short = str(ticker or "").replace(".NS", "").replace(".BO", "").upper()
            base = "usa/data/raw/us" if market.upper() == "USA" else "data/raw/india"
            p = _ROOT / base / f"{short}_D1.parquet"
            if not p.exists(): return None
            try:
                d = _pd.read_parquet(p)
                col = "close" if "close" in d.columns else "Close"
                d.index = _pd.to_datetime(d.index).strftime("%Y-%m-%d")
                strictly_before = [dt for dt in d.index if dt < target_date]
                return float(d.loc[strictly_before[-1], col]) if strictly_before else None
            except Exception:
                return None

        def _split_and_send(mkt_label: str, mkt_key: str, caption_body: str):
            # 2026-08-25 · STALE-DATA GRACEFUL SKIP · CEO directive
            # "if usa data pipeline broken upstream, don't hard-fail CI ·
            # skip gracefully with informative log". Prevents the
            # AEGIS USA CI FAILED · send: failure loop when upstream
            # usa_daily.py hasn't refreshed recommendations.json in days.
            _recs_p = (_ROOT / ("usa/reports/recommendations.json"
                                if mkt_key.lower() == "usa"
                                else "reports/recommendations.json"))
            if _recs_p.exists():
                try:
                    import json as _js_stale
                    _recs_d = _js_stale.loads(_recs_p.read_text(encoding="utf-8"))
                    _recs_asof = str(_recs_d.get("asof", ""))[:10]
                    from datetime import date as _d_stale, timedelta as _td_stale
                    _today = _d_stale.today()
                    try:
                        _recs_d_iso = _d_stale.fromisoformat(_recs_asof)
                        _stale_days = (_today - _recs_d_iso).days
                    except ValueError:
                        _stale_days = 999
                    # 2026-08-25 · threshold tightened from > 4 to >= 3 ·
                    # USA recs at 2026-08-21 vs today 2026-08-25 = 4 days ·
                    # previous > 4 rule didn't fire · CI kept failing. Now
                    # a 3-day-stale market skips gracefully.
                    if _stale_days >= 3:
                        print(f"[stale-data-skip:{mkt_key}] recommendations.json "
                              f"asof={_recs_asof} · stale {_stale_days} days · "
                              f"workbook blocked: upstream recommendations need refresh")
                        return False
                except Exception as _e_stale:
                    print(f"[stale-data-skip:{mkt_key}] check failed · "
                          f"{type(_e_stale).__name__}: {_e_stale}")
                    return False
            else:
                print(f"[stale-data-skip:{mkt_key}] recommendations.json missing")
                return False
            src_wb = _lwb(xlsx_path)
            src_ws = src_wb["AEGIS Daily"] if "AEGIS Daily" in src_wb.sheetnames else src_wb.active
            h = [c.value for c in src_ws[1]]
            c_ctry = h.index("Country") + 1
            c_st = h.index("Status") + 1
            c_tk = h.index("Ticker") + 1
            c_date = h.index("Date") + 1
            c_recommended = h.index("Recommended") + 1 if "Recommended" in h else None
            c_entry = h.index("Entry Price") + 1 if "Entry Price" in h else None
            c_current = h.index("Current Price") + 1 if "Current Price" in h else None
            c_perf = h.index("Current Perf %") + 1 if "Current Perf %" in h else None
            c_exit_pnl = h.index("Exit P&L %") + 1 if "Exit P&L %" in h else None
            c_conf = h.index("Confidence %") + 1 if "Confidence %" in h else None
            c_stop = h.index("Stop Loss") + 1 if "Stop Loss" in h else None
            c_t1 = h.index("Target 1") + 1 if "Target 1" in h else None
            c_t2 = h.index("Target 2") + 1 if "Target 2" in h else None
            c_alerts = h.index("Alerts") + 1 if "Alerts" in h else None
            c_sector_existing = h.index("Sector") + 1 if "Sector" in h else None
            c_prev_close = h.index("Prev Close") + 1 if "Prev Close" in h else None
            c_today_move = h.index("Today Move %") + 1 if "Today Move %" in h else None

            # Load PRIORITY_MATRIX + DECISION vocab BEFORE row iteration
            # so History-sheet row loop can resolve decisions
            PRIORITY_MATRIX = {}
            # 2026-08-14 · Sprint K Part 28 · binding risk signals list.
            # If any of these strings appear in the Alerts column, priority
            # is forced to bucket R (Risk Controller veto · highest priority).
            BINDING_RISK_SIGNALS: list[str] = []
            try:
                import yaml as _yaml
                _pm_path = _ROOT / "configs" / "priority_matrix.yaml"
                if _pm_path.exists():
                    _pm = _yaml.safe_load(_pm_path.read_text(encoding="utf-8")) or {}
                    for bucket, d in (_pm.get("buckets") or {}).items():
                        PRIORITY_MATRIX[bucket] = (
                            d.get("urgency", ""), d.get("reason", ""),
                            d.get("action", ""), d.get("review", ""),
                            d.get("color", "F2F2F2"),
                        )
                    BINDING_RISK_SIGNALS = [str(s).upper()
                                                    for s in (_pm.get("binding_risk_signals") or [])]
            except Exception as _e:
                print(f"[config:priority_matrix] load failed · {_e}")
            PRIORITY_FILLS = {k: _PF(start_color=v[4], end_color=v[4], fill_type="solid")
                                     for k, v in PRIORITY_MATRIX.items()}

            DECISION_RULES = []
            DECISION_COLORS = {}
            try:
                import yaml as _yaml
                _dv_path = _ROOT / "configs" / "decision_vocabulary.yaml"
                if _dv_path.exists():
                    _dv = _yaml.safe_load(_dv_path.read_text(encoding="utf-8")) or {}
                    DECISION_RULES = _dv.get("rules") or []
                    DECISION_COLORS = _dv.get("colors") or {}
            except Exception as _e:
                print(f"[config:decision_vocabulary] load failed · {_e}")

            # 2026-08-14 · operator-approved 6-tier color scheme (msg 380)
            # Load configs/decision_colors.yaml · classify each row by DECISION
            # family · row color + sort by tier_rank. Config-driven per no-hardcode rule.
            DECISION_TIERS: dict = {}     # tier_key -> full tier dict
            TIER_MATCH_ORDER: list = []   # ordered list of tier_keys to walk
            TIER_LEGEND_HEADING = "COLOR LEGEND · row color = actionable priority"
            try:
                import yaml as _yaml
                _dc_path = _ROOT / "configs" / "decision_colors.yaml"
                if _dc_path.exists():
                    _dc = _yaml.safe_load(_dc_path.read_text(encoding="utf-8")) or {}
                    DECISION_TIERS = _dc.get("tiers") or {}
                    TIER_MATCH_ORDER = _dc.get("match_order") or list(DECISION_TIERS.keys())
                    TIER_LEGEND_HEADING = _dc.get("legend_heading") or TIER_LEGEND_HEADING
            except Exception as _e:
                print(f"[config:decision_colors] load failed · {_e}")

            def _canonical_tier_rank(status) -> int:
                """Sort rank for a status · one owner, in config.

                Delegates to backend.delivery.decision_tiers so the
                status -> tier mapping lives in
                configs/decision_colors.yaml under `status_tiers` and
                nowhere else. An unmapped status gets
                `unknown_tier_rank`, which sits above every real tier, so
                it sorts LAST and is never favourable.
                """
                try:
                    from backend.delivery import decision_tiers as _dt
                    return _dt.tier_rank(_ROOT, status)
                except Exception:
                    # Fail unfavourable, never to the front of the list.
                    return 99

            def _decision_tier(decision_text: str, is_new_position: bool) -> str:
                """Return one of the tier keys (strong_buy/buy/new/hold/exit/closed)
                by walking match_order and matching Decision keywords (uppercase)
                or the trigger_on_new_position flag."""
                dt_up = str(decision_text or "").upper()
                for tier_key in TIER_MATCH_ORDER:
                    tier = DECISION_TIERS.get(tier_key) or {}
                    if tier.get("trigger_on_new_position") and is_new_position:
                        return tier_key
                    for kw in (tier.get("keywords_any") or []):
                        if kw.upper() in dt_up:
                            return tier_key
                # Ultimate fallback: hold (yellow)
                return "hold" if "hold" in DECISION_TIERS else next(iter(DECISION_TIERS.keys()), "hold")

            def _resolve_decision(action, inv_quality, status):
                a = str(action or "").strip()
                iq = str(inv_quality or "").strip()
                for rule in DECISION_RULES:
                    m = rule.get("match") or {}
                    if not m:
                        return rule.get("decision", "—"), rule.get("color", "gray")
                    if "action" in m and m["action"] != a:
                        continue
                    if "inv_quality_in" in m and iq not in m["inv_quality_in"]:
                        continue
                    return rule.get("decision", "—"), rule.get("color", "gray")
                return "— UNKNOWN", "gray"

            # Execution Decision Layer config (2026-08-09)
            EXEC_CFG = {}
            try:
                import yaml as _yaml
                _ex_path = _ROOT / "configs" / "execution_windows.yaml"
                if _ex_path.exists():
                    EXEC_CFG = _yaml.safe_load(_ex_path.read_text(encoding="utf-8")) or {}
            except Exception as _e:
                print(f"[config:execution_windows] load failed · {_e}")

            def _next_review_date(review_str, from_date_iso):
                offsets = (EXEC_CFG.get("review_offsets") or {})
                key = str(review_str or "").strip().upper()
                offset = offsets.get(key)
                if offset is None or offset == "null": return ""
                if offset == 0: return from_date_iso
                try:
                    from datetime import date as _dtc, timedelta as _tdc
                    d = _dtc.fromisoformat(from_date_iso[:10])
                    added = 0
                    while added < offset:
                        d += _tdc(days=1)
                        if d.weekday() < 5: added += 1
                    return d.isoformat()
                except Exception:
                    return ""

            def _execution_window(action):
                a = str(action or "").strip()
                for rule in (EXEC_CFG.get("execution_windows") or []):
                    m = rule.get("match") or {}
                    if not m: return rule.get("window", "—")
                    if "action" in m and m["action"] != a: continue
                    return rule.get("window", "—")
                return "—"

            def _price_trigger(action, stop_v, t1_v, curr_v):
                triggers = (EXEC_CFG.get("price_triggers") or {})
                cfg = triggers.get(str(action or "").strip())
                if not cfg: return ""
                source = cfg.get("source")
                label = cfg.get("label", "")
                price = {"stop": stop_v, "target_1": t1_v, "current": curr_v}.get(source)
                if not isinstance(price, (int, float)) or price <= 0: return ""
                return f"{label} {price:.2f}"

            # Filter rows by market
            keep_rows = [row for row in src_ws.iter_rows(min_row=2, values_only=False)
                                    if str(row[c_ctry-1].value or "").upper() == mkt_key.upper()]
            # CEO 2026-09-01 STRENGTHENED CONTRACT · R1 must be completely
            # absent from delivered workbook · source-level filter so R1
            # rows never reach the AEGIS History sheet in the first place.
            # Historical R1 remains preserved in opportunity_registry.jsonl
            # + reports/audit/r1_producer_audit_*.json for audit purposes.
            try:
                from backend.delivery.canonical.retirement import retired_runners as _r1_ret
                _retired_set = _r1_ret(_ROOT)
            except Exception:
                _retired_set = set()
            if _retired_set:
                _c_run_src = h.index("Run_Type") + 1 if "Run_Type" in h else None
                if _c_run_src is not None:
                    _pre = len(keep_rows)
                    keep_rows = [
                        row for row in keep_rows
                        if str(row[_c_run_src - 1].value or "").strip().upper()
                            not in _retired_set
                    ]
                    _n_scrubbed = _pre - len(keep_rows)
                    if _n_scrubbed > 0:
                        print(f"[xlsx:{mkt_key}] R1-retirement source filter · "
                              f"scrubbed {_n_scrubbed} rows (retired={sorted(_retired_set)})")

            # 2026-08-14 · operator directives:
            #   1. "usa list is very big still in xlsx"
            #   2. "we switched to s&P 500 large cap, why we need still old
            #       stocks like trv and all"
            #
            # Root cause: source workbook keeps ALL 507 USA universe-scan rows
            # daily. Also historical position_store carries pre-S&P-500-switch
            # tickers (TRV · V · etc. from earlier universe) that are no longer
            # in the active universe.
            #
            # Filter = CANONICAL_SET  INTERSECT  CURRENT_UNIVERSE_SET
            #   canonical  = v3-selected ∪ position_store (active + exited + history)
            #   universe   = today's active tickers from usa/reports/universe.json
            #                (currently S&P 500 large cap · 500-ish tickers)
            # Historical tickers no longer in the S&P 500 = dropped.
            # India already has ~15 selected only · this filter is a no-op there.
            if mkt_key.upper() == "USA":
                import json as _json
                _canonical: set = set()
                # a. Currently selected candidates (v3)
                _v3 = _ROOT / "usa" / "reports" / "recommendations_v3.json"
                if _v3.exists():
                    try:
                        _d = _json.loads(_v3.read_text(encoding="utf-8"))
                        for _r in (_d.get("recommendations") or []):
                            _tk = str(_r.get("ticker") or "").upper()
                            if _tk: _canonical.add(_tk)
                    except Exception:
                        pass
                # b. Any ticker ever in position_store (active + exited)
                _pos = _ROOT / "usa" / "reports" / "position_store" / "usa" / "positions.json"
                if _pos.exists():
                    try:
                        _pd = _json.loads(_pos.read_text(encoding="utf-8"))
                        for _tk in (_pd.get("positions") or {}).keys():
                            _canonical.add(str(_tk).upper())
                        for _e in (_pd.get("exited") or []):
                            _tk = str(_e.get("ticker") or "").upper()
                            if _tk: _canonical.add(_tk)
                    except Exception:
                        pass
                # c. (removed 2026-08-14 · operator: "we switched to S&P 500
                #     large cap, why we need still old stocks like TRV")
                # history.jsonl is a raw event log · contains pre-switch
                # position openings (Jul 29 TRV, V, HON etc. from earlier
                # universe experiments). Using it re-surfaces stale tickers
                # the operator no longer wants to see. Only positions.json
                # (managed by portfolio_manager · reflects current era) is
                # the authoritative "what am I holding" source.

                # d. Current active universe (S&P 500) · intersect to drop
                # historical tickers no longer in the universe.
                _current_universe: set = set()
                _uni = _ROOT / "usa" / "reports" / "universe.json"
                if _uni.exists():
                    try:
                        _ud = _json.loads(_uni.read_text(encoding="utf-8"))
                        for _t in (_ud.get("tickers") or []):
                            _sym = _t.get("symbol") if isinstance(_t, dict) else str(_t)
                            if _sym:
                                _current_universe.add(str(_sym).upper())
                    except Exception:
                        pass
                # Also add v3 selected as guaranteed-present · even if universe
                # file happens to be stale · today's selections are authoritative.
                _v3_set: set = set()
                if _v3.exists():
                    try:
                        _d = _json.loads(_v3.read_text(encoding="utf-8"))
                        for _r in (_d.get("recommendations") or []):
                            _tk = str(_r.get("ticker") or "").upper()
                            if _tk: _v3_set.add(_tk)
                    except Exception:
                        pass
                _effective_universe = (_current_universe | _v3_set) if _current_universe else _canonical
                _final_set = _canonical & _effective_universe
                _before = len(keep_rows)
                _dropped_stale = _canonical - _effective_universe   # observability
                keep_rows = [row for row in keep_rows
                                    if str(row[c_tk-1].value or "").upper() in _final_set]
                print(f"[xlsx:USA] canonical∩universe filter · {_before} -> {len(keep_rows)} rows "
                      f"(canonical={len(_canonical)} · universe={len(_current_universe)} · "
                      f"final={len(_final_set)} · dropped-as-out-of-universe={len(_dropped_stale)})")
                if _dropped_stale:
                    _sample = sorted(_dropped_stale)[:10]
                    print(f"[xlsx:USA]   dropped historical (not in current universe): "
                          f"{_sample}{'...' if len(_dropped_stale) > 10 else ''}")

            # 2026-08-15 · Section 5 · SKIP rows NEVER appear in the primary
            # portfolio table. SKIP means "not an investment" · showing it as
            # a decision would corrupt portfolio P&L + confuse the operator.
            # SKIP candidates go to a separate research dataset (see
            # reports/research/skip_candidates_{market}.jsonl) so opportunity-
            # cost analysis stays possible without polluting portfolio counts.
            _skipped_rows = [row for row in keep_rows
                                       if str(row[c_st-1].value or "").upper() == "SKIP"]
            _before_skip = len(keep_rows)
            keep_rows = [row for row in keep_rows
                                if str(row[c_st-1].value or "").upper() != "SKIP"]
            if _skipped_rows:
                _skip_out = (_ROOT / "reports" / "research" /
                                    f"skip_candidates_{mkt_key.lower()}.jsonl")
                _skip_out.parent.mkdir(parents=True, exist_ok=True)
                try:
                    import json as _jj
                    with _skip_out.open("a", encoding="utf-8") as _sf:
                        for _sr in _skipped_rows:
                            _sf.write(_jj.dumps({
                                "asof":   str(_sr[c_date-1].value or "")[:10],
                                "ticker": str(_sr[c_tk-1].value or ""),
                                "runner": str(_sr[3].value or "") if len(_sr) > 3 else "",
                                "status": "SKIP",
                                "current_price": _sr[c_current-1].value if c_current else None,
                                "note":   "Filtered from portfolio table · opportunity-cost tracking only",
                            }, default=str) + "\n")
                    print(f"[xlsx:{mkt_key}] SKIP filter · {_before_skip} -> {len(keep_rows)} rows "
                          f"({len(_skipped_rows)} SKIP moved to {_skip_out.relative_to(_ROOT)})")
                except Exception as _e:
                    print(f"[xlsx:{mkt_key}] SKIP research write failed · {_e}")

            # Write market-specific XLSX file · adds "Cap Size" column at end
            from openpyxl import Workbook as _WB
            out_path = xlsx_path.parent / f"aegis_history_{mkt_key.lower()}.xlsx"
            wb2 = _WB()
            ws2 = wb2.active
            ws2.title = f"AEGIS {mkt_key.upper()}"
            # Header + new columns (Cap Size + Opp Age)
            # Opp Age: NEW = row_date == Recommended date · OLD = held from prior day
            # (operator: "if I open sheet on monday, I might see new buy options
            # to invest if I missed old opportunities")
            new_h = list(h) + [
                "Cap Size", "Opp Age",
                "Investability", "Inv Verdict",
                "🎯 DECISION", "Urgency", "Reason", "Action", "Review",
                "Price Trigger", "Next Review", "Execution Window",
            ]
            for c, name in enumerate(new_h, start=1):
                cell = ws2.cell(1, c, name)
                cell.fill = HEADER_FILL if 'HEADER_FILL' in globals() else _PF(
                    start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                cell.font = _Font(bold=True, color="FFFFFF", size=11)
            # Column widths from source
            from openpyxl.utils import get_column_letter as _gcl_src
            for i in range(1, len(h)+1):
                c_letter = _gcl_src(i)
                if c_letter in src_ws.column_dimensions:
                    ws2.column_dimensions[c_letter].width = src_ws.column_dimensions[c_letter].width
            # New Cap Size column width
            from openpyxl.utils import get_column_letter as _gcl
            ws2.column_dimensions[_gcl(len(new_h))].width = 18
            # Data rows · backfill Sector + repair stale Current Price
            latest_date = max((str(r[c_date-1].value or "")[:10] for r in keep_rows), default="")
            for r_idx, row in enumerate(keep_rows, start=2):
                tk = row[c_tk-1].value
                status = row[c_st-1].value
                # CEO audit fix 2026-08-10 · unconditional Current/Prev/Perf/TodayMove
                # recompute from PARQUET at row's Date · applies to ALL statuses
                # (was previously skipped for EXIT rows · leaving stale carry-forward)
                row_dt_str = str(row[c_date-1].value or "")[:10]
                entry_v = row[c_entry-1].value if c_entry else None
                # Current price at row's date
                live_curr = _parquet_close(tk, mkt_key, row_dt_str) if row_dt_str else None
                repaired_current = round(live_curr, 2) if live_curr else None
                # Perf = (Current - Entry) / Entry · always recomputed
                repaired_perf = None
                if repaired_current and isinstance(entry_v, (int, float)) and entry_v > 0:
                    repaired_perf = round((repaired_current - entry_v) / entry_v * 100, 2)
                # Prev Close = strictly-before close of row's date
                live_prev = _parquet_prev_close(tk, mkt_key, row_dt_str) if row_dt_str else None
                repaired_prev_close = round(live_prev, 2) if live_prev else None
                # Today Move = (Current - Prev) / Prev · always recomputed
                repaired_today_move = None
                if repaired_current is not None and repaired_prev_close is not None \
                        and repaired_prev_close > 0:
                    repaired_today_move = round(
                        (repaired_current - repaired_prev_close) / repaired_prev_close * 100, 2)

                for c_idx, cell in enumerate(row, start=1):
                    val = cell.value
                    if c_sector_existing and c_idx == c_sector_existing and not val:
                        val = _sector_for(tk, mkt_key)
                    if repaired_current is not None and c_idx == c_current:
                        val = repaired_current
                    if repaired_perf is not None and c_idx == c_perf:
                        val = repaired_perf
                    if repaired_prev_close is not None and c_prev_close and c_idx == c_prev_close:
                        val = round(repaired_prev_close, 2)
                    if repaired_today_move is not None and c_today_move and c_idx == c_today_move:
                        val = repaired_today_move
                    ws2.cell(r_idx, c_idx, val)
                # 9 appended columns · positions counted from END
                if not hasattr(_split_and_send, "_inv_loaded"):
                    _split_and_send._inv_map_for_sheet2 = {}
                    try:
                        _inv_path = _ROOT / "reports" / f"investability_{mkt_key.lower()}.json"
                        if _inv_path.exists():
                            _inv_data = json.loads(_inv_path.read_text(encoding="utf-8"))
                            for r in (_inv_data.get("results") or []):
                                _split_and_send._inv_map_for_sheet2[r["ticker"]] = {
                                    "score": r["score"], "verdict": r["verdict"]
                                }
                    except Exception:
                        pass
                    _split_and_send._inv_loaded = True
                _inv_s2 = _split_and_send._inv_map_for_sheet2.get(tk, {})
                inv_v_score = _inv_s2.get("score")
                inv_v_verdict = _inv_s2.get("verdict", "")

                # Classify Priority + derive decision fields for History too
                _row_status = row[c_st-1].value
                _row_entry = row[c_entry-1].value if c_entry else None
                _row_current = row[c_current-1].value if c_current else None
                _pnl_pct_hist = None
                if isinstance(_row_entry, (int, float)) and _row_entry > 0 \
                        and isinstance(_row_current, (int, float)):
                    _pnl_pct_hist = (_row_current - _row_entry) / _row_entry * 100
                # 2026-08-25 · HOTFIX · entry_dt was defined AT LINE 1036 but
                # USED at line 1003 (_hist_same_day check) causing
                # UnboundLocalError on USA sender · crashing full 47-min run.
                # Move assignment above first use.
                entry_dt = (str(row[c_recommended-1].value or "")[:10]
                            if c_recommended else "")
                row_dt = str(row[c_date-1].value or "")[:10]

                def _hist_classify(st, iv, pnl, is_same_day=False, alerts=""):
                    q_high = iv in ("🏆 QUALITY", "✓ OK")
                    q_mid = iv == "⚠ MARGINAL"
                    q_low = iv == "✗ AVOID"
                    pnl_neg = isinstance(pnl, (int, float)) and pnl < 0
                    if st == "ROTATED_SAMEDAY": return "J"
                    if st == "EXIT" and is_same_day: return "J"
                    # 2026-08-14 Sprint K Part 28 · Risk Controller veto for History
                    # rows too · same rule as _classify_priority.
                    _alerts_up = str(alerts or "").upper()
                    for _sig in BINDING_RISK_SIGNALS:
                        if _sig in _alerts_up:
                            return "R"
                    if st == "EXIT":
                        return "H" if q_high else "I"
                    if st == "STRONG BUY" and iv == "🏆 QUALITY": return "A"
                    if st in ("BUY", "STRONG BUY") and q_high: return "B"
                    if st in ("BUY", "STRONG BUY") and q_low: return "F"
                    if st == "HOLD" and q_high and pnl_neg: return "C"
                    if st == "HOLD" and q_high: return "D"
                    if q_mid: return "E"
                    if q_low and pnl_neg: return "G"
                    if q_low: return "F"
                    return "E"

                # 2026-08-14 · same-day detection · source has NO "Exit Date"
                # column · derive from row Date when Status==EXIT (matches
                # main-loop convention). Fixes the same phantom-column bug
                # as the KPI aggregator hotfix.
                _hist_ed = str(row[c_date-1].value or "")[:10] if (_row_status == "EXIT" and c_date) else ""
                _hist_same_day = bool(_hist_ed and entry_dt and _hist_ed == entry_dt[:10])
                # Read alerts for History rows so Risk Controller veto also
                # fires here (Sprint K Part 28).
                _hist_alerts = row[c_alerts-1].value if c_alerts else ""
                hist_bucket = _hist_classify(_row_status, inv_v_verdict, _pnl_pct_hist,
                                                                 is_same_day=_hist_same_day,
                                                                 alerts=_hist_alerts)
                _matrix_h = PRIORITY_MATRIX.get(hist_bucket,
                                                                ("—", "—", "—", "—", "F2F2F2"))
                h_urg, h_rea, h_act, h_rev, _ = _matrix_h
                h_decision, _ = _resolve_decision(h_act, inv_v_verdict, _row_status)
                # 2026-08-14 · Sprint K Part 28 · apply same Decision overrides
                # as the Portfolio-sheet path so both sheets tell the same story.
                if hist_bucket == "R":
                    _au = str(_hist_alerts or "").upper()
                    _sig = next((s for s in BINDING_RISK_SIGNALS if s in _au), "HARD STOP")
                    h_decision = f"🔴 EXIT · {_sig.replace('_',' ').title()} · IMMEDIATE"
                elif hist_bucket == "J":
                    h_decision = "⚪ ARTIFACT · not held"
                elif hist_bucket in ("I", "H"):
                    h_decision = "🔴 EXIT"      # 2026-08-20 · one-word · CLOSED collapsed

                # Write 12 appended columns (positions from END)
                # Compute Execution Layer for History rows too
                h_stop = row[c_stop-1].value if c_stop else None
                h_t1 = row[c_t1-1].value if c_t1 else None
                h_price_trig = _price_trigger(h_act, h_stop, h_t1, _row_current)
                h_next_rev = _next_review_date(h_rev, str(row[c_date-1].value or "")[:10]) \
                                     if h_act not in ("CLOSED", "IGNORE") else ""
                h_exec_win = _execution_window(h_act)

                ws2.cell(r_idx, len(new_h) - 11, _cap_size(tk, mkt_key))
                # entry_dt and row_dt already defined earlier in this iteration
                # (moved up as part of the UnboundLocalError hotfix)
                # 2026-08-15 · Section 12 · Opportunity Status vocabulary
                # NEW      · row_dt == entry_dt (genuine first appearance)
                # EXISTING · row_dt > entry_dt (position rolled forward)
                # RE-ENTRY · derived from position_store exited history
                # (RE-ENTRY detection deferred to next wave · needs exit-set
                # cross-check per row · current NEW/EXISTING is the P0 fix.)
                if row_dt and entry_dt and row_dt == entry_dt:
                    opp_age = "🆕 NEW"
                elif row_dt and entry_dt and row_dt > entry_dt:
                    opp_age = "EXISTING"
                else:
                    opp_age = "EXISTING"   # fallback · no first-day distinction
                ws2.cell(r_idx, len(new_h) - 10, opp_age)
                ws2.cell(r_idx, len(new_h) - 9, inv_v_score)
                ws2.cell(r_idx, len(new_h) - 8, inv_v_verdict)
                ws2.cell(r_idx, len(new_h) - 7, h_decision)
                ws2.cell(r_idx, len(new_h) - 6, h_urg)
                ws2.cell(r_idx, len(new_h) - 5, h_rea)
                ws2.cell(r_idx, len(new_h) - 4, h_act)
                ws2.cell(r_idx, len(new_h) - 3, h_rev)
                ws2.cell(r_idx, len(new_h) - 2, h_price_trig)
                ws2.cell(r_idx, len(new_h) - 1, h_next_rev)
                ws2.cell(r_idx, len(new_h), h_exec_win)
                if status in _STATUS_FILLS_LOCAL:
                    fill = _STATUS_FILLS_LOCAL[status]
                    for c in range(1, len(new_h)+1):
                        ws2.cell(r_idx, c).fill = fill
            ws2.freeze_panes = "D2"

            # ═══════════════════════════════════════════════════════════════
            # SHEET 1 · PORTFOLIO GLANCE · operator directive: current XLSX is
            # a transaction log · unusable for P&L glance. Add a top sheet
            # with aggregates + one row per CURRENT position.
            # ═══════════════════════════════════════════════════════════════
            portfolio_ws = wb2.create_sheet("Portfolio", 0)
            # Build one row per unique (Ticker, Run_Type) using LATEST date state
            # 2026-08-26 · was hardcoded c_run = 4 (Country) → every Portfolio
            # Runner column showed "INDIA"/"USA" instead of "R1"/"R2". Real
            # Run_Type is at index of "Run_Type" (5 in current schema · but
            # schema evolves · look up dynamically). Also broke I11 · CANBK
            # missing entry_price flagged because (Ticker, "INDIA") dedup
            # picked a different row than (Ticker, "R2") would have.
            c_run = h.index("Run_Type") + 1 if "Run_Type" in h else 5
            latest_by_ticker = {}
            for r in keep_rows:
                key = (r[c_tk-1].value, str(r[c_run-1].value or ""))
                dt = str(r[c_date-1].value or "")[:10]
                if key not in latest_by_ticker or dt > latest_by_ticker[key][0]:
                    latest_by_ticker[key] = (dt, r)
            positions = [(dt, r) for (dt, r) in latest_by_ticker.values()]

            # 2026-08-12 CEO fix · P0-3 exclude ARTIFACTS from open/closed
            # counts + P1-5 formal P&L / win-rate definitions.
            #
            # Formal definitions (this is the SSoT for the caption + KPI band):
            #   Position P&L (%)         = per-position price change (unweighted)
            #   Realized P&L (sum)       = SUM of Exit P&L across CLOSED trades
            #                              (excludes ARTIFACT · excludes ROTATED_SAMEDAY)
            #   Unrealized P&L (sum)     = SUM of live P&L across ACTIVE positions
            #                              (excludes ARTIFACT · excludes ROTATED_SAMEDAY)
            #   Combined                 = Realized + Unrealized (sum of position %s,
            #                              NOT portfolio-weighted return · see caveat)
            #   Win rate                 = WINS / (WINS + LOSSES)
            #     where WIN = pnl > +0.01% · LOSS = pnl < -0.01% · FLAT = else
            #     ARTIFACT + ROTATED_SAMEDAY are EXCLUDED from all counters.
            # NOTE · a portfolio-weighted return would need per-position sizing
            # which we do not yet emit into the sheet. TODO after Sprint L.
            realized_sum = 0.0; n_realized = 0
            unrealized_sum = 0.0; n_unrealized = 0
            n_win = 0; n_loss = 0; n_flat = 0
            n_artifact = 0
            # 2026-08-21 · operator flagged "P&L says LICI top but row shows EXIT" ·
            # root cause was a single portfolio-wide best_pos/worst_pos being
            # visually paired with the Realized row while actually tracking the
            # best of BOTH buckets. Split into per-bucket bests so the label
            # next to Realized only refers to closed trades, and the label next
            # to Unrealized only refers to open positions.
            best_realized = ("", 0.0); worst_realized = ("", 0.0)
            best_unreal   = ("", 0.0); worst_unreal   = ("", 0.0)
            # 2026-08-21 · Wave 1 · rolling 90-day Exit P&L tracker.
            # Operator: "IN FINAL XLSX U NEED TO SHOW LAST 3 MONTHS P&L FOR
            # CLOSED STOCKS ONLY · PLZ ENSURE THAT TRACKING ONLY · U DONT
            # NEED TO SHOW STOCKS". Aggregate sum + count + win rate over
            # closed exits with row_date within last 90 days of asof.
            from datetime import date as _date_cls, timedelta as _td
            try:
                _asof_dt = _date_cls.fromisoformat(str(latest_date)[:10])
            except (TypeError, ValueError):
                _asof_dt = _date_cls.today()
            _90d_cutoff = _asof_dt - _td(days=90)
            r90_sum = 0.0; r90_n = 0; r90_win = 0; r90_loss = 0
            r90_best = ("", 0.0); r90_worst = ("", 0.0)
            # 2026-08-13 CEO bug fix · previous code used h.index("Recommended Date")
            # and h.index("Exit Date") which don't exist in source header
            # (real column is "Recommended" · there is no "Exit Date" column
            # at all · exit_date is derived on the fly from Date+Status).
            # Result: _row_is_artifact was always False · KPI showed
            # "0 same-day rotations" even when ~23 rows had ARTIFACT decisions.
            _c_rec_date = h.index("Recommended") + 1 if h and "Recommended" in h else None
            _c_date     = c_date   # row date · used as exit_date when status==EXIT
            for dt, r in positions:
                status = r[c_st-1].value
                # ARTIFACT detection · same rule as Priority J:
                #   status == ROTATED_SAMEDAY
                #   OR (status == EXIT AND row Date == Recommended date) · same-day rotation
                _entry_dt = r[_c_rec_date-1].value if _c_rec_date else None
                _exit_dt  = r[_c_date-1].value if (status == "EXIT" and _c_date) else None
                _row_is_artifact = (
                    status == "ROTATED_SAMEDAY"
                    or (_entry_dt and _exit_dt and str(_entry_dt)[:10] == str(_exit_dt)[:10])
                )
                if _row_is_artifact:
                    n_artifact += 1
                    continue   # do NOT contribute to open/closed/win-rate stats

                pnl = None
                is_realized = False
                if status == "EXIT" and c_exit_pnl:
                    v = r[c_exit_pnl-1].value
                    if isinstance(v, (int, float)):
                        pnl = v; realized_sum += v; n_realized += 1
                        is_realized = True
                        # 2026-08-21 · Wave 1 · roll into 90d window if recent
                        try:
                            _row_d = _date_cls.fromisoformat(str(dt)[:10])
                            if _row_d >= _90d_cutoff:
                                r90_sum += v; r90_n += 1
                                if v > 0.01: r90_win += 1
                                elif v < -0.01: r90_loss += 1
                                _tk_v = r[c_tk-1].value
                                if v > r90_best[1]:  r90_best  = (_tk_v, v)
                                if v < r90_worst[1]: r90_worst = (_tk_v, v)
                        except (TypeError, ValueError):
                            pass
                elif status != "EXIT":
                    entry_v = r[c_entry-1].value if c_entry else None
                    tk = r[c_tk-1].value
                    live = _parquet_close(tk, mkt_key, dt)
                    if live and isinstance(entry_v, (int, float)) and entry_v > 0:
                        pnl = round((live - entry_v) / entry_v * 100, 2)
                        unrealized_sum += pnl; n_unrealized += 1
                if pnl is not None:
                    if pnl > 0.01: n_win += 1
                    elif pnl < -0.01: n_loss += 1
                    else: n_flat += 1
                    tk_v = r[c_tk-1].value
                    if is_realized:
                        if pnl > best_realized[1]:  best_realized = (tk_v, pnl)
                        if pnl < worst_realized[1]: worst_realized = (tk_v, pnl)
                    else:
                        if pnl > best_unreal[1]:    best_unreal   = (tk_v, pnl)
                        if pnl < worst_unreal[1]:   worst_unreal  = (tk_v, pnl)
            combined = realized_sum + unrealized_sum
            n_total = n_realized + n_unrealized
            # Win rate denominator excludes flats (per formal definition above)
            _win_denom = max(1, n_win + n_loss)
            win_rate = round(n_win / _win_denom * 100, 1)

            # Portfolio header + KPI banner
            portfolio_ws.merge_cells("A1:L1")
            portfolio_ws["A1"] = f"AEGIS {mkt_key} PORTFOLIO · as of {latest_date or 'today'}"
            portfolio_ws["A1"].font = _Font(bold=True, size=14, color="FFFFFF")
            portfolio_ws["A1"].fill = HEADER_FILL if 'HEADER_FILL' in globals() else _PF(
                start_color="1F4E78", end_color="1F4E78", fill_type="solid")
            portfolio_ws["A1"].alignment = _Align(horizontal="center", vertical="center")
            portfolio_ws.row_dimensions[1].height = 28

            # 2026-08-12 P0-3 · KPI banner shows ARTIFACTS on their own row.
            # 2026-08-15 Section 6 · P&L 2-way separation (SKIP tracked in
            # research file · never included in portfolio P&L):
            #   A. Exit P&L    · closed positions · entry → exit price
            #   B. Active P&L  · active positions · entry → latest price
            # 'closed'/'open' counts EXCLUDE artifacts + SKIP by definition.
            # 2026-08-21 · SKIP dataset tile removed per operator "any way we
            # are not investing, then dont show in portfolio" · research
            # file at reports/research/skip_candidates_*.jsonl persists.
            # 2026-08-21 · label pairs each P&L row with a best/worst FROM THE
            # SAME BUCKET so operator can't misread a still-open winner (LICI
            # HOLD +7.92%) as a closed realized winner.
            def _fmt(pair, empty="—"):
                if not pair[0]: return empty
                return f"{pair[0]} {pair[1]:+.2f}%"
            # 2026-08-21 · operator vocab: "active P&L, exit P&L makes sense".
            # Rename Realized→Exit, Unrealized→Active so labels match the
            # section banners the operator scans daily (EXISTING POSITIONS
            # = active · EXIT · REFERENCE ONLY = exits).
            _r90_win_pct = (round(r90_win / max(1, r90_win + r90_loss) * 100, 1)
                              if (r90_win + r90_loss) else 0.0)
            # 2026-08-21 · Wave 4 · NEW opportunity visibility panel.
            # Operator directive §30 + "new stocks is not flowing day by day
            # is my strong feeling · check throughly plz". Compute today's
            # NEW opportunity summary + zero-reason explanation and surface
            # it as the FIRST KPI row · operator sees NEW status at a glance.
            # 2026-08-21 · NEW-opportunity Strong Guard.
            # Operator directive: "build strong guard for new recommendation
            # engine". Wraps Wave 4/5/6 chain (NEW + Rotation + Ops) with
            # pre/post validation, 3 retries + exponential backoff, held-
            # penalty rotation force (fixes "same stocks daily"), and
            # fallback to last-good diagnostic snapshot on total failure.
            # Guard emits reports/context/new_opp_guard_health_{mkt}.json.
            _guard_summary = "GUARD · unavailable"
            _guard_note    = ""
            _new_summary = "NEW · pending guard"
            _new_detail  = ""
            _rotate_summary = "ROTATE · pending guard"
            _rotate_detail  = ""
            _ops_summary = ""
            _ops_warn    = ""
            # 2026-08-25 · build-only mode skips the 10-min guarded_run · uses
            # whatever intelligence JSON is already on disk. Cuts verify cycle
            # from ~10min to ~30s. Fresh intelligence still runs in normal
            # CI mode (no flag). Operator can run verify locally without
            # waiting for shadow scoring.
            _build_only_here = bool(getattr(args, "build_only", False))
            try:
                from backend.recommendation.new_opp_guard import (
                    guarded_run, summary_line as _guard_line,
                )
                if _build_only_here:
                    print(f"[build-only:{mkt_key}] SKIPPING guarded_run · reading existing intelligence")
                    # Fake a "GREEN attempts=0" guard health so KPI banner renders
                    class _FakeHG:
                        verdict = "GREEN"; attempts = 0; n_new_today = 0
                        n_rotation_suggestions = 0; n_daily_warnings = 0
                        held_penalty_applied = False; held_penalty_promoted = 0
                        degraded_from_previous_day = False
                        notes = "build-only mode · guard skipped"
                        error_history = []
                    _hg = _FakeHG()
                else:
                    _hg = guarded_run(_ROOT, mkt_key.lower(), latest_date)
                _guard_summary = _guard_line(_hg) if hasattr(_hg, 'verdict') else "GREEN"
                _guard_note = _hg.notes or "; ".join(_hg.error_history[:2])
                # After guard runs · pull the just-emitted diagnostics
                from backend.research import (
                    new_opportunity_diagnostic as _nod,
                    rotation_engine as _rot,
                    daily_ops_diagnostic as _dod,
                )
                _diag = _nod.compute(_ROOT, mkt_key.lower(), latest_date)
                _new_summary = _nod.summary_line(_diag)
                _new_detail = (" · ".join(
                    f"{c['runner']}·{c['ticker']}·rank {c.get('rank') or '?'}"
                    for c in _diag.top_new[:5])
                                     if _diag.n_new_today > 0
                                     else (_diag.zero_reason or "no candidates cleared gates"))
                _rep = _rot.compute(_ROOT, mkt_key.lower(), latest_date)
                _rotate_summary = _rot.summary_line(_rep)
                _rotate_detail = (" · ".join(
                    f"{s['existing_ticker']}→{s['new_ticker']} "
                    f"(+{s.get('alpha_delta_pp') or 0}pp)"
                    for s in _rep.suggestions[:3])
                                          if _rep.n_suggestions > 0
                                          else (_rep.reason_if_zero or ""))
                _ops = _dod.compute(_ROOT, mkt_key.lower(), latest_date)
                _ops_summary = _dod.summary_line(_ops)
                _ops_warn = (f"{len(_ops.warnings)} warnings · " +
                                    "; ".join(_ops.warnings[:2])
                                    if _ops.warnings else "no warnings")
            except Exception as _e:
                _guard_note = f"guard error · {type(_e).__name__}: {_e}"
            # 2026-08-21 · Wave 7 · acceptance-gate regression (§32-§35).
            # Runs LAST · consumes prior diagnostics · verdict shown in KPI
            # banner. Non-blocking · operator still sees the XLSX. Failing
            # checks land in reports/context/wave_regression_{market}.json.
            _reg_summary = ""
            _reg_detail  = ""
            try:
                from backend.research import wave_regression as _wreg
                _wrp = _wreg.compute(_ROOT, mkt_key.lower(), latest_date)
                _wreg.emit(_ROOT, _wrp)
                _reg_summary = _wreg.summary_line(_wrp)
                _fails = [c for c in _wrp.checks if c.get("status") == "FAIL"]
                _warns = [c for c in _wrp.checks if c.get("status") == "WARN"]
                if _fails:
                    _reg_detail = " · ".join(
                        f"[{c['code']}] {c['detail'][:60]}" for c in _fails[:3])
                elif _warns:
                    _reg_detail = " · ".join(
                        f"[{c['code']}] {c['detail'][:60]}" for c in _warns[:3])
                else:
                    _reg_detail = "all Wave 1-6 invariants hold"
            except Exception as _e:
                _reg_detail = f"regression check error · {type(_e).__name__}: {_e}"
            # Part 26 · Investability Shadow diagnostic (2026-08-21).
            # Reads the shadow diagnostic emitted by new_opp_guard's parallel
            # chain · surfaces "how much would investability change today".
            _inv_summary = "invest · shadow off"
            _inv_detail  = ""
            try:
                import json as _json
                _inv_p = (_ROOT / "reports" / "context"
                                / f"investability_shadow_diagnostic_{mkt_key.lower()}.json")
                if _inv_p.exists():
                    _idata = _json.loads(_inv_p.read_text(encoding="utf-8"))
                    _mode = "ENFORCE" if _idata.get("enforce_gate") else "SHADOW"
                    _inv_summary = (f"[{_mode}] scored={_idata.get('n_scored',0)} · "
                                            f"pass={_idata.get('n_would_pass',0)} · "
                                            f"fail={_idata.get('n_would_fail',0)}")
                    _rej = _idata.get("would_reject_from_recs") or []
                    _disc = _idata.get("top_discoveries") or []
                    _parts = []
                    if _rej:
                        _parts.append(f"would-reject: " + ", ".join(
                            f"{r['ticker']}({r.get('score','?')})" for r in _rej[:3]))
                    if _disc:
                        _parts.append(f"discoveries: " + ", ".join(
                            f"{r['ticker']}({r.get('score','?')})" for r in _disc[:3]))
                    _inv_detail = " · ".join(_parts) or "no material differences"
            except Exception as _e:
                _inv_detail = f"shadow read error · {type(_e).__name__}: {_e}"
            # 2026-08-24 · KPI BANNER SIMPLIFIED · operator: "toomuch of
            # confusion, multiple columns" + "what u decide tell me instead
            # of asking me". Collapsed 6 diagnostic panels (NEW OPP + ROTATE
            # + OPS + ACCEPTANCE + GUARD + INVESTABILITY) into ONE
            # 🩺 AEGIS HEALTH row. Full detail lives in an APPENDIX section
            # at the bottom for anyone who wants to drill in.
            # Also added: 🔬 SUGGESTED NEW row surfacing the top 3
            # investability-shadow discoveries the recommender missed.
            def _worst_verdict(*verdicts):
                order = {"RED": 3, "FAIL": 3, "❌": 3,
                             "YELLOW": 2, "WARN": 2, "⚠️": 2,
                             "GREEN": 1, "PASS": 1, "✅": 1}
                best = 1
                for v in verdicts:
                    for k, sc in order.items():
                        if k in str(v or ""): best = max(best, sc); break
                return "❌ RED" if best == 3 else "⚠️ YELLOW" if best == 2 else "✅ GREEN"
            _health_verdict = _worst_verdict(
                _guard_summary, _reg_summary, _ops_summary, _new_summary)
            _health_line = (f"{_health_verdict} · "
                                    f"NEW={_new_summary.split('·')[0].strip() if 'NEW' in _new_summary else '?'} · "
                                    f"ROT={_rotate_summary.split('·')[0].strip() if 'ROTATE' in _rotate_summary else '?'} · "
                                    f"GUARD={_guard_summary.split('·')[0].strip()} · "
                                    f"REG={_reg_summary.split('·')[0].strip()}")
            _health_detail = (f"full detail in APPENDIX at bottom · panels: "
                                       f"NEW·ROTATE·OPS·ACCEPTANCE·GUARD·INVESTABILITY")

            # Pull top 3 shadow discoveries for the SUGGESTED NEW row
            _sug_summary = "SUGGESTED · no discoveries"
            _sug_detail  = ""
            try:
                import json as _json
                _inv_p2 = (_ROOT / "reports" / "context"
                                 / f"investability_shadow_diagnostic_{mkt_key.lower()}.json")
                if _inv_p2.exists():
                    _ish = _json.loads(_inv_p2.read_text(encoding="utf-8"))
                    _disc = _ish.get("top_discoveries") or []
                    if _disc:
                        _sug_summary = f"SUGGESTED · {len(_disc)} high-quality picks the recommender missed"
                        _sug_detail = " · ".join(
                            f"{d['ticker']}({d.get('score',0):.0f}·{d.get('verdict','')})"
                            for d in _disc[:3])
                    else:
                        _sug_summary = "SUGGESTED · no discoveries above threshold"
            except Exception:
                pass

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · CLEAN LAYOUT · operator: "just table / same like
            # exit sheet / another two rows for analysis thats it at top /
            # analysis bring to top and rest all table at bottom / very
            # clean and neat correct"
            #
            # Row 1: Title (already set at line 1131)
            # Row 2: Analysis line 1 · Active count + Unrealized P&L + Today's P&L
            # Row 3: Analysis line 2 · Positive P&L + Negative P&L
            # Row 4: BLANK (spacer)
            # Row 5: Column headers (visible cols only, hidden cols skipped)
            # Row 6+: ONE continuous table · row colors signal type
            #        (purple = SUGGESTED NEW, bright purple = NEW today,
            #         green = ACTIVE) · no section banners between rows
            # EXIT rows go ONLY to Exit History (90d) sheet · never here.
            # ─────────────────────────────────────────────────────────

            # 2026-08-26 · CEO CORRECTNESS FIX · Portfolio summary was
            # counting HISTORY OBSERVATIONS (571 rows India · 90 rows USA)
            # instead of unique currently-active Position IDs (122 India ·
            # 62 USA). The accumulated ±849%/-773% P&L totals were noise
            # from repeated daily snapshots · not real portfolio return.
            #
            # New logic (per CEO directive):
            #   1. Source of truth = Registry (opportunity_id · lifecycle-aware)
            #   2. Active count = unique Position IDs where is_active()=True
            #   3. Per-position: (Current - Entry) / Entry from parquet
            #   4. Skip STALE positions (parquet gap > 5 cal days)
            #   5. SUGGESTED / SHADOW never counted in P&L
            #   6. Aggregate = mean per-position pct (equal-weight · until
            #      real capital weights available)
            #   7. Realized (last 90d) computed from Registry CLOSED events
            _today_moves: list = []
            _active_pnls: list = []
            _stale_positions: int = 0
            _realized_pnls: list = []
            try:
                from backend.research import opportunity_registry as _oreg_sum
                from datetime import date as _d_sum, timedelta as _td_sum
                _reg_sum = _oreg_sum.load_all(_ROOT)
                _today_iso = str(latest_date or _d_sum.today().isoformat())[:10]
                _stale_cutoff = (_d_sum.fromisoformat(_today_iso)
                                  - _td_sum(days=5)).isoformat()
                _realized_cutoff = (_d_sum.fromisoformat(_today_iso)
                                     - _td_sum(days=90)).isoformat()
                _seen_pids: set = set()
                for _opps in _reg_sum.values():
                    for _o in _opps:
                        if _o.market.lower() != mkt_key.lower(): continue
                        _pid = getattr(_o, "opportunity_id", None) or \
                               f"{_o.ticker}_{_o.runner}_{_o.created_date}"
                        if _pid in _seen_pids: continue
                        _seen_pids.add(_pid)
                        _tk_s = _o.ticker
                        _cd_s = str(_o.created_date or "")[:10]
                        # Realized (last 90d)
                        # 2026-08-26 · CEO reconciliation fix · exclude
                        # ROTATED_SAMEDAY (created == closed) same-day
                        # artifacts to match Exit History sheet's exclusion.
                        # Previously Registry (41 · included artifacts) vs
                        # Exit History (28 · filtered artifacts) diverged.
                        if (_o.status in ("CLOSED", "EXIT")
                            and _o.closed_date
                            and str(_o.closed_date)[:10] >= _realized_cutoff
                            and str(_o.closed_date)[:10] != _cd_s):
                            _xd = str(_o.closed_date)[:10]
                            _ep_r = _parquet_close(_tk_s, mkt_key, _cd_s)
                            _xp_r = _parquet_close(_tk_s, mkt_key, _xd)
                            if (isinstance(_ep_r, (int,float)) and _ep_r > 0
                                and isinstance(_xp_r, (int,float))):
                                _realized_pnls.append((_xp_r - _ep_r) / _ep_r * 100)
                            continue
                        elif (_o.status in ("CLOSED", "EXIT")
                              and _o.closed_date
                              and str(_o.closed_date)[:10] == _cd_s):
                            # Same-day artifact · skip entirely
                            continue
                        # Active P&L · only currently-active positions
                        if not _o.is_active(): continue
                        _ep = _parquet_close(_tk_s, mkt_key, _cd_s)
                        if not (isinstance(_ep, (int,float)) and _ep > 0): continue
                        _live = _parquet_close(_tk_s, mkt_key, _today_iso)
                        if _live is None:
                            _stale_positions += 1
                            continue
                        # Stale check · parquet's latest date must be recent
                        from pathlib import Path as _P_s
                        _tk_clean = _tk_s.upper().replace(".NS","").replace(".BO","")
                        _p_path = (_ROOT / ("usa/data/raw/us" if mkt_key.lower()=="usa"
                                            else "data/raw/india")
                                   / f"{_tk_clean}_D1.parquet")
                        if _p_path.exists():
                            try:
                                import pandas as _pd_s
                                _df_s = _pd_s.read_parquet(_p_path)
                                _last_date = str(_df_s.index.max())[:10]
                                if _last_date < _stale_cutoff:
                                    _stale_positions += 1
                                    continue
                            except Exception:
                                pass
                        _pnl = (_live - _ep) / _ep * 100
                        _active_pnls.append(_pnl)
                        _prev = _parquet_prev_close(_tk_s, mkt_key, _today_iso)
                        if _prev and _prev > 0:
                            _today_moves.append((_live - _prev) / _prev * 100)
            except Exception as _e_sum:
                print(f"[portfolio_summary:{mkt_key}] Registry aggregation failed · "
                      f"{type(_e_sum).__name__}: {_e_sum} · falling back to XLSX rows")
                # Fallback · but dedupe by ticker to avoid double-counting
                _seen_tk: set = set()
                for _r_a in keep_rows:
                    _st_a = str(_r_a[c_st-1].value or "").upper()
                    if _st_a == "EXIT": continue
                    _tk_a = str(_r_a[c_tk-1].value or "").upper()
                    if not _tk_a or _tk_a in _seen_tk: continue
                    _seen_tk.add(_tk_a)
                    _e_a  = _r_a[c_entry-1].value if c_entry else None
                    _dt_a = str(_r_a[c_date-1].value or "")[:10] if c_date else ""
                    if isinstance(_e_a, (int, float)) and _e_a > 0:
                        _live_a = _parquet_close(_tk_a, mkt_key, _dt_a)
                        if _live_a:
                            _active_pnls.append((_live_a - _e_a) / _e_a * 100)
                            _prev_a = _parquet_prev_close(_tk_a, mkt_key, _dt_a)
                            if _prev_a and _prev_a > 0:
                                _today_moves.append((_live_a - _prev_a) / _prev_a * 100)

            _n_active = len(_active_pnls)
            _avg_pnl  = (sum(_active_pnls) / _n_active) if _n_active else 0
            _today_avg = (sum(_today_moves) / len(_today_moves)) if _today_moves else 0
            _pos = [p for p in _active_pnls if p > 0]
            _neg = [p for p in _active_pnls if p < 0]
            _n_realized = len(_realized_pnls)
            _realized_sum = round(sum(_realized_pnls), 2) if _realized_pnls else 0.0
            _realized_wr = (round(
                sum(1 for p in _realized_pnls if p > 0.5) / _n_realized * 100, 1)
                if _n_realized else 0.0)

            # Row 2 · CURRENT scope primary + scope-labelled Realized 90d
            # reference (locked I25 validator requires the reference to
            # reconcile with the Exit-History body row count · numbers
            # use RAW counting rule that matches I25's body scan).
            portfolio_ws.merge_cells("A2:L2")
            _stale_note = f" · ⚠ {_stale_positions} stale" if _stale_positions else ""
            _r2_text = (
                f"🟢 Active (current): {_n_active} positions  ·  "
                f"Unrealized P&L: {_avg_pnl:+.2f}%  ·  "
                f"Today's P&L: {_today_avg:+.2f}%  ·  "
                f"Realized 90d — historical · see Exit History sheet — "
                f"({_n_realized} exits · WR {_realized_wr}% · "
                f"P&L {_realized_sum:+.2f}%){_stale_note}")
            _r2 = portfolio_ws.cell(2, 1, _r2_text)
            _r2.font = _Font(bold=True, size=11, color="1F4E78")
            _r2.alignment = _Align(horizontal="left", vertical="center")
            _r2.fill = _PF(start_color="E7EEF7", end_color="E7EEF7", fill_type="solid")
            portfolio_ws.row_dimensions[2].height = 20

            # Row 3 · Positive + Negative (equal-weight aggregate · no capital weights yet)
            portfolio_ws.merge_cells("A3:L3")
            _pos_avg = round(sum(_pos) / len(_pos), 2) if _pos else 0
            _neg_avg = round(sum(_neg) / len(_neg), 2) if _neg else 0
            _r3 = portfolio_ws.cell(3, 1,
                f"✅ Positive: {len(_pos)} pos · avg +{_pos_avg:.2f}%  ·  "
                f"❌ Negative: {len(_neg)} pos · avg {_neg_avg:.2f}%  ·  "
                f"(equal-weight · capital weights TBD)")
            _r3.font = _Font(bold=True, size=11, color="1F4E78")
            _r3.alignment = _Align(horizontal="left", vertical="center")
            _r3.fill = _PF(start_color="E7EEF7", end_color="E7EEF7", fill_type="solid")
            portfolio_ws.row_dimensions[3].height = 20

            # Row 4 · blank spacer
            portfolio_ws.row_dimensions[4].height = 8

            # Row 5 · column headers (position table starts here)
            _pos_header_row = 5

            # 2026-08-10 · CEO review fixes (semantic separation):
            #   1. Lifecycle column · NEW/ACTIVE/CLOSED (separate from Runner Status)
            #      Rule: EXITED only when Runner=EXIT AND Portfolio agrees (Priority I)
            #      If Priority=H (Premature Exit?) · Lifecycle=ACTIVE (portfolio challenging)
            #   2. R1/R2 Consensus column · AGREE/SPLIT/R1-only/R2-only
            #   3. Next Review = Recommended Date + horizon (stable · not sliding)
            pos_hdr = [
                # 2026-08-24 · operator: "based on which columns w eneed to
                # take decision is also very confusing for me man". Added
                # 🎯 ACTION column · ONE plain-English sentence per row so
                # operator knows exactly what to do without scanning others.
                # 2026-08-25 · Month column added per operator
                # "add month column plz" + "year also makes sense" +
                # "mm-yyyy makes sense in single column like May 2026".
                # Values formatted "August 2026" via strftime("%b %Y").
                # IDENTITY (5) · Ticker + Action + Decision + Lifecycle + Month
                "Ticker", "🎯 ACTION", "🎯 DECISION", "Lifecycle", "Month",
                # EXECUTION LAYER (3)
                "Price Trigger", "Next Review", "Execution Window",
                # META (7)
                "Runner", "R1/R2 Consensus", "Sector", "Cap", "Entry Date", "Exit Date", "Days",
                # SUPPORTING DECISION FIELDS (7)
                "Urgency", "Reason", "Action", "Review",
                "Status", "Inv Quality", "Investability",
                # PRICE + P&L (4)
                "Entry", "Current", "Exit Price", "P&L %",
                # RISK/TARGET (3)
                "Stop Loss", "Target 1", "Target 2",
                # CONTEXT (3)
                "Action Note", "Alerts", "Exit Reason",
                # 2026-08-14 Sprint K Part 28 · Wave 4 · Post-Exit Assessment
                # is analytical / research-only · NEVER a live trading
                # instruction. Live Decision column stays clean (BUY/HOLD/
                # PROTECT/EXIT/CLOSED).
                "Post-Exit Assessment",
                # 2026-08-15 · Section 13 · Decision Basis · one short reason
                # explaining WHY the Decision was reached. Deterministic ·
                # derived from lifecycle + risk + status.
                "Decision Basis",
            ]
            widths_pos = [12, 46, 24, 12, 10,       # + Month width 10
                              22, 12, 30,
                              8, 14, 22, 20, 12, 12, 8,
                              12, 20, 16, 14, 12, 14, 12,
                              12, 12, 12, 10,
                              12, 12, 12,
                              40, 40, 30,
                              32,
                              22]   # Decision Basis

            # R1/R2 consensus map · build from all keep_rows (before ticker loop)
            # (populated after keep_rows filter · so put function here · use later)
            # 2026-08-21 · Wave 2 · enriched consensus map. Operator §7 + §8 + §32:
            # "One stock = one canonical live portfolio position" · reconcile
            # R1/R2 disagreement · LUPIN R1=EXIT + R2=HOLD must not show as two
            # confusing rows. Map now carries per-ticker bucket set so the
            # write loop can tag SPLIT decisions in the Runner cell.
            def _row_bucket(_r_cells):
                _st = str((_r_cells[c_st-1].value if hasattr(_r_cells[c_st-1], 'value')
                                   else _r_cells[c_st-1]) or "").upper()
                _al_v = (_r_cells[c_alerts-1].value if c_alerts and
                            hasattr(_r_cells[c_alerts-1], 'value') else "")
                _al = str(_al_v or "").upper()
                if _st == "EXIT" or any(sig in _al for sig in BINDING_RISK_SIGNALS):
                    return "EXIT"
                if _st in ("BUY", "STRONG BUY", "ACCUMULATE", "ADD", "BUY BIG"):
                    return "ACTIVE+"
                return "ACTIVE"
            _by_ticker_runners: dict = {}
            _bucket_by_key: dict = {}
            for _r in keep_rows:
                _tk = _r[c_tk-1].value
                _rn = _r[3].value if len(_r) > 3 else None
                if _tk and _rn:
                    _rn_norm = str(_rn).upper().replace("_NEW", "")
                    _by_ticker_runners.setdefault(_tk, set()).add(_rn_norm)
                    _bucket_by_key[(str(_tk).upper(), _rn_norm)] = _row_bucket(_r)
            def _consensus(tk, this_runner):
                runners = _by_ticker_runners.get(tk, set())
                if len(runners) == 1:
                    return f"🔹 {this_runner} ONLY"
                # Both R1 + R2 present · compare their buckets
                _tk_up = str(tk).upper()
                _b_r1 = _bucket_by_key.get((_tk_up, "R1"))
                _b_r2 = _bucket_by_key.get((_tk_up, "R2"))
                if _b_r1 and _b_r2 and _b_r1 == _b_r2:
                    return f"✅ AGREE ({_b_r1})"
                if _b_r1 and _b_r2:
                    # SPLIT · operator wants to see the disagreement clearly
                    return f"⚠️ SPLIT · R1={_b_r1} · R2={_b_r2}"
                return "✅ AGREE"

            # PRIORITY_MATRIX + DECISION vocab + EXEC layer already loaded at top of _split_and_send

            # Load Investability scores (advisory · from reports/investability_{market}.json)
            _inv_map = {}
            try:
                _inv_path = _ROOT / "reports" / f"investability_{mkt_key.lower()}.json"
                if _inv_path.exists():
                    import json as _json
                    _inv_data = _json.loads(_inv_path.read_text(encoding="utf-8"))
                    for r in (_inv_data.get("results") or []):
                        _inv_map[r["ticker"]] = {"score": r["score"], "verdict": r["verdict"]}
            except Exception as _e:
                print(f"[investability] load failed: {_e}")
            # 2026-08-14 · position header row anchored to _pos_header_row
            # (was hardcoded row 7 · now shifts down to accommodate legend).
            for c, name in enumerate(pos_hdr, start=1):
                cell = portfolio_ws.cell(_pos_header_row, c, name)
                cell.font = _Font(bold=True, color="FFFFFF", size=11)
                cell.fill = HEADER_FILL if 'HEADER_FILL' in globals() else _PF(
                    start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                cell.alignment = _Align(horizontal="center", vertical="center")
                portfolio_ws.column_dimensions[_gcl_src(c)].width = widths_pos[c-1]

            # 2026-08-21 · Wave 6 · operator "toomuch of confusion, multiple
            # columns?". Aggressive slim to 10 visible columns · everything
            # else hidden (Excel Unhide reveals for audit).
            #
            # Visible (10): Ticker · Decision · Runner · Sector · Days ·
            #               Urgency · Entry · Current · P&L % · Stop Loss
            #
            # Strong-Buy vs Buy differentiation under vocab v5.0:
            #   both collapse to 🟢 ACTIVE+ in Decision · intensity shows in
            #   Urgency column (HIGH = strong · MEDIUM = normal · LOW = weak).
            # 2026-08-25 · Bloomberg-style redesign · operator asks:
            # "add sector, entry date, exit date, thats needed" +
            # "mm-yyyy too for filtering" + "add confidence plz in a column" +
            # "date sorting needed latest should come top" +
            # "dont remove color coding" (row colors preserved via tier fill).
            # Visible cols: Ticker · Decision · Month · Runner · Sector ·
            #   Entry Date · Exit Date · Days · Urgency · Entry · Current ·
            #   P&L % · Investability (as Confidence) · Stop Loss
            _HIDDEN_COL_NAMES = {
                "🎯 ACTION",              # duplicate of Decision + supporting cols
                "Lifecycle",              # redundant with Decision under v5.0
                "Price Trigger",
                "Next Review",
                "Execution Window",
                "R1/R2 Consensus",        # Runner cell shows the split tag
                "Cap",                    # Sector tells the story
                # Entry Date · UN-HIDDEN per operator
                # Exit Date · UN-HIDDEN per operator
                "Reason",                 # covered by Urgency
                "Action",
                "Review",
                "Status",                 # raw feed · not client-facing
                # Inv Quality · UN-HIDDEN as "Verdict" per operator (2026-08-25)
                # Investability · UN-HIDDEN as "Confidence" per operator
                "Exit Price",
                "Target 1",
                "Target 2",
                "Action Note",
                "Alerts",
                "Exit Reason",
                "Post-Exit Assessment",
                "Decision Basis",
            }
            for c, name in enumerate(pos_hdr, start=1):
                if name in _HIDDEN_COL_NAMES:
                    portfolio_ws.column_dimensions[_gcl_src(c)].hidden = True

            # 2026-08-14 operator-approved · sort by decision-TIER (not
            # priority bucket). Same tier logic used for row color · classifier
            # walks match_order in configs/decision_colors.yaml.
            #
            # Tier ordering (top → bottom):
            #   1 strong_buy  Deep Green
            #   2 buy         Light Green
            #   3 new         Purple  (is_new_position=True)
            #   4 hold        Yellow
            #   5 exit        Light Red
            #   6 closed      Dark Red
            def _sort_key(item):
                dt, r = item
                status = r[c_st-1].value
                # Same-day rotation detection (matches KPI aggregator)
                _e_dt = r[_c_rec_date-1].value if _c_rec_date else None
                _x_dt = r[_c_date-1].value if (status == "EXIT" and _c_date) else None
                is_artifact = (
                    status == "ROTATED_SAMEDAY"
                    or (_e_dt and _x_dt and str(_e_dt)[:10] == str(_x_dt)[:10])
                )
                # P&L for within-tier sorting (best first)
                pnl = 0
                if status == "EXIT" and c_exit_pnl:
                    v = r[c_exit_pnl-1].value
                    if isinstance(v, (int, float)): pnl = v
                else:
                    entry_v = r[c_entry-1].value if c_entry else None
                    tk = r[c_tk-1].value
                    live = _parquet_close(tk, mkt_key, dt)
                    if live and isinstance(entry_v, (int, float)) and entry_v > 0:
                        pnl = round((live - entry_v) / entry_v * 100, 2)
                # ── Reproduce decision-tier from row data (mirrors write-loop) ──
                # Alerts col for risk-veto detection
                alerts_here = str(r[c_alerts-1].value if c_alerts else "").upper()
                # is_new_position · rec_dt == asof AND not an artifact/exit
                is_new = bool(_e_dt) and str(_e_dt)[:10] == str(asof)[:10] \
                             and status != "EXIT" and not is_artifact
                # Pre-classify tier without needing full decision_text · use
                # the same precedence rules as the write loop.
                # CEO 2026-11-03 · the CONDITIONS below are real precedence
                # rules and are kept. What changed is the final hop: the
                # tier now comes from configs/decision_colors.yaml via
                # backend.delivery.decision_tiers, instead of this block's
                # own private keys.
                #
                # Those keys were closed / exit / new / strong_buy / buy /
                # hold, and the config only ever defined new / active /
                # exit. Four of the six matched nothing and fell through to
                # 99, so EXIT rows sorted ABOVE every held position while
                # STRONG BUY, BUY, HOLD and closed artifacts shared one
                # undifferentiated bucket - the opposite of the config's
                # stated new < active < exit. Alias drift, same as the
                # sheet names and the `.NS` tickers.
                if is_artifact:
                    tier_status = "ARTIFACT"
                elif any(sig in alerts_here for sig in BINDING_RISK_SIGNALS):
                    tier_status = "EXIT"
                elif status == "EXIT":
                    tier_status = "EXIT"
                elif is_new:
                    tier_status = "NEW"
                else:
                    tier_status = status
                tier_rank = _canonical_tier_rank(tier_status)
                # 2026-08-25 · operator: "date sorting needed latest should
                # come top". Sort by tier_rank (section grouping) then by
                # row date DESCENDING (latest first within section) ·
                # tiebreak on best P&L.
                _dt_key = str(dt)[:10] if dt else "0"
                return (tier_rank, _dt_key * -1 if False else "", -pnl)

            positions_sorted = sorted(
                positions,
                key=lambda it: (
                    _sort_key(it)[0],       # tier_rank
                    -1 * int(str(it[0])[:10].replace("-", "")) if it[0] else 0,  # date DESC
                    _sort_key(it)[2],       # -pnl tiebreak (best P&L first)
                ),
            )

            # 2026-08-18 · Wave 3 · Section 17 · INDIGO filter.
            # Drop rows whose (mkt, runner, ticker) has a REJECTED opportunity
            # in the registry with created_date == this row's row_date. Those
            # are same-day close/rotation artifacts · must never appear in the
            # active Portfolio (would confuse operator with 'NEW + CLOSED').
            _rejected_row_keys: set = set()
            try:
                from backend.research import opportunity_registry as _oreg
                _reg = _oreg.load_all(_ROOT)
                for _opps in _reg.values():
                    for _o in _opps:
                        if _o.status == "REJECTED":
                            _rejected_row_keys.add(
                                (_o.market.lower(), _o.runner.upper(),
                                  _o.ticker.upper(), _o.created_date[:10]))
            except Exception:
                pass
            if _rejected_row_keys:
                _before_flt = len(positions_sorted)
                _kept = []
                for _item in positions_sorted:
                    _dt, _r = _item
                    _tk = str(_r[c_tk-1].value or "").upper().replace(".NS","").replace(".BO","")
                    _rn = str(_r[3].value or "").upper().replace("_NEW","")
                    _rd = str(_r[c_recommended-1].value or "")[:10] if c_recommended else ""
                    if (mkt_key.lower(), _rn, _tk, _rd) in _rejected_row_keys:
                        continue    # drop INDIGO-style rejected same-day row
                    _kept.append(_item)
                positions_sorted = _kept
                if len(positions_sorted) < _before_flt:
                    print(f"[xlsx:{mkt_key}] INDIGO filter · dropped "
                          f"{_before_flt - len(positions_sorted)} REJECTED same-day rows")

            # 2026-08-18 · Wave 3 · Section 17 · 3-section banner rows.
            # Group positions by section · order them as a flat list where
            # section transitions inject a banner-row placeholder. The write
            # loop below emits banners inline when it encounters one.
            # 2026-08-21 · Wave 3 · Portfolio sheet is JUST NEW + ACTIVE now.
            # Operator directive: "portfolio is main sheet for new and active".
            # Historical exits moved to dedicated "Exit History (90d)" sheet.
            # We keep the "ACTION REQUIRED TODAY" section for today's urgent
            # stops so operator can't miss an immediate exit signal · this is
            # today's decision, not historical reference.
            # 2026-08-25 · CLEAN LAYOUT · operator "just table like exit
            # sheet · no section banners between rows". Sections kept for
            # LOGICAL ordering only (no banner rows emitted). EXIT rows
            # excluded entirely · they live in Exit History (90d) sheet.
            # CEO 2026-09-01 · NEW rows (fresh recommendations) must be
            # visually distinct from SUGGESTED rows (research/shadow
            # candidates). Prior state: both used purple hues (D5A6EA
            # vs E9D5F5) · nearly identical to the eye. Fix: give NEW
            # a distinct light-blue (BDD7EE) so operator can tell
            # "fresh recommendation" apart from "research candidate".
            _SECTION_ORDER = [
                ("suggested_new", None, "D5A6EA", "5B2A82"),   # purple rows · research/shadow
                ("new_opps",      None, "BDD7EE", "1F4E78"),   # light-blue rows · fresh rec
                ("existing",      None, "C6EFCE", "000000"),   # green rows · held
                # "action" removed · EXIT rows go to Exit History only
                # "closed" retired · see Exit History sheet
            ]
            # 2026-08-25 v3 · A17 BULLETPROOF · earlier fixes relied on the
            # 42-ticker investability sample OR raw "Health" column. Both
            # miss tickers not in the sample (BATAINDIA/TATAPOWER).
            # Now use PRIORITY_MATRIX directly: compute the row's bucket
            # by mirroring the classifier logic, then check if bucket's
            # action is EXIT-family. Deterministic · covers every row.
            _EXIT_ACTIONS = {"EXIT", "SKIP", "CLOSED", "IGNORE"}
            _iv_verdict_map: dict = {}
            try:
                import json as _js2
                _iv_p2 = _ROOT / "reports" / f"investability_{mkt_key.lower()}.json"
                if _iv_p2.exists():
                    _iv_data2 = _js2.loads(_iv_p2.read_text(encoding="utf-8"))
                    for _r_iv in (_iv_data2.get("results") or []):
                        _iv_verdict_map[_r_iv["ticker"].upper()] = _r_iv.get("verdict", "")
            except Exception:
                pass
            # Compute live P&L for a row (used by bucket classifier)
            # 2026-08-25 v4 · FIX · raw XLSX "Current Price" is often
            # STALE (BATAINDIA showed 709 = Entry) · same source as sender
            # for ACTION column: use _parquet_close for LIVE bar close.
            def _row_live_pnl_pct(_r):
                try:
                    _e_col = h.index("Entry Price") if "Entry Price" in h else None
                    if _e_col is None: return None
                    _e = _r[_e_col].value
                    if not (isinstance(_e, (int,float)) and _e > 0): return None
                    _tk = str(_r[c_tk-1].value or "")
                    _dt = str(_r[c_date-1].value or "")[:10] if c_date else asof[:10]
                    _live = _parquet_close(_tk, mkt_key, _dt)
                    if _live is None:
                        # Fallback to XLSX Current Price
                        _cc = h.index("Current Price") if "Current Price" in h else None
                        if _cc is not None:
                            _cv = _r[_cc].value
                            if isinstance(_cv, (int,float)):
                                _live = _cv
                    if _live and _e > 0:
                        return (_live - _e) / _e * 100
                except Exception:
                    pass
                return None

            def _row_classify_bucket(_r):
                """Mirror _classify_priority logic to precompute bucket."""
                _st = str(_r[c_st-1].value or "").upper()
                _al = str(_r[c_alerts-1].value if c_alerts else "").upper()
                _tk = str(_r[c_tk-1].value or "").upper() \
                            .replace(".NS","").replace(".BO","")
                _iv = _iv_verdict_map.get(_tk, "")
                _q_high = _iv in ("🏆 QUALITY", "✓ OK")
                _q_low = _iv == "✗ AVOID"
                _pnl = _row_live_pnl_pct(_r)
                _pnl_neg = isinstance(_pnl, (int,float)) and _pnl < 0
                # Binding-risk veto → R
                if any(sig in _al for sig in BINDING_RISK_SIGNALS): return "R"
                # EXIT status routes
                if _st == "EXIT": return "H" if _q_high else "I"
                # STRUCTURAL FAILURE · Status=HOLD but neg P&L → G-family
                # (this catches BATAINDIA/TATAPOWER even when investability
                # sample doesn't have them · negative P&L on a held position
                # with no quality boost is bucket G structural failure)
                if _st in ("HOLD",) and _pnl_neg and not _q_high:
                    return "G"
                # Existing classifier rules for other cases
                if _q_low and _pnl_neg: return "G"
                if _q_low:              return "F"
                if _st == "STRONG BUY" and _iv == "🏆 QUALITY": return "A"
                if _st in ("BUY","STRONG BUY") and _q_high:    return "B"
                if _st == "HOLD" and _q_high and _pnl_neg:     return "C"
                if _st == "HOLD" and _q_high:                  return "D"
                return "E"

            def _row_section(_item):
                _dt, _r = _item
                _st = str(_r[c_st-1].value or "").upper()
                _al = str(_r[c_alerts-1].value if c_alerts else "").upper()
                _rd = str(_r[c_recommended-1].value or "")[:10] if c_recommended else ""
                _same_day = _rd == asof[:10] and _st != "EXIT"
                # 1. Binding-risk signal in Alerts → today's action (bucket R)
                if any(sig in _al for sig in BINDING_RISK_SIGNALS): return "action"
                # 2. Real Status=EXIT → closed bin (Exit History sheet)
                if _st == "EXIT": return "closed"
                # 3. Compute bucket · route based on PRIORITY_MATRIX action
                _bkt = _row_classify_bucket(_r)
                _bkt_action = (PRIORITY_MATRIX.get(_bkt) or ("","","","",""))[2].upper()
                if _bkt in ("R","G","F"): return "action"
                if _bkt in ("H","I","J"): return "closed"
                _tk_sec = str(_r[c_tk-1].value or "").upper() \
                                .replace(".NS","").replace(".BO","")
                _iv = _iv_verdict_map.get(_tk_sec, "")
                _q_low = _iv == "✗ AVOID"
                # Estimate P&L from Entry vs Current (both in source XLSX)
                _pnl_neg = False
                try:
                    _entry_col = h.index("Entry Price") if "Entry Price" in h else None
                    _curr_col  = h.index("Current Price") if "Current Price" in h else None
                    if _entry_col is not None and _curr_col is not None:
                        _e = _r[_entry_col].value; _c_v = _r[_curr_col].value
                        if isinstance(_e, (int, float)) and isinstance(_c_v, (int, float)) and _e > 0:
                            _pnl_neg = (_c_v - _e) / _e < 0
                except Exception:
                    pass
                # Bucket G · quality-avoid + negative P&L · action=EXIT
                # Bucket F · quality-avoid alone · action=SKIP
                # Both should render in ACTION section, not ACTIVE.
                if _q_low:
                    return "action"
                # 4. Same-day new-rec (rec_date == asof) → NEW section
                if _same_day: return "new_opps"
                # 5. Default · ACTIVE
                return "existing"

            # 2026-08-21 · Wave 1 + Wave 3 · investable-only + exits-off-portfolio.
            # Operator directives (2026-08-21 batch):
            #   "only investable stocks we need to see in portfolio"
            #   "portfolio is main sheet for new and active" (Wave 3)
            #   "add new sheet, show last 3 months stock by stock P&L"
            #   § 5 · "a stock cannot simultaneously be NEW and CLOSED on the
            #          same daily recommendation snapshot"
            # Drop from Portfolio sheet (Exit History sheet + research files
            # still track everything):
            #   1. EXIT rows without a today-actionable stop signal → move
            #      entirely to the dedicated Exit History (90d) sheet
            #   2. Same-day rec_dt == asof AND Status == EXIT · JIOFIN artifact
            #   3. NEW candidate rows with ✗ AVOID verdict · not investable
            # Exception: EXIT with a BINDING_RISK_SIGNAL in Alerts (stop hit
            # TODAY) stays in the "ACTION REQUIRED TODAY" section.
            _iv_col_idx = h.index("Investability") + 1 if "Investability" in h else None
            _before_flt3 = len(positions_sorted)
            _kept3 = []
            _n_exit_moved = 0; _n_same_day_artifact = 0; _n_avoid_new = 0
            for _item in positions_sorted:
                _dt2, _r2 = _item
                _st2 = str(_r2[c_st-1].value or "").upper()
                _row_dt2 = str(_dt2)[:10]
                _rec_dt2 = (str(_r2[_c_rec_date-1].value or "")[:10]
                                    if _c_rec_date else "")
                _iv2 = (str(_r2[_iv_col_idx-1].value or "")
                                    if _iv_col_idx else "")
                _al2 = (str(_r2[c_alerts-1].value or "").upper()
                                    if c_alerts else "")
                _is_same_day_artifact = (
                    _st2 == "EXIT" and _rec_dt2 and _rec_dt2 == _row_dt2)
                _is_new_avoid = (
                    _rec_dt2 == asof[:10] and _st2 != "EXIT"
                    and "AVOID" in _iv2.upper())
                _is_today_urgent_stop = (
                    _st2 == "EXIT"
                    and any(sig in _al2 for sig in BINDING_RISK_SIGNALS))
                if _is_same_day_artifact:
                    _n_same_day_artifact += 1; continue
                if _is_new_avoid:
                    _n_avoid_new += 1;         continue
                # EXIT stays only if it's a TODAY urgent stop · else goes to
                # the Exit History sheet
                if _st2 == "EXIT" and not _is_today_urgent_stop:
                    _n_exit_moved += 1;        continue
                _kept3.append(_item)
            positions_sorted = _kept3
            if (_n_exit_moved + _n_same_day_artifact + _n_avoid_new) > 0:
                print(f"[xlsx:{mkt_key}] portfolio filter · "
                      f"{_n_exit_moved} exits → Exit History sheet · "
                      f"{_n_same_day_artifact} same-day artifacts dropped · "
                      f"{_n_avoid_new} NEW·AVOID rows dropped · "
                      f"({_before_flt3} → {len(positions_sorted)})")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · A22/A24 ROOT FIX · Registry fully-closed filter.
            # If a ticker has ALL runners CLOSED in the Registry (no active
            # runner anywhere), it must never appear in Portfolio · not in
            # ACTION, ACTIVE, or NEW sections. IEX(R2)-only-CLOSED had been
            # leaking as a stale STOP_LOSS_HIT ACTION row every day.
            try:
                from backend.research import opportunity_registry as _oreg_fully
                _reg_fully = _oreg_fully.load_all(_ROOT)
                _has_active_runner: dict = {}   # {ticker: bool}
                for _opps in _reg_fully.values():
                    for _o in _opps:
                        if _o.market.lower() != mkt_key.lower(): continue
                        _tkf = _o.ticker.upper().replace(".NS","").replace(".BO","")
                        if _o.is_active():
                            _has_active_runner[_tkf] = True
                        else:
                            _has_active_runner.setdefault(_tkf, False)
                _bef_ff = len(positions_sorted)
                _kept_ff = []
                _n_fully_closed = 0
                for _item in positions_sorted:
                    _dt_ff, _r_ff = _item
                    _tk_ff = str(_r_ff[c_tk-1].value or "") \
                                    .upper().replace(".NS","").replace(".BO","")
                    if _tk_ff in _has_active_runner and \
                       _has_active_runner[_tk_ff] is False:
                        _n_fully_closed += 1
                        continue
                    _kept_ff.append(_item)
                positions_sorted = _kept_ff
                if _n_fully_closed > 0:
                    print(f"[xlsx:{mkt_key}] fully-closed filter · "
                          f"{_n_fully_closed} tickers dropped "
                          f"(all runners CLOSED in Registry) "
                          f"({_bef_ff} → {len(positions_sorted)})")
            except Exception as _e_ff:
                print(f"[xlsx:{mkt_key}] fully-closed filter skipped · "
                      f"{type(_e_ff).__name__}: {_e_ff}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-21 · Wave 2 · canonical position collapse.
            # Operator directive §7 · "One stock = one canonical live
            # portfolio position". §8 · reconcile R1/R2 disagreement.
            # §32 LUPIN test · R1=EXIT + R2=HOLD must render as ONE
            # canonical row (not two confusing independent rows).
            #
            # Consensus rules under vocab v5.0:
            #   both EXIT              → keep EXIT row · canonical EXIT
            #   one EXIT · one non-EXIT → keep non-EXIT · REVIEW tag
            #                              (conservative · operator inspects)
            #   both same bucket       → keep either (deterministic: R1 wins)
            #   different non-EXIT     → priority NEW > ACTIVE+ > ACTIVE
            #
            # The dropped row still lives in aegis_history.xlsx for audit ·
            # only the operator-facing Portfolio view collapses to one row.
            _canon_before = len(positions_sorted)
            _by_pos: dict = {}
            for _item in positions_sorted:
                _dt_c, _r_c = _item
                _tk_c = str(_r_c[c_tk-1].value or "").upper().replace(".NS","").replace(".BO","")
                _by_pos.setdefault(_tk_c, []).append(_item)
            _canonical: list = []
            _n_split_resolved = 0
            _tier_map = {"EXIT": 4, "NEW": 3, "ACTIVE+": 2, "ACTIVE": 1}
            for _tk_c, _items in _by_pos.items():
                if len(_items) == 1:
                    _canonical.append(_items[0]); continue
                # Multi-runner ticker · resolve
                def _item_bucket(_it):
                    _st_i = str(_it[1][c_st-1].value or "").upper()
                    _rd_i = (str(_it[1][_c_rec_date-1].value or "")[:10]
                                 if _c_rec_date else "")
                    _dt_i = str(_it[0])[:10]
                    if _st_i == "EXIT": return "EXIT"
                    if _rd_i == asof[:10]: return "NEW"
                    if _st_i in ("BUY", "STRONG BUY", "ACCUMULATE", "ADD", "BUY BIG"):
                        return "ACTIVE+"
                    return "ACTIVE"
                _bkts = [(_item_bucket(_it), _it) for _it in _items]
                _exit_items = [it for (b, it) in _bkts if b == "EXIT"]
                _non_exit_items = [it for (b, it) in _bkts if b != "EXIT"]
                if _exit_items and not _non_exit_items:
                    # both EXIT · keep first EXIT row (R1 wins by sort)
                    _canonical.append(_exit_items[0])
                elif _exit_items and _non_exit_items:
                    # SPLIT · keep the non-EXIT row · consensus tag added
                    # by _consensus() in the write loop
                    _canonical.append(_non_exit_items[0])
                    _n_split_resolved += 1
                else:
                    # no EXITs · pick highest-priority bucket
                    _sorted = sorted(_bkts,
                                          key=lambda bi: -_tier_map.get(bi[0], 0))
                    _canonical.append(_sorted[0][1])
                    if len({b for b, _ in _bkts}) > 1:
                        _n_split_resolved += 1
            positions_sorted = _canonical
            if _canon_before != len(positions_sorted):
                print(f"[xlsx:{mkt_key}] canonical position collapse · "
                      f"{_canon_before} → {len(positions_sorted)} rows · "
                      f"{_n_split_resolved} R1/R2 splits resolved")

            # 2026-08-25 v3 · RUNNER-AWARE dedup (bulletproof) · IEX has
            # R1 ACTIVE + R2 CLOSED · KOTAKBANK has R1 ACTIVE + R2 CLOSED.
            # Previous filter dropped these entirely (wrong) since the
            # ticker had a CLOSED entry anywhere. Now check (ticker,runner)
            # pair · a ticker only leaves the Portfolio when its OWN runner
            # is CLOSED.
            try:
                from backend.research import opportunity_registry as _oreg_dedup
                _reg_dedup = _oreg_dedup.load_all(_ROOT)
                # 2026-08-26 · CEO §L root cause · was dropping RE-ENTRY
                # tickers because _closed_pairs matched ANY (ticker, runner)
                # with a CLOSED entry. RE-ENTRIES have BOTH: an old CLOSED
                # opportunity AND a new ACTIVE one. Fix: only drop when
                # (ticker, runner) has CLOSED entries AND NO active/re-entry
                # entry · i.e., the ticker has been truly retired.
                _closed_pairs: set = set()      # ticker+runner with CLOSED
                _has_active_pairs: set = set()  # ticker+runner with ACTIVE
                for _opps in _reg_dedup.values():
                    for _o in _opps:
                        if _o.market.lower() != mkt_key.lower(): continue
                        _key = (_o.ticker.upper(),
                                _o.runner.upper().replace("_NEW", ""))
                        if _o.status == "CLOSED":
                            _closed_pairs.add(_key)
                        if _o.is_active():
                            _has_active_pairs.add(_key)
                # Retired pairs: closed AND no active/re-entry
                _retired_pairs = _closed_pairs - _has_active_pairs
                _dedup_before = len(positions_sorted)
                _kept_dd = []
                _n_dropped_closed = 0
                _dropped_tickers = []
                for _item in positions_sorted:
                    _dt_dd, _r_dd = _item
                    _tk_dd = str(_r_dd[c_tk-1].value or "").upper() \
                                    .replace(".NS", "").replace(".BO", "")
                    _rn_dd = str(_r_dd[3].value or "").upper().replace("_NEW", "")
                    if (_tk_dd, _rn_dd) in _retired_pairs:
                        _n_dropped_closed += 1
                        _dropped_tickers.append(f"{_tk_dd}({_rn_dd})")
                        continue
                    _kept_dd.append(_item)
                positions_sorted = _kept_dd
                if _n_dropped_closed > 0:
                    print(f"[xlsx:{mkt_key}] Registry-CLOSED runner-aware dedup · "
                              f"dropped {_n_dropped_closed} rows: "
                              f"{', '.join(_dropped_tickers[:5])}")
            except Exception as _e:
                print(f"[xlsx:{mkt_key}] Registry-dedup failed · {type(_e).__name__}: {_e}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-26 · CEO reconciliation fix · overwrite Row 2/3
            # using the FINAL positions_sorted (the exact rows about to
            # be rendered). Previously Row 2 used Registry (48 unique
            # active PIDs) while the visible table showed only 30 rows
            # after all filters · confusing.
            #
            # Now Row 2 count = visible Portfolio active rows · Row 3
            # winners/losers derived from the same set. Exit History
            # count computed separately below when that sheet is built.
            # ─────────────────────────────────────────────────────────
            _visible_active_pnls: list = []
            _visible_today_moves: list = []
            for _dt_v, _r_v in positions_sorted:
                _st_v = str(_r_v[c_st-1].value or "").upper()
                if _st_v == "EXIT": continue          # EXIT rows go to Exit History
                _tk_v = str(_r_v[c_tk-1].value or "").upper()
                if not _tk_v: continue
                _ep_v = _r_v[c_entry-1].value if c_entry else None
                if not (isinstance(_ep_v, (int, float)) and _ep_v > 0): continue
                _live_v = _parquet_close(_tk_v, mkt_key, str(_dt_v)[:10])
                if not _live_v: continue
                _visible_active_pnls.append((_live_v - _ep_v) / _ep_v * 100)
                _prev_v = _parquet_prev_close(_tk_v, mkt_key, str(_dt_v)[:10])
                if _prev_v and _prev_v > 0:
                    _visible_today_moves.append(
                        (_live_v - _prev_v) / _prev_v * 100)
            if _visible_active_pnls:
                _n_active = len(_visible_active_pnls)
                _avg_pnl  = sum(_visible_active_pnls) / _n_active
                _today_avg = (sum(_visible_today_moves) / len(_visible_today_moves)
                              if _visible_today_moves else 0)
                _pos = [p for p in _visible_active_pnls if p > 0]
                _neg = [p for p in _visible_active_pnls if p < 0]
                _pos_avg = round(sum(_pos)/len(_pos), 2) if _pos else 0
                _neg_avg = round(sum(_neg)/len(_neg), 2) if _neg else 0
                # Overwrite Row 2 · CURRENT scope ONLY (CEO 2026-08-27
                # reconciliation directive · realized-90d numbers live
                # in Exit History sheet · never mixed here)
                _r2_txt = (
                    f"🟢 Active (current): {_n_active} positions  ·  "
                    f"Unrealized P&L: {_avg_pnl:+.2f}%  ·  "
                    f"Today's P&L: {_today_avg:+.2f}%")
                if _stale_positions:
                    _r2_txt += f"  ·  ⚠ {_stale_positions} stale"
                portfolio_ws.cell(2, 1).value = _r2_txt
                _r3_txt = (
                    f"✅ Positive (current): {len(_pos)} pos · avg +{_pos_avg:.2f}%  ·  "
                    f"❌ Negative (current): {len(_neg)} pos · avg {_neg_avg:.2f}%  ·  "
                    f"(equal-weight · capital weights TBD)")
                portfolio_ws.cell(3, 1).value = _r3_txt
                print(f"[xlsx:{mkt_key}] Row 2/3 rewritten · "
                      f"{_n_active} visible active reconciled to Portfolio table")

            # Reorder positions_sorted by (section, existing sort) so
            # rows for each section are contiguous. Keeps within-section
            # ordering (P&L desc within tier).
            # 2026-08-25 · CLEAN LAYOUT · logical grouping WITHOUT banner
            # rows. Rows written contiguously in section order · each row
            # keeps its own tier-fill color (green/purple/etc) so section
            # boundaries are visually implicit. Operator: "no section
            # banners between rows".
            # EXIT rows filtered out entirely · they belong in Exit History.
            _by_section: dict = {k: [] for k, *_ in _SECTION_ORDER}
            for _item in positions_sorted:
                _sec_key = _row_section(_item)
                # HARD RULE · never route to Portfolio: "action" (EXIT-family)
                # or "closed" (already-closed) · both live in Exit History.
                if _sec_key in ("action", "closed"): continue
                _by_section.setdefault(_sec_key, []).append(_item)
            positions_sorted = []
            _cursor = _pos_header_row + 1
            for _sect_key, _banner_text, _fill_hex, _text_hex in _SECTION_ORDER:
                _rr = _by_section.get(_sect_key) or []
                if not _rr: continue
                for _r in _rr:
                    positions_sorted.append(_r)
                    _cursor += 1

            # No banners · row indexes are contiguous from position header + 1
            _banner_row_indexes: dict = {}
            _row_indexes = list(range(_pos_header_row + 1, _cursor))

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SUGGESTED NEW as FULL rows at top of table.
            # Operator: "suggested new picks to be added in below list
            # also we discussed, why its not added with purple / for new
            # also main all these columns then it makes sense right".
            # Rendered as regular position rows with light-purple fill.
            # Section boundary is implicit via row color · no banner.
            # ─────────────────────────────────────────────────────────
            _sug_written = 0
            try:
                import json as _jss
                _sug_p = (_ROOT / "reports" / "context"
                                / f"investability_shadow_diagnostic_{mkt_key.lower()}.json")
                if _sug_p.exists():
                    _sug_data = _jss.loads(_sug_p.read_text(encoding="utf-8"))
                    _sug_picks_raw = (_sug_data.get("top_discoveries") or [])[:15]
                    # 2026-08-26 · CEO NEW SUGGESTION · "yesterday's SUGGESTED
                    # should move to ACTIVE today". Filter SUGGESTED picks to
                    # exclude any ticker that is already ACTIVE in the Registry ·
                    # so a ticker that was SUGGESTED yesterday and is now a real
                    # active position shows only as ACTIVE (not double-listed).
                    _active_tks_reg: set = set()
                    _recent_closed_tks: set = set()   # 2026-08-27 · A22/A24 fix
                    try:
                        from backend.research import opportunity_registry as _oreg_ded
                        from datetime import date as _d_ded, timedelta as _td_ded
                        _reg_ded = _oreg_ded.load_all(_ROOT)
                        _recent_cutoff = (_d_ded.today() - _td_ded(days=30)).isoformat()
                        for _opps_d in _reg_ded.values():
                            for _o_d in _opps_d:
                                if _o_d.market.lower() != mkt_key.lower(): continue
                                _tk_norm = _o_d.ticker.upper().replace(".NS","").replace(".BO","")
                                if _o_d.is_active():
                                    _active_tks_reg.add(_tk_norm)
                                elif _o_d.status == "CLOSED" and _o_d.closed_date \
                                        and str(_o_d.closed_date)[:10] >= _recent_cutoff:
                                    _recent_closed_tks.add(_tk_norm)
                    except Exception:
                        pass
                    _sug_picks = []
                    _sug_promoted = 0
                    _sug_recent_closed_dropped = 0
                    for _p_d in _sug_picks_raw:
                        _tk_d = str(_p_d.get("ticker","")).upper().replace(".NS","").replace(".BO","")
                        if _tk_d in _active_tks_reg:
                            _sug_promoted += 1
                            continue    # already active · show as ACTIVE only
                        # 2026-08-27 · A22/A24 fix · never SUGGEST a ticker that
                        # was closed in the last 30 days (it's in Exit History).
                        # Prevents contradictory "SUGGESTED new" + "recently EXITED"
                        # for the same ticker · A22 duplicate + A24 CLOSED-in-active.
                        if _tk_d in _recent_closed_tks:
                            _sug_recent_closed_dropped += 1
                            continue
                        _sug_picks.append(_p_d)
                        if len(_sug_picks) >= 5: break
                    if _sug_recent_closed_dropped > 0:
                        print(f"[xlsx:{mkt_key}] SUGGESTED filter · "
                              f"{_sug_recent_closed_dropped} tickers dropped "
                              f"(closed within 30d · would double-list with Exit History)")
                    if _sug_promoted > 0:
                        print(f"[xlsx:{mkt_key}] SUGGESTED dedup · "
                              f"{_sug_promoted} picks promoted to ACTIVE · "
                              f"not re-listed as SUGGESTED")
                    if _sug_picks:
                        # Shift ACTIVE rows down by len(_sug_picks) rows
                        _row_indexes = list(
                            range(_pos_header_row + 1 + len(_sug_picks),
                                  _cursor + len(_sug_picks)))
                        _cursor += len(_sug_picks)
                        # Write each SUGGESTED NEW as a full row
                        from datetime import datetime as _dt_sug
                        _month_now = _dt_sug.now().strftime("%b %Y")
                        _sug_fill = _PF(start_color="E9D5F5",
                                        end_color="E9D5F5", fill_type="solid")
                        for _idx_s, _p in enumerate(_sug_picks):
                            _tk_s = str(_p.get("ticker", "?")).upper()
                            _sc_s = _p.get("score", 0)
                            _vd_s = _p.get("verdict", "")
                            # Get live price for proposed entry
                            _live_s = _parquet_close(
                                _tk_s, mkt_key, latest_date or "")
                            _entry_s = round(_live_s, 2) if _live_s else None
                            _stop_s = (round(_live_s * 0.95, 2)
                                       if _live_s else None)
                            _sec_s = _sector_for(_tk_s, mkt_key)
                            _row_num = _pos_header_row + 1 + _idx_s
                            # Fill 34-col vals (matching write loop layout)
                            _sug_vals = [None] * 34
                            _sug_vals[0]  = _tk_s                     # Ticker
                            _sug_vals[2]  = "🟣 SUGGESTED"            # DECISION
                            _sug_vals[4]  = _month_now                # Month
                            _sug_vals[8]  = "SHADOW"                  # Runner
                            _sug_vals[10] = _sec_s                    # Sector
                            _sug_vals[12] = ""                        # Entry Date (pending)
                            _sug_vals[13] = ""                        # Exit Date
                            _sug_vals[14] = 0                         # Days
                            _sug_vals[15] = "REVIEW"                  # Urgency
                            _sug_vals[20] = _vd_s                     # Inv Quality
                            _sug_vals[21] = _sc_s                     # Investability
                            _sug_vals[22] = _entry_s                  # Entry
                            _sug_vals[23] = _entry_s                  # Current
                            _sug_vals[25] = 0.0                       # P&L %
                            _sug_vals[26] = _stop_s                   # Stop Loss
                            for _cc, _vv in enumerate(_sug_vals, start=1):
                                _sc = portfolio_ws.cell(_row_num, _cc, _vv)
                                _sc.fill = _sug_fill
                                _sc.font = _Font(bold=(_cc == 3), size=10,
                                                 color="5B2A82")
                                _sc.alignment = _Align(
                                    horizontal="left" if _cc in (1,3,5,9,11,13,14,16,21)
                                    else "right",
                                    vertical="center", wrap_text=True)
                                if _cc == 15: _sc.number_format = "0"
                                elif _cc == 22: _sc.number_format = "0.0"
                                elif _cc in (23, 24, 27):
                                    _sc.number_format = "#,##0.00"
                                elif _cc == 26:
                                    _sc.number_format = "+0.00%;-0.00%;0.00%"
                        _sug_written = len(_sug_picks)
                        print(f"[xlsx:{mkt_key}] SUGGESTED NEW rows · "
                              f"{_sug_written} picks rendered as purple rows")
            except Exception as _e_sug:
                print(f"[xlsx:{mkt_key}] SUGGESTED NEW skipped · "
                      f"{type(_e_sug).__name__}: {_e_sug}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · CEO Option A · MOMENTUM rows inside existing
            # SUGGESTED NEW section · Runner="MOMENTUM" · purple styling ·
            # only POTENTIAL_ENTRY + REBOUND_WATCH verdicts · rec-level
            # tagged. Zero new column · zero new sheet · zero header change.
            # Reads reports/context/timing_engine_{market}.json.
            # NEVER auto-influences R1/R2 · these are OPERATOR-review rows.
            # ─────────────────────────────────────────────────────────
            _mom_written = 0
            try:
                import json as _jsm
                _te_p = (_ROOT / "reports" / "context"
                         / f"timing_engine_{mkt_key.lower()}.json")
                if _te_p.exists():
                    _te_data = _jsm.loads(_te_p.read_text(encoding="utf-8"))
                    # Filter to actionable verdicts only · cap at 5
                    _mom_picks = [s for s in (_te_data.get("scores") or [])
                                  if s.get("decision") in
                                     ("BUY", "WATCH", "REBOUND_WATCH")][:5]
                    if _mom_picks:
                        # Shift ACTIVE row indices down by len(_mom_picks)
                        _row_indexes = list(
                            range(_pos_header_row + 1 + _sug_written + len(_mom_picks),
                                  _cursor + len(_mom_picks)))
                        _cursor += len(_mom_picks)
                        from datetime import datetime as _dt_mom
                        _month_now = _dt_mom.now().strftime("%b %Y")
                        # Slightly different purple hue to distinguish from SHADOW
                        _mom_fill = _PF(start_color="D4B8F0",
                                        end_color="D4B8F0", fill_type="solid")
                        for _idx_m, _s in enumerate(_mom_picks):
                            _tk_m = str(_s.get("ticker", "?")).upper()
                            _dec_m = _s.get("decision", "")
                            _rec_lvl = _s.get("recommendation_level", "")
                            _rsi = _s.get("rsi_14")
                            _r5 = _s.get("return_5d_pct")
                            _live_m = _parquet_close(
                                _tk_m, mkt_key, latest_date or "")
                            _entry_m = round(_live_m, 2) if _live_m else None
                            _stop_m = (round(_live_m * 0.95, 2)
                                       if _live_m else None)
                            _sec_m = _sector_for(_tk_m, mkt_key)
                            _row_num = (_pos_header_row + 1 + _sug_written
                                        + _idx_m)
                            # Decision string blends the timing verdict + rec level
                            _dec_str = f"🎯 MOMENTUM · {_dec_m}"
                            _reason = _s.get("reason", "")[:50]
                            # Urgency reflects timing state
                            _urg = "REVIEW"
                            _sug_vals = [None] * 34
                            _sug_vals[0]  = _tk_m                    # Ticker
                            _sug_vals[2]  = _dec_str                 # DECISION
                            _sug_vals[4]  = _month_now               # Month
                            _sug_vals[8]  = "MOMENTUM"               # Runner
                            _sug_vals[10] = _sec_m                   # Sector
                            _sug_vals[12] = ""                       # Entry Date (pending)
                            _sug_vals[13] = ""                       # Exit Date
                            _sug_vals[14] = 0                        # Days
                            _sug_vals[15] = _urg                     # Urgency
                            _sug_vals[20] = _s.get("investability_band","UNKNOWN")
                            _sug_vals[21] = _rec_lvl                 # Investability shows rec level
                            _sug_vals[22] = _entry_m                 # Entry
                            _sug_vals[23] = _entry_m                 # Current
                            _sug_vals[25] = 0.0                      # P&L %
                            _sug_vals[26] = _stop_m                  # Stop Loss
                            for _cc, _vv in enumerate(_sug_vals, start=1):
                                _sc = portfolio_ws.cell(_row_num, _cc, _vv)
                                _sc.fill = _mom_fill
                                _sc.font = _Font(bold=(_cc == 3), size=10,
                                                 color="4A1D6E")
                                _sc.alignment = _Align(
                                    horizontal="left" if _cc in (1,3,5,9,11,13,14,16,21)
                                    else "right",
                                    vertical="center", wrap_text=True)
                                if _cc == 15: _sc.number_format = "0"
                                elif _cc == 22 and isinstance(_rec_lvl, (int,float)):
                                    _sc.number_format = "0.0"
                                elif _cc in (23, 24, 27):
                                    _sc.number_format = "#,##0.00"
                                elif _cc == 26:
                                    _sc.number_format = "+0.00%;-0.00%;0.00%"
                        _mom_written = len(_mom_picks)
                        print(f"[xlsx:{mkt_key}] MOMENTUM rows · "
                              f"{_mom_written} timing-engine picks rendered "
                              f"(Runner=MOMENTUM · purple)")
            except Exception as _e_mom:
                print(f"[xlsx:{mkt_key}] MOMENTUM rows skipped · "
                      f"{type(_e_mom).__name__}: {_e_mom}")
            for i, (dt, r) in zip(_row_indexes, positions_sorted):
                # (loop body below is the original write logic)
                # First iteration variable unpacking · pass through
                tk = r[c_tk-1].value
                status = r[c_st-1].value
                entry_v = r[c_entry-1].value if c_entry else None
                rec_dt = str(r[c_recommended-1].value or "")[:10] if c_recommended else ""
                # ─────────────────────────────────────────────────────
                # CEO 2026-08-27 · canonical/provenance layer directive
                # (post-I26 oscillation across runs 33058-33079).
                #
                # Resolve entry via canonical_entry.resolve() · pure
                # function of (market, ticker, runner, entry_date,
                # parquet closes). Priority:
                #   1) Non-quarantined snapshot ledger entry.
                #   2) Parquet close on entry_date (backfilled to the
                #      snapshot ledger so subsequent runs hit path 1).
                # This makes the delivery layer produce byte-identical
                # canonical fields on rerun and eliminates the source-
                # XLSX restamp defect class entirely (I26 by
                # construction · not by manual per-row quarantine).
                #
                # READ / WRITE surfaces:
                #   · READS: snapshot ledger + market-data parquets
                #   · WRITES: snapshot ledger only (append-only backfill)
                #   · NEVER writes to aegis_history.xlsx (locked)
                #   · NEVER touches the downstream canonical
                #     portfolio-JSON emit block (untouched)
                # ─────────────────────────────────────────────────────
                try:
                    from backend.delivery.canonical_entry import resolve as _canon_resolve
                    _canon_runner = r[c_run - 1].value if c_run else None
                    _canon = _canon_resolve(
                        _ROOT, market=mkt_key, ticker=str(tk or ""),
                        runner=str(_canon_runner or ""), entry_date=rec_dt,
                        backfill_snapshot=False, exact_snapshot=True,
                    )
                    if _canon.source == "snapshot" and _canon.entry_date == rec_dt:
                        if not isinstance(entry_v, (int, float)) or entry_v <= 0:
                            entry_v = _canon.entry_price
                        elif abs(entry_v - _canon.entry_price) / _canon.entry_price > 0.001:
                            print(f"[xlsx:{mkt_key}] entry price discrepancy {tk}: "
                                  f"{entry_v} vs {_canon.entry_price} ({_canon.prediction_id})")
                except Exception as _e_canon:
                    # Best-effort · never abort delivery on canonical
                    # lookup failure. If canonical lookup fails, I26
                    # still catches any drift and blocks the shipment.
                    print(f"[xlsx:{mkt_key}] canonical entry lookup "
                          f"skipped · {type(_e_canon).__name__}: {_e_canon}")
                # Compute P&L
                if status == "EXIT":
                    pnl = r[c_exit_pnl-1].value if c_exit_pnl else None
                    curr = r[c_current-1].value if c_current else None
                else:
                    live = _parquet_close(tk, mkt_key, dt)
                    curr = round(live, 2) if live else (r[c_current-1].value if c_current else None)
                    # 2026-08-26 · DOCUMENTED CANONICAL FALLBACK · missing
                    # entry_price on same-day NEW/RE-ENTRY rows uses TODAY's
                    # live close as entry (the position IS opening at market).
                    # Also detects RE-ENTRIES that arrive with a stale
                    # historical price as entry_price (opportunity engine bug
                    # where PID_created_today but entry_price=historical). If
                    # entry drifts >2% vs today's live · treat as stale and
                    # overwrite with live · same-day RE-ENTRY MUST use today's
                    # market price, never a months-old snapshot.
                    if (not isinstance(entry_v, (int, float)) or entry_v <= 0) \
                            and live and rec_dt == str(dt)[:10]:
                        entry_v = round(live, 2)
                    elif (isinstance(entry_v, (int, float)) and entry_v > 0
                          and live and rec_dt == str(dt)[:10]
                          and abs(entry_v - live) / live > 0.02):
                        # Detect and correct stale historical entry_price on
                        # a same-day RE-ENTRY. The 7 unexplained price-drift
                        # positions (ATUL/ADANIGREEN/DELHIVERY etc.) all match
                        # this pattern · RE-ENTRY row dated today with entry
                        # from 2021-2024 close.
                        _stale_entry_prev = entry_v
                        entry_v = round(live, 2)
                        print(f"[xlsx:{mkt_key}] canonical fallback · {tk} "
                              f"same-day RE-ENTRY entry corrected · "
                              f"was {_stale_entry_prev} · now {entry_v} (today's close)")
                    pnl = round((live - entry_v) / entry_v * 100, 2) \
                            if live and isinstance(entry_v, (int, float)) and entry_v > 0 else None
                # Days held
                try:
                    from datetime import date as _dtc
                    d1 = _dtc.fromisoformat(rec_dt); d2 = _dtc.fromisoformat(dt)
                    days = max(0, (d2 - d1).days)
                except Exception:
                    days = ""
                alerts = r[c_alerts-1].value if c_alerts else ""
                exit_reason = ""
                # Row values · P&L stored as decimal (0.0384) so Excel SUM works
                pnl_decimal = pnl / 100.0 if isinstance(pnl, (int, float)) else None
                runner_val = r[c_run - 1].value if c_run else ""
                # Exit Price / Exit Date only for EXIT rows · Stop/T1/T2 only for open
                exit_price = curr if status == "EXIT" else None
                exit_date  = dt if status == "EXIT" else None
                stop_v = r[c_stop - 1].value if (c_stop and status != "EXIT") else None
                t1_v   = r[c_t1 - 1].value   if (c_t1   and status != "EXIT") else None
                t2_v   = r[c_t2 - 1].value   if (c_t2   and status != "EXIT") else None
                # 2026-08-26 · DOCUMENTED CANONICAL FALLBACK POLICY (approved
                # by CEO per "explicitly establish a documented fallback rule"):
                # Same-day NEW/RE-ENTRY positions arriving from upstream
                # (opportunity_engine, missed_opportunity, new_opportunity_
                # outcomes) sometimes lack a stop_loss because the upstream
                # engine only writes the entry idea, not the risk boundary.
                # Rule: if stop_v is missing AND row is same-day AND entry_v
                # is known, apply a conservative -5% stop and log it. This
                # is NOT a silent invention · it prints a canonical-fallback
                # notice for every application AND is tested in
                # tests/lifecycle/test_canonical_stop_fallback.py.
                if (not isinstance(stop_v, (int, float)) or stop_v <= 0) \
                        and rec_dt == str(dt)[:10] \
                        and isinstance(entry_v, (int, float)) and entry_v > 0:
                    _stop_source = "canonical-fallback-5pct"
                    stop_v = round(entry_v * 0.95, 2)
                    print(f"[xlsx:{mkt_key}] canonical stop fallback · {tk} "
                          f"same-day entry without upstream stop · "
                          f"applying -5% ({stop_v}) · documented rule")
                if status == "EXIT" and h and "Exit Reason" in h:
                    exit_reason = r[h.index("Exit Reason")].value or ""
                # Investability lookup (Wave 2 · 11 sub-engines)
                _inv = _inv_map.get(tk, {})
                inv_score = _inv.get("score")
                inv_verdict = _inv.get("verdict", "")
                # 2026-08-12 P1-4 · CEO fix · when Investability hasn't been
                # computed yet for a NEW recommendation, substitute PENDING
                # instead of empty string (previously showed as NaN and the
                # Decision layer defaulted to PROTECT which is contradictory
                # for a same-day STRONG BUY like ZYDUSLIFE +6.43%).
                if not inv_verdict:
                    inv_verdict = "⏳ PENDING"

                # 2026-08-12 P0-1 · CEO fix · lifecycle-first detection.
                # 2026-08-26 · unified with Opportunity Engine's Registry-based
                # NEW / EXISTING / RE-ENTRY classifier. Previously `_is_new_position`
                # was "rec_dt == asof" which mislabeled RE-ENTRIES (ticker
                # returning with new Position ID after prior CLOSED) as NEW.
                # Portfolio's "🆕 NEW" label now agrees with what the Opportunity
                # Engine emits · one canonical definition · no more NEW=0 in
                # engine vs NEW rows in Portfolio.
                _is_new_position = False
                _is_reentry     = False
                try:
                    from backend.delivery.telegram.detail_xlsx import _opportunity_status as _opp_stat
                    _opp_class = _opp_stat(_ROOT, mkt_key.lower(), runner_val, tk, asof)
                    _is_new_position = (_opp_class == "NEW")
                    _is_reentry     = (_opp_class == "RE-ENTRY")
                except Exception:
                    # Fallback · legacy same-day heuristic if Registry lookup fails
                    _is_new_position = bool(rec_dt) and str(rec_dt)[:10] == str(asof)[:10]
                # ARTIFACT detected inline below via is_same_day check.

                def _classify_priority(st, iv, pnl, is_same_day=False, alerts=""):
                    """Returns bucket letter · R (Risk Veto) OR A-J (existing).

                    2026-08-14 · Sprint K Part 28 · Risk Controller has veto.
                    Any binding risk signal in Alerts (STOP_LOSS_HIT · HARD_STOP ·
                    TRAILING_STOP_HIT · GAP_EXIT · PORTFOLIO_MAX_DD · EMERGENCY_EXIT ·
                    CRITICAL_DEEP_LOSS) forces bucket R regardless of Status +
                    Investability. Same-day rotations are still J even if a stop
                    also fired (rotation semantic wins for that pathological case).

                    2026-08-10 · same-day EXIT (Entry Date == Exit Date) reclassified
                    as J (ARTIFACT) instead of I (CLOSED) · not a real trade.
                    """
                    q_high = iv in ("🏆 QUALITY", "✓ OK")
                    q_mid = iv == "⚠ MARGINAL"
                    q_low = iv == "✗ AVOID"
                    pnl_neg = isinstance(pnl, (int, float)) and pnl < 0
                    # ── Risk Controller veto (Sprint K Part 28) ──
                    # Same-day ARTIFACT wins over R (never-held rotation is not
                    # a real position that could be stopped-out).
                    if st == "ROTATED_SAMEDAY": return "J"
                    if st == "EXIT" and is_same_day: return "J"
                    _alerts_up = str(alerts or "").upper()
                    for _sig in BINDING_RISK_SIGNALS:
                        if _sig in _alerts_up:
                            return "R"
                    # ── existing rules ──
                    if st == "EXIT":
                        return "H" if q_high else "I"
                    if st == "STRONG BUY" and iv == "🏆 QUALITY": return "A"
                    if st in ("BUY", "STRONG BUY") and q_high:    return "B"
                    if st in ("BUY", "STRONG BUY") and q_low:     return "F"
                    if st == "HOLD" and q_high and pnl_neg:       return "C"
                    if st == "HOLD" and q_high:                   return "D"
                    if q_mid:                                      return "E"
                    if q_low and pnl_neg:                         return "G"
                    if q_low:                                      return "F"
                    return "E"

                # Compute P&L for classification
                _pnl_for_class = None
                if isinstance(pnl_decimal, (int, float)):
                    _pnl_for_class = pnl_decimal * 100

                # Same-day detection · Entry Date == Exit Date == today = rotation artifact
                _is_same_day = bool(exit_date and rec_dt and str(exit_date)[:10] == rec_dt[:10])
                # 2026-08-14 Sprint K Part 28 · pass Alerts so Risk Controller
                # veto can force bucket R when STOP_LOSS_HIT etc. present.
                priority_bucket = _classify_priority(status, inv_verdict, _pnl_for_class,
                                                                        is_same_day=_is_same_day,
                                                                        alerts=alerts)
                _matrix = PRIORITY_MATRIX.get(priority_bucket,
                                                            ("—", "—", "—", "—", "F2F2F2"))
                priority_tag = priority_bucket   # for color lookup below
                urgency, reason, action, review, _color = _matrix

                # Final Action · human-readable follow-through (kept for context)
                def _final_action(st, iv):
                    q_high = iv in ("🏆 QUALITY", "✓ OK")
                    q_low = iv == "✗ AVOID"
                    if st == "STRONG BUY":
                        if iv == "🏆 QUALITY": return "🟢🟢 STRONG BUY · high conviction"
                        if iv == "✓ OK":       return "🟢 BUY · engine + quality aligned"
                        if iv == "⚠ MARGINAL": return "🟡 BUY SMALL · quality borderline"
                        if q_low:               return "🔴 SKIP · engine buys but quality FAILS"
                    if st == "BUY":
                        if q_high:              return "🟢 BUY · in buy zone · quality confirmed"
                        if iv == "⚠ MARGINAL": return "🟡 BUY SMALL · watch quality"
                        if q_low:               return "🔴 SKIP · buy signal but quality WEAK"
                    if st == "HOLD":
                        if iv == "🏆 QUALITY": return "🟢 HOLD · patient · both endorse"
                        if iv == "✓ OK":       return "🟢 HOLD · quality intact"
                        if iv == "⚠ MARGINAL": return "🟡 HOLD · tighten stop · watching"
                        if q_low:               return "🔴 REDUCE / EXIT · quality degraded"
                    if st == "EXIT":
                        if q_high: return "⚪ EXITED · quality was good · review if premature"
                        return "⚪ EXITED · position closed"
                    if st == "ROTATED_SAMEDAY":
                        return "⚪ Rotation artifact · not held"
                    return "—"

                final_action = _final_action(status, inv_verdict)

                # DECISION · single human-facing synthesis (col 2)
                decision_text, decision_color_key = _resolve_decision(
                    action, inv_verdict, status)

                # 2026-08-14 CEO fix · Sprint K Part 28 · Risk Controller veto +
                # closed-position uniformity + NEW-state routing. Precedence
                # order (highest first · every check is a hard override):
                #
                #   R bucket (RISK VETO · Alerts contains STOP_LOSS_HIT etc.)
                #     -> Decision = 🔴 EXIT · <alert reason> · IMMEDIATE
                #     -> BINDING · overrides Status/Investability/lifecycle
                #   J bucket (ARTIFACT · same-day rotation · never held)
                #     -> Decision = ⚪ ARTIFACT · not held
                #   I OR H bucket (EXIT closed positions · runner exited)
                #     -> Decision = ⚪ CLOSED  (H was HOLD before · Sprint K Part 28)
                #     -> Any "Premature Exit?" analysis moves to Post-Exit Assessment (Wave 4)
                #   NEW position (rec_dt == asof, not EXIT, not artifact)
                #     -> P0-2 · use NEW-state logic, NOT trailing-stop/protect
                #        · QUALITY/OK   -> 🟢 BUY (validate entry)
                #        · MARGINAL     -> 🟡 WATCH · small size
                #        · AVOID        -> 🔴 SKIP · quality fails
                #        · PENDING      -> ⏳ PROVISIONAL BUY · investability not yet computed
                if priority_bucket == "R":
                    # Extract the specific binding-signal name for the decision text
                    _alerts_up = str(alerts or "").upper()
                    _hit_signal = next(
                        (s for s in BINDING_RISK_SIGNALS if s in _alerts_up),
                        "HARD STOP")
                    decision_text, decision_color_key = (
                        f"🔴 EXIT · {_hit_signal.replace('_',' ').title()} · IMMEDIATE",
                        "red")
                elif priority_bucket == "J":
                    # 2026-08-20 · one-word rule · ARTIFACT collapsed to EXIT
                    decision_text, decision_color_key = "🔴 EXIT · same-day rotation", "red"
                elif priority_bucket in ("I", "H"):
                    # 2026-08-20 · one-word rule · CLOSED collapsed to EXIT
                    decision_text, decision_color_key = "🔴 EXIT", "red"
                elif _is_new_position and status != "EXIT":
                    _iv_key = str(inv_verdict).strip()
                    if _iv_key in ("🏆 QUALITY", "✓ OK"):
                        decision_text, decision_color_key = "🟢 BUY · new position · quality confirmed", "green"
                    elif _iv_key == "⚠ MARGINAL":
                        decision_text, decision_color_key = "🟡 WATCH · new · small size only", "yellow"
                    elif _iv_key == "✗ AVOID":
                        decision_text, decision_color_key = "🔴 SKIP · new · quality fails", "red"
                    elif _iv_key == "⏳ PENDING":
                        decision_text, decision_color_key = "⏳ PROVISIONAL BUY · investability pending", "yellow"
                    # else: keep _resolve_decision result

                # ─────────────────────────────────────────────────────────
                # 2026-08-21 · Wave 1 · vocab v5.0 collapse to 4 values.
                # Operator directive: "new + active + active plus + exit
                # makes sense why hold? new will become active + exit thats
                # it, straight and simple · active plus means add more ·
                # only 3 colors thats it, straight and simple".
                #
                # After all precedence logic above computes a rich decision
                # text (with sub-detail like "BUY · new position · quality
                # confirmed" or "EXIT · Stop Loss Hit · IMMEDIATE"), collapse
                # to the 4-value operator vocab. Sub-detail already lives in
                # Reason / Urgency / Action columns · no information loss.
                #   R / I / J / H / any EXIT-family      → 🔴 EXIT
                #   NEW position (rec_dt == asof)         → 🆕 NEW
                #   Existing · BUY/ADD/STRONG BUY family  → 🟢 ACTIVE+
                #   Everything else (HOLD/PROTECT/WATCH)  → 🟢 ACTIVE
                # 3 colors: purple (NEW) · green (ACTIVE + ACTIVE+) · red (EXIT).
                _dec_upper = str(decision_text or "").upper()
                _is_exit_family = (
                    priority_bucket in ("R", "I", "J", "H")
                    or "EXIT" in _dec_upper or "CLOSED" in _dec_upper
                    or "ARTIFACT" in _dec_upper or "SKIP" in _dec_upper
                )
                _is_buy_family = (
                    status in ("BUY", "STRONG BUY", "ACCUMULATE", "ADD", "BUY BIG")
                    or " BUY" in _dec_upper or "ADD" in _dec_upper
                )
                if _is_exit_family:
                    decision_text, decision_color_key = "🔴 EXIT", "red"
                elif _is_reentry and status != "EXIT":
                    decision_text, decision_color_key = "🔁 RE-ENTRY", "purple"
                elif _is_new_position and status != "EXIT":
                    decision_text, decision_color_key = "🆕 NEW", "purple"
                elif _is_buy_family:
                    decision_text, decision_color_key = "🟢 ACTIVE+", "green"
                else:
                    decision_text, decision_color_key = "🟢 ACTIVE", "green"

                # 2026-08-10 CEO v6 · closed positions get BLANK actionable fields
                # (operator: "You don't want CLOSED · Next Review 15-Aug ·
                # Decision HOLD · nonsense")
                # 2026-08-14 · R (risk veto) is NOT terminal · needs execution today
                # (Price Trigger + Exec Window populated). I/H/J stay terminal.
                is_terminal = action in ("CLOSED", "IGNORE") or priority_bucket in ("I", "J", "H")
                price_trigger = "" if is_terminal else _price_trigger(action, stop_v, t1_v, curr)
                next_review_anchor = rec_dt if rec_dt else dt
                next_review = "" if is_terminal else _next_review_date(review, next_review_anchor)
                exec_window = "" if is_terminal else _execution_window(action)

                # 2026-08-10 CEO fix v6 · added REVIEWING state (explicit)
                # 4 lifecycle states operator can act on unambiguously:
                #   🆕 NEW        · first day of recommendation
                # 2026-08-20 · operator directive "exit or close one word is
                # enough · prefer exit default". Lifecycle vocab collapsed to:
                #   🆕 NEW     · first day of the opportunity (rec_dt == today)
                #   🟢 ACTIVE  · held (BUY/HOLD/PROTECT)
                #   🔴 EXIT    · closed / rotated / same-day artifact · anything
                #                terminal · one word covers I / H / J / R buckets
                # Also · terminal Decision (starts with EXIT/CLOSED/ARTIFACT)
                # FORCES Lifecycle=EXIT · fixes the NTPC/LICI/BATAINDIA case
                # where Decision was EXIT but Lifecycle stayed ACTIVE.
                _dec_up = str(decision_text or "").upper()
                _is_terminal_decision = (
                    priority_bucket in ("R", "I", "J", "H")
                    or _dec_up.startswith("🔴 EXIT") or "CLOSED" in _dec_up
                    or "ARTIFACT" in _dec_up
                )
                # 2026-08-26 · CEO lifecycle-from-Registry fix.
                # Was `rec_dt == dt` (same-day heuristic) which mislabeled
                # existing ACTIVE positions (SBIN entry 08-21, ZYDUSLIFE
                # entry 08-11) as NEW when their aegis_history rows were
                # regenerated today. Now uses the Registry-based
                # `_is_new_position` / `_is_reentry` flags · Portfolio
                # Lifecycle column agrees with the Opportunity Engine.
                if _is_terminal_decision:
                    lifecycle = "🔴 EXIT"
                elif _is_reentry:
                    lifecycle = "🔁 RE-ENTRY"
                elif _is_new_position:
                    lifecycle = "🆕 NEW"
                else:
                    lifecycle = "🟢 ACTIVE"

                # 2026-08-10 CEO fix #3: R1/R2 Consensus column
                consensus = _consensus(tk, runner_val)

                # 2026-08-14 Sprint K Part 28 · Wave 4 · Post-Exit Assessment.
                # Analytical / research-only classification of the CLOSE event.
                # Never a trading instruction. Live Decision column is separate.
                #   R bucket → Stop Loss Triggered · was <alert>
                #   H bucket → Premature Exit? · quality was intact
                #   I bucket → Clean Exit · quality had degraded
                #   J bucket → Same-Day Rotation · never held
                #   active   → blank
                _post_exit_assessment = ""
                if priority_bucket == "R":
                    _au = str(alerts or "").upper()
                    _sig = next((s for s in BINDING_RISK_SIGNALS if s in _au), "HARD_STOP")
                    _post_exit_assessment = f"Stop Loss Triggered · {_sig.replace('_',' ').title()}"
                    if isinstance(pnl_decimal, (int, float)):
                        _post_exit_assessment += f" @ {pnl_decimal*100:+.2f}%"
                elif priority_bucket == "H":
                    _post_exit_assessment = "Premature Exit? · quality intact at close"
                elif priority_bucket == "I":
                    _post_exit_assessment = "Clean Exit · quality had degraded"
                elif priority_bucket == "J":
                    _post_exit_assessment = "Same-Day Rotation · never held"

                # 2026-08-15 · Section 13 · Decision Basis · one short reason
                # explaining WHY. Deterministic derivation · matches the
                # priority classifier's decision chain.
                _au = str(alerts or "").upper()
                if priority_bucket == "R":
                    _sig = next((s for s in BINDING_RISK_SIGNALS if s in _au), "HARD STOP")
                    _decision_basis = f"STOP LOSS HIT · {_sig.replace('_',' ').title()}"
                elif priority_bucket == "J":
                    _decision_basis = "SAME-DAY ROTATION"
                elif priority_bucket in ("I", "H"):
                    _decision_basis = "MODEL EXIT · Runner closed"
                elif _is_new_position and status != "EXIT":
                    _decision_basis = "NEW OPPORTUNITY"
                elif str(inv_verdict or "").strip() == "✗ AVOID":
                    _decision_basis = "QUALITY FAILED"
                elif priority_bucket == "E":
                    _decision_basis = "PROTECT · watch"
                elif priority_bucket == "G":
                    _decision_basis = "RISK REDUCTION"
                elif status in ("STRONG BUY", "BUY"):
                    _decision_basis = "MODEL CONTINUES · buy signal"
                else:
                    _decision_basis = "MODEL CONTINUES"

                # 2026-08-24 · plain-English 🎯 ACTION column · single
                # sentence per row so operator can decide without scanning
                # 10 columns. Format: "<VERB> at ₹P (stop ₹S · T1 ₹T1)".
                def _fmt_num(x):
                    try:
                        v = float(x)
                        return f"{v:,.2f}" if v > 0 else "?"
                    except Exception:
                        return "?"
                # 2026-08-24 · operator: "dont confuse more make this actions:
                # new - active - active + and exit". Four verbs · one-word each
                # · matches vocab v5.0. EXIT covers both live stop-hits and
                # historical closes (one-word rule). Currency prefix stays
                # market-appropriate (₹ for India · $ for USA).
                _cur = "$" if mkt_key.lower() == "usa" else "₹"
                _curr_s = _fmt_num(curr)
                _stop_s = _fmt_num(stop_v)
                _t1_s   = _fmt_num(t1_v)
                _entry_s = _fmt_num(entry_v)
                _pnl_s  = (f"{pnl_decimal*100:+.1f}%"
                                 if isinstance(pnl_decimal, (int, float)) else "?")
                _dec_up_a = str(decision_text or "").upper()
                # EXIT dominates · both R-bucket (stop hit) and I/H/J
                # buckets (historical close) surface as one word EXIT.
                if ("EXIT" in _dec_up_a or "CLOSED" in _dec_up_a
                    or priority_bucket in ("R", "I", "H", "J")):
                    if priority_bucket == "R":
                        _action_str = (f"🔴 EXIT · {_decision_basis[:40]} · "
                                              f"was entry {_cur}{_entry_s}")
                    else:
                        _action_str = f"🔴 EXIT · P&L {_pnl_s} · exit {_cur}{_curr_s}"
                elif "NEW" in _dec_up_a:
                    _action_str = (f"🟣 NEW · {tk} @ {_cur}{_curr_s} · "
                                          f"stop {_cur}{_stop_s} · T1 {_cur}{_t1_s}")
                elif "ACTIVE+" in _dec_up_a or "ACTIVE +" in _dec_up_a:
                    _action_str = (f"🟢 ACTIVE+ · @ {_cur}{_curr_s} · "
                                          f"stop {_cur}{_stop_s} · P&L {_pnl_s}")
                else:
                    _action_str = (f"🟢 ACTIVE · stop {_cur}{_stop_s} · "
                                          f"P&L {_pnl_s}")

                # 2026-08-25 · Month column · operator "mm-yyyy makes sense
                # in single column like May 2026, June 2026" · format as
                # "August 2026" (full month name + year) via strftime.
                def _month_label(_iso: str) -> str:
                    _s = str(_iso or "")[:7]
                    if not _s or "-" not in _s: return ""
                    try:
                        from datetime import datetime as _dt2
                        return _dt2.strptime(_s, "%Y-%m").strftime("%b %Y")
                    except Exception:
                        return _s
                _month_p = _month_label(rec_dt)
                vals = [
                    # IDENTITY (1-5) · Ticker + Action + Decision + Lifecycle + Month
                    tk, _action_str, decision_text, lifecycle, _month_p,
                    # EXECUTION LAYER (6-8)
                    price_trigger, next_review, exec_window,
                    # META (9-15)
                    runner_val, consensus, _sector_for(tk, mkt_key), _cap_size(tk, mkt_key),
                    rec_dt, exit_date, days,
                    # DECISION SUPPORT (16-22)
                    urgency, reason, action, review,
                    status, inv_verdict, inv_score,
                    # PRICE + P&L (23-26)
                    entry_v, curr, exit_price, pnl_decimal,
                    # RISK/TARGET (27-29)
                    stop_v, t1_v, t2_v,
                    # CONTEXT (30-32)
                    _ACTIONS.get(status, ""), alerts or "", exit_reason,
                    # POST-EXIT ASSESSMENT (33)
                    _post_exit_assessment,
                    # DECISION BASIS (34)
                    _decision_basis,
                ]
                for c, v in enumerate(vals, start=1):
                    cell = portfolio_ws.cell(i, c, v)
                    # +1 shift on all text/format columns after Month insertion at col 5
                    text_cols = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 18, 19, 20, 21, 30, 31, 32, 33, 34}
                    cell.alignment = _Align(
                        horizontal="left" if c in text_cols else "right",
                        vertical="center", wrap_text=True)
                    # Number formats
                    # +2 shift on numeric col indices (ACTION at 2 + Month at 5)
                    if c == 15 and isinstance(days, int):       # Days
                        cell.number_format = "0"
                    elif c == 22 and isinstance(inv_score, (int, float)):  # Investability
                        cell.number_format = "0.0"
                    elif c in (23, 24, 25, 27, 28, 29):         # Entry/Curr/Exit/Stop/T1/T2
                        cell.number_format = "#,##0.00"
                    elif c == 26 and pnl_decimal is not None:   # P&L %
                        cell.number_format = "+0.00%;-0.00%;0.00%"

                # DECISION cell keeps col 3 · ACTION at col 2 · Month at col 5
                _dec_hex = DECISION_COLORS.get(decision_color_key, "E7E6E6")
                portfolio_ws.cell(i, 3).fill = _PF(
                    start_color=_dec_hex, end_color=_dec_hex, fill_type="solid")
                portfolio_ws.cell(i, 3).font = _Font(bold=True, size=11)
                # 🎯 ACTION cell (col 2) also gets emphasis · this is the
                # single column operator scans to decide.
                portfolio_ws.cell(i, 2).font = _Font(bold=True, size=11)

                # 2026-08-14 · operator-approved 6-tier color scheme (msg 380 approved).
                # Row color = decision-TIER (from configs/decision_colors.yaml).
                # Config-driven · edit YAML → next CI cycle picks up.
                _row_tier = _decision_tier(decision_text, _is_new_position)
                _tier_def = DECISION_TIERS.get(_row_tier) or {}
                _tier_hex_fill = _tier_def.get("hex_fill") or "F2F2F2"
                _tier_hex_text = _tier_def.get("hex_text") or "000000"
                _tier_bold = bool(_tier_def.get("bold"))
                _row_fill = _PF(start_color=_tier_hex_fill, end_color=_tier_hex_fill, fill_type="solid")
                _row_font = _Font(color=_tier_hex_text, bold=_tier_bold)
                for c in range(1, len(pos_hdr) + 1):
                    _cell = portfolio_ws.cell(i, c)
                    _cell.fill = _row_fill
                    # Preserve ACTION (col 2) + DECISION (col 3) + Month (col 5) fonts.
                    if c not in (2, 3, 5):
                        # Keep existing font (alignment / number format) but tint text
                        try:
                            _cell.font = _Font(color=_tier_hex_text, bold=_tier_bold,
                                                    size=_cell.font.size or 11)
                        except Exception:
                            _cell.font = _row_font
            portfolio_ws.freeze_panes = f"A{_pos_header_row + 1}"

            # 2026-08-25 · APPENDIX REMOVED per operator "very clean and
            # neat". All diagnostic drill-in lives in reports/context/*.json
            # for anyone who needs to audit · not cluttering the Portfolio.

            # ═══════════════════════════════════════════════════════════════
            # SHEET 2 · EXIT HISTORY (90d) · Wave 3 · 2026-08-21
            # Operator directive: "add new sheet, show last 3 months stock
            # by stock P&L profit loss, makes sense to track it. portfolio
            # is main sheet for new and active" · columns per operator:
            # stock name · start date · closed date · entry price · closing
            # price · P&L.
            # ═══════════════════════════════════════════════════════════════
            exit_ws = wb2.create_sheet("Exit History (90d)", 1)
            # 2026-08-25 · operator: "sector missing exit sheet" +
            # "add month column plz" + "year also makes sense" · Month
            # column formatted YYYY-MM covers both.
            _exit_hdr = ["Stock", "Sector", "Month", "Runner",
                            "Entry Date", "Exit Date",
                            "Days Held", "Entry Price", "Exit Price",
                            "P&L %", "Confidence", "Verdict", "Exit Reason"]
            _exit_widths = [14, 22, 12, 8, 12, 12, 10, 14, 14, 12, 12, 14, 46]
            # Title row (widened for Confidence + Verdict cols)
            exit_ws.merge_cells("A1:M1")
            exit_ws["A1"] = f"AEGIS {mkt_key} · EXIT HISTORY · last 90 days as of {latest_date or 'today'}"
            exit_ws["A1"].font = _Font(bold=True, size=14, color="FFFFFF")
            exit_ws["A1"].fill = _PF(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
            exit_ws["A1"].alignment = _Align(horizontal="center", vertical="center")
            exit_ws.row_dimensions[1].height = 28
            # 2026-08-25 · CLEAN LAYOUT · match Portfolio · 2 analysis rows
            # at top (rows 2-3), blank spacer (row 4), header (row 5),
            # data (row 6+). Operator: "same for exit sheet and portfolio".
            # Analysis rows computed after body loop populates _exit_rows;
            # cells are pre-created here as placeholders and filled later.
            exit_ws.merge_cells("A2:M2")
            exit_ws.merge_cells("A3:M3")
            exit_ws.row_dimensions[2].height = 20
            exit_ws.row_dimensions[3].height = 20
            exit_ws.row_dimensions[4].height = 8    # blank spacer
            # Header row (shifted from row 3 → row 5)
            _EXIT_HDR_ROW = 5
            for _c, _n in enumerate(_exit_hdr, start=1):
                _hc = exit_ws.cell(_EXIT_HDR_ROW, _c, _n)
                _hc.font = _Font(bold=True, color="FFFFFF", size=11)
                _hc.fill = _PF(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
                _hc.alignment = _Align(horizontal="center", vertical="center")
                exit_ws.column_dimensions[_gcl_src(_c)].width = _exit_widths[_c-1]
            # Body · walk keep_rows for EXIT status within last 90 days
            _exit_rows: list = []
            _exit_cutoff = (_asof_dt - _td(days=90)).isoformat()
            for _r in keep_rows:
                _st_e = str(_r[c_st-1].value or "").upper()
                if _st_e != "EXIT": continue
                _row_dt_e = str(_r[c_date-1].value or "")[:10]
                if _row_dt_e < _exit_cutoff: continue
                _rn_e = str(_r[c_run-1].value or "").upper().replace("_NEW", "")
                _tk_e = str(_r[c_tk-1].value or "").upper().replace(".NS","").replace(".BO","")
                _entry_dt_e = (str(_r[_c_rec_date-1].value or "")[:10]
                                        if _c_rec_date else "")
                _pnl_e = _r[c_exit_pnl-1].value if c_exit_pnl else None
                _entry_p = _r[c_entry-1].value if c_entry else None
                _exit_p = _r[h.index("Current Price") + 1 - 1].value if "Current Price" in h else None
                _reason = (_r[h.index("Exit Reason") + 1 - 1].value
                                    if "Exit Reason" in h else "")
                try:
                    from datetime import date as _d
                    _d0 = _d.fromisoformat(_entry_dt_e)
                    _d1 = _d.fromisoformat(_row_dt_e)
                    _days_held = (_d1 - _d0).days
                except Exception:
                    _days_held = ""
                # 2026-08-25 v3 · A18 fix v3 · shared plain-English sanitizer
                # applied to BOTH the keep_rows path (here) AND the Registry-
                # sync path below. Previous versions only sanitized here so
                # 3 Registry-sourced rows leaked jargon every run.
                _reason_s = _plain_exit_reason(_reason)
                # Sector lookup
                _sec_e = _sector_for(_tk_e, mkt_key)
                _exit_rows.append((
                    _row_dt_e, _tk_e, _sec_e, _rn_e, _entry_dt_e, _row_dt_e,
                    _days_held, _entry_p, _exit_p, _pnl_e, _reason_s,
                ))
            # 2026-08-25 · operator: "why sunpharma should present in exit
            # sheet too?" · Sync Registry-CLOSED events so today's exits
            # appear in Exit History same day (previously only appeared
            # after CI wrote the history XLSX back to git next day).
            try:
                from backend.research import opportunity_registry as _oreg_eh
                _reg_eh = _oreg_eh.load_all(_ROOT)
                _seen_keys = {(x[1], x[3], str(x[0])[:10]) for x in _exit_rows}
                # CEO 2026-08-28 · BULLETPROOF FIX · one canonical
                # Exit History population.
                #
                # Prior state · we filtered ORPHAN_AUTO_CLOSE rows out
                # of the body and routed them to orphan_audit JSONL.
                # That satisfied A23 (my rewrite) but VIOLATED I20
                # (LOCKED · in xlsx_validator.py) which requires
                # Registry-CLOSED ⊆ Exit-History body strictly.
                # Two validators disagreeing on the same population =
                # whack-a-mole. Bulletproof fix: ONE population = every
                # Registry-CLOSED in the 90d window · zero filtering.
                # Composition banner (already emits X orphan · Y
                # rotation · Z clean) provides the readability the
                # filter was trying to give.
                #
                # Additional discipline · category-based sort at the
                # end of the loop puts REAL trades (rotation ·
                # signal_exit · target · stop_loss) FIRST and orphans
                # LAST · operator scans real trades at the top of the
                # sheet · orphan audit at the bottom.
                #
                # Orphan audit JSONL still emitted as a BACKUP ledger
                # (defensive · orphans documented in both places).
                _orphan_audit_p = (_ROOT / "reports" / "delivery"
                                    / f"orphan_audit_{mkt_key.lower()}.jsonl")
                _orphan_audit_p.parent.mkdir(parents=True, exist_ok=True)
                _n_orphan_included = 0
                import json as _json_orphan
                _orphan_lines: list = []
                for _opps in _reg_eh.values():
                    for _o in _opps:
                        if _o.market.lower() != mkt_key.lower(): continue
                        if _o.status != "CLOSED": continue
                        if not _o.closed_date: continue
                        if _o.closed_date < _exit_cutoff: continue
                        _key = (_o.ticker.upper(), _o.runner, _o.closed_date)
                        if _key in _seen_keys: continue     # already in exit_rows
                        # Backup ledger · orphans get an extra copy in
                        # JSONL for defensive analysis · but they still
                        # go into the Exit History body (I20 requires
                        # every Registry-CLOSED to be visible there).
                        _reason_raw = str(_o.closed_reason or "").upper()
                        if "ORPHAN_AUTO_CLOSE" in _reason_raw:
                            _n_orphan_included += 1
                            _orphan_lines.append({
                                "ticker":        _o.ticker.upper(),
                                "runner":        _o.runner,
                                "created_date":  str(_o.created_date)[:10],
                                "closed_date":   str(_o.closed_date)[:10],
                                "closed_reason": str(_o.closed_reason),
                                "ts_utc":        _o.ts_utc,
                                "pid":           _o.opportunity_id,
                            })
                        # Synthesize a row from Registry data
                        try:
                            from datetime import date as _dz
                            _dh = (_dz.fromisoformat(_o.closed_date)
                                        - _dz.fromisoformat(_o.created_date)).days
                        except Exception:
                            _dh = ""
                        # A18 · use shared sanitizer to strip "→ TK.NS" jargon
                        _reason_e = _plain_exit_reason(_o.closed_reason)
                        # 2026-08-25 · fill missing Entry/Exit prices from
                        # parquet · Registry sync had None for both, leaving
                        # R2 rows blank in Exit History. Sector always looked
                        # up via _sector_for · rarely returns "—" now.
                        _entry_p_reg = _parquet_close(
                            _o.ticker, mkt_key, _o.created_date)
                        _exit_p_reg  = _parquet_close(
                            _o.ticker, mkt_key, _o.closed_date)
                        _pnl_reg = None
                        if (isinstance(_entry_p_reg, (int, float))
                            and isinstance(_exit_p_reg, (int, float))
                            and _entry_p_reg > 0):
                            _pnl_reg = round(
                                (_exit_p_reg - _entry_p_reg)
                                / _entry_p_reg * 100, 2)
                        _exit_rows.append((
                            _o.closed_date, _o.ticker.upper(),
                            _sector_for(_o.ticker, mkt_key),
                            _o.runner, _o.created_date, _o.closed_date,
                            _dh,
                            round(_entry_p_reg, 2) if _entry_p_reg else None,
                            round(_exit_p_reg, 2) if _exit_p_reg else None,
                            _pnl_reg, _reason_e,
                        ))
                        _seen_keys.add(_key)
                # Emit orphan audit log · BACKUP ledger · deterministic
                # CEO 2026-11-07 · THIS TRUNCATED AN AUDIT LEDGER.
                #
                # Mode "w" rewrote the whole file from this pass's own set,
                # destroying every record written by any other component.
                # Measured 2026-11-07: the 11 durable episode-lineage rows for
                # India's aged-out rotation closes went from 37 back to 26, and
                # A23 then failed again on exactly those episodes (ATUL,
                # BHARATFORG, DELHIVERY, HCLTECH, HEROMOTOCO...). The India fix
                # verified locally and was erased by the sender on the next run.
                #
                # Determinism is kept - this pass still rewrites ITS rows in
                # sorted order. What changes is that rows it did not generate are
                # carried forward instead of deleted, which is what an audit
                # ledger has to mean. Keyed by opportunity_id, so its own rows are
                # refreshed rather than duplicated.
                _own_ids = {str(_r.get("opportunity_id") or "")
                            for _r in _orphan_lines}
                _own_ids.discard("")
                _foreign_rows = []
                if _orphan_audit_p.exists():
                    for _ln in _orphan_audit_p.read_text(
                            encoding="utf-8", errors="replace").splitlines():
                        if not _ln.strip():
                            continue
                        try:
                            _obj = _json_orphan.loads(_ln)
                        except Exception:
                            continue
                        # CEO 2026-11-26 · the August USA rows store their
                        # episode under `pid`. With only opportunity_id /
                        # position_id consulted, their id resolved to "" and
                        # the `if _oid and ...` test silently dropped all 490 -
                        # the ledger went 504 -> 39 rows, and publication
                        # rightly refused to copy the result back, so USA
                        # never reached Telegram. A row whose id cannot be
                        # read cannot be one of THIS pass's rows either, so it
                        # is carried forward rather than deleted.
                        _oid = str(_obj.get("opportunity_id")
                                   or _obj.get("position_id")
                                   or _obj.get("pid") or "")
                        if not _oid or _oid not in _own_ids:
                            _foreign_rows.append(_obj)
                _orphan_lines.sort(key=lambda r: (r["closed_date"], r["ticker"]))
                _foreign_rows.sort(key=lambda r: (str(r.get("closed_date") or ""),
                                                  str(r.get("ticker") or "")))
                with _orphan_audit_p.open("w", encoding="utf-8") as _oaf:
                    for _line in _orphan_lines:
                        _oaf.write(_json_orphan.dumps(_line, default=str, ensure_ascii=False) + "\n")
                    for _line in _foreign_rows:
                        _oaf.write(_json_orphan.dumps(_line, default=str, ensure_ascii=False) + "\n")
                if _foreign_rows:
                    print(f"[exit_history:{mkt_key}] orphan backup · preserved "
                          f"{len(_foreign_rows)} record(s) from another component")
                print(f"[exit_history:{mkt_key}] orphan backup · "
                      f"{_n_orphan_included} ORPHAN_AUTO_CLOSE rows included in body AND mirrored to "
                      f"{_orphan_audit_p.relative_to(_ROOT)} (audit only · "
                      f"NOT in shipped Exit History body)")
            except Exception as _e:
                print(f"[exit_history:{mkt_key}] registry sync skipped · {_e}")
            # Sort · CEO 2026-08-28 bulletproof design · category then date.
            # · REAL trades (rotation · signal_exit · target · stop_loss)
            #   FIRST · most-recent first within group · operator scan focus
            # · ORPHAN_AUTO_CLOSE LAST · most-recent first within group ·
            #   still in body so I20 passes · but visually deprioritized
            # Tuple field 10 is the sanitized reason string.
            def _cat_priority(reason_str):
                r = str(reason_str or "").upper()
                # 1 = orphan (last) · 0 = real trade (first)
                if "ORPHAN_AUTO_CLOSE" in r or "AUTO CLOSE" in r:
                    return 1
                return 0
            _exit_rows.sort(
                key=lambda x: (
                    _cat_priority(x[10] if len(x) > 10 else ""),   # real first
                    # date-desc within category · negate ISO-string
                    # by encoding as YYYYMMDD int negated
                    -1 * int(str(x[0])[:10].replace("-","")) if x[0] else 0,
                ))
            # 2026-08-25 · CLEAN LAYOUT · body starts row 6 (after title +
            # 2 analysis + blank + header). Month color-band cadence:
            # walk in date-desc order · alternate light/dark grey each
            # time the month changes so operator scans monthly cohorts.
            _rowptr = _EXIT_HDR_ROW + 1
            _last_month = None
            _band_toggle = True   # True → light grey, False → white
            for _er in _exit_rows:
                (_dt_key, _tk_e, _sec_e, _rn_e, _entry_dt_e, _exit_dt_e,
                 _days_held, _entry_p, _exit_p, _pnl_e, _reason) = _er
                # Format as "August 2026" (matches Portfolio Month column)
                try:
                    from datetime import datetime as _dt3
                    _month_e = _dt3.strptime(str(_exit_dt_e or _dt_key)[:7],
                                                                "%Y-%m").strftime("%b %Y")
                except Exception:
                    _month_e = str(_exit_dt_e or _dt_key)[:7]
                # 2026-08-25 · add Confidence + Verdict per operator
                # "add same for all portfolio / exit stocks for us forward
                # validation". Lookup from investability_{market}.json.
                _iv_lookup = _iv_verdict_map if '_iv_verdict_map' in dir() else {}
                _iv_data_local = {}
                try:
                    import json as _js4
                    _iv_p_l = _ROOT / "reports" / f"investability_{mkt_key.lower()}.json"
                    if _iv_p_l.exists():
                        _iv_full = _js4.loads(_iv_p_l.read_text(encoding="utf-8"))
                        for _r_iv in (_iv_full.get("results") or []):
                            _iv_data_local[_r_iv["ticker"].upper()] = {
                                "score":   _r_iv.get("score"),
                                "verdict": _r_iv.get("verdict"),
                            }
                except Exception:
                    pass
                _iv_row = _iv_data_local.get(_tk_e.upper(), {})
                _conf_v = _iv_row.get("score")
                _vrd_v  = _iv_row.get("verdict", "")
                _vals = [_tk_e, _sec_e, _month_e, _rn_e, _entry_dt_e, _exit_dt_e,
                             _days_held, _entry_p, _exit_p,
                             (_pnl_e / 100.0 if isinstance(_pnl_e, (int, float)) else ""),
                             _conf_v if _conf_v is not None else "",
                             _vrd_v,
                             str(_reason or "")]
                for _c, _v in enumerate(_vals, start=1):
                    _cell = exit_ws.cell(_rowptr, _c, _v)
                    _cell.font = _Font(size=10)
                    _cell.alignment = _Align(horizontal="center", vertical="center")
                    if _c == 10:   # P&L column shifted +2 (Sector + Month)
                        _cell.number_format = "+0.00%;-0.00%;0.00%"
                # 2026-08-25 · operator "exit color code to entire row" ·
                # fill EVERY cell in the row with the P&L-based color, not
                # just the P&L cell.
                _row_fill_e = None
                if isinstance(_pnl_e, (int, float)):
                    if _pnl_e > 0.01:
                        _row_fill_e = _PF(start_color="C6EFCE",
                                                    end_color="C6EFCE", fill_type="solid")
                    elif _pnl_e < -0.01:
                        _row_fill_e = _PF(start_color="F8CBAD",
                                                    end_color="F8CBAD", fill_type="solid")
                if _row_fill_e is not None:
                    for _c in range(1, len(_exit_hdr) + 1):
                        exit_ws.cell(_rowptr, _c).fill = _row_fill_e
                # 2026-08-25 v2 · MONTH COLOR BAND on ALL rows (not just
                # zero-P&L). Operator "month colors missing". The Month
                # CELL gets its own distinctive fill · alternates per
                # month change so operator can scan monthly cohorts even
                # when the row background is green/red from P&L color.
                _cur_month = str(_exit_dt_e or _dt_key)[:7]
                if _cur_month != _last_month:
                    _band_toggle = not _band_toggle
                    _last_month = _cur_month
                _month_fill_hex = "BDD7EE" if _band_toggle else "FFF2CC"
                _month_cell = exit_ws.cell(_rowptr, 3)   # Month is col 3
                _month_cell.fill = _PF(start_color=_month_fill_hex,
                                       end_color=_month_fill_hex,
                                       fill_type="solid")
                _month_cell.font = _Font(bold=True, size=10, color="1F4E78")
                _rowptr += 1
            if not _exit_rows:
                exit_ws.merge_cells(f"A{_EXIT_HDR_ROW+1}:M{_EXIT_HDR_ROW+1}")
                _empty = exit_ws.cell(_EXIT_HDR_ROW+1, 1, "no exits in the last 90 days")
                _empty.alignment = _Align(horizontal="center")
                _empty.font = _Font(size=10, italic=True, color="7F7F7F")
            exit_ws.freeze_panes = f"A{_EXIT_HDR_ROW+1}"

            # 2026-08-25 · POPULATE the 2 analysis rows at top now that
            # _exit_rows is finalized. Row 2 · Total realized P&L +
            # exit count + win rate. Row 3 · Positive + Negative breakdown.
            try:
                # CEO 2026-08-27 reconciliation · REALIZED 90d scope
                # ONLY · canonical outcome_ledger formulas · same
                # across India + USA · never mixes current-portfolio
                # numbers into this summary.
                from backend.delivery.outcome_ledger import (
                    compute_realized_90d as _oc_realized,
                    format_exit_history_summary as _oc_r2,
                    format_exit_history_row3 as _oc_r3,
                )
                _oc_rows = []
                for _er in _exit_rows:
                    _pnl_v = _er[9]
                    _reason_v = _er[10] if len(_er) > 10 else ""
                    _oc_rows.append({
                        "pnl_pct":     _pnl_v if isinstance(_pnl_v, (int, float)) else None,
                        "exit_reason": str(_reason_v or ""),
                    })
                _oc_m = _oc_realized(_oc_rows)
                _r2e = exit_ws.cell(2, 1, _oc_r2(_oc_m))
                _r2e.font = _Font(bold=True, size=11, color="1F4E78")
                _r2e.alignment = _Align(horizontal="left", vertical="center")
                _r2e.fill = _PF(start_color="E7EEF7",
                                end_color="E7EEF7", fill_type="solid")
                _r3e = exit_ws.cell(3, 1, _oc_r3(_oc_m))
                _r3e.font = _Font(bold=True, size=11, color="1F4E78")
                _r3e.alignment = _Align(horizontal="left", vertical="center")
                _r3e.fill = _PF(start_color="E7EEF7",
                                end_color="E7EEF7", fill_type="solid")
                print(f"[exit_history:{mkt_key}] realized-90d banner · "
                      f"{_oc_m.n_exits} exits · WR {_oc_m.wr_pct}% · "
                      f"P&L {_oc_m.realized_pnl_pct:+.2f}% · "
                      f"comp: orphan={_oc_m.n_orphan_auto_close} "
                      f"rot={_oc_m.n_rotation} other={_oc_m.n_other} "
                      f"zero-excluded={_oc_m.n_zero_pnl_excluded}")
            except Exception as _e_top:
                print(f"[exit_history:{mkt_key}] top analysis rows skipped · "
                      f"{type(_e_top).__name__}: {_e_top}")

            # CEO 2026-08-28 · Monthly Summary moves to its OWN sheet ·
            # contract rule C5 · lineage-population rows only in Exit History
            # body · summary/decoration rows never inside a lineage
            # population. Prior state · monthly-summary trailer written
            # inline into Exit History body forced every validator (I28 ·
            # A22 · A23) to teach itself to skip trailer strings. Fixed
            # at source · Exit History body ends at the last lineage row ·
            # summary lives on a separate sheet.
            try:
                from collections import defaultdict as _dd
                _by_month = _dd(list)
                for _er in _exit_rows:
                    _dt_key = str(_er[0])[:7]     # YYYY-MM
                    _pnl_v = _er[9]               # P&L % index in tuple
                    # 2026-08-25 · exclude 0.0% same-day rotation artifacts ·
                    # they inflate the exit count without being real trades.
                    if isinstance(_pnl_v, (int, float)) and abs(_pnl_v) > 0.01:
                        _by_month[_dt_key].append(_pnl_v)
                # Create Monthly Summary as sheet position 2 · after Exit
                # History but before the main History sheet.
                _existing_pos = wb2.sheetnames.index("Exit History (90d)")
                _monthly_ws = wb2.create_sheet("Monthly Summary", _existing_pos + 1)
                _monthly_ws.merge_cells("A1:H1")
                _monthly_ws["A1"] = (f"AEGIS {mkt_key} · MONTHLY P&L SUMMARY · "
                                      f"last 3 months as of {latest_date or 'today'}")
                _monthly_ws["A1"].font = _Font(bold=True, size=14, color="FFFFFF")
                _monthly_ws["A1"].fill = _PF(start_color="1F4E78",
                                              end_color="1F4E78", fill_type="solid")
                _monthly_ws["A1"].alignment = _Align(horizontal="center",
                                                      vertical="center")
                _monthly_ws.row_dimensions[1].height = 28
                # Column headers on row 3 · row 2 stays blank for readability
                _sum_hdr = ["Month", "N Exits", "Wins", "Losses",
                                "Total P&L %", "Positive P&L %", "Negative P&L %", "Win Rate"]
                _widths_ms = [14, 10, 8, 8, 14, 16, 16, 12]
                for _c, _n in enumerate(_sum_hdr, start=1):
                    _sc = _monthly_ws.cell(3, _c, _n)
                    _sc.font = _Font(bold=True, size=11, color="FFFFFF")
                    _sc.fill = _PF(start_color="4472C4",
                                    end_color="4472C4", fill_type="solid")
                    _sc.alignment = _Align(horizontal="center")
                    _monthly_ws.column_dimensions[_gcl_src(_c)].width = _widths_ms[_c-1]
                # Body rows · most-recent-month first · limit 3 months
                from datetime import datetime as _dt5
                _ms_row = 4
                for _month in sorted(_by_month.keys(), reverse=True)[:3]:
                    _vals_m = _by_month[_month]
                    _n_ex = len(_vals_m)
                    _wins = [v for v in _vals_m if v > 0]
                    _losses = [v for v in _vals_m if v < 0]
                    _total = round(sum(_vals_m), 2)
                    _pos_sum = round(sum(_wins), 2)
                    _neg_sum = round(sum(_losses), 2)
                    _win_rate = (round(len(_wins) / max(1, len(_wins) + len(_losses)) * 100, 1)
                                        if (_wins or _losses) else 0.0)
                    try:
                        _month_label_s = _dt5.strptime(_month, "%Y-%m").strftime("%b %Y")
                    except Exception:
                        _month_label_s = _month
                    _row_vals = [_month_label_s, _n_ex, len(_wins), len(_losses),
                                        f"{_total:+.2f}%", f"{_pos_sum:+.2f}%",
                                        f"{_neg_sum:+.2f}%", f"{_win_rate}%"]
                    for _c, _v in enumerate(_row_vals, start=1):
                        _mc = _monthly_ws.cell(_ms_row, _c, _v)
                        _mc.font = _Font(size=10, bold=(_c == 5))
                        _mc.alignment = _Align(horizontal="center")
                        if _c == 5 and isinstance(_total, (int, float)):
                            if _total > 0:
                                _mc.fill = _PF(start_color="C6EFCE",
                                                end_color="C6EFCE", fill_type="solid")
                            elif _total < 0:
                                _mc.fill = _PF(start_color="F8CBAD",
                                                end_color="F8CBAD", fill_type="solid")
                    _ms_row += 1
                _monthly_ws.freeze_panes = "A4"
                print(f"[monthly_summary:{mkt_key}] separate sheet · "
                      f"{_ms_row - 4} months rendered (0% rotation artifacts excluded)")
            except Exception as _e:
                print(f"[monthly_summary:{mkt_key}] skipped · "
                      f"{type(_e).__name__}: {_e}")

            # Rename Sheet 3 · full history stays last
            ws2.title = f"AEGIS {mkt_key} History"

            # 2026-08-25 · operator "add month column plz in ... even in
            # 3rd sheet" + "mm-yyyy makes sense in single column like
            # May 2026" · Insert Month as leftmost column, formatted
            # "August 2026" (full month name + year).
            try:
                from datetime import datetime as _dt4
                ws2.insert_cols(1)
                _hist_h = [c.value for c in ws2[1]]
                ws2.cell(1, 1, "Month").font = _Font(bold=True, color="FFFFFF", size=11)
                ws2.cell(1, 1).fill = _PF(start_color="1F4E78",
                                                          end_color="1F4E78", fill_type="solid")
                _date_col_hist = None
                for _ci, _cn in enumerate(_hist_h, start=1):
                    if str(_cn or "").strip() == "Date":
                        _date_col_hist = _ci; break
                if _date_col_hist is not None:
                    for _hr in range(2, ws2.max_row + 1):
                        _dv = ws2.cell(_hr, _date_col_hist).value
                        _s = str(_dv or "")[:7] if _dv else ""
                        try:
                            _m = (_dt4.strptime(_s, "%Y-%m").strftime("%b %Y")
                                      if _s and "-" in _s else "")
                        except Exception:
                            _m = _s
                        ws2.cell(_hr, 1, _m)
            except Exception as _e:
                print(f"[history:{mkt_key}] Month column insert skipped · {_e}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · A17 POST-BUILD SAFETY-NET · product-grade fix.
            # Root cause: the sender has 2 independent bucket classifiers
            # (_row_classify_bucket vs _classify_priority) that can disagree,
            # letting rows with ACTION="🔴 EXIT" land in the ACTIVE section.
            # This sweep guarantees A17 can never fire regardless of upstream
            # logic: any ACTIVE row whose ACTION column starts "🔴 EXIT" is
            # migrated to the "🔴 EXIT · ACTION REQUIRED TODAY" section.
            # Idempotent · no-op when upstream is already correct.
            # ─────────────────────────────────────────────────────────
            try:
                pws = portfolio_ws
                _mig_count = 0
                _active_hdr_row = None
                _action_hdr_row = None
                _next_hdr_after_active = None
                # 1. Find section header row indexes · a row can BOTH be
                # the ACTION header AND terminate the ACTIVE band, so we
                # check each condition independently (no elif skips).
                for _rr in range(1, pws.max_row + 1):
                    _v = str(pws.cell(_rr, 1).value or "")
                    _is_active_hdr = ("🟢" in _v and "ACTIVE" in _v.upper())
                    _is_action_hdr = ("🔴 EXIT" in _v and
                                      "ACTION" in _v.upper())
                    _is_any_hdr = _is_active_hdr or _is_action_hdr or \
                                  _v.startswith(("🆕", "🟣", "🔴"))
                    if _is_active_hdr and _active_hdr_row is None:
                        _active_hdr_row = _rr
                    if _is_action_hdr and _action_hdr_row is None:
                        _action_hdr_row = _rr
                    if _active_hdr_row is not None and \
                       _next_hdr_after_active is None and \
                       _is_any_hdr and not _is_active_hdr and \
                       _rr > _active_hdr_row:
                        _next_hdr_after_active = _rr
                # Fallback: no next header found → ACTIVE runs to end
                if _active_hdr_row and _next_hdr_after_active is None:
                    _next_hdr_after_active = pws.max_row + 1
                if _active_hdr_row and _next_hdr_after_active:
                    # 2. Find A17-violating rows inside the ACTIVE band
                    _rescue_rows = []
                    for _rr in range(_active_hdr_row + 1,
                                     _next_hdr_after_active):
                        _act = str(pws.cell(_rr, 2).value or "")
                        _tk = str(pws.cell(_rr, 1).value or "")
                        if _act.startswith("🔴 EXIT") and _tk and \
                           not _tk.startswith(("🟢","🔴","🆕","🟣")):
                            # Capture the row's cells + formatting to move
                            _cells = []
                            for _cc in range(1, pws.max_column + 1):
                                _c = pws.cell(_rr, _cc)
                                _cells.append({
                                    "value": _c.value,
                                    "font": _c.font.copy() if _c.font else None,
                                    "fill": _c.fill.copy() if _c.fill else None,
                                    "align": _c.alignment.copy() if _c.alignment else None,
                                    "num_fmt": _c.number_format,
                                })
                            _rescue_rows.append((_rr, _cells))
                    if _rescue_rows and _action_hdr_row:
                        # 3. Insert rescued rows right after ACTION header,
                        # deleting them from the ACTIVE band.
                        # openpyxl · delete bottom-up to keep indexes stable.
                        _rescue_rows.sort(key=lambda t: t[0])
                        # First, delete the leak rows (bottom-up) so indexes stay valid
                        for _rr, _ in reversed(_rescue_rows):
                            pws.delete_rows(_rr, 1)
                        # After delete, ACTION header row shifts if it was
                        # below the deleted rows. Recompute.
                        _action_hdr_row_new = None
                        for _rr in range(1, pws.max_row + 1):
                            _v = str(pws.cell(_rr, 1).value or "")
                            if "🔴 EXIT" in _v and "ACTION" in _v.upper():
                                _action_hdr_row_new = _rr; break
                        if _action_hdr_row_new:
                            # Insert blank rows for rescued items
                            pws.insert_rows(_action_hdr_row_new + 1,
                                            amount=len(_rescue_rows))
                            for _i, (_, _cells) in enumerate(_rescue_rows):
                                _tgt = _action_hdr_row_new + 1 + _i
                                for _cc, _cd in enumerate(_cells, start=1):
                                    _c = pws.cell(_tgt, _cc, _cd["value"])
                                    if _cd["font"]:  _c.font = _cd["font"]
                                    if _cd["fill"]:  _c.fill = _cd["fill"]
                                    if _cd["align"]: _c.alignment = _cd["align"]
                                    if _cd["num_fmt"]: _c.number_format = _cd["num_fmt"]
                            _mig_count = len(_rescue_rows)
                if _mig_count:
                    print(f"[a17_safety_net:{mkt_key}] migrated {_mig_count} "
                          f"EXIT rows from ACTIVE → ACTION REQUIRED "
                          f"(product-grade fix · classifier invariant enforced)")
            except Exception as _e:
                print(f"[a17_safety_net:{mkt_key}] skipped · "
                      f"{type(_e).__name__}: {_e}")

            # 2026-08-26 · CEO canonical-population reconciliation ·
            # after ALL Portfolio writes finish (positions + SUGGESTED +
            # MOMENTUM + safety-net migrations), recompute Row 2/3 from
            # the ACTUAL VISIBLE R1/R2 rows on the sheet. Excludes
            # SHADOW / MOMENTUM / EXIT / SUGGESTED · counts only genuine
            # investment positions. This is the final authoritative pass
            # · guarantees header ≡ visible investment count.
            #
            # CEO 2026-08-31 · population-contract fix · split the
            # visible universe into ACTIVE / NEW / SUGGESTED counts so
            # the banner never conflates them. Prior state (bug): banner
            # said "Active (current): 36 positions" while body = 29
            # ACTIVE + 3 NEW + 4 SUGGESTED. That violated the Definitions
            # sheet's own rule: "Active count = unique Position IDs
            # classified as ACTIVE, excluding SUGGESTED/EXIT".
            try:
                # CEO 2026-09-01 · R1 retirement · load retired-runner set
                # from configs/aegis_retirement.yaml · all delivery-layer
                # consumers honor the same authority.
                try:
                    from backend.delivery.canonical.retirement import retired_runners as _retired_set
                    _RETIRED = _retired_set(_ROOT)
                except Exception:
                    _RETIRED = set()
                _n_r1_retired_hidden = 0
                _visible_pnls_final: list = []
                _visible_moves_final: list = []
                _visible_by_row: list = []
                _visible_tickers_final: list = []   # for Option B canonical emit
                # Population counters · separate ACTIVE / NEW / SUGGESTED
                _n_active_only = 0     # Lifecycle==ACTIVE (and not SUGGESTED)
                _n_new_only    = 0     # Lifecycle==NEW
                _n_suggested   = 0     # DECISION contains SUGGESTED or Runner==SHADOW
                for _rn_i in range(6, portfolio_ws.max_row + 1):
                    _rn_val  = str(portfolio_ws.cell(_rn_i, 9).value or "").upper()
                    _st_val  = str(portfolio_ws.cell(_rn_i, 20).value or "").upper()
                    _dec_val = str(portfolio_ws.cell(_rn_i, 3).value or "")
                    _life_val = str(portfolio_ws.cell(_rn_i, 4).value or "").upper()
                    _dec_upper = _dec_val.upper()
                    # CEO 2026-09-01 · R1 retirement · hide retired-runner
                    # rows from production Portfolio view · they remain in
                    # AEGIS History sheet + Registry for provenance · never
                    # deleted · just not counted as CURRENT production
                    # exposure.
                    if _rn_val in _RETIRED:
                        _n_r1_retired_hidden += 1
                        # Clear the row so it doesn't appear in the visible
                        # Portfolio body · but preserve the row range so we
                        # don't shift other data (openpyxl-safe: set values
                        # to empty · fill grey · won't be counted below)
                        for _cc in range(1, portfolio_ws.max_column + 1):
                            portfolio_ws.cell(_rn_i, _cc).value = None
                        continue
                    # SUGGESTED / SHADOW · counted separately, excluded from
                    # ACTIVE-P&L population but STILL visible in Portfolio.
                    if _rn_val == "SHADOW" or "SUGGESTED" in _dec_upper:
                        _n_suggested += 1
                        continue
                    # MOMENTUM · research runner · excluded from visible universe
                    if _rn_val == "MOMENTUM":
                        continue
                    # EXIT · not currently held · excluded from visible universe
                    if _st_val == "EXIT" or "🔴 EXIT" in _dec_val or "EXIT" in _dec_upper.split():
                        continue
                    # Row is CURRENT HOLDING · categorize by lifecycle
                    if "NEW" in _life_val:
                        _n_new_only += 1
                    else:
                        # ACTIVE / ACTIVE+ / HOLD / etc. all count as ACTIVE
                        _n_active_only += 1
                    _entry_v = portfolio_ws.cell(_rn_i, 23).value
                    _curr_v  = portfolio_ws.cell(_rn_i, 24).value
                    _pnl_v   = portfolio_ws.cell(_rn_i, 26).value
                    _visible_by_row.append(_rn_i)
                    _visible_tickers_final.append({
                        "ticker":   str(portfolio_ws.cell(_rn_i, 1).value or ""),
                        "runner":   _rn_val,
                        "decision": _dec_val,
                        "lifecycle": str(portfolio_ws.cell(_rn_i, 4).value or ""),
                        "entry_date": str(portfolio_ws.cell(_rn_i, 13).value or "")[:10],
                    })
                    if isinstance(_pnl_v, (int, float)):
                        _visible_pnls_final.append(_pnl_v * 100)
                    elif (isinstance(_entry_v, (int, float)) and _entry_v > 0
                          and isinstance(_curr_v, (int, float))):
                        _visible_pnls_final.append((_curr_v - _entry_v) / _entry_v * 100)
                _n_visible = len(_visible_by_row)   # ACTIVE + NEW (excludes SUGGESTED)
                _pnl_avg_f = (sum(_visible_pnls_final) / len(_visible_pnls_final)
                              if _visible_pnls_final else 0)
                _today_avg_f = (sum(_today_moves) / len(_today_moves)
                                if _today_moves else 0)
                _pos_f = [p for p in _visible_pnls_final if p > 0]
                _neg_f = [p for p in _visible_pnls_final if p < 0]
                _pos_avg_f = round(sum(_pos_f)/len(_pos_f), 2) if _pos_f else 0
                _neg_avg_f = round(sum(_neg_f)/len(_neg_f), 2) if _neg_f else 0
                # 2026-08-27 · CEO reconciliation · read the ACTUAL Exit
                # History sheet (single source of truth) and compute the
                # I25-compatible metrics from it. I25 counts EVERY body
                # row with numeric P&L in col 10 · we mirror that same
                # rule here so Portfolio-header count == Exit-History
                # body count by construction. The Exit-History banner
                # separately uses canonical outcome_ledger (rotation-
                # excluded) for statistical evidence.
                _eh_n = 0
                _eh_pnls_pct: list = []
                if "Exit History (90d)" in wb2.sheetnames:
                    _eh_ws = wb2["Exit History (90d)"]
                    for _eh_r in range(6, _eh_ws.max_row + 1):
                        _eh_pnl_c = _eh_ws.cell(_eh_r, 10).value
                        if isinstance(_eh_pnl_c, (int, float)):
                            _eh_n += 1
                            # Normalize to %: values stored as fraction
                            # (0.05) → 5%; values already in % pass
                            # through. Threshold 5 same as prior code.
                            _eh_pnls_pct.append(
                                _eh_pnl_c * 100 if abs(_eh_pnl_c) < 5
                                else _eh_pnl_c)
                _eh_sum = round(sum(_eh_pnls_pct), 2) if _eh_pnls_pct else 0.0
                _eh_wr  = (round(sum(1 for p in _eh_pnls_pct if p > 0)
                                    / len(_eh_pnls_pct) * 100, 1)
                           if _eh_pnls_pct else 0.0)
                # CEO 2026-08-31 · Portfolio banner population split ·
                # separate ACTIVE / NEW / SUGGESTED counts so the banner
                # can never conflate them. P&L numbers get explicit
                # scope labels (ACTIVE holdings · equal-weight per
                # position). Realized 90d reference paren stays
                # untouched · locked I25 regex `Realized 90d[^(]*\(\s*
                # (\d+)\s*exits` requires the FIRST `(` after
                # "Realized 90d" to be the count paren, so scope labels
                # for that segment must use em-dashes not parens.
                # Adding "(equal-weight per trade)" INSIDE the count
                # paren keeps I25 happy · the regex captures {_eh_n}
                # before hitting our added phrase.
                # CEO 2026-08-31 · B2 · Lifecycle and Decision are two
                # distinct axes, not one. Banner must not label them the
                # same way. Row 2 = Lifecycle (position state) · Row 3 =
                # Decision (today's model call). Positive/negative moves
                # to a labeled sub-section within Row 3.
                #
                # Compute Decision-axis counts from the body's Decision +
                # Status columns (independent of Lifecycle counts).
                _n_fresh_rec = 0    # Decision col 3 contains "NEW"
                _n_strong_buy = 0
                _n_buy = 0
                _n_hold = 0
                for _rd_i in range(6, portfolio_ws.max_row + 1):
                    _rd_v = str(portfolio_ws.cell(_rd_i, 3).value or "").upper()
                    _sd_v = str(portfolio_ws.cell(_rd_i, 20).value or "").upper()
                    _rn_v = str(portfolio_ws.cell(_rd_i, 9).value or "").upper()
                    if "SUGGESTED" in _rd_v or _rn_v == "SHADOW":
                        continue
                    if "NEW" in _rd_v:
                        _n_fresh_rec += 1
                    elif "STRONG BUY" in _sd_v:
                        _n_strong_buy += 1
                    elif "BUY" in _sd_v:
                        _n_buy += 1
                    elif "HOLD" in _sd_v:
                        _n_hold += 1
                # CEO 2026-08-31 clarification · three distinct axes:
                #   Lifecycle  = position state (ACTIVE / NEW)
                #   Decision   = today's model call (BUY / HOLD / NEW-REC / EXIT)
                #   Suggested  = display category (recommendation surfaced · not held)
                # Banner MUST label them separately · never conflate Suggested
                # with Lifecycle=NEW · never conflate Decision=NEW with Lifecycle=NEW.
                _r2_final = (
                    f"🟢 Lifecycle: {_n_active_only} ACTIVE · "
                    f"{_n_new_only} NEW  ·  "
                    f"🟣 Suggested: {_n_suggested} (display category · not currently held)"
                    f"  ·  Unrealized P&L — ACTIVE holdings, equal-weight per position — "
                    f"{_pnl_avg_f:+.2f}%  ·  "
                    f"Today's P&L: {_today_avg_f:+.2f}%  ·  "
                    f"Realized 90d — historical · see Exit History sheet — "
                    f"({_eh_n} exits · WR {_eh_wr}% · P&L {_eh_sum:+.2f}% · equal-weight per trade)")
                if _stale_positions:
                    _r2_final += f"  ·  ⚠ {_stale_positions} stale"
                portfolio_ws.cell(2, 1).value = _r2_final
                _r3_final = (
                    f"📋 Today's decisions: {_n_strong_buy} STRONG-BUY · "
                    f"{_n_buy} BUY · {_n_hold} HOLD · "
                    f"{_n_fresh_rec} FRESH-REC  ·  "
                    f"✅ ACTIVE positive: {len(_pos_f)} pos avg +{_pos_avg_f:.2f}%  ·  "
                    f"❌ ACTIVE negative: {len(_neg_f)} pos avg {_neg_avg_f:.2f}%  ·  "
                    f"(equal-weight per position · capital-weighted return TBD)")
                portfolio_ws.cell(3, 1).value = _r3_final
                print(f"[xlsx:{mkt_key}] Row 2/3 FINAL reconciliation · "
                      f"{_n_visible} genuine investment positions "
                      f"(excludes SHADOW/MOMENTUM/EXIT/SUGGESTED)")
                # 2026-08-26 · CEO Option B · sender emits canonical
                # INVESTMENT_ACTIVE list as JSON · SINGLE source of truth
                # for I8 validator. Registry raw active - business-rule
                # exclusions (AVOID/degraded/bucket-terminal/SHADOW/etc.)
                # = the exact set rendered here.
                try:
                    import json as _js_can
                    from datetime import datetime as _dt_can, timezone as _tz_can
                    _canon_p = (_ROOT / "reports" / "context"
                                / f"portfolio_canonical_{mkt_key.lower()}.json")
                    _canon_p.parent.mkdir(parents=True, exist_ok=True)
                    _canon_payload = {
                        "engine":  "aegis.delivery.portfolio_canonical.v1",
                        "market":  mkt_key.lower(),
                        "generated_utc": _dt_can.now(_tz_can.utc).isoformat(
                                          timespec="seconds"),
                        "n_investment_active":   _n_visible,
                        "investment_active":     _visible_tickers_final,
                    }
                    _canon_p.write_text(
                        _js_can.dumps(_canon_payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
                    print(f"[xlsx:{mkt_key}] canonical INVESTMENT_ACTIVE "
                          f"list emitted · {_n_visible} positions · "
                          f"{_canon_p.relative_to(_ROOT)}")
                except Exception as _e_can:
                    print(f"[xlsx:{mkt_key}] canonical emit failed · "
                          f"{type(_e_can).__name__}: {_e_can}")
            except Exception as _e_final:
                print(f"[xlsx:{mkt_key}] final Row 2/3 reconciliation failed · "
                      f"{type(_e_final).__name__}: {_e_final}")

            # CEO 2026-08-28 · Path A directive · Registry-ACTIVE completeness.
            # Portfolio MUST show every Registry ACTIVE position · stable
            # across CI runs. Prior state · Portfolio filters iterated
            # today's source-XLSX signal fires and dropped positions that
            # weren't signaled today (3-7 varying · 18 Registry ACTIVE).
            # Fix · after the main row emit + reconciliation, append
            # canonical rows for every Registry ACTIVE position not yet
            # displayed. Uses backend/delivery/portfolio_source (Registry
            # + snapshot ledger + parquet · pure function · deterministic).
            try:
                from backend.delivery.portfolio_source import (
                    missing_tickers as _pf_missing,
                )
                # Snapshot which (runner, ticker) the main loop displayed
                _displayed_rt: set = set()
                for _r in range(6, portfolio_ws.max_row + 1):
                    _tk = portfolio_ws.cell(_r, 1).value
                    if not _tk: continue
                    _tks = str(_tk).upper()
                    if not _tks or ' ' in _tks or _tks.startswith(('🟢','🔴','🆕','🟣','📊','AEGIS','TICKER')):
                        continue
                    _rn = portfolio_ws.cell(_r, 9).value
                    if _rn:
                        _displayed_rt.add((str(_rn).upper().replace("_NEW",""), _tks))
                _missing = _pf_missing(_ROOT, mkt_key, asof, _displayed_rt)
                # CEO 2026-09-01 · R1 retirement · Path-A must NOT append
                # retired-runner Registry-ACTIVE rows to production
                # Portfolio view · they remain in Registry/History for
                # audit provenance · but never appear as current position.
                try:
                    from backend.delivery.canonical.retirement import retired_runners as _pa_retired
                    _pa_retired_set = _pa_retired(_ROOT)
                except Exception:
                    _pa_retired_set = set()
                _missing_before_ret = len(_missing) if _missing else 0
                if _missing and _pa_retired_set:
                    _missing = [_m for _m in _missing
                                 if str(_m.get("runner", "")).upper() not in _pa_retired_set]
                    _n_pa_hidden = _missing_before_ret - len(_missing)
                    if _n_pa_hidden > 0:
                        print(f"[xlsx:{mkt_key}] R1-retirement · Path-A hid "
                              f"{_n_pa_hidden} retired-runner Registry-ACTIVE rows "
                              f"from production Portfolio (audit trail preserved)")
                if _missing:
                    _from_row = portfolio_ws.max_row + 1
                    from openpyxl.styles import (
                        Font as _PfFont, PatternFill as _PfFill,
                        Alignment as _PfAlign,
                    )
                    _hold_fill = _PfFill(start_color="F0F4F8",
                                          end_color="F0F4F8", fill_type="solid")
                    # CEO 2026-08-28 · missing-field semantics (rule C4):
                    # holding-no-signal rows MUST NOT fabricate LOW / PENDING
                    # / 0 · engine did not evaluate these positions today.
                    # Emit explicit em-dash so the operator reads "not
                    # evaluated" not "engine says LOW" (which is a real
                    # signal-row value).
                    _MISSING = "—"
                    for _pi, _p in enumerate(_missing):
                        _rr = _from_row + _pi
                        # CEO 2026-09-01 · Path-A rows were showing Sector=—
                        # because portfolio_source._sector_lookup reads
                        # configs/sector_map.json which does not exist.
                        # Use the sender's own _sector_for helper (same
                        # lookup used by signal rows) so Path-A rows get
                        # a real sector when one is knowable. Only fall
                        # back to "—" when truly unknown.
                        try:
                            _sec_v = _sector_for(_p["ticker"], mkt_key) or \
                                     _p.get("sector") or _MISSING
                        except Exception:
                            _sec_v = _p.get("sector") or _MISSING
                        _cells = {
                            1:  _p["ticker"],
                            2:  f"🟢 ACTIVE (holding · no signal today)",
                            3:  "🟢 ACTIVE",
                            4:  "🟢 ACTIVE",
                            5:  _p["entry_date"][:7],
                            9:  _p["runner"],
                            10: "🔹 R1 ONLY" if _p["runner"] == "R1" else "🔸 R2 ONLY",
                            11: _sec_v,
                            13: _p["entry_date"],
                            15: _p["days_held"],
                            16: _MISSING,        # Urgency · not evaluated
                            17: "Registry-sourced · today's signal not fired",
                            20: "HOLD",
                            21: _MISSING,        # Inv Quality · not evaluated
                            22: _MISSING,        # Investability · not scored
                            23: _p["entry_price"],
                            24: _p["current_price"],
                            26: _p["pnl_pct"] / 100.0,   # decimal · % format applied below
                            30: (f"Hold · position from {_p['created_date']} · "
                                  f"today's signal did not fire"),
                        }
                        for _cc, _vv in _cells.items():
                            _sc = portfolio_ws.cell(_rr, _cc, _vv)
                            _sc.fill = _hold_fill
                            _sc.font = _PfFont(size=10)
                            # Match signal-row P&L display · Excel-formats
                            # decimal 0.0836 as "8.36%" · same as signal rows.
                            if _cc == 26 and isinstance(_vv, (int, float)):
                                _sc.number_format = "0.00%"
                    print(f"[xlsx:{mkt_key}] Portfolio completeness · "
                          f"appended {len(_missing)} Registry-ACTIVE positions "
                          f"not in today's source signals · "
                          f"total Portfolio ACTIVE = "
                          f"{len(_displayed_rt) + len(_missing)}")
                    # CEO 2026-08-31 · banner must reflect POST-PathA counts.
                    # Prior bug (CEO deep-review 2026-08-31): banner said
                    # "16 ACTIVE" but body had 29 ACTIVE (16 signal-enriched
                    # + 13 Path-A holding rows). Definitions sheet declares
                    # Portfolio source = Registry ACTIVE · so holding rows
                    # MUST be counted. Support BOTH the current banner
                    # format "Current Portfolio: N ACTIVE · M NEW · K
                    # SUGGESTED" AND the legacy "Active (current): N".
                    _r2_true = portfolio_ws.cell(2, 1).value or ""
                    if _r2_true:
                        import re as _re_up
                        _n_added = len(_missing)
                        _r2_str = str(_r2_true)
                        # New format · bump the ACTIVE count only
                        _m_new = _re_up.search(
                            r"(?:Lifecycle|Current Portfolio):\s*(\d+)\s+ACTIVE",
                            _r2_str)
                        if _m_new:
                            _old_active = int(_m_new.group(1))
                            _new_active = _old_active + _n_added
                            _r2_str = _re_up.sub(
                                r"(Lifecycle|Current Portfolio):\s*\d+\s+ACTIVE",
                                lambda m: f"{m.group(1)}: {_new_active} ACTIVE",
                                _r2_str, count=1)
                        elif "Active (current)" in _r2_str:
                            # Legacy format · fall back to prior behavior
                            _new_n = len(_displayed_rt) + len(_missing)
                            _r2_str = _re_up.sub(
                                r"Active \(current\):\s*\d+",
                                f"Active (current): {_new_n}",
                                _r2_str)
                        portfolio_ws.cell(2, 1).value = _r2_str
            except Exception as _e_pf:
                print(f"[xlsx:{mkt_key}] Portfolio completeness pass skipped · "
                      f"{type(_e_pf).__name__}: {_e_pf}")

            # CEO 2026-08-31 · lifecycle freshness post-process.
            # Prior bug (CEO deep-review 2026-08-31): MRF/BHARTIARTL/
            # RELIANCE displayed as Lifecycle=NEW with entry_date=Aug 25
            # and Days=0 on an Aug 31 workbook · temporally inconsistent.
            # Root cause: is_new_position flag uses rec_date==asof (row
            # was regenerated today) rather than actual entry event.
            # Fix (delivery layer only · does NOT touch R1/R2/E1/E2/E3):
            # after all rows are emitted, if entry_date < asof:
            #   · Lifecycle=NEW → downgrade to ACTIVE (position is not
            #     "new today" · it's a re-recommendation of a held pos)
            #   · Days must equal (asof - entry_date) not 0
            try:
                from datetime import date as _lc_date
                _asof_lc = _lc_date.fromisoformat(str(asof)[:10])
                _n_lc_lifecycle = 0
                _n_lc_days = 0
                for _lr in range(6, portfolio_ws.max_row + 1):
                    _life_cell = portfolio_ws.cell(_lr, 4)
                    _life_v = str(_life_cell.value or "")
                    _ent_v = portfolio_ws.cell(_lr, 13).value
                    _ent_str = str(_ent_v)[:10] if _ent_v else ""
                    try:
                        _ent_d = _lc_date.fromisoformat(_ent_str)
                    except Exception:
                        continue
                    _true_days = (_asof_lc - _ent_d).days
                    # Fix Lifecycle: NEW → ACTIVE if position is not
                    # actually born today.
                    if "NEW" in _life_v.upper() and _true_days > 0:
                        _life_cell.value = "🟢 ACTIVE"
                        _n_lc_lifecycle += 1
                    # CEO 2026-09-01 · row-background recolor for the
                    # "held position that got a fresh rec today" class ·
                    # any row where Lifecycle=ACTIVE but Decision=NEW
                    # AND entry_date < asof · previously got the purple
                    # NEW-tier fill from main emit · visually
                    # indistinguishable from SUGGESTED. Recolor to
                    # green ACTIVE tier so operator can tell them
                    # apart. Runs on EVERY row that qualifies · not
                    # only rows my post-process actively promoted.
                    _dec_cell = portfolio_ws.cell(_lr, 3)
                    _dec_v = str(_dec_cell.value or "").upper()
                    _life_v_now = str(_life_cell.value or "").upper()
                    _run_v = str(portfolio_ws.cell(_lr, 9).value or "").upper()
                    _is_active_lifecycle = "ACTIVE" in _life_v_now and "NEW" not in _life_v_now
                    _is_new_decision = "NEW" in _dec_v and "SUGGESTED" not in _dec_v
                    _is_shadow_runner = _run_v == "SHADOW"
                    if _is_active_lifecycle and _is_new_decision and \
                            not _is_shadow_runner and _true_days > 0:
                        try:
                            from openpyxl.styles import PatternFill as _LcFill
                            _new_active_fill = _LcFill(
                                start_color="C6EFCE", end_color="C6EFCE",
                                fill_type="solid")
                            for _fill_c in range(1, portfolio_ws.max_column + 1):
                                portfolio_ws.cell(_lr, _fill_c).fill = _new_active_fill
                        except Exception:
                            pass
                    # Fix Days column · always trust entry_date-derived
                    # value if a real date is present.
                    _days_cell = portfolio_ws.cell(_lr, 15)
                    if _days_cell.value != _true_days:
                        _days_cell.value = _true_days
                        _n_lc_days += 1
                if _n_lc_lifecycle or _n_lc_days:
                    print(f"[xlsx:{mkt_key}] lifecycle post-process · "
                          f"{_n_lc_lifecycle} rows NEW→ACTIVE (entry_date<asof) · "
                          f"{_n_lc_days} Days values corrected from entry_date")
                # Re-sync banner counts · if the lifecycle promotion moved
                # N rows from NEW to ACTIVE, the banner must reflect that
                # (else banner "29 ACTIVE · 3 NEW" while body has 32 ACTIVE
                # + 0 NEW). Read the current banner, subtract from NEW,
                # add to ACTIVE.
                if _n_lc_lifecycle > 0:
                    import re as _re_lc2
                    _bnr = str(portfolio_ws.cell(2, 1).value or "")
                    _m_a = _re_lc2.search(
                        r"(?:Lifecycle|Current Portfolio):\s*(\d+)\s+ACTIVE\s*·\s*(\d+)\s+NEW",
                        _bnr)
                    if _m_a:
                        _cur_a = int(_m_a.group(1))
                        _cur_n = int(_m_a.group(2))
                        _new_a = _cur_a + _n_lc_lifecycle
                        _new_n = max(0, _cur_n - _n_lc_lifecycle)
                        _bnr = _re_lc2.sub(
                            r"(Lifecycle|Current Portfolio):\s*\d+\s+ACTIVE\s*·\s*\d+\s+NEW",
                            lambda m: f"{m.group(1)}: {_new_a} ACTIVE · {_new_n} NEW",
                            _bnr, count=1)
                        portfolio_ws.cell(2, 1).value = _bnr
                        print(f"[xlsx:{mkt_key}] banner re-synced post-lifecycle · "
                              f"ACTIVE {_cur_a}→{_new_a} · NEW {_cur_n}→{_new_n}")
            except Exception as _e_lc:
                print(f"[xlsx:{mkt_key}] lifecycle post-process skipped · "
                      f"{type(_e_lc).__name__}: {_e_lc}")

            # CEO 2026-08-27 reconciliation directive · Definitions sheet.
            # Publishes the scope + formula + composition rules INSIDE the
            # workbook so the reader can never misinterpret current vs
            # historical numbers. Identical across markets.
            # Import styles LOCALLY here · the module-level aliases
            # _Font / _Align are set further down (~line 4074) and
            # were NOT in scope on the first CI run · Definitions sheet
            # got silently dropped by the except-Exception handler.
            try:
                from openpyxl.styles import (
                    Font as _DefFont,
                    Alignment as _DefAlign,
                    PatternFill as _DefFill,
                )
                from backend.delivery.outcome_ledger import (
                    DEFINITIONS_SHEET_NAME as _DEF_NAME,
                    DEFINITIONS_ROWS as _DEF_ROWS,
                )
                if _DEF_NAME in wb2.sheetnames:
                    del wb2[_DEF_NAME]
                _def_ws = wb2.create_sheet(_DEF_NAME)
                _def_ws.column_dimensions["A"].width = 42
                _def_ws.column_dimensions["B"].width = 110
                for _di, (_k, _v) in enumerate(_DEF_ROWS, start=1):
                    _c1 = _def_ws.cell(_di, 1, _k)
                    _c2 = _def_ws.cell(_di, 2, _v)
                    _c2.alignment = _DefAlign(wrap_text=True, vertical="top")
                    if _k.startswith("──"):
                        _c1.font = _DefFont(bold=True, size=11, color="FFFFFF")
                        _c1.fill = _DefFill(start_color="1F4E78",
                                             end_color="1F4E78", fill_type="solid")
                        _def_ws.merge_cells(start_row=_di, start_column=1,
                                             end_row=_di, end_column=2)
                    elif _di == 1:
                        _c1.font = _DefFont(bold=True, size=14, color="1F4E78")
                        _def_ws.merge_cells(start_row=_di, start_column=1,
                                             end_row=_di, end_column=2)
                    elif not _v:
                        _c1.font = _DefFont(bold=True, size=11, color="1F4E78")
                    else:
                        _c1.font = _DefFont(bold=True, size=10)
                        _c2.font = _DefFont(size=10, color="404040")
                print(f"[xlsx:{mkt_key}] Definitions sheet emitted · "
                      f"{len(_DEF_ROWS)} rows")
            except Exception as _e_def:
                print(f"[xlsx:{mkt_key}] Definitions sheet skipped · "
                      f"{type(_e_def).__name__}: {_e_def}")

            wb2.save(out_path)
            src_wb.close()
            # ── Standard XLSX name · CEO 2026-09-01 · aegis_{market}_YYYY-MM-DD.xlsx
            # The dated file is the authoritative daily snapshot per CEO directive.
            # The undated aegis_history_{market}.xlsx remains as the "latest" alias
            # for backwards compatibility while consumers migrate over. Both files
            # are byte-identical at emission time.
            try:
                import shutil as _sh_std
                _std_dated = out_path.parent / (
                    f"aegis_{mkt_key.lower()}_{latest_date}.xlsx"
                )
                _sh_std.copyfile(out_path, _std_dated)
                print(f"[xlsx:{mkt_key}] standard-name snapshot -> "
                      f"{_std_dated.relative_to(_ROOT)}")

                # CEO 2026-09-02 · SINGLE-SOURCE-OF-TRUTH RESTORE (LOCK contract)
                # The legacy sender above builds the 5-sheet OLD workbook and
                # just clobbered both out_path AND _std_dated. Rebuild the
                # 3-sheet canonical (01_Portfolio · 02_Today_Momentum ·
                # 03_Exit_History) BEFORE the Telegram send below so operator
                # receives the LOCKED contract, not the 5-sheet legacy.
                # Idempotent · no engine mods · zero signal-chain impact.
                try:
                    from datetime import date as _dt
                    from scripts.build_aegis_3sheet_workbook import (
                        build_workbook as _build_3sheet,
                    )
                    _asof_today = _dt.today().isoformat()
                    _res_3s = _build_3sheet(mkt_key.lower(), _ROOT, _asof_today)
                    print(f"[xlsx:{mkt_key}] 3-sheet canonical RESTORED "
                          f"(LOCK contract) · asof={_asof_today} · "
                          f"sheets={_res_3s['sheets']} · out_path + "
                          f"dated snapshot both 3-sheet")
                except Exception as _e_3s:
                    print(f"[xlsx:{mkt_key}] WARN 3-sheet restore FAILED · "
                          f"legacy 5-sheet remains · "
                          f"{type(_e_3s).__name__}: {_e_3s}")
                    return False
            except Exception as _e_std:
                print(f"[xlsx:{mkt_key}] standard-name snapshot failed · "
                      f"{type(_e_std).__name__}: {_e_std}")
                return False
            # Skip send if market has 0 rows (e.g., USA freshly wiped for S&P 500 reset)
            if len(keep_rows) == 0:
                print(f"[xlsx:{mkt_key}] SKIPPED · 0 rows for market (fresh start · awaiting next pipeline run)")
                return False
            from backend.context import price_integrity_guard as _pig
            _pig_positions = _pig.workbook_positions(out_path, mkt_key)
            # Settle aged-out closures before A23 evaluates the new workbook.
            try:
                from backend.delivery.lineage import episode_lineage
                lineage = episode_lineage.reconcile(_ROOT, mkt_key.lower(), asof)
                print(f"[lineage:{mkt_key}] {episode_lineage.summary_line(lineage)}")
                if lineage["unaccounted_after"]:
                    return False
            except Exception as exc:
                print(f"[lineage:{mkt_key}] reconciliation failed: {exc}")
                return False
            # 2026-08-25 · CRITICAL FIX · re-compute wave_regression AFTER
            # the safety-net has fixed the built XLSX. The earlier
            # wave_regression run at line ~1240 fires BEFORE the XLSX is
            # even written, so its output reflects yesterday's file state
            # and the delivery_gate (below) was reading STALE FAIL codes
            # for A17/A18/A22/A24 even after the safety-net cleaned them
            # up. Root cause of the "same 4 blockers persist" pattern.
            try:
                from backend.research import wave_regression as _wreg_post
                _wr_post = _wreg_post.compute(
                    _ROOT, mkt_key.lower(), latest_date)
                _wreg_post.emit(_ROOT, _wr_post)
                _post_fails = [c for c in _wr_post.checks
                                if c.get("status") == "FAIL"]
                print(f"[post_build_regression:{mkt_key}] recomputed · "
                      f"verdict={_wr_post.verdict} · "
                      f"{len(_post_fails)} FAILs after safety-net")
            except Exception as _e_pbr:
                print(f"[post_build_regression:{mkt_key}] recompute skipped · "
                      f"{type(_e_pbr).__name__}: {_e_pbr}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · LOSS ATTRIBUTION v2 + AVOIDANCE GUARD · CEO
            # directive "walk forward validation what it learnt from exit
            # data / any strategy on loss stocks / sector or cap analysis
            # to overcome losses / can u explore and build and push into
            # testing for future data and active portfolio in losses".
            #
            # Runs AFTER XLSX save · reads Registry + parquet + investability
            # · emits reports/research/loss_patterns_{mkt}.json (post-mortem
            # · 6-category classifier · sector + cap-size rollup) +
            # reports/context/loss_avoidance_{mkt}.json (forward-looking
            # · per-active-loser HOLD/TIGHTEN_STOP/EXIT/REVIEW verdict).
            # Non-blocking · never mutates recs · operator promotes findings.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import loss_attribution_v2 as _la
                _la_rep = _la.compute(_ROOT, mkt_key.lower())
                _la.emit(_ROOT, _la_rep)
                _la.emit_markdown(_ROOT, _la_rep)
                print(f"[loss_attribution:{mkt_key}] "
                      f"{_la.summary_line(_la_rep)}")
            except Exception as _e_la:
                print(f"[loss_attribution:{mkt_key}] skipped · "
                      f"{type(_e_la).__name__}: {_e_la}")

            try:
                from backend.research import loss_avoidance_guard as _lag
                _lag_positions = [
                    position for position in _pig_positions if position["status"] == "ACTIVE"
                ]
                _lag_rep = _lag.compute(_ROOT, mkt_key.lower(),
                                        _lag_positions)
                _lag.emit(_ROOT, _lag_rep)
                print(f"[loss_avoidance:{mkt_key}] "
                      f"{_lag.summary_line(_lag_rep)}")
                # Surface EXIT-verdict tickers in log for immediate attention
                for _v_lag in _lag_rep.verdicts:
                    if _v_lag.get("verdict") == "EXIT":
                        print(f"  ⚠ EXIT verdict · {_v_lag['ticker']} · "
                              f"pnl {_v_lag['pnl_pct']:+.2f}% · "
                              f"{', '.join(_v_lag.get('signals_fired', [])[:2])}")
            except Exception as _e_lag_o:
                print(f"[loss_avoidance:{mkt_key}] skipped · "
                      f"{type(_e_lag_o).__name__}: {_e_lag_o}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · PHASE A · Lifecycle Stabilization
            # audit. Runs 10 audits (Position ID immutable · one-active-
            # per-pair · NEW/EXISTING/RE-ENTRY classifier · no CLOSED→NEW
            # leaks · no SKIP in Portfolio · SKIP-not-in-P&L · Active vs
            # Exit P&L formula discipline · price alignment). Emits JSON
            # for CI monitoring. Non-blocking initially · promote to
            # BLOCKING after Phase A complete + 2-3 clean days.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import lifecycle_stabilization as _ls
                _ls_rep = _ls.compute(_ROOT, mkt_key.lower())
                _ls.emit(_ROOT, _ls_rep)
                print(f"[lifecycle_stabilization:{mkt_key}] "
                      f"{_ls.summary_line(_ls_rep)}")
                for _a in _ls_rep.audits:
                    if _a.status == "FAIL":
                        print(f"  ❌ {_a.code} {_a.name} · {_a.detail}")
            except Exception as _e_ls:
                print(f"[lifecycle_stabilization:{mkt_key}] skipped · "
                      f"{type(_e_ls).__name__}: {_e_ls}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · PHASE B · Opportunity Engine
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import opportunity_engine as _oe
                _oe_rep = _oe.compute(_ROOT, mkt_key.lower(), latest_date)
                _oe.emit(_ROOT, _oe_rep)
                print(f"[opportunity_engine:{mkt_key}] "
                      f"{_oe.summary_line(_oe_rep)}")
            except Exception as _e_oe:
                print(f"[opportunity_engine:{mkt_key}] skipped · "
                      f"{type(_e_oe).__name__}: {_e_oe}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · PHASE C · Attribution Matrix
            # (multi-dim rollups · winner-vs-loser dimensions · false pos)
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import attribution_matrix as _am
                _am_rep = _am.compute(_ROOT, mkt_key.lower())
                _am.emit(_ROOT, _am_rep)
                print(f"[attribution_matrix:{mkt_key}] "
                      f"{_am.summary_line(_am_rep)}")
                # Phase D · auto-file tickets from findings (N-gated)
                try:
                    from backend.research import research_ticket as _rt
                    _filed = _rt.auto_file_from_attribution(
                        _ROOT, mkt_key.lower(), _am_rep)
                    if _filed:
                        print(f"[research_ticket:{mkt_key}] filed "
                              f"{len(_filed)} tickets · {_filed[:3]}")
                except Exception as _e_rt:
                    print(f"[research_ticket:{mkt_key}] skipped · "
                          f"{type(_e_rt).__name__}: {_e_rt}")
            except Exception as _e_am:
                print(f"[attribution_matrix:{mkt_key}] skipped · "
                      f"{type(_e_am).__name__}: {_e_am}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M.1 · Hardening engines · NEW-opportunity
            # forward outcomes + ranking effectiveness + missed-opportunity
            # classifier (successful reject vs missed winner).
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import new_opportunity_outcomes as _oo
                _oo_rep = _oo.compute(_ROOT, mkt_key.lower())
                _oo.emit(_ROOT, _oo_rep)
                print(f"[new_opp_outcomes:{mkt_key}] "
                      f"{_oo.summary_line(_oo_rep)[:200]}")
            except Exception as _e_oo:
                print(f"[new_opp_outcomes:{mkt_key}] skipped · "
                      f"{type(_e_oo).__name__}: {_e_oo}")
            try:
                from backend.research import ranking_effectiveness as _re
                _re_rep = _re.compute(_ROOT, mkt_key.lower())
                _re.emit(_ROOT, _re_rep)
                print(f"[ranking_effectiveness:{mkt_key}] "
                      f"{_re.summary_line(_re_rep)}")
            except Exception as _e_re:
                print(f"[ranking_effectiveness:{mkt_key}] skipped · "
                      f"{type(_e_re).__name__}: {_e_re}")
            try:
                from backend.research import missed_opportunity_v2 as _mo
                _mo_rep = _mo.compute(_ROOT, mkt_key.lower())
                _mo.emit(_ROOT, _mo_rep)
                print(f"[missed_opportunity:{mkt_key}] "
                      f"{_mo.summary_line(_mo_rep)}")
            except Exception as _e_mo:
                print(f"[missed_opportunity:{mkt_key}] skipped · "
                      f"{type(_e_mo).__name__}: {_e_mo}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · Short-Term Momentum + Backtest
            # Quick rise + quick fall detector with volatility-adjusted
            # thresholds · RSI · volume · sector context · multi-timeframe.
            # Backtest walk-forward evaluates verdict accuracy.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import short_term_momentum as _sm
                _sm_rep = _sm.compute(_ROOT, mkt_key.lower())
                _sm.emit(_ROOT, _sm_rep)
                print(f"[short_term_momentum:{mkt_key}] "
                      f"{_sm.summary_line(_sm_rep)}")
            except Exception as _e_sm:
                print(f"[short_term_momentum:{mkt_key}] skipped · "
                      f"{type(_e_sm).__name__}: {_e_sm}")
            try:
                from backend.research import short_term_momentum_backtest as _smb
                _smb_rep = _smb.compute(_ROOT, mkt_key.lower(),
                                        lookback_days=60, universe_limit=100)
                _smb.emit(_ROOT, _smb_rep)
                print(f"[momentum_backtest:{mkt_key}] "
                      f"{_smb.summary_line(_smb_rep)}")
            except Exception as _e_smb:
                print(f"[momentum_backtest:{mkt_key}] skipped · "
                      f"{type(_e_smb).__name__}: {_e_smb}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M.1 · Timing Engine (M10)
            # Investability + Momentum + Regime → Timing Score + Verdict
            # NON-BLOCKING research output · never mutates R1/R2
            # ─────────────────────────────────────────────────────────
            try:
                from backend.decision import timing_engine as _te
                _te_rep = _te.compute(_ROOT, mkt_key.lower())
                _te.emit(_ROOT, _te_rep)
                print(f"[timing_engine:{mkt_key}] "
                      f"{_te.summary_line(_te_rep)}")
            except Exception as _e_te:
                print(f"[timing_engine:{mkt_key}] skipped · "
                      f"{type(_e_te).__name__}: {_e_te}")
            try:
                from backend.research import momentum_attribution as _ma
                _ma_rep = _ma.compute(_ROOT, mkt_key.lower())
                _ma.emit(_ROOT, _ma_rep)
                print(f"[momentum_attribution:{mkt_key}] "
                      f"{_ma.summary_line(_ma_rep)}")
            except Exception as _e_ma:
                print(f"[momentum_attribution:{mkt_key}] skipped · "
                      f"{type(_e_ma).__name__}: {_e_ma}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · LOCK GATE · 8-check verifier
            # CEO's final acceptance gate. Verdict: READY_TO_LOCK /
            # ALMOST_READY / NOT_READY. Non-blocking · surfaces status.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import sprint_m_lock_gate as _lg
                _lg_rep = _lg.compute(_ROOT, mkt_key.lower())
                _lg.emit(_ROOT, _lg_rep)
                print(f"[sprint_m_lock_gate:{mkt_key}] "
                      f"{_lg.summary_line(_lg_rep)}")
                print(f"  {_lg_rep.recommendation}")
            except Exception as _e_lg:
                print(f"[sprint_m_lock_gate:{mkt_key}] skipped · "
                      f"{type(_e_lg).__name__}: {_e_lg}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · Part 22 · Consolidated Alpha Report
            # (25 CEO metrics + top-10 tickets · JSON + markdown)
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import aegis_alpha_report as _ar
                _ar_rep = _ar.compute(_ROOT, mkt_key.lower())
                _ar.emit(_ROOT, _ar_rep)
                _ar.emit_markdown(_ROOT, _ar_rep)
                print(f"[alpha_report:{mkt_key}] {_ar.summary_line(_ar_rep)}")
            except Exception as _e_ar:
                print(f"[alpha_report:{mkt_key}] skipped · "
                      f"{type(_e_ar).__name__}: {_e_ar}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · Part 19 · CEO Daily Summary
            # (5-section digest · markdown for daily glance)
            # ─────────────────────────────────────────────────────────
            try:
                from backend.delivery import ceo_daily_summary as _cd
                _cd_rep = _cd.compute(_ROOT, mkt_key.lower())
                _cd.emit(_ROOT, _cd_rep)
                print(f"[ceo_daily:{mkt_key}] {_cd.summary_line(_cd_rep)}")
            except Exception as _e_cd:
                print(f"[ceo_daily:{mkt_key}] skipped · "
                      f"{type(_e_cd).__name__}: {_e_cd}")

            # ─────────────────────────────────────────────────────────
            # 2026-08-25 · SPRINT M · PHASE E · Emerging Leader (Small-Cap)
            # Separate research pipeline · never contaminates R1/R2.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.research import emerging_leader_engine as _el
                # Only run India for now (universe cap coverage)
                if mkt_key.lower() == "india":
                    _el_rep = _el.compute(_ROOT, mkt_key.lower())
                    _el.emit(_ROOT, _el_rep)
                    print(f"[emerging_leader:{mkt_key}] "
                          f"{_el.summary_line(_el_rep)}")
            except Exception as _e_el:
                print(f"[emerging_leader:{mkt_key}] skipped · "
                      f"{type(_e_el).__name__}: {_e_el}")

            # 2026-08-25 · PRICE INTEGRITY GUARD · CEO directive:
            # "check if ur entry price what u r offering and exit price
            # are inlined in data and date and on that day with history
            # we preserved". 6 checks · PI1/PI2/PI5 block delivery on
            # FAIL · PI3/PI4/PI6 WARN. Positions extracted from the
            # freshly-built XLSX so we validate what the operator will
            # actually see.
            try:
                _pig_rep = _pig.compute(_ROOT, mkt_key.lower(),
                                        _pig_positions, asof)
                _pig.emit(_ROOT, _pig_rep)
                print(f"[price_integrity:{mkt_key}] "
                      f"{_pig.summary_line(_pig_rep)}")
                for _pig_chk in _pig_rep.checks:
                    if _pig_chk.status == "FAIL":
                        print(f"  {_pig_chk.code} FAIL · "
                              f"{_pig_chk.detail}")
                        for _v in _pig_chk.violations[:3]:
                            print(f"    · {_v}")
                if any(check.status == "FAIL" and check.code in {"PI1", "PI2", "PI5"}
                       for check in _pig_rep.checks):
                    return False
            except Exception as _e_pig:
                print(f"[price_integrity:{mkt_key}] check failed: {_e_pig}")
                return False

            # 2026-08-25 · ZERO-TOLERANCE DELIVERY GATE ·
            # operator: "u shouldnt give me a chance to question right"
            # Consult all guards BEFORE the Telegram POST. If any hard-
            # blocking check FAILs, send a plain-text alert INSTEAD of
            # the defective XLSX. Operator never sees a broken report.
            _build_only_mode = bool(getattr(args, "build_only", False))
            try:
                from backend.delivery.delivery_gate import (
                    decide as _gate_decide, emit as _gate_emit,
                    blocked_summary as _gate_blocked,
                )
                _gd = _gate_decide(_ROOT, mkt_key.lower())
                _gate_emit(_ROOT, mkt_key.lower(), _gd)
                if _gd.verdict == "BLOCK":
                    print(f"[gate:{mkt_key}] 🚫 BLOCKED · {len(_gd.blocking_codes)} check(s) fail")
                    for _r in _gd.reasons[:5]:
                        print(f"  · {_r[:140]}")
                    if not _build_only_mode:
                        _alert = _gate_blocked(_gd)
                        _ok_alert, _msg_alert = _send_markdown(token, chat_id, _alert)
                        print(f"[gate:{mkt_key}] alert sent={_ok_alert}")
                        return False
                    else:
                        print(f"[gate:{mkt_key}] BUILD-ONLY mode · no Telegram alert · exiting with BLOCK verdict")
                        return False
                if _gd.override_used:
                    print(f"[gate:{mkt_key}] delivery blocked: gate override is active")
                    return False
            except Exception as _e:
                print(f"[gate:{mkt_key}] gate check errored · {type(_e).__name__}: {_e} · delivery blocked")
                return False

            # ─────────────────────────────────────────────────────────
            # 2026-08-26 · CEO DELIVERY CONTRACT · xlsx_validator runs
            # 22 invariants against the built XLSX. Fail-before-send:
            # if any BLOCK-severity invariant FAILs, refuse to POST.
            # This is the ROOT-CAUSE fix that ends the daily bug cycle.
            # ─────────────────────────────────────────────────────────
            try:
                from backend.delivery import xlsx_validator as _xval
                _val_rep = _xval.validate(_ROOT, mkt_key.lower(), out_path)
                _xval.emit(_ROOT, _val_rep)
                print(f"[xlsx_validator:{mkt_key}] "
                      f"{_xval.summary_line(_val_rep)}")
                for _iv in _val_rep.invariants:
                    if _iv.status == "FAIL":
                        print(f"  ❌ {_iv.code} · {_iv.name} · {_iv.detail[:80]}")
                if _xval.should_block_send(_val_rep):
                    print(f"[xlsx_validator:{mkt_key}] 🚫 BLOCKED · "
                          f"refusing Telegram POST · sending alert instead")
                    if not _build_only_mode:
                        _alert_x = _xval.render_blocked_alert(_val_rep)
                        _ok_x, _msg_x = _send_markdown(token, chat_id, _alert_x)
                        print(f"[xlsx_validator:{mkt_key}] alert sent={_ok_x}")
                    return False
            except Exception as _e_val:
                print(f"[xlsx_validator:{mkt_key}] validator errored · "
                      f"{type(_e_val).__name__}: {_e_val} · delivery blocked")
                return False

            # BUILD-ONLY · XLSX is written · skip Telegram POST · return OK
            if _build_only_mode:
                print(f"[build-only:{mkt_key}] XLSX built at {out_path.name} · Telegram skipped")
                return True

            # Send · gate passed AND validator passed
            # 2026-08-10 · operator: "simple note with date · why note so big"
            # Suppress heartbeat banner + Monday operator guide from Telegram
            # caption (kept in stdout logs · zero UI clutter for operator)
            full_caption = caption_body
            # CEO 2026-09-03 · Telegram must attach the DATED per-market file
            # (aegis_{market}_YYYY-MM-DD.xlsx) not the undated latest-alias
            # (aegis_history_{market}.xlsx) · so the operator can archive daily
            # snapshots by filename. Fall back to out_path only if the dated
            # snapshot is missing (should never happen after the 3-sheet builder).
            from datetime import date as _dt_send
            _asof_send = _dt_send.today().isoformat()
            _dated_path = out_path.parent / f"aegis_{mkt_key.lower()}_{_asof_send}.xlsx"
            _attach_path = _dated_path if _dated_path.exists() else out_path
            ok, msg = _send_document(token, chat_id, _attach_path, caption=full_caption)
            print(f"[xlsx:{mkt_key}] file={_attach_path.name} · rows={len(keep_rows)} · sent={ok}")
            if not ok:
                print(f"  detail: {msg[:180]}")
            # Ledger v2 · record the attachment ACTUALLY sent together with
            # Telegram's own answer. Without this the only delivery
            # evidence was a boolean beside the unified workbook's name.
            _rec = record_attachment_delivery(
                mkt_key, _attach_path, ok, chat_id=chat_id, detail=msg)
            print(f"[ledger:{mkt_key}] message_id={_rec['message_id']} "
                  f"http={_rec['http_status']} "
                  f"receipt_verified={_rec['receipt_verified']}")
            # 2026-08-25 · PI3 · seed parquet fingerprints on successful
            # send · establishes baseline for tomorrow's immutability
            # check. Only seed when send actually succeeded · a failed
            # send may indicate corrupt data we don't want to bless.
            if ok:
                try:
                    from backend.context import price_integrity_guard as _pig_seed
                    _seed_tickers = set()
                    for _r_seed in keep_rows:
                        _tk_seed = str(_r_seed[c_tk-1].value or "") \
                                   .upper().replace(".NS","").replace(".BO","")
                        if _tk_seed: _seed_tickers.add(_tk_seed)
                    _pig_seed.save_fingerprints(
                        _ROOT, mkt_key.lower(), _seed_tickers,
                        asof=latest_date)
                    print(f"[price_integrity:{mkt_key}] fingerprints seeded · "
                          f"{len(_seed_tickers)} tickers · asof={latest_date}")
                except Exception as _e_seed:
                    print(f"[price_integrity:{mkt_key}] seed skipped · "
                          f"{type(_e_seed).__name__}: {_e_seed}")
            return ok

        # Import Font at module scope (used in split_and_send)
        from openpyxl.styles import Font as _Font
        from openpyxl.styles import Alignment as _Align

        # 2026-08-10 · operator directive · "why note is so big · simple note
        # with date in note like yesterday" · stripped captions to bare date
        india_caption = f"📊 AEGIS India · {asof}"
        usa_caption   = f"📊 AEGIS USA · {asof}"

        xlsx_ok = True
        if "india" in markets:
            xlsx_ok &= _split_and_send("India", "INDIA", india_caption)
        if "usa" in markets:
            xlsx_ok &= _split_and_send("USA",   "USA",   usa_caption)
        # Guard 10 · Data Integrity audit (CEO 17-point checklist · 2026-08-10)
        # Runs AFTER the XLSX is written · audits Prev Close · Today Move · PnL
        # math · Recommended immutability · Entry Price immutability · Opp Age
        try:
            from backend.context.data_integrity_guard import (
                audit as _di_audit, emit as _di_emit, render_summary as _di_render)
            _di_paths = [
                _ROOT / "reports" / "telegram" / f"aegis_history_{m}.xlsx" for m in markets
            ]
            _di_result = _di_audit(_ROOT, _di_paths)
            _di_emit(_ROOT, _di_result)
            print(f"[guard10:integrity] {_di_render(_di_result)}")
            if _di_result.get("verdict") == "RED":
                print(f"[guard10:integrity] 🔴 {_di_result['n_issues']} integrity issues detected · investigation needed")
                for i in _di_result.get("issues", [])[:5]:
                    print(f"    ✗ {i.get('type')}: {i.get('ticker')} {i.get('date','')}")
        except Exception as _e:
            print(f"[guard10:integrity] check failed · {type(_e).__name__}: {_e}")

        if args.build_only:
            return 0 if xlsx_ok else 1

        # Record successful heartbeat (only if send actually worked)
        if xlsx_ok:
            try:
                from backend.context.pipeline_heartbeat import record_run as _hb_record
                for _m in markets:
                    _hb_record(_ROOT, _m, asof)
            except Exception as e:
                print(f"[heartbeat] record failed · {type(e).__name__}: {e}")
        # Optional · Google Sheets mirror (silent no-op if creds absent)
        gs_ok, gs_msg = maybe_sync_google_sheet(xlsx_path)
        if gs_ok:
            print(f"[gsheets] {gs_msg}")
        # CEO 2026-11-04 · this used to read
        #   {"kind": "unified_xlsx", "file": ".../aegis_history.xlsx", ...}
        # which named the one workbook the delivery contract forbids
        # sending. Nothing was mis-SENT - the sends are per-market - but
        # the ledger said otherwise, and it is the only evidence that
        # survives a run. It is now labelled for what it is: a summary of
        # the split-and-send, with the per-market receipts recorded
        # separately by record_attachment_delivery().
        _append_delivery_ledger({
            "ts_utc":  datetime.now(timezone.utc).isoformat(),
            "engine":  "aegis.delivery.telegram.xlsx.v2",
            "schema":  DELIVERY_LEDGER_SCHEMA,
            "kind":    "split_and_send_summary",
            "source_workbook": str(xlsx_path.relative_to(_ROOT)).replace("\\", "/"),
            "note":    "source only · split into per-market attachments, "
                       "never sent as-is",
            "markets": sorted(markets),
            "ok":      xlsx_ok,
            "gsheets": gs_ok,
        })
    except Exception as e:
        print(f"[xlsx] render/send failed · {type(e).__name__}: {e}")
        xlsx_ok = False

    # Terminal marker for retry-wrapper compatibility
    print(f"sent ({len(markets)} messages + 1 xlsx).")
    return 0 if (all_ok and xlsx_ok) else 1


if __name__ == "__main__":
    # Whole-step guarantee · the delivery step performs ZERO registry
    # mutations. Nested read_only() blocks save and restore, so the
    # narrower guard around the workbook build remains correct.
    with _oreg_ro.read_only():
        sys.exit(main())
