"""QQQ·TQQQ 포트폴리오 계산 → 구글 시트 기록 → 슬랙 알림 (조회·계산만, 주문 없음)

toss_sheet.py 다음에 실행해요. 시트의 config·plan·ledger·toss·watchlist 탭을 읽어 pf.py로 계산하고,
holdings·signals·status·market 탭을 갱신해요. 알림은 같은 종가(date)에 대해 한 번만 보내요.

필요한 환경변수: GOOGLE_SA_JSON, SHEET_ID, SLACK_WEBHOOK_URL
공개 저장소라 Actions 로그에 금액·보유 내역을 찍지 않아요.
"""
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

KST = ZoneInfo("Asia/Seoul")
DASH = "https://claude.ai/artifact/MTeeTeR4rURZheDH7B2p9X"
READ = {"config": "config!A1:C50", "plan": "plan!A1:G100", "ledger": "ledger!A1:G5000",
        "toss": "toss!A1:I500", "watchlist": "watchlist!A1:C200", "realized": "realized!A1:K2000"}


def session():
    cred = service_account.Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SA_JSON"]), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return AuthorizedSession(cred), f"https://sheets.googleapis.com/v4/spreadsheets/{os.environ['SHEET_ID'].strip()}"


def get(s, base, rng):
    r = s.get(f"{base}/values/{rng}", timeout=30)
    r.raise_for_status()
    return r.json().get("values") or []


def put(s, base, rng, values):
    r = s.put(f"{base}/values/{rng}", params={"valueInputOption": "USER_ENTERED"}, json={"values": values}, timeout=60)
    r.raise_for_status()


def clear(s, base, rng):
    s.post(f"{base}/values/{rng}:clear", timeout=30).raise_for_status()


def slack(text):
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print("[SLACK 미설정] 알림 1건 건너뜀")
        return False
    r = requests.post(url, json={"text": text}, timeout=15)
    if r.status_code != 200:
        print("슬랙 전송 실패:", r.status_code)
        return False
    return True


def fear_greed():
    """CNN 공포·탐욕 지수(0~100). 비공식 경로라 실패하면 None"""
    try:
        r = requests.get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata", timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
            "Accept": "application/json", "Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"})
        r.raise_for_status()
        d = r.json()["fear_and_greed"]
        return [round(float(d["score"])), round(float(d["previous_1_week"])), "'" + str(d["timestamp"])[:10]]
    except Exception as e:
        print("[경고] 공포·탐욕 지수 조회 실패:", type(e).__name__, getattr(getattr(e, "response", None), "status_code", ""))
        return None


def usd(v):
    return f"${float(v):,.0f}"


def won(v):
    return f"{float(v):,.0f}원"


def signal_lines(sig):
    out = []
    for r in sig:
        t, memo, price, dd, tier, sug, fc, fs = r[0], r[1], r[2], r[4], r[9], r[11], r[14], r[15]
        out.append(f"• *{memo} {t}* {tier}차 신호 · 고점 대비 {dd}% · 현재가 ${price}")
        if not sug:
            out.append("   → 개별 종목 상한(30%)이라 이번엔 보류")
        else:
            how = []
            if fc:
                how.append(f"토스 달러 현금 {usd(fc)} 사용")
            if fs:
                how.append(f"SGOV {usd(fs)}어치 매도")
            out.append(f"   → 약 {usd(sug)} 매수 검토 — " + " + ".join(how))
    return out


def main():
    now = datetime.now(KST)
    s, base = session()
    with tempfile.TemporaryDirectory() as tmp:
        ind, outd = os.path.join(tmp, "in"), os.path.join(tmp, "out")
        os.makedirs(ind)
        for k, rng in READ.items():
            try:
                v = get(s, base, rng)
            except Exception:  # realized 탭이 아직 없을 때 등
                v = []
            json.dump(v, open(os.path.join(ind, f"{k}.json"), "w"), ensure_ascii=False)
        mk = get(s, base, "market!A1:A5000")
        open(os.path.join(ind, "market_last.txt"), "w").write(mk[-1][0].lstrip("'") if len(mk) > 1 else "")
        prev = get(s, base, "status!A1:AP2")
        ph = prev[0] if prev else []
        pv = dict(zip(ph, prev[1])) if len(prev) > 1 else {}

        p = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "pf.py"), ind, outd],
                           capture_output=True, text=True)
        if p.returncode != 0:  # 오류 메시지 마지막 줄만 (금액이 섞이지 않게)
            raise RuntimeError("계산 실패: " + (p.stderr.strip().splitlines() or ["알 수 없음"])[-1][:300])
        load = lambda n: json.load(open(os.path.join(outd, n), encoding="utf-8"))
        market, holdings, status, sig, al = load("market.json"), load("holdings.json"), load("status.json"), load("signals.json"), load("alerts.json")

    st = al["status"]
    D = st["date"]
    imm_done = pv.get("alerted_for", "").lstrip("'") == D
    wk_done = pv.get("weekly_for", "").lstrip("'") == D
    sat = now.isoweekday() == 6 and (datetime.fromisoformat(D).isoweekday() == 5 or now.hour >= 8)

    msgs = []
    if not imm_done:
        if al["trend_changed"]:
            head = "📉 *추세 이탈*" if st["trend_state"] == 0 else "📈 *추세 회복*"
            msgs.append("\n".join([f"{head} ({D} 종가)",
                                   f"QQQ ${st['qqq']} · 200일선 ${st['ma200']} ({st['gap_pct']:+}%)",
                                   *[a for a in al["actions"] if a.startswith("추세")]]))
        if al["new_signals"]:
            msgs.append("\n".join([f"🛒 *관심 종목 매수 신호* ({D} 종가)", *signal_lines(al["new_signals"]),
                                   f"대기 자금: 달러 현금 {usd(st['usd_cash'])} · SGOV {usd(st['sgov_usd'])}"]))
        vx = [a for a in al["actions"] if a.startswith("시장 폭락 신호")]
        if vx:
            msgs.append("🚨 *VIX 급등*\n" + vx[0])
    if st.get("rebal_flag") == 1 and str(pv.get("rebal_flag", "")) != "1":  # 목표에서 벗어난 첫날만
        rb = [a for a in al["actions"] if a.startswith("리밸런싱")]
        msgs.append("⚖️ *리밸런싱 필요*\n" + (rb[0] if rb else "") + f"\n<{DASH}|대시보드 열기>")
    if sat and not wk_done:
        on = [r for r in sig[1:] if r[9] in (1, 2)]
        nxt = f"${st['exit_below']} 아래로 마감하면 이탈" if st["trend_state"] == 1 else f"${st['reenter_above']} 위로 마감하면 회복"
        lines = [f"📋 *주간 포트폴리오 요약* ({D} 종가)",
                 f"추세: {st['trend']} · 200일선 대비 {st['gap_pct']:+}% · 다음 기준: QQQ {nxt}",
                 f"총 평가액 {won(st['total_krw'])} ({st['pl_pct']:+}%)",
                 f"지수 안 TQQQ {st['tqqq_in_index_pct']}% (목표 {st['tqqq_target_pct']}%) · 개별 종목 {st['stock_pct']}% (상한 30%)",
                 f"대기 자금: 달러 현금 {usd(st['usd_cash'])} · SGOV {usd(st['sgov_usd'])} · 원화 {won(st['krw_cash'])} (현금성 {st['cash_pct']}%)"]
        if on:
            lines.append("신호 상태: " + ", ".join(f"{r[1] or r[0]} {r[9]}차" for r in on))
        bad = [r[0] for r in sig[1:] if r[13] == "찾을 수 없는 종목"]
        if bad:
            lines.append("watchlist 종목코드 확인 필요: " + ", ".join(bad))
        if st["source"].startswith("추정") and any(len(r) > 1 for r in get(s, base, "toss!A2:B3")):
            lines.append("⚠️ 토스 연동이 끊겼어요. GitHub price-alert 저장소의 toss-sheet 실행 기록을 확인해 주세요")
        if isinstance(st["days_since_signal"], int) and st["days_since_signal"] >= 180:
            lines.append("관심 종목 매수 신호가 6개월째 없어요. 대기 자금을 계속 둘지 검토해 보세요")
        if now.month == 12:
            lines.append(f"올해 실현 이익: 해외 {won(st['realized_ytd_krw'])} (토스 앱 기준 ${st.get('realized_usd_avg') or 0:,.2f}, 공제 한도까지 {won(st['tax_room_krw'])}) · 국내 {won(st['realized_kr_krw'])}")
        lines.append(f"할 일: {st['actions']}")
        lines.append(f"<{DASH}|대시보드 열기>")
        msgs.append("\n".join(lines))

    sent = all(slack(m) for m in msgs) if msgs else True

    # 시트 기록
    if market:
        for i in range(0, len(market), 200):
            r = s.post(f"{base}/values/market!A1:append", params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
                       json={"values": market[i:i + 200]}, timeout=60)
            r.raise_for_status()
    clear(s, base, "holdings!A1:K200")
    put(s, base, "holdings!A1", holdings)
    clear(s, base, "signals!A1:P200")
    put(s, base, "signals!A1", sig)
    head, row = status[0] + ["updated_at", "alerted_for", "weekly_for", "fear_score", "fear_week", "fear_date"], status[1]
    row = row + ["'" + now.strftime("%Y-%m-%d %H:%M"),   # 글자로 저장 (날짜 서식으로 바뀌지 않게)
                 "'" + D if (imm_done or sent) else pv.get("alerted_for", ""),
                 "'" + D if (wk_done or (sat and sent)) else pv.get("weekly_for", "")]
    row = row + (fear_greed() or [pv.get("fear_score", ""), pv.get("fear_week", ""),  # 실패하면 지난 값과 그 날짜 유지
                                  "'" + pv["fear_date"].lstrip("'") if pv.get("fear_date") else ""])
    put(s, base, "status!A1:AP2", [head, row])
    print(f"[완료] {now:%Y-%m-%d %H:%M} KST · 기준 종가 {D} · 알림 {len(msgs)}건{'' if sent else ' (전송 실패 있음)'}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        slack(f"⚠️ 포트폴리오 갱신 실패: {str(e)[:300]}")
        raise
