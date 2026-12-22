"""대시보드 '자산 최신화' 요청 확인 (price-alert 작업이 5분마다 실행)

시트 config 탭 B11(refresh_request)에 값이 있으면 토스 조회(toss_sheet) → 포트폴리오 계산(portfolio)을 돌리고 칸을 비워요.
요청이 없으면 시트를 한 번 읽고 바로 끝나요. 공개 저장소라 금액·보유 내역은 로그에 남기지 않아요.
"""
import os

CELL = "config!B11"


def main():
    if not os.environ.get("GOOGLE_SA_JSON"):
        print("[최신화 요청] GOOGLE_SA_JSON 없음 — 건너뜀")
        return
    import portfolio
    s, base = portfolio.session()
    v = portfolio.get(s, base, CELL)
    req = (v[0][0] if v and v[0] else "").strip()
    if not req:
        print("[최신화 요청] 없음")
        return
    print("[최신화 요청] 있음 — 토스 조회·계산 실행")
    try:
        import toss_sheet
        toss_sheet.main()
    except Exception as e:  # 토스가 실패해도 계산은 지난 토스 값으로 진행
        print("[경고] 토스 조회 실패:", type(e).__name__)
    try:
        portfolio.main()
    except Exception as e:
        portfolio.slack(f"⚠️ 포트폴리오 갱신 실패 (대시보드 요청): {str(e)[:300]}")
        raise
    finally:
        # 같은 요청을 반복 실행하지 않도록 비움 (실패해도 비우고, 실패 알림은 슬랙으로 감)
        portfolio.put(s, base, CELL, [[""]])


if __name__ == "__main__":
    main()
