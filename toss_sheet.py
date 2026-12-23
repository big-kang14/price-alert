"""토스증권 보유 종목을 구글 시트 toss 탭에 기록 (조회만, 주문 없음)

필요한 환경변수: TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, GATE_PROXY(Fixie 고정 IP),
GOOGLE_SA_JSON(서비스 계정 키 JSON 전체), SHEET_ID
"""
import json
import os
from datetime import datetime, timedelta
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
    """매수·매도·주식 입출고(분할·병합 포함) 거래내역 전체 (계좌 개설일부터). 공개 로그에는 건수만 남김"""
    out, cur = [], None
    for _ in range(200):  # 안전장치: 최대 2만 건
        params = {"transactionTypes": "BUY,SELL,SECURITIES_TRANSFER_IN,SECURITIES_TRANSFER_OUT", "limit": 100}
        if cur:
            params["cursor"] = cur
        r = (toss_call("GET", "/api/v1/transactions", tok, acc, params=params).get("result") or {})
        out += r.get("transactions") or []
        cur = r.get("nextCursor")
        if not r.get("hasNext") or not cur:
            break
    return out


ORDER = {"SECURITIES_TRANSFER_OUT": 0, "SECURITIES_TRANSFER_IN": 1, "BUY": 2, "SELL": 3}


def realized(txs):
    """연도·시장·종목별 실현손익을 세 가지 방식으로 계산.
    - realized_krw: 원화·이동평균 (매수·매도 때 각 거래의 적용 환율, 토스증권 양도세 계산 방식)
    - realized_krw_fifo: 원화·선입선출 (세법 원칙 방식, 참고용)
    - realized_usd_fifo: 달러·선입선출
    - realized_usd_avg: 달러·평균단가 (증권사 앱 표시 방식에 가까움)
    매수 원가 = 정산금액(수수료 포함), 매도 대금 = 정산금액(수수료·세금 차감). 귀속 연도는 결제일 기준.
    주식 출고(분할·병합 등) 때 빠진 물량의 원가는 같은 종목의 다음 입고 물량으로 넘김."""
    last_fx = next((num(t["exchangeRate"]) for t in sorted(txs, key=lambda t: t.get("settlementDate") or "", reverse=True)
                    if t.get("exchangeRate")), 0)
    rows = sorted((t for t in txs if not t.get("isCancellation") and t.get("symbol") and t.get("quantity")
                   and t.get("transactionType") in ORDER),
                  key=lambda t: (t.get("settlementDate") or "9999", ORDER[t["transactionType"]], t.get("transactionTime") or "~"))
    fifo, avg, stash, res, split = {}, {}, {}, {}, {}
    # 같은 날 입고가 있는 출고 = 분할·병합(원가를 새 주식으로 넘김). 입고 없는 출고 = 단주 정리 등 처분(대금 0으로 봄)
    ins = {((t.get("marketCountry") or ("US" if t.get("currency") == "USD" else "KR")), t["symbol"], t.get("settlementDate"))
           for t in rows if t["transactionType"] == "SECURITIES_TRANSFER_IN"}

    def take(L, q):  # 선입선출로 q주를 꺼내 (원화 원가, 달러 원가, 모자란 수량)
        ck = cu = 0.0
        while q > 1e-9 and L:
            n = min(q, L[0][0])
            ck += n * L[0][1]; cu += n * L[0][2]
            L[0][0] -= n; q -= n
            if L[0][0] <= 1e-9:
                L.pop(0)
        return ck, cu, q

    for t in rows:
        typ = t["transactionType"]
        mk = t.get("marketCountry") or ("US" if t.get("currency") == "USD" else "KR")
        key, q = (mk, t["symbol"]), num(t["quantity"])
        usd = t.get("currency") == "USD"
        net = num(t.get("netAmount") if t.get("netAmount") is not None else t.get("amount") or 0)
        fx = 1.0 if not usd else (num(t["exchangeRate"]) if t.get("exchangeRate") else last_fx)
        L = fifo.setdefault(key, [])
        A = avg.setdefault(key, [0.0, 0.0, 0.0])  # 수량, 달러 원가 합계, 원화 원가 합계
        if typ == "SECURITIES_TRANSFER_OUT" and (mk, t["symbol"], t.get("settlementDate")) in ins:
            ck, cu, _ = take(L, q)
            fr = min(1.0, q / A[0]) if A[0] > 1e-9 else 0.0
            au, ak = A[1] * fr, A[2] * fr
            A[0] = max(0.0, A[0] - q); A[1] -= au; A[2] -= ak
            st = stash.setdefault(key, [0.0, 0.0, 0.0, 0.0, 0.0])
            st[0] += ck; st[1] += cu; st[2] += au; st[3] += q; st[4] += ak
            continue
        if typ == "SECURITIES_TRANSFER_IN":
            st = stash.pop(key, None)
            if st and st[3] > 1e-9 and q > 1e-9:
                ratio = q / st[3]  # 병합 10:1이면 0.1
                for lot in L:  # 바뀌지 못한 남은 옛 주식(단주)도 새 주식 단위로 환산
                    lot[0] *= ratio; lot[1] /= ratio; lot[2] /= ratio
                A[0] *= ratio
                split[key] = (t.get("settlementDate") or "", ratio)
            else:
                st = st or [0.0, 0.0, 0.0, 0.0, 0.0]
            L.append([q, st[0] / q if q else 0, st[1] / q if q else 0])
            A[0] += q; A[1] += st[2]; A[2] += st[4]
            continue
        if typ == "SECURITIES_TRANSFER_OUT":  # 입고 없는 출고: 직전 분할·병합(10일 이내) 뒤 남은 옛 주식 정리면 새 단위로 환산
            sp = split.get(key)
            if sp and sp[0] and (t.get("settlementDate") or "") <= (datetime.fromisoformat(sp[0]) + timedelta(days=10)).strftime("%Y-%m-%d"):
                q = q * sp[1]
        if typ == "BUY":
            L.append([q, net * fx / q if q else 0, (net if usd else 0) / q if q else 0])
            A[0] += q; A[1] += net if usd else 0; A[2] += net * fx
            continue
        lone_out = typ == "SECURITIES_TRANSFER_OUT"
        if lone_out:
            net = 0.0
        y = (t.get("settlementDate") or "")[:4]
        r = res.setdefault((y, mk, t["symbol"]), {"pk": 0.0, "pka": 0.0, "pf": 0.0, "pa": 0.0, "sell": 0.0, "n": 0, "note": set()})
        ck, cu, short = take(L, q)
        fr = min(1.0, q / A[0]) if A[0] > 1e-9 else 0.0
        au, ak = A[1] * fr, A[2] * fr
        if A[0] + 1e-9 < q:
            short = max(short, q - A[0])
        A[0] = max(0.0, A[0] - q); A[1] -= au; A[2] -= ak
        if lone_out:  # 단주 정리 등: 물량·원가만 빼고 손익에는 넣지 않음 (대금은 거래내역에 따로 입금돼 계산 불가)
            r["note"].add("단주 정리·출고 있음(손익 제외)")
            continue
        if short > 1e-9:
            r["note"].add("매수 기록 부족(원가 0으로 계산)")
        if usd and not t.get("exchangeRate") and not lone_out:
            r["note"].add("미결제 포함(추정 환율)")
        r["pk"] += net * fx - ck
        r["pka"] += net * fx - ak
        if usd:
            r["pf"] += net - cu; r["pa"] += net - au
        r["sell"] += net * fx
        r["n"] += 0 if lone_out else 1
    # realized_krw = 원화·이동평균 (토스 양도세 계산 방식), realized_krw_fifo = 원화·선입선출 (참고)
    return [[y, mk, sym, round(v["pka"]), round(v["sell"]), v["n"], " · ".join(sorted(v["note"])), round(v["pa"], 2), round(v["pf"], 2), round(v["pk"])]
            for (y, mk, sym), v in sorted(res.items())]


def debug_rows(txs, symbols):
    """확인용: 지정한 종목의 거래 원본 (비공개 시트에만 기록)"""
    out = [["settlementDate", "type", "symbol", "quantity", "filledPrice", "amount", "netAmount", "exchangeRate", "settled", "isCancellation"]]
    for t in sorted(txs, key=lambda t: (t.get("settlementDate") or "", t.get("transactionTime") or "")):
        if t.get("symbol") in symbols:
            out.append([t.get("settlementDate"), t.get("transactionType"), t.get("symbol"), t.get("quantity"), t.get("filledPrice"),
                        t.get("amount"), t.get("netAmount"), t.get("exchangeRate"), t.get("settled"), t.get("isCancellation")])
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
    # 실현손익 (realized 탭) — 실패해도 보유 종목 기록은 유지
    try:
        txs = transactions(tok, acc)
        rz = realized(txs)
        sid = os.environ["SHEET_ID"].strip()
        meta = s.get(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}", params={"fields": "sheets.properties.title"}, timeout=30).json()
        if "realized" not in [x["properties"]["title"] for x in meta.get("sheets", [])]:
            s.post(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
                   json={"requests": [{"addSheet": {"properties": {"title": "realized"}}}]}, timeout=30).raise_for_status()
        s.post(f"{base}/realized!A1:K2000:clear", timeout=30).raise_for_status()
        head = [["year", "market", "symbol", "realized_krw", "sell_krw", "sells", "note", "updated_at", "realized_usd_avg", "realized_usd_fifo", "realized_krw_fifo"]]
        s.put(f"{base}/realized!A1", params={"valueInputOption": "RAW"},
              json={"values": head + [r[:7] + [ts] + r[7:] for r in rz]}, timeout=30).raise_for_status()
        dbg = [x.strip().upper() for x in os.environ.get("DEBUG_SYMBOLS", "MSTU").split(",") if x.strip()]
        if dbg:
            if "realized_debug" not in [x["properties"]["title"] for x in meta.get("sheets", [])]:
                s.post(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}:batchUpdate",
                       json={"requests": [{"addSheet": {"properties": {"title": "realized_debug"}}}]}, timeout=30).raise_for_status()
            s.post(f"{base}/realized_debug!A1:J2000:clear", timeout=30).raise_for_status()
            s.put(f"{base}/realized_debug!A1", params={"valueInputOption": "RAW"},
                  json={"values": [[("" if c is None else str(c)) for c in r] for r in debug_rows(txs, set(dbg))]}, timeout=30).raise_for_status()
        print(f"[실현손익] {len(rz)}개 행 기록")
    except Exception as e:
        print("[경고] 실현손익 계산 실패:", type(e).__name__, str(e)[:120])
    print(f"[시트 기록] {now:%Y-%m-%d %H:%M} KST")  # 공개 저장소라 종목·수량·금액은 로그에 남기지 않음


if __name__ == "__main__":
    main()
