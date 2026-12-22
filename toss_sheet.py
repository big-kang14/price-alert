"""토스증권 보유 종목을 구글 시트 toss 탭에 기록 (조회만, 주문 없음)

필요한 환경변수: TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, GATE_PROXY(Fixie 고정 IP),
GOOGLE_SA_JSON(서비스 계정 키 JSON 전체), SHEET_ID
"""
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

from price_alert import num, toss_call, toss_token

TAB = "toss"
HEAD = ["date", "symbol", "name", "currency", "quantity", "value", "purchase", "avg_price", "fetched_at"]


def holdings():
    tok = toss_token()
    accs = toss_call("GET", "/api/v1/accounts", tok)["result"] or []
    if not accs:
        raise RuntimeError("토스 계좌가 없습니다")
    acc = next((a for a in accs if a.get("accountType") == "BROKERAGE"), accs[0])["accountSeq"]
    res = toss_call("GET", "/api/v1/holdings", tok, acc)["result"]
    out = []
    for it in res.get("items") or []:
        mv = it.get("marketValue") or {}
        q = num(it.get("quantity") or 0)
        buy = num(mv.get("purchaseAmount") or 0)
        out.append({"symbol": it["symbol"], "name": it.get("name") or it["symbol"],
                    "currency": it.get("currency") or "KRW", "quantity": q,
                    "value": num(mv.get("amount") or 0), "purchase": buy,
                    "avg_price": round(buy / q, 4) if q else 0})
    return out, tok, acc


def cash(tok, acc):
    """매수 가능 현금 (원화·달러). 실패한 통화는 건너뜀"""
    out = {}
    for c in ("KRW", "USD"):
        try:
            r = toss_call("GET", "/api/v1/buying-power", tok, acc, params={"currency": c})
            out[c] = num((r.get("result") or r).get("cashBuyingPower") or 0)
        except RuntimeError as e:
            print(f"[경고] 현금({c}) 조회 실패: {e}")
    return out


def main():
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    items, tok, acc = holdings()
    d, ts = "'" + now.strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d %H:%M")
    rows = [HEAD] + [[d, i["symbol"], i["name"], i["currency"], i["quantity"],
                      i["value"], i["purchase"], i["avg_price"], ts] for i in items]
    for c, v in cash(tok, acc).items():  # 현금은 symbol CASH, 수량 1, 평가액=매입금액=잔액
        rows.append([d, "CASH", f"현금({c})", c, 1, v, v, v, ts])
    if len(rows) == 1:  # 보유 종목이 없어도 조회 시각은 남김
        rows.append(["'" + now.strftime("%Y-%m-%d"), "", "", "", 0, 0, 0, 0, now.strftime("%Y-%m-%d %H:%M")])
    cred = service_account.Credentials.from_service_account_info(
        json.loads(os.environ["GOOGLE_SA_JSON"]), scopes=["https://www.googleapis.com/auth/spreadsheets"])
    s = AuthorizedSession(cred)
    base = f"https://sheets.googleapis.com/v4/spreadsheets/{os.environ['SHEET_ID'].strip()}/values"
    r = s.post(f"{base}/{TAB}!A1:I500:clear", timeout=30)
    r.raise_for_status()
    r = s.put(f"{base}/{TAB}!A1", params={"valueInputOption": "USER_ENTERED"}, json={"values": rows}, timeout=30)
    r.raise_for_status()
    print(f"[시트 기록] {len(rows) - 1}개 종목, {now:%Y-%m-%d %H:%M} KST")
    for r in rows[1:]:
        print(f"  {r[1]:<8} {r[4]:>12} {r[3]}")


if __name__ == "__main__":
    main()
