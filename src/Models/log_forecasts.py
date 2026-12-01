"""
[파일 정의서]
- 파일명: src/Models/log_forecasts.py
- 역할: 기록·검증 (예측 이력 append-only 로그 + 실적 대조 성적표)
- 배경: samgyup_metrics.json(XGB 익월 예측)·samgyup_forecast.csv(계절+추세 6개월)는 실행마다 덮어써서
        "모델이 제대로 맞추고 있는지" 를 나중에 확인할 수 없었다(git 이력에만 남고, 3_reports/ml 은 자동 커밋 대상도 아니었음).
        2026-12-01 부터 매 실행의 예측을 로그에 쌓고, 실적이 확정된 달은 자동으로 채점한다.
- 입력: data/3_reports/ml/samgyup_metrics.json, data/2_dashboard/samgyup_forecast.csv, data/1_processed/samgyup_unified_monthly.csv
- 출력:
    data/3_reports/ml/forecast_log.csv         append-only. run_date, model, base_month, target_month, horizon_m, pred, low, high, note
                                               (같은 run_date·model·target_month 는 마지막 값으로 교체 — 하루에 두 번 돌려도 중복 없음)
    data/3_reports/ml/forecast_log_scored.csv  로그 + 실적(actual)·오차·나이브(base_month 실적 그대로) 오차. 실적이 확정된 달만
    data/3_reports/ml/forecast_scorecard.csv   모델×지평별 n, MAE, 나이브 MAE, 나이브 대비 %, 방향 적중률
- 실적 확정 기준: target_month 가 이번 달보다 이전(월이 끝난 달). 같은 달 안의 부분 실적은 채점하지 않음.
- 옵션: --backfill  git 이력에서 과거 커밋의 두 파일을 꺼내 커밋 시각을 run_date 로 로그를 거꾸로 채움(최초 1회용, 중복 안전)
"""
from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import PROJECT_ROOT, DATA_DASHBOARD, DATA_PROCESSED  # noqa: E402
from utils.io_safe import atomic_to_csv  # noqa: E402

ML_DIR = PROJECT_ROOT / "data" / "3_reports" / "ml"
LOG = ML_DIR / "forecast_log.csv"
SCORED = ML_DIR / "forecast_log_scored.csv"
SCORECARD = ML_DIR / "forecast_scorecard.csv"
METRICS = ML_DIR / "samgyup_metrics.json"
SEASONAL = DATA_DASHBOARD / "samgyup_forecast.csv"
ACTUALS = DATA_PROCESSED / "samgyup_unified_monthly.csv"
COLS = ["run_date", "model", "base_month", "target_month", "horizon_m", "pred", "low", "high", "note"]


def _ms(x) -> pd.Timestamp:
    return pd.Timestamp(x).to_period("M").to_timestamp()


def rows_from_metrics(text: str, run_date: str) -> list[dict]:
    m = json.loads(text)
    if "next_month_pred" not in m or "next_month_from" not in m:
        return []
    base = _ms(m["next_month_from"])
    miss = m.get("next_month_missing_features") or []
    note = f"missing={len(miss)}" + (";fallback" if m.get("next_month_base_fallback") else "")
    return [{"run_date": run_date, "model": "xgb_next_month", "base_month": base.strftime("%Y-%m"),
             "target_month": (base + pd.offsets.MonthBegin(1)).strftime("%Y-%m"), "horizon_m": 1,
             "pred": round(float(m["next_month_pred"])), "low": None, "high": None, "note": note}]


def rows_from_seasonal(text: str, run_date: str) -> list[dict]:
    fc = pd.read_csv(io.StringIO(text), parse_dates=["date"])
    if "type" not in fc.columns:
        return []
    act = fc[fc["type"] == "actual"].dropna(subset=["base"])
    fut = fc[fc["type"] == "forecast"].dropna(subset=["base"])
    if act.empty or fut.empty:
        return []
    base = _ms(act["date"].max())
    out = []
    has_model = "model" in fc.columns
    for r in fut.itertuples():
        t = _ms(r.date)
        h = (t.year - base.year) * 12 + (t.month - base.month)
        if h <= 0:
            continue
        model = (str(r.model) if has_model and isinstance(r.model, str) and r.model else "seasonal_trend")
        out.append({"run_date": run_date, "model": model, "base_month": base.strftime("%Y-%m"),
                    "target_month": t.strftime("%Y-%m"), "horizon_m": h, "pred": round(float(r.base)),
                    "low": None if pd.isna(r.low) else round(float(r.low)), "high": None if pd.isna(r.high) else round(float(r.high)),
                    "note": ""})
    return out


def load_log() -> pd.DataFrame:
    if LOG.exists():
        df = pd.read_csv(LOG, dtype={"base_month": str, "target_month": str, "run_date": str})
        return df.reindex(columns=COLS)
    return pd.DataFrame(columns=COLS)


def append(rows: list[dict]) -> pd.DataFrame:
    log = load_log()
    new = pd.DataFrame(rows, columns=COLS)
    df = pd.concat([log, new], ignore_index=True)
    df = df.drop_duplicates(subset=["run_date", "model", "target_month"], keep="last")
    df = df.sort_values(["run_date", "model", "target_month"]).reset_index(drop=True)
    ML_DIR.mkdir(parents=True, exist_ok=True)
    atomic_to_csv(df, LOG, index=False, encoding="utf-8-sig")
    return df


def collect_current(run_date: str) -> list[dict]:
    rows = []
    if METRICS.exists():
        rows += rows_from_metrics(METRICS.read_text(encoding="utf-8"), run_date)
    if SEASONAL.exists():
        rows += rows_from_seasonal(SEASONAL.read_text(encoding="utf-8-sig"), run_date)
    return rows


def backfill_from_git() -> list[dict]:
    """과거 커밋의 두 산출물에서 예측을 복원. run_date = 커밋 날짜(그날 실행분)."""
    rows = []
    for rel, fn, enc in ((METRICS, rows_from_metrics, "utf-8"), (SEASONAL, rows_from_seasonal, "utf-8-sig")):
        relp = rel.relative_to(PROJECT_ROOT).as_posix()
        r = subprocess.run(["git", "log", "--format=%H %cI", "--", relp], cwd=PROJECT_ROOT, capture_output=True, text=True)
        for line in r.stdout.splitlines():
            sha, ts = line.split(" ", 1)
            run_date = ts[:10]
            blob = subprocess.run(["git", "show", f"{sha}:{relp}"], cwd=PROJECT_ROOT, capture_output=True)
            if blob.returncode != 0:
                continue
            try:
                rows += fn(blob.stdout.decode(enc, errors="replace").lstrip("﻿"), run_date)
            except Exception as e:
                print(f"  [backfill 건너뜀] {relp}@{sha[:7]} ({run_date}): {type(e).__name__}: {e}")
    return rows


def score(log: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    act = pd.read_csv(ACTUALS, parse_dates=["date"])
    act["m"] = act["date"].dt.to_period("M").dt.to_timestamp()
    a = act.groupby("m")["price_won_per_kg"].mean()
    this_month = _ms(date.today())
    a = a[a.index < this_month]                                   # 끝난 달만 실적으로 인정
    amap = {k.strftime("%Y-%m"): float(v) for k, v in a.items()}
    s = log.copy()
    s["actual"] = s["target_month"].map(amap)
    s["base_actual"] = s["base_month"].map(amap)                  # 나이브 = 기준월 실적 그대로
    s = s.dropna(subset=["actual", "base_actual"]).copy()
    s["err"] = s["actual"] - s["pred"]
    s["abs_err"] = s["err"].abs()
    s["naive_abs_err"] = (s["actual"] - s["base_actual"]).abs()
    s["dir_hit"] = np.sign(s["pred"] - s["base_actual"]) == np.sign(s["actual"] - s["base_actual"])
    s["in_band"] = np.where(s["low"].notna() & s["high"].notna(), (s["actual"] >= s["low"]) & (s["actual"] <= s["high"]), np.nan)
    # 같은 (model, base_month, target_month) 예측이 여러 날 반복 로깅된 경우 마지막 실행만 채점(중복 가중 방지)
    s = s.sort_values("run_date").drop_duplicates(subset=["model", "base_month", "target_month"], keep="last")
    card = []
    for (model, h), g in s.groupby(["model", "horizon_m"]):
        mae, mae_n = g["abs_err"].mean(), g["naive_abs_err"].mean()
        card.append({"model": model, "horizon_m": int(h), "n": len(g), "mae": round(mae), "mae_naive": round(mae_n),
                     "vs_naive_pct": round((mae / mae_n - 1) * 100, 1) if mae_n else None,
                     "dir_hit_pct": round(g["dir_hit"].mean() * 100, 1),
                     "in_band_pct": None if g["in_band"].isna().all() else round(pd.to_numeric(g["in_band"]).mean() * 100, 1),
                     "first_target": g["target_month"].min(), "last_target": g["target_month"].max()})
    return s.sort_values(["model", "target_month", "run_date"]), pd.DataFrame(card)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true", help="git 이력에서 과거 예측 복원")
    ap.add_argument("--run-date", default=date.today().isoformat())
    args = ap.parse_args()
    rows = collect_current(args.run_date)
    if args.backfill:
        bf = backfill_from_git()
        print(f"[backfill] git 이력에서 {len(bf)}건 복원")
        rows = bf + rows
    log = append(rows)
    print(f"[로그] 이번 실행 {len(rows)}건 추가 → 누적 {len(log)}건 ({LOG})")
    scored, card = score(log)
    atomic_to_csv(scored, SCORED, index=False, encoding="utf-8-sig")
    atomic_to_csv(card, SCORECARD, index=False, encoding="utf-8-sig")
    pd.set_option("display.width", 200)
    if card.empty:
        print("[성적표] 실적이 확정된 예측이 아직 없습니다 (다음 달부터 채점).")
    else:
        print("[성적표] 모델 × 지평 (실적 확정분만, 나이브 = 기준월 실적 그대로)")
        print(card.to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
