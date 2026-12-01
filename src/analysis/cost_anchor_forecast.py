"""
[파일 정의서]
- 파일명: cost_anchor_forecast.py
- 역할: 분석 + 운영 예측기 (삼겹양지 1~6개월 전망 — 원가 앵커 모델)
- 배경 (2026-12-02): 기존 운영 전망은 '최근 3개월 평균 × 계절지수'로 원가를 보지 않았다. 검증에서 나이브를 이긴 신호는
  모두 원가 쪽(6개월 원가·환율 추세, 원가 대비 괴리 되돌림 반감기 ~5개월, 전가 시차 ~3개월)이었으므로 이를 하나의
  회귀로 묶고, 장기 표본(수입 쇠고기 CPI 1995~ 대리, 플레이트 원가 2005~)과 삼겹양지(2016~)에서 walk-forward 로 검증한다.
- 모델 (지평 h = 1..6 각각 릿지 회귀, 확장 창 walk-forward):
    Δ_h log P_t  =  a + b1·gap_t + b2·Δ3 log cost_t + b3·Δ6 log plate_usd_t + b4·Δ6 log fx_t + b5·seas_h(t) [+ b6·Δ3 log P_t]
      gap_t   = log P_t − log cost_t − (36개월 이동평균)       원가 대비 괴리 (양수 = 원가보다 비쌈 → 되돌림 하락 압력)
      cost_t  = USDA 플레이트 Choice USD/kg × 월평균 환율       원화 원가
      Δ3 cost = 최근 3개월 원가 변화 (전가 시차: 아직 가격에 안 반영된 원가 변화)
      Δ6 plate, Δ6 fx = 6개월 추세 (기존 '6개월 추세 신호' 성분)
      seas_h  = 플레이트 USD 의 월별 계절 로그편차(학습 구간에서 추정) 의 t → t+h 차이 (그릴 시즌 앞 원가 상승 등)
    P 는 월평균 가격. 피처는 월 t 말에 알 수 있는 값만 사용 (CPI 타깃은 발표 지연 때문에 P 를 1개월 늦춰 사용).
- 비교 기준: naive(변화 0), drift(학습 평균 변화), seasonal(기존 운영 모델과 같은 '자기 계절지수'만)
- 산출물:
    data/3_reports/analysis/cost_anchor_validation.csv   타깃×피처셋×지평별 OOS MAE(%)·나이브 대비·방향 적중
    data/3_reports/analysis/cost_anchor_oos_pred.csv     OOS 월별 예측·실적 (삼겹양지)
- 검증 결과와 결정 (2026-12-02, 상세 data/3_reports/analysis/cost_anchor_note.md):
    · 릿지 회귀는 CPI 표본에서 나이브 대비 −2~−10%, 전후반 부호 불안정. 삼겹양지(학습 24~40행)에서는 계수 부호가 CPI 와 어긋나
      h=5·6 에서 +19% 같은 비현실적 경로를 냈다 → 학습 모델은 운영에 쓰지 않는다.
    · 무학습 구조 규칙  pred_h = −(1 − 0.5^(h/HL))·gap_t + κ·seas_h,  HL=12개월, κ=0.5  이 삼겹양지 전 구간(2017~, 34개월) OOS 에서
      h3 −6%, h5 −7%, h6 −10% (나이브 대비), 방향 56~61%. h1·h2 는 개선 없음(월 단위는 잡음). 격자 12칸에서 고른 값이라
      실제 이득은 이보다 작다고 봐야 함. 기존 운영 모델(자기 계절지수)은 같은 달에서 나이브보다 14~25% 나빴다.
- 운영 사용: forecast_path() — 구조 규칙으로 최신 실적월에서 1~6개월 경로. build_samgyup_model.py 가 호출해 samgyup_forecast.csv 를 만든다.
    밴드 = 지평별 OOS 잔차 표준편차 × 1.3 (기존과 같은 폭 규칙).
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import DATA_PROCESSED, DATA_REPORTS, EXCHANGE_RATE_XLSX, MACRO_RAW_CSV, USDA_PLATE_USD_KG_CSV  # noqa: E402
from utils.io_safe import atomic_to_csv  # noqa: E402

OUT_DIR = DATA_REPORTS / "analysis"
HORIZONS = (1, 2, 3, 4, 5, 6)
GAP_WINDOW = 36
PARTIAL_MONTH_SHARE = 0.3        # 당월 관측 수가 직전 6개월 중앙값의 30% 미만이면 '부분 월' 로 보고 기준월에서 제외
ALPHA = 3.0                      # 릿지 축소 (표준화 피처 기준)
MIN_TRAIN = {"samgyup": 24, "cpi": 36}
BASE_FEATS = ["gap", "dc3", "dp6", "dfx6", "seas"]
HL_MONTHS = 12.0                 # 괴리 되돌림 반감기 (삼겹양지 OLS h=6 계수 −0.30 ≈ 12개월, 격자 3/5/8/12 중 OOS 최선)
KAPPA = 0.5                      # 플레이트 USD 계절성의 가격 반영 비율 (0/0.5/1 중 OOS 최선)
SETS = {"anchor": BASE_FEATS, "anchor+own": BASE_FEATS + ["own3"], "seasonal": ["seas_own"], "trend_only": ["dp6", "dfx6"]}


def _m(s):
    return pd.to_datetime(s, errors="coerce").dt.to_period("M").dt.to_timestamp()


# ────────────────────────────── 데이터 ──────────────────────────────
def load_cost() -> pd.DataFrame:
    """월평균 plate_usd(USDA Choice Plate USD/kg, 2005~), fx(원/달러), cost = plate_usd × fx."""
    u = pd.read_csv(USDA_PLATE_USD_KG_CSV)
    u = u[u["primal_desc"].astype(str).str.contains("Plate", case=False, na=False)]
    plate = u.groupby(_m(u["report_date"]))["choice_usd_per_kg"].mean()
    ex = pd.read_excel(EXCHANGE_RATE_XLSX)
    fx = pd.to_numeric(ex["Close"], errors="coerce").groupby(_m(ex["Date"])).mean()
    df = pd.DataFrame({"plate_usd": plate, "fx": fx}).dropna()
    df = df.reindex(pd.date_range(df.index.min(), df.index.max(), freq="MS"))
    df["cost"] = df["plate_usd"] * df["fx"]
    return df


def load_target(kind: str) -> pd.Series:
    if kind == "samgyup":
        s = pd.read_csv(DATA_PROCESSED / "samgyup_unified_monthly.csv", parse_dates=["date"])
        g = s.groupby(_m(s["date"])).agg(P=("price_won_per_kg", "mean"), n=("n_obs", "sum")).sort_index()
        # 월초 실행이면 당월 행이 며칠치(관측 수 매우 적음) → 기준월로 쓰지 않는다 (직전 6개월 중앙값의 30% 미만이면 제외)
        if len(g) >= 7 and g["n"].iloc[-1] < PARTIAL_MONTH_SHARE * g["n"].iloc[-7:-1].median():
            g = g.iloc[:-1]
        return g["P"]
    mac = pd.read_csv(MACRO_RAW_CSV, parse_dates=["date"])
    c = mac[mac["indicator_id"] == "kr_cpi_beef_imp"]
    return pd.to_numeric(c["value"], errors="coerce").groupby(_m(c["date"])).mean()


def build_frame(kind: str, p_lag: int | None = None) -> pd.DataFrame:
    """월 격자 프레임. P 는 타깃(월평균), 피처는 월 t 말 기준으로 알 수 있는 값."""
    p_lag = (1 if kind == "cpi" else 0) if p_lag is None else p_lag
    cost = load_cost()
    P = load_target(kind)
    idx = pd.date_range(min(cost.index.min(), P.index.min()), max(cost.index.max(), P.index.max()) + pd.offsets.MonthBegin(6), freq="MS")
    f = pd.DataFrame(index=idx)
    f["P"] = P.reindex(idx)
    f[["plate_usd", "fx", "cost"]] = cost.reindex(idx)
    lp, lc = np.log(f["P"]), np.log(f["cost"])
    Pf = lp.shift(p_lag)                                   # 피처용 가격 (CPI 는 발표 지연으로 1개월 전 값)
    ratio = Pf - lc
    f["gap"] = ratio - ratio.rolling(GAP_WINDOW, min_periods=12).mean()   # 삼겹양지 2016~2024 는 결측 달이 많아 12개월만 요구
    f["dc3"] = lc - lc.shift(3)
    f["dp6"] = np.log(f["plate_usd"]) - np.log(f["plate_usd"].shift(6))
    f["dfx6"] = np.log(f["fx"]) - np.log(f["fx"].shift(6))
    f["own3"] = Pf - Pf.shift(3)
    for h in HORIZONS:
        f[f"y{h}"] = lp.shift(-h) - lp                      # t → t+h 로그 변화 (타깃)
    return f


def _season_table(x: pd.Series) -> pd.Series:
    """월별 계절 로그편차 (12개월 중심 이동평균 대비). 인덱스 1~12."""
    lx = np.log(x.dropna())
    ma = lx.rolling(12, center=True, min_periods=9).mean()
    dev = (lx - ma).dropna()
    s = dev.groupby(dev.index.month).mean()
    return (s - s.mean()).reindex(range(1, 13)).fillna(0.0)


def _seas_diff(tbl: pd.Series, idx: pd.DatetimeIndex, h: int) -> np.ndarray:
    m0 = idx.month.values
    m1 = ((m0 - 1 + h) % 12) + 1
    return tbl.reindex(m1).values - tbl.reindex(m0).values


def _ridge(Xtr, ytr, Xte, alpha=ALPHA):
    mu, sd = Xtr.mean(0), Xtr.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    Ztr, Zte = (Xtr - mu) / sd, (Xte - mu) / sd
    k = Ztr.shape[1]
    b = np.linalg.solve(Ztr.T @ Ztr + alpha * np.eye(k), Ztr.T @ (ytr - ytr.mean()))
    return Zte @ b + ytr.mean()


# ────────────────────────────── walk-forward ──────────────────────────────
def walk(f: pd.DataFrame, feats: list[str], h: int, min_train: int) -> pd.DataFrame:
    """확장 창. t 시점 예측에는 타깃이 확정된(t+h ≤ 현재) 학습 행만 사용 → 타깃 누수 없음."""
    y = f[f"y{h}"]
    rows = []
    base_feats = [c for c in feats if c not in ("seas", "seas_own")]
    valid = f.index[f["P"].notna() & f[base_feats].notna().all(axis=1)] if base_feats else f.index[f["P"].notna()]
    for t in valid:
        tr_idx = [u for u in valid if u + pd.offsets.MonthBegin(h) <= t]   # 타깃 확정분만 (t+h 가 t 이전)
        tr = f.loc[tr_idx].dropna(subset=[f"y{h}"])
        if len(tr) < min_train or pd.isna(y.get(t)):
            continue
        X_cols = list(base_feats)
        Xtr, Xte = tr[X_cols].values if X_cols else np.zeros((len(tr), 0)), f.loc[[t], X_cols].values if X_cols else np.zeros((1, 0))
        if "seas" in feats:
            tbl = _season_table(f.loc[:t, "plate_usd"])
            Xtr = np.column_stack([Xtr, _seas_diff(tbl, tr.index, h)]); Xte = np.column_stack([Xte, _seas_diff(tbl, pd.DatetimeIndex([t]), h)])
        if "seas_own" in feats:
            tbl = _season_table(f.loc[:t, "P"])
            Xtr = np.column_stack([Xtr, _seas_diff(tbl, tr.index, h)]); Xte = np.column_stack([Xte, _seas_diff(tbl, pd.DatetimeIndex([t]), h)])
        pred = float(_ridge(Xtr, tr[f"y{h}"].values, Xte)[0]) if Xtr.shape[1] else float(tr[f"y{h}"].mean())
        rows.append({"date": t, "h": h, "pred": pred, "actual": float(y[t]), "drift": float(tr[f"y{h}"].mean()), "n_train": len(tr)})
    return pd.DataFrame(rows)


def summarize(res: pd.DataFrame, label: str, kind: str, h: int) -> dict:
    mae = (res["actual"] - res["pred"]).abs().mean() * 100
    mae_n = res["actual"].abs().mean() * 100
    mae_d = (res["actual"] - res["drift"]).abs().mean() * 100
    half = len(res) // 2
    def vs(a, b): return round((a / b - 1) * 100, 1)
    return {"target": kind, "feats": label, "h": h, "n": len(res), "oos_from": f"{res['date'].min():%Y-%m}", "oos_to": f"{res['date'].max():%Y-%m}",
            "mae_pct": round(mae, 2), "mae_naive_pct": round(mae_n, 2), "vs_naive_pct": vs(mae, mae_n), "vs_drift_pct": vs(mae, mae_d),
            "dir_hit_pct": round((np.sign(res["pred"]) == np.sign(res["actual"])).mean() * 100, 1),
            "vs_naive_half1": vs((res["actual"] - res["pred"]).abs().iloc[:half].mean(), res["actual"].abs().iloc[:half].mean()) if half >= 6 else None,
            "vs_naive_half2": vs((res["actual"] - res["pred"]).abs().iloc[half:].mean(), res["actual"].abs().iloc[half:].mean()) if half >= 6 else None}


def validate() -> tuple[pd.DataFrame, pd.DataFrame]:
    rows, preds = [], []
    for kind in ("cpi", "samgyup"):
        f = build_frame(kind)
        for label, feats in SETS.items():
            for h in HORIZONS:
                res = walk(f, feats, h, MIN_TRAIN[kind])
                if len(res) < 12:
                    continue
                rows.append(summarize(res, label, kind, h))
                if kind == "samgyup" and label == "anchor":
                    preds.append(res.assign(feats=label))
    return pd.DataFrame(rows), (pd.concat(preds, ignore_index=True) if preds else pd.DataFrame())


# ────────────────────────────── 무학습 구조 규칙 ──────────────────────────────
def structural_pred(gap: np.ndarray, seas_diff: np.ndarray, h: int, hl: float = HL_MONTHS, kappa: float = KAPPA) -> np.ndarray:
    """Δ_h log P 예측 = 괴리의 h개월 되돌림분(반감기 hl) + 플레이트 계절 차이 × κ. 학습 없음."""
    return -(1 - 0.5 ** (h / hl)) * gap + kappa * seas_diff


def validate_structural(kind: str = "samgyup", grid=((3, 0.0), (5, 0.5), (8, 0.5), (12, 0.0), (12, 0.5), (12, 1.0))) -> pd.DataFrame:
    """전 구간 OOS (파라미터만 고정, 학습 없음). 계절표는 플레이트 전체(2005~)로 한 번 추정 — 월별 편차는 표본 내 정보지만
    연도 수준이 아닌 '달의 모양'만 쓰므로 누수 영향은 작다고 보고, 전후반 분할로 안정성을 따로 본다."""
    f = build_frame(kind)
    tbl = _season_table(load_cost()["plate_usd"])
    rows = []
    for hl, kappa in grid:
        for h in HORIZONS:
            d = f.dropna(subset=["gap", f"y{h}"])
            if len(d) < 12:
                continue
            pred = structural_pred(d["gap"].values, _seas_diff(tbl, d.index, h), h, hl, kappa)
            err, nerr = np.abs(d[f"y{h}"].values - pred), np.abs(d[f"y{h}"].values)
            half = len(d) // 2
            rows.append({"target": kind, "hl": hl, "kappa": kappa, "h": h, "n": len(d), "oos_from": f"{d.index.min():%Y-%m}", "oos_to": f"{d.index.max():%Y-%m}",
                         "mae_pct": round(err.mean() * 100, 2), "mae_naive_pct": round(nerr.mean() * 100, 2),
                         "vs_naive_pct": round((err.mean() / nerr.mean() - 1) * 100, 1),
                         "vs_naive_half1": round((err[:half].mean() / nerr[:half].mean() - 1) * 100, 1),
                         "vs_naive_half2": round((err[half:].mean() / nerr[half:].mean() - 1) * 100, 1),
                         "dir_hit_pct": round((np.sign(pred) == np.sign(d[f"y{h}"].values)).mean() * 100, 1),
                         "resid_sd_pct": round(float((d[f"y{h}"].values - pred).std()) * 100, 1),
                         "chosen": (hl == HL_MONTHS and kappa == KAPPA)})
    return pd.DataFrame(rows)


# ────────────────────────────── 운영 예측 경로 ──────────────────────────────
def forecast_path(hmax: int = 6, band_k: float = 1.3) -> tuple[pd.DataFrame, dict]:
    """최신 실적월에서 1..hmax 개월 경로 (구조 규칙). 반환 (DataFrame[date,type,base,low,high,model], info)."""
    f = build_frame("samgyup")
    known = f.index[f["P"].notna() & f["gap"].notna()]
    t0 = known.max()
    P0, gap0 = float(f.loc[t0, "P"]), float(f.loc[t0, "gap"])
    tbl = _season_table(load_cost()["plate_usd"])
    val = validate_structural("samgyup", grid=((HL_MONTHS, KAPPA),))
    sd_by_h = val.set_index("h")["resid_sd_pct"].to_dict()
    info = {"model": "cost_anchor", "base_month": f"{t0:%Y-%m}", "base_price": round(P0), "gap_pct": round(gap0 * 100, 1),
            "cost_krw": round(float(f.loc[t0, "cost"])), "plate_usd": round(float(f.loc[t0, "plate_usd"]), 2), "fx": round(float(f.loc[t0, "fx"])),
            "hl_months": HL_MONTHS, "kappa": KAPPA, "resid_sd_pct": sd_by_h}
    rows = []
    for h in range(1, hmax + 1):
        sdiff = float(_seas_diff(tbl, pd.DatetimeIndex([t0]), h)[0])
        pred = float(structural_pred(np.array([gap0]), np.array([sdiff]), h)[0])
        sd = sd_by_h.get(h, 8.0) / 100
        d = t0 + pd.offsets.MonthBegin(h)
        rows.append({"date": d.strftime("%Y-%m-%d"), "type": "forecast", "base": round(P0 * np.exp(pred)),
                     "low": round(P0 * np.exp(pred - band_k * sd)), "high": round(P0 * np.exp(pred + band_k * sd)), "model": "cost_anchor",
                     "gap_part_pct": round(-(1 - 0.5 ** (h / HL_MONTHS)) * gap0 * 100, 1), "seas_part_pct": round(KAPPA * sdiff * 100, 1)})
    return pd.DataFrame(rows), info


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pd.set_option("display.width", 220)
    val, preds = validate()
    atomic_to_csv(val, OUT_DIR / "cost_anchor_validation.csv", index=False, encoding="utf-8-sig")
    if len(preds):
        atomic_to_csv(preds, OUT_DIR / "cost_anchor_oos_pred.csv", index=False, encoding="utf-8-sig")
    for kind in ("cpi", "samgyup"):
        sub = val[val["target"] == kind]
        print(f"\n[{kind}] OOS walk-forward — MAE(%) · 나이브 대비(음수 = 모델이 나음) · 방향 적중")
        print(sub.pivot_table(index=["feats"], columns="h", values="vs_naive_pct").round(1).to_string())
        print(sub[sub["feats"] == "anchor"][["h", "n", "oos_from", "oos_to", "mae_pct", "mae_naive_pct", "vs_naive_pct", "vs_drift_pct", "dir_hit_pct", "vs_naive_half1", "vs_naive_half2"]].to_string(index=False))
    st = validate_structural("samgyup")
    atomic_to_csv(st, OUT_DIR / "cost_anchor_structural.csv", index=False, encoding="utf-8-sig")
    print("\n[삼겹양지 무학습 구조 규칙 OOS] 나이브 대비 MAE % (전체 / 전반 / 후반), 방향 적중")
    print(st[["hl", "kappa", "h", "n", "vs_naive_pct", "vs_naive_half1", "vs_naive_half2", "dir_hit_pct", "chosen"]].to_string(index=False))
    path, info = forecast_path()
    print("\n[운영 경로] " + ", ".join(f"{k}={v}" for k, v in info.items()))
    print(path.to_string(index=False))


if __name__ == "__main__":
    main()
