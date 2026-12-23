"""대시보드 '자산 최신화' 요청 + 아침 정기 갱신 확인 (price-alert 작업이 5분마다 실행)

- 시트 config 탭 B11(refresh_request)에 값이 있으면 토스 조회(toss_sheet) → 포트폴리오 계산(portfolio)을 돌리고 칸을 비워요.
- 화~토 한국시간 07:00 이후인데 오늘 07:00 이후 갱신(status 탭 updated_at)이 없으면 정기 갱신으로 한 번 돌려요.
요청이 없으면 시트를 한 번 읽고 바로 끝나요. 공개 저장소라 금액·보유 내역은 로그에 남기지 않아요.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

CELL = "config!B11"
UPD = "status!A1:AZ2"   # 헤더에서 updated_at 열을 찾아 읽음 (열 위치가 바뀌어도 동작)
FAIL = "config!B12"  # 아침 갱신 실패 알림을 보낸 날짜


def daily_due(s, base, portfolio):
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    if now.isoweekday() not in (2, 3, 4, 5, 6) or now.hour < 7:
        return False
    v = portfolio.get(s, base, UPD)
    row = dict(zip(v[0], v[1])) if len(v) > 1 else {}
    last = str(row.get("updated_at", "")).strip().lstrip("'")
    try:  # 시트가 날짜 일련번호(예: 46378.78)로 돌려준 경우
        from datetime import timedelta
        last = (datetime(1899, 12, 30) + timedelta(days=float(last))).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        pass
    ok = len(last) >= 16 and last[4] == "-"
    print(f"[정기 갱신 확인] 마지막 갱신 {last if ok else '읽을 수 없음'}")
    return (not ok) or last < now.strftime("%Y-%m-%d") + " 07:00"


def main():
    if not os.environ.get("GOOGLE_SA_JSON"):
        print("[최신화 요청] GOOGLE_SA_JSON 없음 — 건너뜀")
        return
    import portfolio
    s, base = portfolio.session()
    v = portfolio.get(s, base, CELL)
    req = (v[0][0] if v and v[0] else "").strip()
    if not req:
        if not daily_due(s, base, portfolio):
            print("[최신화 요청] 없음")
            return
        print("[정기 갱신] 오늘 아침 갱신 실행")
    else:
        print("[최신화 요청] 있음 — 토스 조회·계산 실행")
    try:
        import toss_sheet
        toss_sheet.main()
    except Exception as e:  # 토스가 실패해도 계산은 지난 토스 값으로 진행
        print("[경고] 토스 조회 실패:", type(e).__name__)
    try:
        portfolio.main()
    except Exception as e:
        today = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
        if req:
            portfolio.slack(f"⚠️ 포트폴리오 갱신 실패 (대시보드 요청): {str(e)[:300]}")
        else:  # 아침 갱신은 5분마다 다시 시도하므로 실패 알림은 하루 한 번만
            f = portfolio.get(s, base, FAIL)
            if (f[0][0] if f and f[0] else "").lstrip("'") != today:
                portfolio.slack(f"⚠️ 포트폴리오 아침 갱신 실패 (5분마다 다시 시도해요): {str(e)[:300]}")
                portfolio.put(s, base, FAIL, [["'" + today]])
        raise
    finally:
        # 같은 요청을 반복 실행하지 않도록 비움 (실패해도 비우고, 실패 알림은 슬랙으로 감)
        if req:
            portfolio.put(s, base, CELL, [[""]])


if __name__ == "__main__":
    main()
