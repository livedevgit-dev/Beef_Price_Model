"""
[파일 정의서]
- 파일명: usda_history.py
- 역할: 공통 유틸 (USDA 부위별 시세 이력 읽기·쓰기)
- 대상: data/0_raw/usda_beef_history.parquet (2026-12-30 CSV 58MB → Parquet 2MB 전환, GitHub 파일 100MB 한도 대응)
- 저장 규칙:
    · 가격·물량은 원본 텍스트('88,842', '.00') 그대로 문자열로 보존. 숫자형은 number_trades·slug_id 뿐
    · 날짜 오름차순 + 고정 행 그룹: 새 날짜가 끝에만 붙어 앞쪽 그룹의 바이트가 유지되므로 git 이 변경분만 저장한다
      (내림차순이면 갱신할 때마다 약 1.7MB, 오름차순이면 약 0.13MB 증가)
- 빈 문자열은 결측으로 저장하고, 읽을 때 결측은 NaN 으로 통일한다 (기존 CSV 왕복과 같은 동작)
"""

import numpy as np
import pandas as pd

from utils.io_safe import atomic_to_parquet

NUMERIC_COLS = ("number_trades", "slug_id")
ROW_GROUP_SIZE = 20_000


def load_usda_history(path, columns=None):
    df = pd.read_parquet(path, columns=columns)
    for c in df.columns:
        if c not in NUMERIC_COLS:
            df[c] = df[c].astype(object).where(df[c].notna(), np.nan)
    return df


def save_usda_history(df, path):
    """자료형을 고정해 저장. 숫자 컬럼에 숫자가 아닌 값이 오면 조용히 버리지 않고 예외를 낸다."""
    out = {}
    for c in df.columns:
        s = df[c].astype(object)
        s = s.where(s.notna() & (s.astype(str).str.strip() != ""), None)
        if c in NUMERIC_COLS:
            s = pd.to_numeric(s.map(lambda v: v.replace(",", "") if isinstance(v, str) else v))
            out[c] = s.astype("float64" if c == "number_trades" else "Int64")
        else:
            out[c] = s.map(lambda v: None if v is None else str(v)).astype("string")
    atomic_to_parquet(pd.DataFrame(out), path, index=False, engine="pyarrow",
                      compression="zstd", row_group_size=ROW_GROUP_SIZE)
