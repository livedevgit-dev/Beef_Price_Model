# [파일 정의서]
# - 파일명: crawl_imp_price_meatbox.py
# - 역할: 수집
# - 대상: 수입육
# - 데이터 소스: 미트박스
# - 주요 기능: StaleElement 에러를 방지하며 일일 B2B 도매가를 수집하는 로직
# - 데이터 보호 (2026-10-30, 당일 전용·백필 불가 데이터이므로):
#   1. 기존 마스터를 읽지 못하면 중단 (예전엔 빈 표로 대체 후 전체 이력을 오늘분으로 덮어쓸 수 있었음)
#   2. 저장 전 git 밖 날짜별 백업(BEEF_BACKUP_DIR, 기본 <프로젝트 상위>/Beef_Price_Model_backups/meatbox), 원자적 쓰기
#   3. 페이지 이동 후 표 내용이 실제로 바뀔 때까지 대기 (이전 페이지 재수집 → 부분 수집 12일 발생했던 문제)
#   4. 오늘 수집 건수가 최근 10일 중앙값의 75% 미만이면 실패 처리, 같은 날 재실행이 더 적게 수집하면 기존 유지
#   5. 등급(프라임/초이스 등) 컬럼 저장 — 같은 품목의 등급별 가격이 평균되어 진동하던 문제 대응
#   6. 품목별 시세번호도 별도 파일(meatbox_item_ids.csv)에 저장 — 놓친 날 복구용. 실패해도 시세 수집에는 영향 없음

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException, StaleElementReferenceException
import pandas as pd
import time
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from io import StringIO

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import DATA_PROCESSED, MEATBOX_ITEM_IDS_CSV, PROJECT_ROOT
from utils.selenium_chrome import build_chrome_driver
from utils.io_safe import atomic_to_csv

URL = "https://www.meatbox.co.kr/fo/sise/siseListPage.do"


_CLICK_CLOSE_IN_OVERLAY_JS = """
// "닫기"는 페이지 곳곳에 있을 수 있어, 큰 fixed/absolute 레이어(모달) 안의 것만 클릭
function meatboxClickCloseInOverlay() {
    var xpath = "//*[self::button or self::a][normalize-space()='닫기']";
    var result = document.evaluate(xpath, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
    for (var i = 0; i < result.snapshotLength; i++) {
        var el = result.snapshotItem(i);
        var cs = window.getComputedStyle(el);
        if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.05) continue;
        var r = el.getBoundingClientRect();
        if (r.width < 2 || r.height < 2) continue;
        var p = el.parentElement, depth = 0;
        while (p && depth < 14) {
            var pcs = window.getComputedStyle(p);
            var pr = p.getBoundingClientRect();
            if ((pcs.position === 'fixed' || pcs.position === 'absolute') &&
                pr.width > 260 && pr.height > 120) {
                el.click();
                return true;
            }
            p = p.parentElement;
            depth++;
        }
    }
    return false;
}
return meatboxClickCloseInOverlay();
"""

_BCLOSE_IN_POPUP_JS = """
if (!window.jQuery) return false;
var $hosts = jQuery('.popup_of:visible, .mypop:visible, .notice_pop:visible, .grade_pop:visible')
    .filter(function () { return jQuery(this).outerWidth() > 200; });
if (!$hosts.length) return false;
var $btn = $hosts.find('.b-close:visible').first();
if ($btn.length) { $btn.trigger('click'); return true; }
return false;
"""

def dismiss_meatbox_overlays(driver, rounds: int = 3, send_escape: bool = True) -> None:
    """
    광고·프로모션(Braze 인앱), dim 레이어, bPopup 계열이 시세 테이블을 가리는 경우 제거/닫기.

    .b-close는 팝업 박스(.popup_of 등) 안에서만 클릭한다. 전역 .b-close 클릭은 시세 UI를 망가뜨릴 수 있음.
    send_escape=False이면 ESC 미전송(페이지 넘긴 뒤 반복 호출 시 포커스·UI 간섭 방지).
    """
    close_selectors = (
        "#btnCloseJoinBanner",
        "button.banner_close",
        ".banner_close:not(script)",
        ".search_area .search_con .search_bottom .close",
        ".grade_confirm",
    )
    strip_overlay_js = """
        document.querySelectorAll(
            '.ab-iam-root, .ab-iam-root-v3, iframe[src*="braze"], iframe[src*="appboy"]'
        ).forEach(function(el) { el.remove(); });
        document.body.classList.remove('ab-pause-scrolling');
        document.documentElement.classList.remove('ab-pause-scrolling');
        document.querySelectorAll('.dim-layer').forEach(function(el) { el.remove(); });
    """
    for _ in range(rounds):
        try:
            driver.execute_script(strip_overlay_js)
        except Exception:
            pass
        for sel in close_selectors:
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    if el.is_displayed():
                        driver.execute_script("arguments[0].click();", el)
            except Exception:
                continue
        try:
            driver.execute_script(_BCLOSE_IN_POPUP_JS)
        except Exception:
            pass
        try:
            driver.execute_script(_CLICK_CLOSE_IN_OVERLAY_JS)
        except Exception:
            pass
        if send_escape:
            try:
                ActionChains(driver).send_keys(Keys.ESCAPE).perform()
            except Exception:
                pass
        time.sleep(0.25)


MIN_EXPECTED_PAGES = 20
# 오늘 수집 건수가 최근 N일(실수집일) 중앙값의 이 비율 미만이면 부분 수집으로 보고 실패 처리
MIN_ROWS_RATIO = 0.75
RECENT_DAYS_FOR_RATIO = 10
REAL_COLLECTION_START = "2026-01-23"   # 이전 구간은 주말 포함 일괄 백필이라 건수 비교에서 제외
# git 밖 날짜별 백업 (최근 BACKUP_KEEP_DAYS 개 유지)
BACKUP_DIR = Path(os.environ.get("BEEF_BACKUP_DIR", str(PROJECT_ROOT.parent / "Beef_Price_Model_backups"))) / "meatbox"
BACKUP_KEEP_DAYS = 60
# 페이지 이동 후 표 내용 변경 대기(초)
PAGE_CHANGE_TIMEOUT_SEC = 15
# 목록이 실제로 짧아진 날(페이지네이션상 마지막 페이지 도달)은 이 페이지 수 이상이면 정상 처리
# (2026-10-12: 평소 21~24페이지 → 사이트 목록 19페이지로 축소되어 정상 수집이 실패 처리됨)
MIN_PAGES_AT_LIST_END = 10
# 20페이지 미만 구간에서만: 테이블 파싱 실패·다음페이지 미탐지 시 최대 대기(초)
STALL_MAX_SEC = 30
POLL_INTERVAL_SEC = 1.0


def _is_last_page(driver, current_page: int) -> bool:
    """페이지네이션에 현재보다 큰 번호나 '>' 링크가 없으면 목록의 실제 마지막 페이지."""
    for a in driver.find_elements(By.XPATH, "//a"):
        try:
            t = a.text.strip()
        except StaleElementReferenceException:
            continue
        if t == ">" or (t.isdigit() and len(t) <= 3 and int(t) > current_page):
            return False
    return True


def _table_signature(driver):
    """현재 시세 표의 앞부분 텍스트 — 페이지 이동이 실제로 반영됐는지 비교하는 용도.
    문서 첫 tbody 는 빈 보조 표(5행)라 고정값이므로, 행이 가장 많은 tbody(시세 표)를 기준으로 한다.
    (클릭 후 표 교체까지 1~3초 걸려, 고정 대기만으로는 이전 페이지를 다시 읽는 경우가 있었음)"""
    try:
        bodies = [tb.find_elements(By.CSS_SELECTOR, "tr") for tb in driver.find_elements(By.CSS_SELECTOR, "tbody")]
        rows = max(bodies, key=len) if bodies else []
        return "|".join(r.text for r in rows[:3]) if rows else None
    except StaleElementReferenceException:
        return None


def _wait_table_changed(driver, prev_sig, timeout=PAGE_CHANGE_TIMEOUT_SEC) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sig = _table_signature(driver)
        if sig and sig != prev_sig:
            return True
        time.sleep(0.3)
    return False


def _pick_column(df, keyword):
    """헤더 이름으로 열 선택 (사이트 열 순서가 바뀌어도 엉뚱한 열을 읽지 않도록)."""
    for c in df.columns:
        if keyword in str(c):
            return c
    raise KeyError(f"시세 표에서 '{keyword}' 열을 찾을 수 없습니다: {list(df.columns)}")


def _backup_master(master_file: Path, today_date: str):
    """git 밖 폴더에 날짜별 사본 저장, 오래된 사본 정리."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"master_price_data_{today_date}.csv"
    if not dest.exists():
        shutil.copy2(str(master_file), str(dest))
    for f in sorted(BACKUP_DIR.glob("master_price_data_*.csv"))[:-BACKUP_KEEP_DAYS]:
        try:
            f.unlink()
        except OSError:
            pass
    return dest


def _save_item_ids(pages: list[str], today_date: str) -> None:
    """수집한 화면에서 품목별 시세번호를 저장. 부가 기능이므로 어떤 오류도 시세 수집으로 번지지 않게 한다."""
    try:
        from utils.meatbox_items import extract_items, save_items
        items = [it for page in pages for it in extract_items(page)]
        if not items:
            print("[경고] 시세번호를 찾지 못해 품목 번호 저장을 건너뜁니다 (시세 수집은 계속).", flush=True)
            return
        total, added = save_items(items, MEATBOX_ITEM_IDS_CSV, today_date)
        print(f"[품목 번호] 저장 완료 (전체 {total}개, 신규 {added}개)", flush=True)
    except Exception as e:
        print(f"[경고] 품목 번호 저장 실패, 시세 수집은 계속합니다: {type(e).__name__}: {e}", flush=True)


def _parse_meatbox_tables_from_html(html: str):
    """미트박스 시세 테이블 후보만 추출. 없으면 None."""
    try:
        dfs = pd.read_html(StringIO(html))
    except Exception:
        return None
    cols_join = lambda df: " ".join([str(c) for c in df.columns])
    candidates = [
        df for df in dfs
        if len(df) > 1 and ("품목" in cols_join(df) or "보관" in cols_join(df))
    ]
    if not candidates:
        return None
    return max(candidates, key=len)


def get_price_data(min_expected_pages: int = MIN_EXPECTED_PAGES) -> bool:
    master_file = DATA_PROCESSED / "master_price_data.csv"

    today_date = datetime.now().strftime("%Y-%m-%d")
    target_cols = ['date', 'part_name', 'country', 'wholesale_price', 'brand', 'grade']

    print("="*60)
    print("[시스템] 미트박스 시세 수집")
    print("="*60)

    # 1. 기존 마스터 로드 — 읽기 실패 시 덮어쓰지 않고 중단 (당일 전용 데이터라 이력 유실은 복구 불가)
    today_existing = 0
    if master_file.exists():
        try:
            df_master = pd.read_csv(str(master_file), encoding="utf-8-sig")
        except Exception as e:
            print(f"[오류] 기존 마스터 파일을 읽지 못해 중단합니다 (덮어쓰기 방지): {e}")
            return False
        for col in target_cols:
            if col not in df_master.columns:
                df_master[col] = '-' if col == 'brand' else pd.NA
        df_master = df_master[target_cols]
        cond_empty = df_master['part_name'].isna() | (df_master['part_name'] == '')
        cond_today = df_master['date'] == today_date
        today_existing = int(cond_today.sum())
        df_master = df_master[~(cond_empty | cond_today)]
        print(f"[파일 정리] 기존 파일 로드 (오늘 제외 {len(df_master)}행, 오늘 기존 {today_existing}행)")
    else:
        df_master = pd.DataFrame(columns=target_cols)

    # 2. 크롤링
    chrome_options = Options()
    chrome_options.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--start-maximized")
    chrome_options.add_argument("--log-level=3")
    # document.complete 대기로 멈춤 방지(분석·추적 스크립트가 끝나지 않는 사이트 대응)
    try:
        chrome_options.page_load_strategy = "eager"
    except Exception:
        pass

    driver = build_chrome_driver(chrome_options)
    driver.set_page_load_timeout(120)
    driver.maximize_window()
    # implicit 대기는 find_elements에도 적용되어, 없는 배너·닫기 셀렉터마다 최대 N초씩 묶임 → 0으로 두고 명시 대기만 사용
    driver.implicitly_wait(0)

    print("[시스템] 미트박스 시세 페이지 로딩...", flush=True)
    try:
        driver.get(URL)
    except TimeoutException:
        print("[경고] page load 타임아웃, 현재 DOM으로 계속합니다.", flush=True)
    time.sleep(1.5)
    print("[시스템] 광고·레이어 정리 중...", flush=True)
    dismiss_meatbox_overlays(driver, rounds=3, send_escape=True)
    print("[시스템] 수집 루프 시작", flush=True)

    raw_dfs = []
    raw_pages = []   # 품목 번호 추출용 화면 원문
    current_page = 1
    crawled_pages = 0
    reached_list_end = False

    try:
        wait = WebDriverWait(driver, 20)

        while True:
            # 20페이지 미만일 때만: 30초까지 테이블·다음페이지 미준비 상태를 허용하고 재시도
            under_min_pages = current_page < min_expected_pages
            stall_deadline = time.monotonic() + STALL_MAX_SEC if under_min_pages else time.monotonic() + 3.0

            # 초기 진입 후에는 ESC·과한 닫기 클릭을 줄여 시세 테이블·페이지네이션 유지
            dismiss_meatbox_overlays(driver, rounds=1, send_escape=False)

            target_df = None
            print(f"[수집] {current_page}페이지... ", end="", flush=True)
            crawled_pages = current_page

            while time.monotonic() < stall_deadline:
                try:
                    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "tbody tr")))
                except TimeoutException:
                    if not under_min_pages:
                        break
                    time.sleep(POLL_INTERVAL_SEC)
                    dismiss_meatbox_overlays(driver, rounds=1, send_escape=False)
                    continue

                time.sleep(1)
                html = driver.page_source
                target_df = _parse_meatbox_tables_from_html(html)
                if target_df is not None:
                    break
                if not under_min_pages:
                    break
                time.sleep(POLL_INTERVAL_SEC)
                dismiss_meatbox_overlays(driver, rounds=1, send_escape=False)

            if target_df is not None:
                raw_dfs.append(target_df)
                raw_pages.append(html)
                print(f"OK ({len(target_df)}건)", flush=True)
            else:
                if under_min_pages:
                    print(f"Skip (시세 테이블 미확인, 최대 {STALL_MAX_SEC}초 대기)", flush=True)
                else:
                    print("Skip", flush=True)

            time.sleep(1.5)
            next_page = current_page + 1
            moved = False
            nav_deadline = time.monotonic() + STALL_MAX_SEC if under_min_pages else time.monotonic() + 5.0

            while time.monotonic() < nav_deadline:
                for attempt in range(3):
                    target_btn = None
                    try:
                        target_btn = driver.find_element(By.XPATH, f"//a[normalize-space()='{next_page}']")
                    except Exception:
                        try:
                            target_btn = driver.find_element(By.XPATH, "//a[contains(@class, 'next')]")
                        except Exception:
                            target_btn = None

                    if target_btn:
                        try:
                            prev_sig = _table_signature(driver)
                            driver.execute_script("arguments[0].click();", target_btn)
                            # 클릭 직후 이전 페이지 표를 다시 읽지 않도록 내용이 바뀔 때까지 대기
                            if _wait_table_changed(driver, prev_sig):
                                moved = True
                                break
                            print("(이동 확인 실패, 재시도) ", end="", flush=True)
                        except StaleElementReferenceException:
                            time.sleep(1)
                            continue
                    time.sleep(1)

                if moved:
                    break
                if not under_min_pages:
                    break
                time.sleep(POLL_INTERVAL_SEC)
                dismiss_meatbox_overlays(driver, rounds=1, send_escape=False)

            if moved:
                current_page += 1
            else:
                reached_list_end = _is_last_page(driver, current_page)
                break

    except Exception as e:
        print(f"\n[에러] 크롤링 중단: {e}")
    finally:
        driver.quit()

    _save_item_ids(raw_pages, today_date)

    if crawled_pages < min_expected_pages and reached_list_end and crawled_pages >= MIN_PAGES_AT_LIST_END:
        print(
            f"\n[안내] 목록 마지막 페이지({crawled_pages})까지 수집 — 기대치({min_expected_pages}) 미만이지만 "
            "사이트 목록이 짧아진 것으로 보고 정상 처리합니다.",
            flush=True,
        )
    elif crawled_pages < min_expected_pages:
        print(
            f"\n[오류] 페이지 수집 부족: {crawled_pages}페이지 "
            f"(최소 기대 {min_expected_pages}페이지)",
            flush=True,
        )
        print("[오류] 이번 실행을 실패로 처리합니다.", flush=True)
        return False

    # 3. 데이터 저장
    if raw_dfs:
        full_df = pd.concat(raw_dfs, ignore_index=True)
        try:
            clean_df = pd.DataFrame({
                '품목명': full_df[_pick_column(full_df, '품목')],
                '등급': full_df[_pick_column(full_df, '등급')],
                '보관': full_df[_pick_column(full_df, '보관')],
                '도매시세_raw': full_df[_pick_column(full_df, '도매시세')],
            })
            clean_df['품목명'] = clean_df['품목명'].astype(str).str.replace('관심상품 등록하기', '', regex=False).str.strip()
            clean_df = clean_df[clean_df['보관'].astype(str).str.contains("냉동")]
            clean_df['원산지'] = clean_df['품목명'].apply(lambda x: '미국' if '미국' in str(x) else ('호주' if '호주' in str(x) else '기타'))
            clean_df = clean_df[clean_df['원산지'] != '기타']
            
            def extract_price(text):
                digits = re.sub(r'[^0-9]', '', str(text).split('원')[0])
                return int(digits) if digits else 0
            
            clean_df['도매시세'] = clean_df['도매시세_raw'].apply(extract_price)
            clean_df = clean_df[clean_df['도매시세'] > 0].reset_index(drop=True)

            final_df = pd.DataFrame({
                'date': [today_date] * len(clean_df),
                'part_name': clean_df['품목명'].tolist(),
                'country': clean_df['원산지'].tolist(),
                'wholesale_price': clean_df['도매시세'].tolist(),
                'brand': ['-'] * len(clean_df),
                'grade': clean_df['등급'].astype(str).str.strip().tolist(),
            })
            # 날짜·품목·시세 등 모든 컬럼이 동일한 행은 한 건만 유지 (다중 페이지·재시도로 인한 완전 중복 제거)
            _n_final = len(final_df)
            final_df = final_df.drop_duplicates(keep="first").reset_index(drop=True)
            if len(final_df) < _n_final:
                print(
                    f"[파일 정리] 금일 수집분 내 완전 동일 행 {_n_final - len(final_df)}건 제거",
                    flush=True,
                )

            # 부분 수집 검증: 최근 실수집일 건수 중앙값 대비
            hist = df_master[df_master['date'] >= REAL_COLLECTION_START].groupby('date').size()
            recent = hist.sort_index().tail(RECENT_DAYS_FOR_RATIO)
            if len(recent) >= 5:
                floor = recent.median() * MIN_ROWS_RATIO
                if len(final_df) < floor:
                    print(f"[오류] 오늘 수집 {len(final_df)}건 < 최근 {len(recent)}일 중앙값 {recent.median():.0f}건의 "
                          f"{MIN_ROWS_RATIO:.0%} ({floor:.0f}건) — 부분 수집으로 보고 저장하지 않습니다.", flush=True)
                    return False
            if today_existing > len(final_df):
                print(f"[안내] 오늘 이미 저장된 {today_existing}건이 이번 수집({len(final_df)}건)보다 많아 기존 데이터를 유지합니다.",
                      flush=True)
                return True

            new_master_df = pd.concat([df_master, final_df], ignore_index=True).sort_values(
                by=["date", "country", "part_name"]
            )
            _n_master = len(new_master_df)
            new_master_df = new_master_df.drop_duplicates(keep="first").reset_index(drop=True)
            if len(new_master_df) < _n_master:
                print(
                    f"[파일 정리] 마스터 병합 후 완전 동일 행 {_n_master - len(new_master_df)}건 제거 "
                    f"(잔여 {len(new_master_df)}행)",
                    flush=True,
                )
            if master_file.exists():
                print(f"[백업] {_backup_master(master_file, today_date)}", flush=True)
            atomic_to_csv(new_master_df, master_file, index=False, encoding="utf-8-sig")

            print(f"\n[성공] 데이터 저장 완료! (오늘 수집: {len(final_df)}건)")
            return True

        except Exception as e:
            print(f"[오류] 데이터 저장 실패: {e}")
            return False

    print("\n[오류] 수집된 원본 데이터가 없어 저장을 건너뜁니다.")
    return False

if __name__ == "__main__":
    ok = get_price_data()
    raise SystemExit(0 if ok else 1)