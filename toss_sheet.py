"""임시 진단: 보유 종목에 미국주식이 잡히는지만 확인 (수량·금액 출력 안 함, 시트 기록 안 함)"""
from collections import Counter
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
    return out


if __name__ == "__main__":
    items = holdings()
    print("[진단] 통화별 종목 수:", dict(Counter(i["currency"] for i in items)))
    for s in ("TQQQ", "QQQM"):
        m = [i for i in items if i["symbol"].upper() == s]
        print(f"[진단] {s}:", "있음" if m else "없음",
              {k: bool(m[0][k]) for k in ("quantity", "value", "purchase", "avg_price")} if m else "")
    print("[진단] GOOGLE_SA_JSON 등록:", bool(os.environ.get("GOOGLE_SA_JSON", "").strip()))
