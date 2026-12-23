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


def transactions(tok, acc):
    """매수·매도 거래내역 전체 (계좌 개설일부터). 공개 로그에는 건수만 남김"""
    out, cur = [], None
    for _ in range(200):  # 안전장치: 최대 2만 건
        params = {"transactionTypes": "BUY,SELL", "limit": 100}
        if cur:
            params["cursor"] = cur
        r = (toss_call("GET", "/api/v1/transactions", tok, acc, params=params).get("result") or {})
        out += r.get("transactions") or []
        cur = r.get("nextCursor")
        if not r.get("hasNext") or not cur:
            break
    return out


def realized(txs):
    """종목별 선입선출(먼저 산 것부터 판 것으로 계산)로 연도·시장별 원화 실현손익.
    매수 원가 = 정산금액(수수료 포함), 매도 대금 = 정산금액(수수료·세금 차감). 미국주식은 각 거래의 적용 환율로 원화 환산.
    귀속 연도는 결제일 기준."""
    last_fx = next((num(t["exchangeRate"]) for t in sorted(txs, key=lambda t: t.get("settlementDate") or "", reverse=True)
                    if t.get("exchangeRate")), 0)
    rows = sorted((t for t in txs if not t.get("isCancellation") and t.get("symbol") and t.get("quantity")),
                  key=lambda t: (t.get("settlementDate") or "9999", 0 if t["transactionType"] == "BUY" else 1, t.get("transactionTime") or "~"))
    # 같은 결제일 안에서는 매수를 먼저 (당일 매수·매도, 미결제 거래의 순서가 뒤집혀 원가가 0이 되는 것 방지)
    lots, res = {}, {}
    for t in rows:
        mk = t.get("marketCountry") or ("US" if t.get("currency") == "USD" else "KR")
        sym, q = t["symbol"], num(t["quantity"])
        net = num(t.get("netAmount") if t.get("netAmount") is not None else t.get("amount") or 0)
        fx = 1.0 if t.get("currency") != "USD" else (num(t["exchangeRate"]) if t.get("exchangeRate") else last_fx)
        est = t.get("currency") == "USD" and not t.get("exchangeRate")
        krw = net * fx
        L = lots.setdefault((mk, sym), [])
        if t["transactionType"] == "BUY":
            L.append([q, krw / q if q else 0])
            continue
        y = (t.get("settlementDate") or "")[:4]
        k = (y, mk, sym)
        r = res.setdefault(k, {"pnl": 0.0, "sell": 0.0, "n": 0, "note": set()})
        need, cost = q, 0.0
        while need > 1e-9 and L:
            take = min(need, L[0][0])
            cost += take * L[0][1]
            L[0][0] -= take
            need -= take
            if L[0][0] <= 1e-9:
                L.pop(0)
        if need > 1e-9:
            r["note"].add("매수 기록 부족(원가 0으로 계산)")
        if est:
            r["note"].add("미결제 포함(추정 환율)")
        if not t.get("settled", True):
            r["note"].add("미결제 포함")
        r["pnl"] += krw - cost
        r["sell"] += krw
        r["n"] += 1
    return [[y, mk, sym, round(v["pnl"]), round(v["sell"]), v["n"], " · ".join(sorted(v["note"]))]
            for (y, mk, sym), v in sorted(res.items())]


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
    # 실현손익 (realized 탭) — 실패해도 보유 종목 기록은 유지
    try:
        rz = realized(transactions(tok, acc))
        sid = os.environ["SHEET_ID"].strip()
        meta = s.get(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}", params={"fields": "sheets.properties.title"}, timeout=30).json()
        if "realized" not in [x["properties"]["title"] for x in meta.get("sheets", [])]:
            s.post(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
                   json={"requests": [{"addSheet": {"properties": {"title": "realized"}}}]}, timeout=30).raise_for_status()
        s.post(f"{base}/realized!A1:H2000:clear", timeout=30).raise_for_status()
        head = [["year", "market", "symbol", "realized_krw", "sell_krw", "sells", "note", "updated_at"]]
        s.put(f"{base}/realized!A1", params={"valueInputOption": "RAW"},
              json={"values": head + [r + [ts] for r in rz] or head}, timeout=30).raise_for_status()
        print(f"[실현손익] {len(rz)}개 행 기록")
    except Exception as e:
        print("[경고] 실현손익 계산 실패:", type(e).__name__, str(e)[:120])
    print(f"[시트 기록] {now:%Y-%m-%d %H:%M} KST")  # 공개 저장소라 종목·수량·금액은 로그에 남기지 않음


if __name__ == "__main__":
    main()
