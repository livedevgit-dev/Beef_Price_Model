"""
[파일 정의서]
- 파일명: import_aging_stock.py
- 역할: 분석 + 지표 생성 (파이프라인 --full 끝에 자동 실행)
- 목적: "냉동 수입육은 입항 후 ~12개월까지 도매 간 전매 풀에서 돌고, 12개월을 넘기면 유통기한(18개월)에 쫓겨
        소매·양념육으로 처분 압박을 받는다" (2026-12-01 도매상 교차 확인) 는 구조를 통관량으로 정량화해,
        "지금 처분 압박에 걸린 물량이 얼마인가" 를 삼겹양지 가격의 선행 지표로 만든다.
- 객관 자료가 없는 '월별 소진 속도'는 세 갈래로 접근한다.
    A. 재고-흐름 회계: KMTA 양지 재고(beef_stock_data) + KMTA 양지 수입량(master_import_volume, 미국+호주)
       → 소진량_t = 재고_{t-1} + 수입_t − 재고_t, 회전기간 = 재고 / 평균 소진량.
       (재고 조사는 회원사 창고 표본이므로 회전기간은 하한. 수입량은 전국이라 소진량 평균 ≈ 수입량 평균이 되어
        표본 비율은 이 자료로 식별되지 않는다.)
    B. FIFO 연령: 재고가 가장 최근 코호트들로 구성된다고 보면(오래된 것부터 밀려 나감) 재고 = 최근 k개월 수입 누적
       → 재고 중 가장 오래된 코호트의 월령, 10개월 초과 재고량.
    C. 통관 코호트 압력(장기, 1995~): 관세청 냉동 정육(frozen_boneless) 미국·호주·전체 월별 통관량에서
       "처분 창(입항 후 A1~A2개월)에 들어온 물량" = Σ 통관_{t-a}, a∈[A1,A2]. 소진 가정은 창 위치로 표현하고
       여러 창을 두어 삼겹양지 가격과의 선행 상관으로 어느 창이 맞는지 역추정한다.
       정규화: 직전 24개월 평균 월 통관량으로 나눔(= 처분 창 물량이 '몇 달치 수요'인지).
- 산출물:
    data/1_processed/import_aging_stock.csv      월별 지표 (long: date, series, indicator, value)
    data/3_reports/analysis/import_aging_screen.csv  지표 × 삼겹양지 지평 1·3·6개월 × 선행 0~6 상관
- 주의: 삼겹양지 월가는 2016-12~ (약 120개월). 창·지평·선행 조합이 많아 우연 상관이 섞이므로
        indicator_screen 과 같은 전후반 분할 부호 일치(stable) 기준을 적용하고, 채택은 walk-forward 로 따로 검증할 것.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import (BEEF_STOCK_XLSX, DATA_PROCESSED, DATA_REPORTS, IMPORT_AGING_STOCK_CSV,  # noqa: E402
                    KR_CUSTOMS_BEEF_MONTHLY_CSV, MACRO_RAW_CSV, MASTER_IMPORT_VOLUME_CSV)
from utils.io_safe import atomic_to_csv  # noqa: E402

OUT_IND = IMPORT_AGING_STOCK_CSV
OUT_SCREEN = DATA_REPORTS / "analysis" / "import_aging_screen.csv"

# 도매상 교차 확인(2026-12-01): 제조 후 ~12개월까지 전매 풀, 유통기한 18개월. 제조→통관 약 1~2개월이므로
# 통관 기준 월령으로는 약 10~11개월부터 처분 창. 창 위치를 여러 개 두고 가격 상관으로 역추정한다.
PRESSURE_WINDOWS = {            # (통관 후 월령 시작, 끝) — 양끝 포함
    "w06_11": (6, 11),           # 소진이 빠른 경우(제조 후 8~13개월)
    "w08_13": (8, 13),
    "w10_15": (10, 15),          # 도매상 설명과 가장 가까운 창(제조 후 12~17개월)
    "w12_17": (12, 17),          # 통관 후 12개월부터
}
POOL_WINDOW = (0, 9)             # 전매 풀(통관 후 0~9개월) — 투기적 재고 규모
NORM_MONTHS = 24                 # 정규화: 직전 24개월 평균 월 통관량 (수요 능력 대용)
FIFO_PRESS_AGE = 10              # FIFO 연령 지표: 이 월령 초과 재고를 '처분 압박 재고'로 봄

HORIZONS = (1, 3, 6)
LEADS = range(0, 7)
MIN_N = 24
GOOD_R, GOOD_HALF = 0.40, 0.25


# ────────────────────────────────── 데이터 ──────────────────────────────────
def _ms(idx) -> pd.DatetimeIndex:
    return pd.to_datetime(idx).to_period("M").to_timestamp()


def load_customs() -> dict[str, pd.Series]:
    c = pd.read_csv(KR_CUSTOMS_BEEF_MONTHLY_CSV, parse_dates=["date"])
    c = c[c["group"] == "frozen_boneless"]
    out = {}
    for cc in ("US", "AU", "ALL"):
        s = c[c["country"] == cc].set_index("date")["imp_kg"].astype(float) / 1e6   # kt
        s.index = _ms(s.index)
        s = s.groupby(level=0).sum().sort_index()
        out[f"customs_{cc}_frozen_boneless"] = s.reindex(pd.date_range(s.index.min(), s.index.max(), freq="MS"))
    return out


def load_kmta_yj() -> tuple[pd.Series, pd.Series]:
    """KMTA 양지: (수입량 미국+호주 kt, 조사재고량 kt). 2019-01~."""
    m = pd.read_csv(MASTER_IMPORT_VOLUME_CSV)
    m["m"] = pd.to_datetime(m["std_date"].astype(str) + "-01", errors="coerce")
    imp = m.groupby("m")["부위별_양지_합계"].sum(min_count=1).astype(float) / 1e3
    stk = pd.read_excel(BEEF_STOCK_XLSX)
    stk["m"] = pd.to_datetime(stk["기준년월"].astype(str) + "-01", errors="coerce")
    stk = stk[stk["부위별 부위별"].astype(str).str.strip() == "양지"]
    stock = stk.groupby("m")["조사재고량 조사재고량"].sum(min_count=1).astype(float) / 1e3
    idx = pd.date_range(min(imp.index.min(), stock.index.min()), max(imp.index.max(), stock.index.max()), freq="MS")
    return imp.reindex(idx), stock.reindex(idx)


def _to_monthly(s: pd.Series) -> pd.Series:
    s = s.dropna().astype(float)
    s.index = _ms(s.index)
    s = s.groupby(level=0).mean().sort_index()
    return s.reindex(pd.date_range(s.index.min(), s.index.max(), freq="MS"))


def load_targets() -> dict[str, pd.Series]:
    """삼겹양지 월가(2016-12~, 결측 多) + 수입 쇠고기 CPI(1995~, 소매 단계 — 처분 압력이 닿는 곳이라 장기 검증용)."""
    T = {}
    sg = pd.read_csv(DATA_PROCESSED / "samgyup_unified_monthly.csv", parse_dates=["date"]).set_index("date")["price_won_per_kg"]
    T["삼겹양지(월)"] = _to_monthly(sg)
    mac = pd.read_csv(MACRO_RAW_CSV, parse_dates=["date"])
    cpi = mac[mac["indicator_id"] == "kr_cpi_beef_imp"].set_index("date")["value"]
    cpi = pd.to_numeric(cpi, errors="coerce")
    if cpi.notna().sum() >= MIN_N:
        T["수입 쇠고기 CPI"] = _to_monthly(cpi)
    return T


# ────────────────────────────────── A. 재고-흐름 회계 ──────────────────────────────────
def stock_flow(imp: pd.Series, stock: pd.Series) -> pd.DataFrame:
    df = pd.DataFrame({"import_kt": imp, "stock_kt": stock})
    df["exit_kt"] = df["stock_kt"].shift(1) + df["import_kt"] - df["stock_kt"]      # 소진(출고) 추정
    df["exit_avg12_kt"] = df["exit_kt"].rolling(12, min_periods=9).mean()
    df["turnover_m"] = df["stock_kt"] / df["exit_avg12_kt"]                           # 회전기간(월) — 표본 재고라 하한
    df["stock_months_of_import"] = df["stock_kt"] / df["import_kt"].rolling(12, min_periods=9).mean()
    return df


# ────────────────────────────────── B. FIFO 연령 ──────────────────────────────────
def fifo_age(imp: pd.Series, stock: pd.Series, press_age: int = FIFO_PRESS_AGE) -> pd.DataFrame:
    """재고가 최근 코호트부터 채워진다고 보고, 재고량을 최근 수입량으로 거꾸로 채워 가장 오래된 코호트의 월령과
    press_age 초과 재고량을 구한다. (수입량은 미국+호주 양지 — 재고 조사는 전 원산지이므로 근사)"""
    rows = []
    imp_v = imp.values
    for i, (dt, s) in enumerate(stock.items()):
        if np.isnan(s):
            rows.append((dt, np.nan, np.nan, np.nan))
            continue
        remain, age, old = s, 0, 0.0
        oldest = np.nan
        for a in range(0, 36):
            j = i - a
            if j < 0:
                break
            v = imp_v[j]
            if np.isnan(v):
                break
            take = min(remain, v)
            if a > press_age:
                old += take
            remain -= take
            if remain <= 1e-9:
                oldest = a
                break
        if np.isnan(oldest) and remain > 1e-9:
            oldest = a                               # 수입 이력이 모자라면 하한
        rows.append((dt, oldest, old, old / s if s else np.nan))
    return pd.DataFrame(rows, columns=["date", "fifo_oldest_age_m", f"fifo_stock_over{press_age}m_kt",
                                        f"fifo_share_over{press_age}m"]).set_index("date")


# ────────────────────────────────── C. 통관 코호트 압력 ──────────────────────────────────
def cohort_pressure(s: pd.Series) -> pd.DataFrame:
    norm = s.shift(1).rolling(NORM_MONTHS, min_periods=18).mean()
    out = {}
    lo, hi = POOL_WINDOW
    pool = sum(s.shift(a) for a in range(lo, hi + 1))
    out["pool_kt"] = pool
    out["pool_months"] = pool / norm
    for nm, (a1, a2) in PRESSURE_WINDOWS.items():
        pw = sum(s.shift(a) for a in range(a1, a2 + 1))
        out[f"press_{nm}_kt"] = pw
        out[f"press_{nm}_months"] = pw / norm        # 처분 창 물량 = 몇 달치 평균 수요
    return pd.DataFrame(out)


# ────────────────────────────────── 스크리닝 ──────────────────────────────────
def _screen_one(x: pd.Series, y: pd.Series, series: str, indicator: str, form: str, target: str) -> list[dict]:
    rows = []
    for h in HORIZONS:
        dy = np.log(y) - np.log(y.shift(h))                       # 미래 h개월 가격 변화
        dy_fwd = dy.shift(-h)                                     # t 시점에서 본 t→t+h 변화
        xx = x if form == "level" else (x - x.shift(h))
        for k in LEADS:
            s = pd.concat([xx.shift(k), dy_fwd], axis=1).dropna()
            if len(s) < MIN_N:
                continue
            r = s.iloc[:, 0].corr(s.iloc[:, 1])
            half = len(s) // 2
            r1 = s.iloc[:half, 0].corr(s.iloc[:half, 1])
            r2 = s.iloc[half:, 0].corr(s.iloc[half:, 1])
            stable = bool(np.sign(r1) == np.sign(r2)) and min(abs(r1), abs(r2)) >= GOOD_HALF
            rows.append({"series": series, "indicator": indicator, "form": form, "target": target, "horizon_m": h, "lead_m": k,
                         "n": len(s), "r": round(r, 3), "r_half1": round(r1, 2), "r_half2": round(r2, 2),
                         "stable": stable, "useful": bool(stable and abs(r) >= GOOD_R)})
    return rows


def main():
    OUT_SCREEN.parent.mkdir(parents=True, exist_ok=True)
    T = load_targets()
    long_rows: list[pd.DataFrame] = []
    screen_rows: list[dict] = []

    # A + B: KMTA 양지
    imp, stock = load_kmta_yj()
    sf = stock_flow(imp, stock)
    fa = fifo_age(imp, stock)
    kmta = pd.concat([sf, fa], axis=1)
    long_rows.append(kmta.stack(future_stack=True).rename("value").reset_index()
                     .rename(columns={"level_0": "date", "level_1": "indicator"}).assign(series="kmta_yangji"))
    for col in ("stock_kt", "exit_kt", "turnover_m", "stock_months_of_import",
                "fifo_oldest_age_m", f"fifo_stock_over{FIFO_PRESS_AGE}m_kt", f"fifo_share_over{FIFO_PRESS_AGE}m"):
        for form in ("level", "diff"):
            for tn, y in T.items():
                screen_rows += _screen_one(kmta[col], y, "kmta_yangji", col, form, tn)

    # C: 관세청 코호트
    for nm, s in load_customs().items():
        cp = cohort_pressure(s)
        cp["import_kt"] = s
        long_rows.append(cp.stack(future_stack=True).rename("value").reset_index()
                         .rename(columns={"level_0": "date", "level_1": "indicator"}).assign(series=nm))
        for col in cp.columns:
            if col.endswith("_months") or col == "import_kt":
                for form in ("level", "diff"):
                    for tn, y in T.items():
                        screen_rows += _screen_one(cp[col], y, nm, col, form, tn)

    ind = pd.concat(long_rows, ignore_index=True)[["date", "series", "indicator", "value"]].dropna(subset=["value"])
    ind["date"] = pd.to_datetime(ind["date"]).dt.strftime("%Y-%m-%d")
    ind = ind.sort_values(["series", "indicator", "date"])
    atomic_to_csv(ind, OUT_IND, index=False, encoding="utf-8-sig")

    sc = pd.DataFrame(screen_rows)
    atomic_to_csv(sc, OUT_SCREEN, index=False, encoding="utf-8-sig")

    # ── 콘솔 요약 ──
    pd.set_option("display.width", 240)
    last = sf.dropna(subset=["stock_kt"]).tail(1)
    print(f"[재고-흐름] KMTA 양지 {sf.index.min():%Y-%m}~{last.index[0]:%Y-%m}: "
          f"월평균 수입 {sf['import_kt'].mean():.2f}kt, 월평균 소진(추정) {sf['exit_kt'].mean():.2f}kt, "
          f"최신 재고 {last['stock_kt'].iloc[0]:.1f}kt = 소진 {last['turnover_m'].iloc[0]:.1f}개월분 (표본 재고 → 하한)")
    fl = fa.dropna().tail(1)
    print(f"[FIFO 연령] 최신 가장 오래된 코호트 {fl['fifo_oldest_age_m'].iloc[0]:.0f}개월, "
          f"{FIFO_PRESS_AGE}개월 초과 재고 {fl[f'fifo_stock_over{FIFO_PRESS_AGE}m_kt'].iloc[0]:.1f}kt "
          f"({fl[f'fifo_share_over{FIFO_PRESS_AGE}m'].iloc[0]*100:.0f}%)")
    cp_us = cohort_pressure(load_customs()["customs_US_frozen_boneless"]).dropna().tail(1)
    print("[코호트 압력, 미국 냉동정육 최신] " + ", ".join(
        f"{nm}: {cp_us[f'press_{nm}_kt'].iloc[0]:.0f}kt({cp_us[f'press_{nm}_months'].iloc[0]:.1f}개월분)" for nm in PRESSURE_WINDOWS))
    print(f"[스크리닝] {len(sc)}행 저장: {OUT_SCREEN}")
    for tn in T:
        sub = sc[sc["target"] == tn]
        best = (sub.assign(absr=sub["r"].abs()).sort_values(["useful", "stable", "absr"], ascending=False)
                  .groupby(["series", "indicator", "form"]).head(1)
                  .sort_values(["useful", "stable", "absr"], ascending=False).head(12))
        print(f"\n타깃 '{tn}' 지표별 최적 조합 상위 12 (useful = 전후반 부호 일치 & |r|≥{GOOD_R}):")
        print(best[["series", "indicator", "form", "horizon_m", "lead_m", "n", "r", "r_half1", "r_half2", "useful"]].to_string(index=False))
    # 창 위치별 부호 요약 — 처분 창이 늦을수록(10~17개월) 음(−), 이를수록(6~11) 0~양(+)이면 도매상 설명과 일치
    w = sc[(sc["form"] == "level") & sc["indicator"].str.startswith("press_") & (sc["lead_m"] <= 3)]
    piv = w.groupby(["target", "indicator", "horizon_m"])["r"].mean().unstack("horizon_m").round(2)
    print("\n[처분 창 위치별 평균 r (level, 선행 0~3, 전 원산지 평균)] 음수 = 창 물량 많을수록 이후 가격 하락")
    print(piv.to_string())
    print(f"[완료] 지표 {ind['indicator'].nunique()}종 저장: {OUT_IND}")


if __name__ == "__main__":
    main()
