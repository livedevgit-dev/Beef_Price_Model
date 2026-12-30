# [파일 정의서]
# - 파일명: meatbox_items.py
# - 역할: 미트박스 시세 화면에서 품목별 시세번호(siseSeq)를 읽어 목록으로 보관
# - 용도: 수집을 건너뛴 날의 시세를 나중에 채울 때 품목을 찾는 열쇠 (시세 수집과는 독립)
# - 산출: data/0_raw/meatbox_item_ids.csv (품목당 1행)
# - 주의: 시세번호는 고정값이 아니라 새로 매겨진다(2026-01 4355만대 → 2026-12 4914만대).
#         그래서 품목 구분은 코드 조합(KEY_COLS)으로 하고, 시세번호는 가장 최근 값으로 갱신한다.

import re
from pathlib import Path

import pandas as pd
from lxml import html as lxml_html

from utils.io_safe import atomic_to_csv

# 화면 하트 버튼의 data-* 속성 → 저장 열
CODE_ATTRS = {
    "data-itemkindcd": "item_kind_cd",
    "data-itemcatseq": "item_cat_seq",
    "data-origincd": "origin_cd",
    "data-brandcd": "brand_cd",
    "data-gradecd": "grade_cd",
    "data-keepingcd": "keeping_cd",
    "data-estno": "est_no",
}
KEY_COLS = list(CODE_ATTRS.values())
COLS = ["part_name", "grade", "keeping", "sise_seq", "last_price", "first_seen", "last_seen"] + KEY_COLS


def _text(row, element_id: str) -> str:
    return " ".join("".join(row.xpath(f'.//*[@id="{element_id}"]//text()')).split())


def extract_items(page_html: str) -> list[dict]:
    """시세 화면 HTML 한 페이지 → 품목 목록 (미국·호주산 냉동만, 시세 수집 대상과 동일 기준)."""
    items = []
    for row in lxml_html.fromstring(page_html).xpath("//tbody/tr"):
        seq = re.search(r"goViewPage\(\s*'?(\d+)", " ".join(row.xpath(".//a/@href | .//a/@onclick")))
        heart = row.xpath(".//b[@data-itemcatseq]")
        if not seq or not heart:
            continue
        name, keeping = _text(row, "prd_name"), _text(row, "prd_keeping")
        if "냉동" not in keeping or not ("미국" in name or "호주" in name):
            continue
        price = re.sub(r"[^0-9]", "", _text(row, "prd_price").split("원")[0])
        items.append({
            "part_name": name, "grade": _text(row, "prd_grade"), "keeping": keeping,
            "sise_seq": seq.group(1), "last_price": price,
            **{col: (heart[0].get(attr) or "").strip() for attr, col in CODE_ATTRS.items()},
        })
    return items


def save_items(items: list[dict], path: Path, today: str) -> tuple[int, int]:
    """기존 목록에 병합 저장. 오늘 보이지 않은 품목도 지우지 않는다. 반환: (전체 품목 수, 신규 품목 수)."""
    new = pd.DataFrame(items).drop_duplicates(KEY_COLS, keep="last").assign(first_seen=today, last_seen=today)
    old = (pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
           if path.exists() else pd.DataFrame(columns=COLS))
    first = old.set_index(KEY_COLS)["first_seen"].to_dict()
    keys = list(new[KEY_COLS].itertuples(index=False, name=None))
    new["first_seen"] = [first.get(k, today) for k in keys]
    merged = (pd.concat([old, new], ignore_index=True)
              .drop_duplicates(KEY_COLS, keep="last")
              .sort_values(["part_name", "grade"] + KEY_COLS)[COLS])
    atomic_to_csv(merged, path, index=False, encoding="utf-8-sig")
    return len(merged), sum(k not in first for k in keys)
