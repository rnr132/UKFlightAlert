"""sweep.py's real_sweep(): the glue between fetching, detection, link
enrichment and the heartbeat. The network is stubbed and storage points at
a tmp dir, but the function body that runs nightly runs for real — this is
the one path where a typo wouldn't show up until the scheduled job broke.

The clock is frozen. The first version of this test seeded its fare on
"the next Saturday" by the real calendar and asserted exactly one product
flagged it — so whenever that Saturday fell in a school holiday, both
products (correctly) flagged it, the test failed, and the CI gate skipped
the real digest: 16-29 Oct 2026, the whole of October half-term. A test
that depends on the date it runs is a time bomb in a nightly job.
"""
import json
from datetime import date, datetime, timezone

import pytest

import booking_links
import detect
import storage
import sweep
from config import load_config
from conftest import DETECT_CFG


def _frozen_clock(monkeypatch, when):
    """Make real_sweep() and storage believe it is `when` (UTC)."""

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

    monkeypatch.setattr(sweep, "datetime", FrozenDatetime)
    monkeypatch.setattr(storage, "_today_utc", lambda: when.date())


@pytest.fixture
def run_sweep(store, tmp_path, monkeypatch):
    """Seed one fare, run the real real_sweep() as of `today`, return the heartbeat."""

    def _run(today, depart, ret):
        _frozen_clock(monkeypatch, datetime(today.year, today.month, today.day, 9, tzinfo=timezone.utc))
        store.seed(today, depart, ret, [200.0] * 6, 100.0, dest="AAA")

        config = load_config()
        config["detection"] = dict(DETECT_CFG["detection"])
        monkeypatch.setattr(sweep, "HEARTBEAT_PATH", tmp_path / "heartbeat.jsonl")
        monkeypatch.setattr(sweep, "load_token", lambda cfg: "dummy-token")
        monkeypatch.setattr(
            sweep,
            "sweep_one",
            lambda *a, **k: {"origin": a[6], "month": a[7], "ok": True, "fetched": 0, "changed": 0, "cheapest": None},
        )
        enriched = []
        monkeypatch.setattr(
            booking_links, "attach_booking_links", lambda flags, cfg, token: enriched.append(len(flags)) or flags
        )

        sweep.real_sweep(config, origin_filter="LHR")

        heartbeat = json.loads((tmp_path / "heartbeat.jsonl").read_text().splitlines()[-1])
        return heartbeat, enriched

    return _run


def test_real_sweep_writes_per_product_flags_and_records_the_funnel(run_sweep):
    # Fri 2 Oct 2026; Sat 10 -> Sun 11 Oct is a weekend trip nowhere near a school holiday.
    today = date(2026, 10, 2)
    heartbeat, enriched = run_sweep(today, date(2026, 10, 10), date(2026, 10, 11))

    assert heartbeat["sweep_date"] == "2026-10-02"
    assert heartbeat["flags_found"] == 1
    assert heartbeat["flags_found_by_product"] == {"holiday": 0, "weekend": 1}
    funnel = heartbeat["funnel"]["weekend"]
    assert funnel["changed"] == 1 and funnel["flagged"] == 1
    assert list(funnel) == list(detect.FUNNEL_STAGES)

    written = detect.FLAGS_DIR / "weekend" / f"{today.isoformat()}.jsonl"
    assert [json.loads(line)["destination"] for line in written.read_text().splitlines()] == ["AAA"]
    assert not (detect.FLAGS_DIR / "holiday").exists(), "a quiet product must not create an empty file"
    assert sorted(enriched) == [0, 1], "link enrichment runs once per product, including the empty one"


def test_a_weekend_trip_in_a_school_holiday_is_flagged_by_both_products(run_sweep):
    """The overlap the first version of the test tripped over, pinned as
    the intended behaviour: Sat 24 -> Sun 25 Oct is a weekend trip *and*
    inside October half-term, so both products flag it."""
    today = date(2026, 10, 16)
    heartbeat, enriched = run_sweep(today, date(2026, 10, 24), date(2026, 10, 25))

    assert heartbeat["flags_found_by_product"] == {"holiday": 1, "weekend": 1}
    for product in ("weekend", "holiday"):
        written = detect.FLAGS_DIR / product / f"{today.isoformat()}.jsonl"
        assert [json.loads(line)["destination"] for line in written.read_text().splitlines()] == ["AAA"]
    assert sorted(enriched) == [1, 1]
