"""CEO 2026-12-03 · Guard 9 said "missed 82 trading days, last run 2026-08-11".

The heartbeat file was written only by the legacy send path; local runs
deliver through send_certified_workbook and never wrote it.
"""
import json
from pathlib import Path

from backend.context import pipeline_heartbeat as hb

ROOT = Path(__file__).resolve().parents[2]


def _ledger(root, day, market, ok=True):
    p = root / "reports" / f"telegram_command_center_{day}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"market": market, "receipt_verified": ok, "telegram_ok": ok}) + "\n",
                 encoding="utf-8")


def test_a_verified_delivery_counts_as_the_last_run(tmp_path):
    hb.record_run(tmp_path, "india", "2026-08-11")
    _ledger(tmp_path, "2026-12-02", "india")
    r = hb.check(tmp_path, "india", "2026-12-03")
    assert r["last_asof"] == "2026-12-02" and r["missed_trading_days"] == 1


def test_unverified_or_other_market_deliveries_do_not_count(tmp_path):
    hb.record_run(tmp_path, "india", "2026-11-27")
    _ledger(tmp_path, "2026-12-02", "india", ok=False)
    _ledger(tmp_path, "2026-12-01", "usa")
    assert hb.check(tmp_path, "india", "2026-12-03")["last_asof"] == "2026-11-27"


def test_a_certified_send_records_the_heartbeat():
    src = (ROOT / "scripts" / "telegram_command_center_send.py").read_text(encoding="utf-8")
    body = src[src.index("def send_certified_workbook"):src.index("def _record_heartbeat")]
    assert "_record_heartbeat(market, asof)" in body
