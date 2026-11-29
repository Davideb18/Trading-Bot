import numpy as np

from scripts.prop_detail_array_cache import DetailArrayCache
from scripts import run_final_certification as cert


def _make_window(
    *,
    net_pnl=2000.0,
    dd_wick=12.0,
    day_dd=95.0,
    max_slot=505.0,
    margin_bars=0,
    inact=False,
    payouts=8,
    withdrawn=1600.0,
):
    return {
        "net_pnl": net_pnl,
        "max_overall_dd_wick": dd_wick,
        "max_daily_dd_wick": day_dd,
        "max_slot_notional_observed": max_slot,
        "funded_margin_gt_25pct_bars": margin_bars,
        "funded_notional_gt_2x_bars": 0,
        "official_daily_breach_wick_bars": 0,
        "official_overall_breach_wick_bars": 0,
        "official_breach_close": None,
        "official_breach_wick": None,
        "inactivity_30d_breach": inact,
        "funded_withdrawal_policies": {
            "reset_5250_to_5000": {
                "payout_count": payouts,
                "withdrawn_net_trader_80pct_usdt": withdrawn,
            }
        },
    }


def _make_seq_summary(
    *,
    total=701,
    resolved=490,
    qualified=490,
    payouts=380,
    funded_res=380,
    fail_off=0,
    funded_fail_off=0,
    inact=0,
    funded_inact=0,
    halt=0,
    funded_halt=0,
    day_dd=101.0,
    coh_dd=135.0,
    med_qual=185.0,
    med_pay=295.0,
):
    open_end = total - resolved
    return {
        "total_cohorts": total,
        "resolved_cohorts": resolved,
        "qualified_count": qualified,
        "qualify_rate_pct": round(100.0 * qualified / total, 1),
        "resolved_pass_rate_pct": round(100.0 * qualified / resolved, 1),
        "first_payout_count": payouts,
        "first_payout_rate_pct": round(100.0 * payouts / total, 1),
        "funded_started_count": qualified,
        "funded_resolved_count": funded_res,
        "funded_resolved_payout_rate_pct": round(100.0 * payouts / funded_res, 1),
        "funded_fail_official": funded_fail_off,
        "funded_fail_inactivity_30d": funded_inact,
        "funded_halt_internal_guard": funded_halt,
        "funded_open_end": qualified - funded_res,
        "funded_worst_daily_dd_wick": day_dd,
        "funded_worst_overall_dd_wick": coh_dd,
        "fail_official": fail_off,
        "fail_inactivity_30d": inact,
        "halt_internal_guard": halt,
        "open_end": open_end,
        "median_days_to_qualify": med_qual,
        "p95_days_to_qualify": med_qual + 40.0,
        "median_days_to_first_payout": med_pay,
        "p95_days_to_first_payout": med_pay + 60.0,
        "worst_daily_dd_wick": day_dd,
        "worst_overall_dd_wick": coh_dd,
        "total_official_daily_breach_wick_bars": 0,
        "total_official_overall_breach_wick_bars": 0,
        "total_shock_1coin_50_breach_bars": 0,
    }


def _make_row(
    cid="NAT_S3_AGG1150_SLOT550_OFF",
    *,
    max_slot=505.0,
    oos_net=870.0,
    net_2y=2009.0,
    halt_os=0,
    inact_os=0,
    margin_bars=0,
):
    w2y = _make_window(net_pnl=net_2y, max_slot=max_slot, margin_bars=margin_bars)
    woos = _make_window(net_pnl=oos_net, max_slot=max_slot, margin_bars=margin_bars)
    wtr = _make_window(net_pnl=net_2y - oos_net, max_slot=max_slot, margin_bars=margin_bars)
    os_seq = _make_seq_summary(halt=halt_os, inact=inact_os)
    ts_seq = _make_seq_summary(med_qual=290.0, med_pay=390.0)
    crash_os = _make_seq_summary(total=31, resolved=31, qualified=31, payouts=31, funded_res=31, day_dd=69.0, coh_dd=69.0)
    aut_os = _make_seq_summary(total=57, resolved=10, qualified=10, payouts=10, funded_res=10, day_dd=48.0, coh_dd=48.0)
    return {
        "candidate": {"id": cid},
        "train_1y_funded": wtr,
        "oos_1y_funded": woos,
        "full_2y_continuous_funded": w2y,
        "train_1y_funded_two_step": wtr,
        "oos_1y_funded_two_step": woos,
        "full_2y_continuous_funded_two_step": w2y,
        "program_comparison": {
            "one_step_summary": os_seq,
            "two_step_summary": ts_seq,
        },
        "oct_2025_daily_crash_sweep": {
            "one_step_summary": crash_os,
            "two_step_summary": crash_os,
        },
        "autumn_2026_daily_crash_sweep": {
            "one_step_summary": aut_os,
            "two_step_summary": aut_os,
        },
    }


def test_build_job_plan_orders_10bps_first_and_respects_flags():
    jobs = cert.build_job_plan()
    assert len(jobs) == 10
    assert [j["slippage_bps"] for j in jobs[:5]] == [10] * 5
    assert [j["slippage_bps"] for j in jobs[5:]] == [28] * 5
    minimal = cert.build_job_plan(include_top60=False, include_nomeme=False, include_s2=False)
    assert [j["job_id"] for j in minimal] == [
        "base__NAT_S3_AGG1150_SLOT550_OFF__s1__10bps",
        "base__NAT_S3_AGG1150_SLOT550_OFF__s1__28bps",
    ]


def test_evaluate_go_no_go_enforces_all_10_gates_and_gap_limits():
    s3_10 = _make_row("NAT_S3_AGG1150_SLOT550_OFF", max_slot=505.89, oos_net=870.58)
    s3_28 = _make_row("NAT_S3_AGG1150_SLOT550_OFF", max_slot=505.89, oos_net=650.0, net_2y=1865.22)
    card_os = cert.evaluate_go_no_go(s3_10, s3_28, "one_step")
    assert card_os["verdict"] == "GO"
    assert card_os["gates_passed"] == 10
    assert card_os["failed_gates"] == []

    # S2 with $700 slot breaches 1-Step -35% gap ($247.73 >= $200) and halts internal guard on 1-Step,
    # while passing G10 on 2-Step ($247.73 < $250).
    s2_10 = _make_row("NAT_S2_AGG1150_SLOT700_OFF", max_slot=700.0, halt_os=12)
    s2_28 = _make_row("NAT_S2_AGG1150_SLOT700_OFF", max_slot=700.0, halt_os=14)
    s2_os = cert.evaluate_go_no_go(s2_10, s2_28, "one_step")
    assert s2_os["verdict"] == "NO_GO"
    assert "G3_internal_guard_halts" in s2_os["failed_gates"]
    assert "G10_survives_1coin_35pct_gap" in s2_os["failed_gates"]

    s2_ts = cert.evaluate_go_no_go(s2_10, s2_28, "two_step")
    assert s2_ts["gates"]["G10_survives_1coin_35pct_gap"] is True

    # Autumn 2026 tail window (2026-10-17..2026-11-10) breaches must also trigger NO_GO gates
    aut_bad_10 = _make_row("NAT_S3_AGG1150_SLOT550_OFF")
    aut_bad_10["autumn_2026_daily_crash_sweep"]["one_step_summary"]["worst_overall_dd_wick"] = 260.0
    aut_bad_10["autumn_2026_daily_crash_sweep"]["one_step_summary"]["halt_internal_guard"] = 1
    card_aut = cert.evaluate_go_no_go(aut_bad_10, s3_28, "one_step")
    assert card_aut["verdict"] == "NO_GO"
    assert "G3_internal_guard_halts" in card_aut["failed_gates"]
    assert "G8_overall_dd_headroom" in card_aut["failed_gates"]
    assert card_aut["metrics_10bps"]["worst_cohort_dd_wick_usdt"] == 260.0


def test_build_certification_report_prefers_nomeme_when_tied_on_go(tmp_path, monkeypatch):
    monkeypatch.setattr(cert, "OUT", tmp_path)
    r10 = _make_row("NAT_S3_AGG1150_SLOT550_OFF")
    r28 = _make_row("NAT_S3_AGG1150_SLOT550_OFF", net_2y=1865.0, oos_net=750.0)
    completed = {
        "base__NAT_S3_AGG1150_SLOT550_OFF__s1__10bps": {"slippage_bps_roundtrip": 10, "candidates": [r10]},
        "base__NAT_S3_AGG1150_SLOT550_OFF__s1__28bps": {"slippage_bps_roundtrip": 28, "candidates": [r28]},
        "base_top60_nomeme__NAT_S3_AGG1150_SLOT550_OFF__s1__10bps": {"slippage_bps_roundtrip": 10, "candidates": [r10]},
        "base_top60_nomeme__NAT_S3_AGG1150_SLOT550_OFF__s1__28bps": {"slippage_bps_roundtrip": 28, "candidates": [r28]},
    }
    summary, text = cert.build_certification_report(
        completed,
        {"research": {"mcap_mode": "hybrid"}, "verified_pairs_count": 250},
        step_days=1,
    )
    assert summary["recommended"]["one_step"]["preset"] == "base_top60_nomeme"
    assert summary["recommended"]["one_step"]["verdict"] == "GO"
    assert "RACCOMANDAZIONE ONE-STEP: [GO] base_top60_nomeme" in text
    assert (tmp_path / "final_certification_report.txt").is_file()
    assert (tmp_path / "final_certification_summary.json").is_file()


def test_detail_array_cache_skips_overwrite_when_already_complete(tmp_path):
    cache = DetailArrayCache(tmp_path, "rev1")
    ts = np.array([100, 160, 220], dtype=np.int64)
    ohlc = np.ones((3, 4), dtype=np.float64)
    key = ["BTC_1m", 3]
    out1 = cache.save(key, (ts, ohlc))
    assert out1 is not None
    # Second save on an already-published entry returns immediately without replacing mapped files
    ts_path, _, complete_path = cache.paths(key)
    mtime_before = ts_path.stat().st_mtime_ns
    assert complete_path.is_file()
    out2 = cache.save(key, (ts, ohlc))
    assert out2 is not None
    assert ts_path.stat().st_mtime_ns == mtime_before
    assert not list(cache.root.glob("*.tmp"))
