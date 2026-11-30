"""
[파일 정의서]
- 파일명: run_auto.py
- 역할: 실행 (스마트 자동 오케스트레이터 — .bat 하나로 일/주/월 작업 자동 판단)
- 동작(상태 기반 — 고정날짜 아님, 주말·공휴일 누락에 강함):
    1. 매 실행: 일일 갱신(미트박스·한우). 단 '전체 갱신'이 도래했으면 그걸로 대체.
    2. 전체 갱신(--full): 마지막 실행 후 7일 이상 경과 시 (또는 월간 ML 직전).
    3. 월초 수입 갱신(--monthly): 이번 달에 아직 안 했으면 1회 — 전월 수입을
       KMTA→식약처 보완 경로로 수집. (--full이 돈 날은 식약처 포함이라 자동 충족 처리)
    4. 월간 ML·리포트: 이번 달에 아직 안 했고 28일 이후면 실행.
- 상태파일: data/.run_state/last_full.txt, last_ml.txt, last_import.txt (ISO 날짜)
- 실행: python src/run_auto.py   (--dry 면 판단만 출력, 실행 안 함)
"""
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
STATE = ROOT / "data" / ".run_state"
PY = sys.executable
DRY = "--dry" in sys.argv

FULL_INTERVAL_DAYS = 7     # 전체 갱신 주기
ML_DAY = 28                # 이 날짜 이후면 월간 ML 대상


def _read(m):
    p = STATE / m
    if not p.exists():
        return None
    try:
        return date.fromisoformat(p.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def _mark(m):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / m).write_text(date.today().isoformat(), encoding="utf-8")


def _days_since(d):
    return 99999 if d is None else (date.today() - d).days


def _ran_this_month(d):
    t = date.today()
    return d is not None and d.year == t.year and d.month == t.month


def _run(script, args, label):
    print(f"\n{'='*64}\n>>> {label}\n    실행: {script} {' '.join(args)}\n{'='*64}")
    if DRY:
        print("    [DRY] 실제 실행 생략")
        return 0
    proc = subprocess.Popen(
        [PY, str(SRC / script)] + args,
        cwd=str(ROOT),
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )
    # 자식 출력을 한 줄씩 받아 sys.stdout 으로 내보낸다 — 수동 실행이면 __main__ 에서 stdout 이 콘솔+파일 Tee 라
    # 콘솔에 보이는 동시에 logs/pipeline_manual.log 에도 남는다 (2026-11-30: 수동 실행 실패 단계가 추적 불가했던 문제)
    for line in proc.stdout:
        print(line, end="")
    proc.wait()
    sys.stdout.flush()
    return proc.returncode


SKIPPED_RC = 3   # run_daily_update: 다른 파이프라인이 잠금을 쥐고 있어 건너뜀 (실패 아님)


class _Tee:
    """콘솔과 로그 파일에 동시에 쓰는 stdout 대체물 (수동 실행 전용)."""

    def __init__(self, *streams):
        self._streams = streams

    def write(self, s):
        for st in self._streams:
            try:
                st.write(s)
            except Exception:
                pass
        return len(s)

    def flush(self):
        for st in self._streams:
            try:
                st.flush()
            except Exception:
                pass

    def isatty(self):
        return False


def _enable_manual_log():
    """콘솔(수동 실행)일 때만 logs/pipeline_manual.log 에 함께 기록. 스케줄 실행은 bat 이 pipeline_task.log 로 리다이렉트."""
    try:
        if not sys.stdout.isatty():
            return
        from datetime import datetime
        log_dir = ROOT / "logs"
        log_dir.mkdir(exist_ok=True)
        f = open(log_dir / "pipeline_manual.log", "a", encoding="utf-8")
        sys.stdout = _Tee(sys.stdout, f)
        sys.stderr = _Tee(sys.stderr, f)
        print(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} run_auto START (manual, {' '.join(sys.argv[1:]) or 'no args'}) =====")
    except Exception as e:  # 로그 파일 문제로 수동 실행이 막히면 안 됨
        print(f"[안내] 수동 실행 로그 파일을 열지 못해 콘솔에만 출력합니다: {e}")


def main():
    today = date.today()
    last_full = _read("last_full.txt")
    last_ml = _read("last_ml.txt")
    last_import = _read("last_import.txt")

    ml_due = today.day >= ML_DAY and not _ran_this_month(last_ml)
    full_due = _days_since(last_full) >= FULL_INTERVAL_DAYS or (ml_due and last_full != today)
    import_due = not _ran_this_month(last_import)   # 월 1회 — 새 달 첫 실행 시 전월 수입 수집

    print(f"\n[스마트 자동실행] {today.isoformat()} ({['월','화','수','목','금','토','일'][today.weekday()]})")
    print(f"  마지막 전체갱신: {last_full or '없음'} ({_days_since(last_full)}일 전)")
    print(f"  마지막 월간수입: {last_import or '없음'}")
    print(f"  마지막 월간ML  : {last_ml or '없음'}")
    print(f"  판단 → 전체갱신: {'예' if full_due else '아니오(일일만)'} / 월간수입: {'예' if import_due else '아니오'} / 월간ML: {'예' if ml_due else '아니오'}")

    failed = []   # 실패 단계 — 종료 코드로 노출해 작업 스케줄러 '마지막 실행 결과'에 드러나게 함
    skipped = []  # 다른 실행이 잠금을 쥐고 있어 건너뜀 (그쪽이 같은 일을 하므로 실패로 보지 않음)

    # 1) 일일 또는 전체
    if full_due:
        rc = _run("run_daily_update.py", ["--full"], "전체 갱신 (주기 도래 — 데이터+거시+예측+경보 전부)")
        if rc == 0 and not DRY:
            _mark("last_full.txt")
            _mark("last_import.txt")   # --full은 식약처 수입 포함 → 월간 수입도 충족
        elif rc == SKIPPED_RC:
            skipped.append("전체 갱신")
        elif rc != 0:
            failed.append("전체 갱신")
    else:
        rc = _run("run_daily_update.py", [], "일일 갱신 (미트박스·한우)")
        if rc == SKIPPED_RC:
            skipped.append("일일 갱신")
        elif rc != 0:
            failed.append("일일 갱신")

    # 1-2) 월초 수입 갱신 (--full이 안 돈 경우에만 — 전월 수입 KMTA→식약처 보완)
    if import_due and not full_due:
        rc = _run("run_daily_update.py", ["--monthly"], "월간 수입 갱신 (전월 — KMTA→식약처 보완)")
        if rc == 0 and not DRY:
            _mark("last_import.txt")
        elif rc == SKIPPED_RC:
            skipped.append("월간 수입 갱신")
        elif rc != 0:
            failed.append("월간 수입 갱신")

    # 2) 월간 ML·리포트
    if ml_due:
        rc = _run("run_ml.py", [], "월간 ML·시장리포트 (월말 — 예측/랭킹/리포트 갱신)")
        if rc == 0 and not DRY:
            _mark("last_ml.txt")
        elif rc != 0:
            failed.append("월간 ML")

    print(f"\n{'='*64}\n[완료] 스마트 자동실행 종료. 상세는 위 로그·현황판 참고.")
    if skipped:
        print(f"[안내] 건너뜀: {', '.join(skipped)} — 다른 파이프라인 실행(수동/스케줄)이 같은 작업을 수행 중이었습니다 (실패 아님)")
    if failed:
        print(f"[!] 실패 포함: {', '.join(failed)} — 위 로그의 [FAIL] 항목 확인 (종료 코드 1)")
    print("=" * 64)
    return 1 if failed else 0


if __name__ == "__main__":
    _enable_manual_log()
    _rc = main()
    from datetime import datetime as _dt
    print(f"===== {_dt.now():%Y-%m-%d %H:%M:%S} run_auto END (exit {_rc}) =====")
    sys.stdout.flush()
    sys.exit(_rc)
