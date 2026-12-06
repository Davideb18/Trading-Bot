"""Final 100% Certification Orchestrator for NFIX8-Prop (HyroTrader One-Step & Two-Step).

Runs ONLY the proven natural finalists across daily rolling starts (`--cohort-step-days 1`,
701 independent daily cohorts over 2024-11-15 -> 2026-11-15) with 1m intrabar wick fidelity,
both at realistic live friction (10 bps RT + strict wick) and extreme execution stress
(28 bps RT + strict wick), comparing:
  1. `base` (Top 40, $20M vol, $100M mcap, 60d age, vol<=0.50, roc<=0.85)
  2. `base_top60` (Top 60, identical quality filters — eliminates Top-40 slot crowding)
  3. `base_nomeme` (Top 40, identical quality filters + objective zero-memecoin/political/fan filter)
  4. `base_top60_nomeme` (Top 60, identical quality filters + objective zero-memecoin/political/fan filter)

Evaluates both `NAT_S3_AGG1150_SLOT550_OFF` (1-Step & 2-Step) and `NAT_S2_AGG1150_SLOT700_OFF`
(head-to-head 2-Step check) after Bug #1 (5m phase boundary alignment) and Bug #2 (strict 30d
inactivity cohort halt) fixes, and produces an automated quantitative GO / NO-GO scorecard.

Resumable at individual job granularity; safe to interrupt (`Ctrl+C`) and restart anytime.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import warnings

warnings.filterwarnings(
    "ignore",
    category=FutureWarning,
    message=r".*pyarrow\.feather\.read_table.*",
)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import run_natural_benchmark_auto as auto_bench

OUT = Path("user_data/forensic/strict_validation")
JOBS_DIR = OUT / "_cert_jobs"
ENGINE = Path("scripts/prop_backtest_1to1.py")
STRATEGY = Path("user_data/strategies/NostalgiaForInfinityX8_Prop.py")

CERT_PRESET_SPECS: dict[str, dict[str, Any]] = {
    "base": {
        "number_assets": 40,
        "exclude_meme_political_fan": False,
        "label": "BASE Top40 (Filtro Matematico Puro)",
    },
    "base_top60": {
        "number_assets": 60,
        "exclude_meme_political_fan": False,
        "label": "TOP60 (Filtro Matematico Puro, Anti-Crowding)",
    },
    "base_nomeme": {
        "number_assets": 40,
        "exclude_meme_political_fan": True,
        "label": "BASE Top40 NOMEME (Zero Meme/Politiche/Fan)",
    },
    "base_top60_nomeme": {
        "number_assets": 60,
        "exclude_meme_political_fan": True,
        "label": "TOP60 NOMEME (Zero Meme/Politiche/Fan + Anti-Crowding)",
    },
}

DEFAULT_SLIPPAGES = (10, 28)
HEARTBEAT_SEC = 300.0
WORKER_STAGGER_SEC = 4.0


def schedule_path_for(preset: str) -> Path:
    return OUT / f"pairlist_schedule_{preset}_1h_2y.json"


def build_job_plan(
    *,
    include_top60: bool = True,
    include_nomeme: bool = True,
    include_s2: bool = True,
    slippages: tuple[int, ...] = DEFAULT_SLIPPAGES,
    step_days: int = 1,
) -> list[dict[str, Any]]:
    """Deterministic ordered list of certification jobs."""
    presets = ["base"]
    if include_top60:
        presets.append("base_top60")
    if include_nomeme:
        presets.append("base_nomeme")
    if include_top60 and include_nomeme:
        presets.append("base_top60_nomeme")

    jobs: list[dict[str, Any]] = []
    # Prioritize all 10bps jobs first so realistic live metrics finish earliest, then 28bps stress.
    for slip in slippages:
        for preset in presets:
            cands = ["NAT_S3_AGG1150_SLOT550_OFF"]
            if preset == "base" and include_s2:
                cands.append("NAT_S2_AGG1150_SLOT700_OFF")
            for cid in cands:
                job_id = f"{preset}__{cid}__s{step_days}__{slip}bps"
                jobs.append(
                    {
                        "job_id": job_id,
                        "preset": preset,
                        "candidate_id": cid,
                        "slippage_bps": int(slip),
                        "strict_wick_guard": True,
                        "step_days": int(step_days),
                    }
                )
    return jobs


def validate_single_hourly_schedule(
    preset: str,
    *,
    mcap_mode: str,
    research_mode: bool,
) -> list[str]:
    """Validate a single 1h schedule file against preset invariants."""
    spec = CERT_PRESET_SPECS[preset]
    spath = schedule_path_for(preset)
    doc = auto_bench.read_json(spath)
    issues: list[str] = []
    if not isinstance(doc, dict) or not doc:
        return [f"schedule mancante o illeggibile: {spath}"]
    if doc.get("resolution") != "1h":
        issues.append(f"{preset}: resolution != '1h'")
    if doc.get("mcap_mode") != mcap_mode or (
        not research_mode and doc.get("zero_lookahead") is not True
    ):
        issues.append(f"{preset}: mcap_mode != {mcap_mode} o zero_lookahead non certificato")
    if doc.get("pairlist_order") != "volume_top_n_then_filters":
        issues.append(f"{preset}: pairlist_order != 'volume_top_n_then_filters'")
    diag = doc.get("coverage_diagnostics") or {}
    if diag.get("empty_hours") != 0 or diag.get("empty_days") != 0:
        issues.append(f"{preset}: empty_hours/empty_days != 0")
    if not doc.get("anti_survivorship") or not doc.get("include_archived_delisted"):
        issues.append(f"{preset}: anti_survivorship/include_archived_delisted mancanti")
    filters = doc.get("filters") or {}
    if int(filters.get("number_assets", 0)) != int(spec["number_assets"]):
        issues.append(f"{preset}: number_assets != {spec['number_assets']}")
    if bool(doc.get("exclude_meme_political_fan", False)) != bool(
        spec["exclude_meme_political_fan"]
    ):
        issues.append(
            f"{preset}: exclude_meme_political_fan != {spec['exclude_meme_political_fan']}"
        )
    buckets: dict[str, list[str]] = {}
    for key, val in (doc.get("schedule") or {}).items():
        if val:
            buckets.setdefault(auto_bench._schedule_day_key(key), []).extend(val)
    day = date(2024, 11, 15)
    missing_days = 0
    while day < date(2026, 11, 15):
        if not buckets.get(day.isoformat()):
            missing_days += 1
        day += timedelta(days=1)
    if missing_days:
        issues.append(f"{preset}: {missing_days} giorni senza coppie")
    return issues


def ensure_certification_schedules(
    presets: list[str],
    *,
    mcap_mode: str,
    research_mode: bool,
) -> None:
    """Build any missing/outdated certification 1h schedule from local feathers (zero downloads)."""
    for preset in presets:
        issues = validate_single_hourly_schedule(
            preset, mcap_mode=mcap_mode, research_mode=research_mode
        )
        if not issues:
            print(f"Schedule oraria [{preset}] gia pronta e valida.", flush=True)
            continue
        spath = schedule_path_for(preset)
        print(
            f"Generazione schedule oraria [{preset}] ({CERT_PRESET_SPECS[preset]['label']})...",
            flush=True,
        )
        cmd = [
            sys.executable,
            "-u",
            "scripts/prop_prepare_benchmark_data.py",
            "--start",
            "2024-11-15",
            "--end",
            "2026-11-15",
            "--resolution",
            "1h",
            "--anti-survivorship",
            "--include-archived-delisted",
            "--mcap-mode",
            mcap_mode,
            "--preset",
            preset,
            "--output",
            str(spath),
        ]
        if mcap_mode == "hybrid" and not auto_bench.present(OUT / "coingecko_mcap_snapshot.json"):
            cmd.append("--fetch-coingecko")
        auto_bench.run(cmd)
        post_issues = validate_single_hourly_schedule(
            preset, mcap_mode=mcap_mode, research_mode=research_mode
        )
        if post_issues:
            raise RuntimeError(
                f"Schedule [{preset}] non valida dopo rigenerazione: {'; '.join(post_issues)}"
            )


def run_certification_preflight(
    presets: list[str],
    *,
    mcap_mode: str,
    research_mode: bool,
    allow_synthetic: bool,
) -> dict[str, Any]:
    """Strict offline data & schedule preflight across all active certification schedules."""
    start = int(datetime(2024, 11, 15, tzinfo=timezone.utc).timestamp())
    end = int(datetime(2026, 11, 15, tzinfo=timezone.utc).timestamp())
    meta = {
        "mode": "research" if research_mode else "strict",
        "mcap_mode": mcap_mode,
        "allow_synthetic_market_data": allow_synthetic,
        "live_parity_certified": False,
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "research": meta,
        "presets": presets,
        "issues": [],
        "warnings": [],
        "schedule_evidence": {},
        "verified_pairs_count": 0,
    }
    issues = report["issues"]
    arch_issues, _ = auto_bench._archive_issues_and_pairs()
    issues.extend(arch_issues)

    required: dict[str, list[int]] = {"BTC/USDT:USDT": [start, end]}
    union_pairs: set[str] = {"BTC/USDT:USDT"}
    for preset in presets:
        issues.extend(
            validate_single_hourly_schedule(
                preset, mcap_mode=mcap_mode, research_mode=research_mode
            )
        )
        doc = auto_bench.read_json(schedule_path_for(preset))
        report["schedule_evidence"][preset] = {
            "label": CERT_PRESET_SPECS[preset]["label"],
            "zero_lookahead": doc.get("zero_lookahead"),
            "validation_status": doc.get("validation_status"),
            "mcap_mode": doc.get("mcap_mode"),
            "exclude_meme_political_fan": bool(doc.get("exclude_meme_political_fan", False)),
            "unique_pairs_2y": len(doc.get("ever_whitelisted_2y") or []),
            "coverage_diagnostics": doc.get("coverage_diagnostics"),
            "mcap_provenance_counts": doc.get("mcap_provenance_counts"),
        }
        try:
            schedule = {int(k): v for k, v in doc["schedule"].items()}
            active: list[str] = []
            sched_pairs: set[str] = set()
            for ts in range(start, end, 3600):
                active = schedule.get(ts, active)
                if not active:
                    raise ValueError(f"whitelist vuota a {ts}")
                for pair in active:
                    sched_pairs.add(pair)
                    bounds = required.setdefault(pair, [ts, ts + 3600])
                    bounds[0], bounds[1] = min(bounds[0], ts), max(bounds[1], ts + 3600)
            ever_set = set(doc.get("ever_whitelisted_2y") or [])
            if not (sched_pairs | {"BTC/USDT:USDT"}).issubset(ever_set):
                raise ValueError("ever_whitelisted_2y incompleto")
            union_pairs.update(ever_set)
        except Exception as exc:
            issues.append(f"{preset}: {exc}")

    if not issues:
        import pandas as pd

        futures = ROOT / "user_data/data/bybit/futures"
        for idx, (pair, (first, last)) in enumerate(sorted(required.items()), 1):
            if idx == 1 or idx % 25 == 0 or idx == len(required):
                print(f"Preflight candele/mark/funding {idx}/{len(required)}: {pair}", flush=True)
            prefix = pair.replace("/", "_").replace(":", "_")
            for tf in auto_bench.TIMEFRAMES:
                path = futures / f"{prefix}-{tf}-futures.feather"
                try:
                    auto_bench.inspect_candle_file(path, tf, first, last)
                    if pair == "BTC/USDT:USDT" and tf == "1d":
                        dates = pd.to_datetime(
                            pd.read_feather(path, columns=["date"])["date"], utc=True
                        )
                        warmup = dates[
                            (dates >= pd.Timestamp("2024-07-18", tz="UTC"))
                            & (dates < pd.Timestamp("2024-11-15", tz="UTC"))
                        ]
                        if len(warmup) < 120:
                            issues.append("BTC: meno di 120 candele giornaliere di warmup")
                except Exception as exc:
                    issues.append(f"{path.name}: {exc}")
            for kind in ("mark", "funding_rate"):
                path = futures / f"{prefix}-1h-{kind}.feather"
                if not auto_bench.present(path) and research_mode and allow_synthetic:
                    report["warnings"].append(f"{pair}: {kind} sintetico autorizzato")
                    continue
                try:
                    auto_bench.inspect_candle_file(
                        path, "1h", first, last, funding=(kind == "funding_rate")
                    )
                except Exception as exc:
                    issues.append(f"{path.name}: {exc}")
        report["verified_pairs_count"] = len(required)

    report["union_pairs"] = sorted(union_pairs)
    report["passed"] = not issues
    auto_bench.atomic_json(OUT / "final_certification_preflight.json", report)
    for issue in issues[:20]:
        print("BLOCCO PREFLIGHT: " + issue, flush=True)
    return report


def cert_engine_signature(job: dict[str, Any], *, mcap_mode: str, research_mode: bool) -> str:
    schedule = schedule_path_for(job["preset"])
    payload = {
        "kind": "final_certification_v1",
        "mcap_mode": mcap_mode,
        "research_mode": bool(research_mode),
        "job": job,
        "start": "2024-11-15",
        "end": "2026-11-15",
        "timeframe_detail": "1m",
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode())
    for p in (ROOT / ENGINE, ROOT / schedule, ROOT / STRATEGY, ROOT / "user_data/config_prop_nfix8.json"):
        digest.update(p.read_bytes() if p.is_file() else b"missing")
    for p in sorted((ROOT / "freqtrade").rglob("*.py")):
        digest.update(p.relative_to(ROOT).as_posix().encode())
        digest.update(p.read_bytes())
    for p in sorted((ROOT / "user_data/data/bybit/futures").glob("*.feather")):
        st = p.stat()
        digest.update(f"{p.name}:{st.st_size}:{st.st_mtime_ns}".encode())
    return digest.hexdigest()


def warm_union_indicator_cache(
    union_pairs: list[str],
    cache_dir: Path,
    *,
    research_mode: bool,
    allow_synthetic: bool,
) -> None:
    """Ensure 100% of `union_pairs` exist in `cache_dir` before launching parallel workers."""
    mpath = cache_dir / "_manifest.json"
    ppath = cache_dir / "_price_prec.pkl"
    if auto_bench.present(mpath) and auto_bench.present(ppath):
        mdoc = auto_bench.read_json(mpath)
        if mdoc.get("complete") and set(union_pairs) <= set(mdoc.get("universe") or []):
            print(
                f"Cache indicatori condivisa gia completa ({len(union_pairs)} coppie in {cache_dir.name}).",
                flush=True,
            )
            return

    print(
        f"Allineamento unico cache indicatori su tutte le {len(union_pairs)} coppie ({cache_dir.name})...",
        flush=True,
    )
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    warm_out = JOBS_DIR / "_cache_warm.json"
    cmd = [
        sys.executable,
        "-u",
        str(ENGINE),
        "--start",
        "2024-11-15",
        "--end",
        "2026-11-15",
        "--timeframe-detail",
        "1m",
        "--ram-profile",
        "auto",
        "--cache-dir",
        str(cache_dir),
        "--prepare-cache-only",
        "--output-json",
        str(warm_out),
        "--pairs",
        *union_pairs,
    ]
    if research_mode and allow_synthetic:
        cmd.append("--allow-synthetic-market-data")
    if auto_bench.detail_cache_enabled():
        cmd.extend(["--detail-array-cache", str(auto_bench.DETAIL_CACHE_DIR)])
    try:
        auto_bench.run(cmd)
    finally:
        warm_out.unlink(missing_ok=True)


def job_output_valid(doc: dict[str, Any], job: dict[str, Any]) -> bool:
    if not isinstance(doc, dict) or doc.get("schema_version") != 4:
        return False
    if doc.get("cohort_step_days") != job["step_days"]:
        return False
    if int(round(float(doc.get("slippage_bps_roundtrip", -1)))) != int(job["slippage_bps"]):
        return False
    if doc.get("strict_wick_guard") is not True:
        return False
    cands = doc.get("candidates") or []
    if len(cands) != 1:
        return False
    row = cands[0]
    if (row.get("candidate") or {}).get("id") != job["candidate_id"]:
        return False
    return bool(auto_bench.complete_row(row))


def evaluate_go_no_go(
    row_10: dict[str, Any],
    row_28: dict[str, Any],
    program: str,
) -> dict[str, Any]:
    """Evaluate all 10 hard quantitative gates for 1-5 year production freeze."""
    if program not in ("one_step", "two_step"):
        raise ValueError(f"Unsupported program: {program}")
    is_two = program == "two_step"
    sfx = "_two_step" if is_two else ""
    off_daily_usd = 250.0 if is_two else 200.0
    off_overall_usd = 500.0 if is_two else 400.0

    tr_10 = row_10["train_1y_funded" + sfx]
    tr_28 = row_28["train_1y_funded" + sfx]
    f2_10 = row_10["full_2y_continuous_funded" + sfx]
    f2_28 = row_28["full_2y_continuous_funded" + sfx]
    oos_10 = row_10["oos_1y_funded" + sfx]
    oos_28 = row_28["oos_1y_funded" + sfx]
    seq_10 = row_10["program_comparison"][program + "_summary"]
    seq_28 = row_28["program_comparison"][program + "_summary"]
    oct_10 = row_10["oct_2025_daily_crash_sweep"][program + "_summary"]
    oct_28 = row_28["oct_2025_daily_crash_sweep"][program + "_summary"]
    aut_10 = row_10["autumn_2026_daily_crash_sweep"][program + "_summary"]
    aut_28 = row_28["autumn_2026_daily_crash_sweep"][program + "_summary"]

    def _program_zero_official_breach(
        wins: tuple[dict[str, Any], ...],
        summaries: tuple[dict[str, Any], ...],
    ) -> bool:
        for s in summaries:
            if (
                int(s.get("fail_official", 0)) != 0
                or int(s.get("funded_fail_official", 0)) != 0
                or int(s.get("total_official_daily_breach_wick_bars", 0)) != 0
                or int(s.get("total_official_overall_breach_wick_bars", 0)) != 0
            ):
                return False
        for w in wins:
            if (
                int(w.get("official_daily_breach_wick_bars", 0)) != 0
                or int(w.get("official_overall_breach_wick_bars", 0)) != 0
                or int(w.get("funded_notional_gt_2x_bars", 0)) != 0
                or w.get("official_breach_close") is not None
                or w.get("official_breach_wick") is not None
            ):
                return False
        return True

    safe_10 = _program_zero_official_breach((tr_10, oos_10, f2_10), (seq_10, oct_10, aut_10))
    safe_28 = _program_zero_official_breach((tr_28, oos_28, f2_28), (seq_28, oct_28, aut_28))

    margin_bars = sum(
        int(r[w + sfx].get("funded_margin_gt_25pct_bars", 0))
        for r in (row_10, row_28)
        for w in ("train_1y_funded", "oos_1y_funded", "full_2y_continuous_funded")
    )

    halts_10 = max(
        int(seq_10.get("halt_internal_guard", 0)) + int(seq_10.get("funded_halt_internal_guard", 0)),
        int(oct_10.get("halt_internal_guard", 0)) + int(oct_10.get("funded_halt_internal_guard", 0)),
        int(aut_10.get("halt_internal_guard", 0)) + int(aut_10.get("funded_halt_internal_guard", 0)),
    )
    halts_28 = max(
        int(seq_28.get("halt_internal_guard", 0)) + int(seq_28.get("funded_halt_internal_guard", 0)),
        int(oct_28.get("halt_internal_guard", 0)) + int(oct_28.get("funded_halt_internal_guard", 0)),
        int(aut_28.get("halt_internal_guard", 0)) + int(aut_28.get("funded_halt_internal_guard", 0)),
    )
    res_28 = max(1, int(seq_28.get("resolved_cohorts", 0)))
    halt_28_pct = 100.0 * halts_28 / res_28

    inact_10 = (
        max(
            int(seq_10.get("fail_inactivity_30d", 0)) + int(seq_10.get("funded_fail_inactivity_30d", 0)),
            int(oct_10.get("fail_inactivity_30d", 0)) + int(oct_10.get("funded_fail_inactivity_30d", 0)),
            int(aut_10.get("fail_inactivity_30d", 0)) + int(aut_10.get("funded_fail_inactivity_30d", 0)),
        )
        + (1 if f2_10.get("inactivity_30d_breach") else 0)
    )
    inact_28 = max(
        int(seq_28.get("fail_inactivity_30d", 0)) + int(seq_28.get("funded_fail_inactivity_30d", 0)),
        int(oct_28.get("fail_inactivity_30d", 0)) + int(oct_28.get("funded_fail_inactivity_30d", 0)),
        int(aut_28.get("fail_inactivity_30d", 0)) + int(aut_28.get("funded_fail_inactivity_30d", 0)),
    )
    inact_28_pct = 100.0 * inact_28 / res_28

    eval_res_10 = float(seq_10.get("resolved_pass_rate_pct") or 0.0)
    eval_res_28 = float(seq_28.get("resolved_pass_rate_pct") or 0.0)
    fund_res_10 = float(seq_10.get("funded_resolved_payout_rate_pct") or 0.0)
    fund_res_28 = float(seq_28.get("funded_resolved_payout_rate_pct") or 0.0)

    worst_day_10 = max(
        float(f2_10.get("max_daily_dd_wick", 0.0)),
        float(seq_10.get("worst_daily_dd_wick", 0.0)),
        float(seq_10.get("funded_worst_daily_dd_wick", 0.0)),
        float(oct_10.get("worst_daily_dd_wick", 0.0)),
        float(aut_10.get("worst_daily_dd_wick", 0.0)),
    )
    worst_day_28 = max(
        float(f2_28.get("max_daily_dd_wick", 0.0)),
        float(seq_28.get("worst_daily_dd_wick", 0.0)),
        float(seq_28.get("funded_worst_daily_dd_wick", 0.0)),
        float(oct_28.get("worst_daily_dd_wick", 0.0)),
        float(aut_28.get("worst_daily_dd_wick", 0.0)),
    )
    worst_ov_10 = max(
        float(f2_10.get("max_overall_dd_wick", 0.0)),
        float(seq_10.get("worst_overall_dd_wick", 0.0)),
        float(seq_10.get("funded_worst_overall_dd_wick", 0.0)),
        float(oct_10.get("worst_overall_dd_wick", 0.0)),
        float(aut_10.get("worst_overall_dd_wick", 0.0)),
    )
    worst_ov_28 = max(
        float(f2_28.get("max_overall_dd_wick", 0.0)),
        float(seq_28.get("worst_overall_dd_wick", 0.0)),
        float(seq_28.get("funded_worst_overall_dd_wick", 0.0)),
        float(oct_28.get("worst_overall_dd_wick", 0.0)),
        float(aut_28.get("worst_overall_dd_wick", 0.0)),
    )

    max_slot_obs = max(
        float(f2_10.get("max_slot_notional_observed", 0.0)),
        float(f2_28.get("max_slot_notional_observed", 0.0)),
    )
    max_agg_obs = max(
        float(f2_10.get("max_aggregate_notional_observed", 0.0)),
        float(f2_28.get("max_aggregate_notional_observed", 0.0)),
    )
    gap35_loss_usd = round(max_slot_obs * (0.35 + 0.0039), 2)
    gap50_loss_usd = round(max_slot_obs * (0.50 + 0.0039), 2)

    gates = {
        "G1_zero_official_fail": bool(safe_10 and safe_28),
        "G2_funded_margin_le_25pct": margin_bars == 0,
        "G3_internal_guard_halts": halts_10 == 0 and halt_28_pct <= 1.0,
        "G4_inactivity_30d": inact_10 == 0 and inact_28_pct <= 1.0,
        "G5_resolved_eval_pass_rate": eval_res_10 >= 98.0 and eval_res_28 >= 95.0,
        "G6_resolved_funded_payout_rate": fund_res_10 >= 98.0 and fund_res_28 >= 95.0,
        "G7_daily_dd_headroom": (
            worst_day_10 <= 0.70 * off_daily_usd and worst_day_28 <= 0.80 * off_daily_usd
        ),
        "G8_overall_dd_headroom": (
            worst_ov_10 <= 0.60 * off_overall_usd and worst_ov_28 <= 0.75 * off_overall_usd
        ),
        "G9_oos_profitability": (
            float(oos_10.get("net_pnl", 0.0)) >= 700.0
            and float(oos_28.get("net_pnl", 0.0)) >= 500.0
        ),
        "G10_survives_1coin_35pct_gap": gap35_loss_usd < off_daily_usd,
    }
    failed_gates = [k for k, ok in gates.items() if not ok]
    wd_10 = (f2_10.get("funded_withdrawal_policies") or {}).get("reset_5250_to_5000") or {}
    wd_28 = (f2_28.get("funded_withdrawal_policies") or {}).get("reset_5250_to_5000") or {}

    return {
        "program": program,
        "verdict": "GO" if not failed_gates else "NO_GO",
        "gates_passed": sum(1 for v in gates.values() if v),
        "gates_total": len(gates),
        "failed_gates": failed_gates,
        "gates": gates,
        "metrics_10bps": {
            "net_pnl_2y_usdt": f2_10.get("net_pnl"),
            "net_pnl_oos_1y_usdt": oos_10.get("net_pnl"),
            "dd_2y_wick_usdt": f2_10.get("max_overall_dd_wick"),
            "worst_daily_dd_wick_usdt": round(worst_day_10, 2),
            "worst_cohort_dd_wick_usdt": round(worst_ov_10, 2),
            "eval_qualify_rate_pct": seq_10.get("qualify_rate_pct"),
            "eval_resolved_pass_rate_pct": seq_10.get("resolved_pass_rate_pct"),
            "eval_open_end": seq_10.get("open_end"),
            "eval_fail_official": seq_10.get("fail_official"),
            "eval_halt_internal_guard": seq_10.get("halt_internal_guard"),
            "eval_fail_inactivity_30d": seq_10.get("fail_inactivity_30d"),
            "inactivity_30d_breach_2y": bool(f2_10.get("inactivity_30d_breach", False)),
            "inactivity_breach_dt_2y": f2_10.get("inactivity_breach_dt"),
            "p1_qualified_count": seq_10.get("p1_qualified_count"),
            "p1_fail_inactivity_30d": seq_10.get("p1_fail_inactivity_30d"),
            "p2_fail_inactivity_30d": seq_10.get("p2_fail_inactivity_30d"),
            "p2_halt_internal_guard": seq_10.get("p2_halt_internal_guard"),
            "p2_open_end": seq_10.get("p2_open_end"),
            "funded_resolved_payout_rate_pct": seq_10.get("funded_resolved_payout_rate_pct"),
            "funded_fail_inactivity_30d": seq_10.get("funded_fail_inactivity_30d"),
            "funded_halt_internal_guard": seq_10.get("funded_halt_internal_guard"),
            "funded_open_end": seq_10.get("funded_open_end"),
            "median_days_to_qualify": seq_10.get("median_days_to_qualify"),
            "p95_days_to_qualify": seq_10.get("p95_days_to_qualify"),
            "median_days_to_first_payout": seq_10.get("median_days_to_first_payout"),
            "p95_days_to_first_payout": seq_10.get("p95_days_to_first_payout"),
            "payout_count_2y": wd_10.get("payout_count"),
            "trader_80pct_withdrawn_2y_usdt": wd_10.get("withdrawn_net_trader_80pct_usdt"),
            "oct25_worst_daily_dd_wick": oct_10.get("worst_daily_dd_wick"),
            "oct25_worst_overall_dd_wick": oct_10.get("worst_overall_dd_wick"),
            "aut26_worst_daily_dd_wick": aut_10.get("worst_daily_dd_wick"),
            "aut26_worst_overall_dd_wick": aut_10.get("worst_overall_dd_wick"),
        },
        "metrics_28bps": {
            "net_pnl_2y_usdt": f2_28.get("net_pnl"),
            "net_pnl_oos_1y_usdt": oos_28.get("net_pnl"),
            "worst_daily_dd_wick_usdt": round(worst_day_28, 2),
            "worst_cohort_dd_wick_usdt": round(worst_ov_28, 2),
            "eval_resolved_pass_rate_pct": seq_28.get("resolved_pass_rate_pct"),
            "eval_halt_internal_guard": seq_28.get("halt_internal_guard"),
            "eval_fail_inactivity_30d": seq_28.get("fail_inactivity_30d"),
            "funded_resolved_payout_rate_pct": seq_28.get("funded_resolved_payout_rate_pct"),
            "funded_fail_inactivity_30d": seq_28.get("funded_fail_inactivity_30d"),
            "funded_halt_internal_guard": seq_28.get("funded_halt_internal_guard"),
            "median_days_to_qualify": seq_28.get("median_days_to_qualify"),
            "median_days_to_first_payout": seq_28.get("median_days_to_first_payout"),
            "payout_count_2y": wd_28.get("payout_count"),
            "trader_80pct_withdrawn_2y_usdt": wd_28.get("withdrawn_net_trader_80pct_usdt"),
        },
        "shock_bounds": {
            "max_slot_notional_observed_usdt": round(max_slot_obs, 2),
            "max_aggregate_notional_observed_usdt": round(max_agg_obs, 2),
            "instant_gap_35pct_loss_usdt": gap35_loss_usd,
            "instant_gap_50pct_loss_usdt": gap50_loss_usd,
            "official_daily_limit_usdt": off_daily_usd,
        },
    }


def _rank_key(card: dict[str, Any]) -> tuple[Any, ...]:
    m10 = card["metrics_10bps"]
    # Prefer GO, more gates passed, zero-memecoin when tied on GO, faster 1st payout, higher OOS & 2Y PnL, lower cohort DD.
    is_go = 1 if card["verdict"] == "GO" else 0
    gates_ok = int(card["gates_passed"])
    nomeme_bonus = 1 if "nomeme" in card["preset"] else 0
    med_pay = float(m10.get("median_days_to_first_payout") or 9999.0)
    med_qual = float(m10.get("median_days_to_qualify") or 9999.0)
    oos = float(m10.get("net_pnl_oos_1y_usdt") or 0.0)
    net2y = float(m10.get("net_pnl_2y_usdt") or 0.0)
    coh_dd = float(m10.get("worst_cohort_dd_wick_usdt") or 9999.0)
    return (
        is_go,
        gates_ok,
        round(float(m10.get("funded_resolved_payout_rate_pct") or 0.0), 1),
        round(float(m10.get("eval_resolved_pass_rate_pct") or 0.0), 1),
        nomeme_bonus,
        -round(med_pay, 1),
        -round(med_qual, 1),
        round(oos, 2),
        round(net2y, 2),
        -round(coh_dd, 2),
    )


def build_certification_report(
    completed_by_job: dict[str, dict[str, Any]],
    preflight: dict[str, Any],
    *,
    step_days: int,
) -> tuple[dict[str, Any], str]:
    """Aggregate 10bps + 28bps pairs into GO/NO-GO scorecards and readable Italian report."""
    pairs_map: dict[tuple[str, str], dict[int, dict[str, Any]]] = {}
    for job_id, doc in completed_by_job.items():
        parts = job_id.split("__")
        if len(parts) < 4:
            continue
        preset, cid = parts[0], parts[1]
        slip = int(round(float(doc.get("slippage_bps_roundtrip", 0))))
        pairs_map.setdefault((preset, cid), {})[slip] = doc["candidates"][0]

    scorecards: list[dict[str, Any]] = []
    for (preset, cid), by_slip in sorted(pairs_map.items()):
        if 10 not in by_slip or 28 not in by_slip:
            continue
        for program in ("one_step", "two_step"):
            card = evaluate_go_no_go(by_slip[10], by_slip[28], program)
            card["preset"] = preset
            card["preset_label"] = CERT_PRESET_SPECS[preset]["label"]
            card["candidate_id"] = cid
            scorecards.append(card)

    ranked_os = sorted(
        [c for c in scorecards if c["program"] == "one_step"], key=_rank_key, reverse=True
    )
    ranked_ts = sorted(
        [c for c in scorecards if c["program"] == "two_step"], key=_rank_key, reverse=True
    )
    best_os = ranked_os[0] if ranked_os else None
    best_ts = ranked_ts[0] if ranked_ts else None

    actual_cohorts = None
    for by_slip in pairs_map.values():
        if 10 in by_slip:
            pc = by_slip[10].get("program_comparison") or {}
            os_sum = pc.get("one_step_summary") or {}
            if os_sum.get("total_cohorts"):
                actual_cohorts = int(os_sum["total_cohorts"])
                break
    cohorts_label = actual_cohorts if actual_cohorts is not None else 700
    lines = [
        "==========================================================================================================",
        f"  REPORT CERTIFICAZIONE FINALE NFIX8-PROP ({cohorts_label} COORTI GIORNALIERE, WICK 1M, 10BPS + STRESS 28BPS)         ",
        "==========================================================================================================",
        f"Generato UTC : {datetime.now(timezone.utc).isoformat()}",
        f"Passo coorti : ogni {step_days} giorno/i (rolling start giornaliero su 2 anni 2024-11-15 -> 2026-11-15)",
        f"Modalita dati: mcap={preflight.get('research', {}).get('mcap_mode')} | coppie verificate={preflight.get('verified_pairs_count')}",
        "",
    ]

    for title, winner in (
        ("RACCOMANDAZIONE ONE-STEP", best_os),
        ("RACCOMANDAZIONE TWO-STEP", best_ts),
    ):
        if not winner:
            continue
        m10 = winner["metrics_10bps"]
        m28 = winner["metrics_28bps"]
        sb = winner["shock_bounds"]
        lines.append(
            f">>> {title}: [{winner['verdict']}] {winner['preset']} | {winner['candidate_id']} "
            f"(Gate {winner['gates_passed']}/{winner['gates_total']})"
        )
        lines.append(
            f"    10bps -> 2Y Net: {m10['net_pnl_2y_usdt']:+.2f}$ (OOS: {m10['net_pnl_oos_1y_usdt']:+.2f}$) | "
            f"MaxDayDD: {m10['worst_daily_dd_wick_usdt']:.2f}$ | DD(2Y/Coorti): {m10['dd_2y_wick_usdt']:.2f}$/{m10['worst_cohort_dd_wick_usdt']:.2f}$ | "
            f"Eval Chiuse: {m10['eval_resolved_pass_rate_pct']}% (inatt={m10['eval_fail_inactivity_30d']}, halt={m10['eval_halt_internal_guard']}) | "
            f"1stPay Chiuse: {m10['funded_resolved_payout_rate_pct']}% (inatt={m10['funded_fail_inactivity_30d']}) | "
            f"Med Qualifica={m10['median_days_to_qualify']}g, Med 1stPay={m10['median_days_to_first_payout']}g | "
            f"Payout 2Y={m10['payout_count_2y']} ({m10['trader_80pct_withdrawn_2y_usdt']}$ net)"
        )
        lines.append(
            f"    28bps -> 2Y Net: {m28['net_pnl_2y_usdt']:+.2f}$ (OOS: {m28['net_pnl_oos_1y_usdt']:+.2f}$) | "
            f"MaxDayDD: {m28['worst_daily_dd_wick_usdt']:.2f}$ | WorstCohDD: {m28['worst_cohort_dd_wick_usdt']:.2f}$ | "
            f"Eval Chiuse: {m28['eval_resolved_pass_rate_pct']}% (inatt={m28['eval_fail_inactivity_30d']}, halt={m28['eval_halt_internal_guard']}) | "
            f"1stPay Chiuse: {m28['funded_resolved_payout_rate_pct']}% | "
            f"Gap -35%={sb['instant_gap_35pct_loss_usdt']}$ (lim {sb['official_daily_limit_usdt']}$)"
        )
        if winner["failed_gates"]:
            lines.append(f"    Gate non superati: {', '.join(winner['failed_gates'])}")
        lines.append("")

    for section_title, group in (
        ("TABELLA COMPLETA ONE-STEP (ORDINATA PER SICUREZZA E RENDIMENTO):", ranked_os),
        ("TABELLA COMPLETA TWO-STEP (ORDINATA PER SICUREZZA E RENDIMENTO):", ranked_ts),
    ):
        lines.append(section_title)
        lines.append(
            "----------------------------------------------------------------------------------------------------------"
        )
        for idx, c in enumerate(group, 1):
            m10 = c["metrics_10bps"]
            m28 = c["metrics_28bps"]
            fail_str = (
                "OK" if not c["failed_gates"] else ("FAIL:" + ",".join(c["failed_gates"]))
            )
            lines.append(
                f"#{idx:02d} [{c['verdict']:5s} {c['gates_passed']:2d}/10] {c['preset']:18s} | {c['candidate_id']:26s} | "
                f"10bps 2Y={m10['net_pnl_2y_usdt']:+8.2f}$ OOS={m10['net_pnl_oos_1y_usdt']:+7.2f}$ "
                f"DayDD={m10['worst_daily_dd_wick_usdt']:6.2f}$ CohDD={m10['worst_cohort_dd_wick_usdt']:6.2f}$ | "
                f"EvalRes={m10['eval_resolved_pass_rate_pct']}% (inatt={m10['eval_fail_inactivity_30d']}, halt={m10['eval_halt_internal_guard']}, open={m10['eval_open_end']}) | "
                f"1stPayRes={m10['funded_resolved_payout_rate_pct']}% (inatt={m10['funded_fail_inactivity_30d']}) | "
                f"Med(Qual/1stPay)={m10['median_days_to_qualify']}g/{m10['median_days_to_first_payout']}g | "
                f"28bps(Net={m28['net_pnl_2y_usdt']:+7.2f}$, EvalRes={m28['eval_resolved_pass_rate_pct']}%, 1stPayRes={m28['funded_resolved_payout_rate_pct']}%) | {fail_str}"
            )
        lines.append("")

    report_text = "\n".join(lines) + "\n"
    summary_doc = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "step_days": step_days,
        "preflight": preflight,
        "recommended": {
            "one_step": best_os,
            "two_step": best_ts,
        },
        "scorecards": scorecards,
    }
    auto_bench.atomic_json(OUT / "final_certification_summary.json", summary_doc)
    auto_bench.atomic_text(OUT / "final_certification_report.txt", report_text)
    return summary_doc, report_text


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Parallel worker count (0 = auto from physical RAM & CPU cores).",
    )
    parser.add_argument(
        "--step-days",
        type=int,
        default=1,
        help="Rolling cohort launch step in days (default: 1 = 701 daily cohorts).",
    )
    parser.add_argument("--research", action="store_true", help="Allow hybrid market-cap research schedules.")
    parser.add_argument("--mcap-mode", choices=("strict", "hybrid"), default="strict")
    parser.add_argument("--allow-synthetic-market-data", action="store_true")
    parser.add_argument("--no-top60", action="store_true", help="Skip Top-60 whitelist variants.")
    parser.add_argument("--no-nomeme", action="store_true", help="Skip Zero-Memecoin whitelist variants.")
    parser.add_argument("--no-s2", action="store_true", help="Skip NAT_S2_AGG1150_SLOT700_OFF Two-Step comparison.")
    parser.add_argument("--check-only", action="store_true", help="Validate schedules and data only; no backtests.")
    args = parser.parse_args(argv)

    if not args.research and (args.allow_synthetic_market_data or args.mcap_mode != "strict"):
        parser.error("--mcap-mode hybrid and --allow-synthetic-market-data require --research")
    if args.workers < 0 or args.step_days <= 0:
        parser.error("--workers must be >= 0 and --step-days must be >= 1")

    auto_bench.RESEARCH_MODE = bool(args.research)
    auto_bench.ALLOW_SYNTHETIC = bool(args.allow_synthetic_market_data)
    auto_bench.MCAP_MODE = args.mcap_mode
    auto_bench.LOCAL_DATA_ONLY = True

    os.chdir(ROOT)
    OUT.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)

    jobs = build_job_plan(
        include_top60=not args.no_top60,
        include_nomeme=not args.no_nomeme,
        include_s2=not args.no_s2,
        step_days=args.step_days,
    )
    active_presets = list(dict.fromkeys(j["preset"] for j in jobs))
    workers = args.workers if args.workers > 0 else auto_bench.choose_workers()
    ram_gb = auto_bench.detect_total_ram_gb()
    cpus = os.cpu_count() or 1
    free_gb = shutil.disk_usage(ROOT).free / (1024.0**3)
    print(
        f"Certificazione Finale: {len(jobs)} job su {len(active_presets)} whitelist ({', '.join(active_presets)}), "
        f"step={args.step_days}g | Hardware: {ram_gb:.1f} GB RAM, {cpus} core, {free_gb:.1f} GB liberi -> {workers} worker.",
        flush=True,
    )

    if not args.check_only:
        ensure_certification_schedules(
            active_presets, mcap_mode=args.mcap_mode, research_mode=args.research
        )
    preflight = run_certification_preflight(
        active_presets,
        mcap_mode=args.mcap_mode,
        research_mode=args.research,
        allow_synthetic=args.allow_synthetic_market_data,
    )
    if not preflight["passed"]:
        raise SystemExit(
            "Preflight fallito; nessun backtest avviato. Vedi "
            + str(OUT / "final_certification_preflight.json")
        )
    if args.check_only:
        print("Preflight completato con successo (--check-only).", flush=True)
        return

    ind_cache = auto_bench.indicator_cache_dir()
    warm_union_indicator_cache(
        preflight["union_pairs"],
        ind_cache,
        research_mode=args.research,
        allow_synthetic=args.allow_synthetic_market_data,
    )

    completed: dict[str, dict[str, Any]] = {}
    pending: list[dict[str, Any]] = []
    for job in jobs:
        jid = job["job_id"]
        jpath = JOBS_DIR / f"{jid}.json"
        mpath = JOBS_DIR / f"{jid}.run.json"
        sig = cert_engine_signature(job, mcap_mode=args.mcap_mode, research_mode=args.research)
        doc = auto_bench.read_json(jpath)
        if (
            auto_bench.present(jpath)
            and job_output_valid(doc, job)
            and auto_bench.read_json(mpath).get("engine_signature") == sig
        ):
            completed[jid] = doc
        else:
            pending.append(job)

    if completed:
        print(f"Ripristinati {len(completed)}/{len(jobs)} job gia completati.", flush=True)

    if pending:
        eff_workers = min(workers, len(pending))
        ram_prof = "normal" if eff_workers > 1 else "auto"
        merge_lock = threading.Lock()
        procs_lock = threading.Lock()
        active_procs: set[Any] = set()
        running_started: dict[str, float] = {}
        stop_hb = threading.Event()
        cancel_ev = threading.Event()

        def _hb_loop() -> None:
            while not stop_hb.wait(HEARTBEAT_SEC):
                with merge_lock:
                    if not running_started:
                        continue
                    now = time.monotonic()
                    desc = ", ".join(
                        f"{k} ({(now - t) / 60.0:.0f}m)" for k, t in running_started.items()
                    )
                    ts = datetime.now().strftime("%H:%M:%S")
                    print(
                        f"[{ts}] Attivi ({len(completed)}/{len(jobs)} completati): {desc}",
                        flush=True,
                    )

        def _run_job(job: dict[str, Any], stagger_sec: float = 0.0) -> None:
            jid = job["job_id"]
            if stagger_sec > 0 and cancel_ev.wait(stagger_sec):
                raise RuntimeError(f"Annullato prima di {jid}")
            if cancel_ev.is_set():
                raise RuntimeError(f"Annullato prima di {jid}")
            jpath = JOBS_DIR / f"{jid}.json"
            mpath = JOBS_DIR / f"{jid}.run.json"
            lpath = JOBS_DIR / f"{jid}.log"
            sig = cert_engine_signature(job, mcap_mode=args.mcap_mode, research_mode=args.research)
            auto_bench.atomic_json(mpath, {"engine_signature": sig, "job": job})
            cmd = [
                sys.executable,
                "-u",
                str(ENGINE),
                *auto_bench.common_args(ram_prof),
                "--cache-dir",
                str(ind_cache),
                "--pairlist-schedule",
                str(schedule_path_for(job["preset"])),
                "--cohort-step-days",
                str(job["step_days"]),
                "--slippage-bps",
                str(job["slippage_bps"]),
                "--strict-wick-guard",
                "--candidates",
                job["candidate_id"],
                "--grid-json",
                str(jpath),
                "--overwrite-suite",
            ]
            t0 = time.monotonic()
            with merge_lock:
                running_started[jid] = t0
                ts = datetime.now().strftime("%H:%M:%S")
                print(f"[{ts}] Avviato job: {jid} (log: {lpath})", flush=True)
            last_err: BaseException | None = None
            for attempt in range(2):
                if cancel_ev.is_set():
                    break
                try:
                    auto_bench._run_logged_worker(cmd, lpath, active_procs, procs_lock)
                    doc = auto_bench.read_json(jpath)
                    if not job_output_valid(doc, job):
                        raise RuntimeError(f"Output job non valido o incompleto: {jpath}")
                    mins = (time.monotonic() - t0) / 60.0
                    row = doc["candidates"][0]
                    with merge_lock:
                        running_started.pop(jid, None)
                        completed[jid] = doc
                        ts = datetime.now().strftime("%H:%M:%S")
                        print(
                            f"[{ts}] Completato {len(completed)}/{len(jobs)}: {jid} ({mins:.1f}m) | "
                            f"{auto_bench._summarize_completed_row(row)}",
                            flush=True,
                        )
                    return
                except KeyboardInterrupt:
                    cancel_ev.set()
                    raise
                except Exception as exc:
                    last_err = exc
                    if attempt == 0 and not cancel_ev.is_set():
                        print(f"Retry job {jid} dopo errore ({exc})...", flush=True)
                        if cancel_ev.wait(10.0):
                            break
            with merge_lock:
                running_started.pop(jid, None)
            raise RuntimeError(f"Job {jid} fallito: {last_err}")

        hb = threading.Thread(target=_hb_loop, daemon=True)
        hb.start()
        pool = ThreadPoolExecutor(max_workers=max(1, eff_workers))
        try:
            futs = {
                pool.submit(
                    _run_job,
                    job,
                    WORKER_STAGGER_SEC * idx if idx < eff_workers else 0.0,
                ): job["job_id"]
                for idx, job in enumerate(pending)
            }
            for fut in as_completed(futs):
                fut.result()
        except BaseException:
            cancel_ev.set()
            auto_bench._terminate_procs(active_procs, procs_lock)
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)
        finally:
            stop_hb.set()

    auto_bench.run_script("prop_shock_bounds.py")
    _, report_text = build_certification_report(completed, preflight, step_days=args.step_days)
    print("\n" + report_text, flush=True)
    print(
        f"CERTIFICAZIONE COMPLETATA! Invia a Davide questi 2 file:\n"
        f"  1) {OUT / 'final_certification_report.txt'}\n"
        f"  2) {OUT / 'final_certification_summary.json'}",
        flush=True,
    )


if __name__ == "__main__":
    main()
