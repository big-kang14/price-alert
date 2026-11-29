#!/usr/bin/env python3
"""코인(Gate.io) · 국내주식 · 미국주식 가격 알림 → Slack

실행:  python price_alert.py          # 일반 체크 (5분마다 자동 실행)
       python price_alert.py report   # 시세 리포트 즉시 전송
       python price_alert.py test     # 연결 테스트 + 리포트
"""
import json
import os
import sys
import time
from datetime import datetime

import requests
import yaml
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
GATE = "https://api.gateio.ws/api/v4"
UA = {"User-Agent": "Mozilla/5.0"}
HYST = 0.005  # 목표가 재알림 조건: 목표가에서 0.5% 이상 되돌아간 뒤 다시 도달하면 재알림


# ---------------------------------------------------------------- 설정 / 상태
def load_config():
    raw = os.environ.get("WATCHLIST", "").strip()
    if not raw and os.path.exists("watchlist.yaml"):
        with open("watchlist.yaml", encoding="utf-8") as f:
            raw = f.read()
    if not raw:
        sys.exit("WATCHLIST(종목 설정)가 없습니다.")
    return yaml.safe_load(raw) or {}


def load_state():
    st = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
        except Exception:
            st = {}
    for k in ("armed", "cool", "levels", "vol", "fail", "reports"):
        st.setdefault(k, {})
    return st


def save_state(st):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)


# ---------------------------------------------------------------- Slack
def post(text):
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print("[SLACK 미설정]\n" + text)
        return
    for i in range(0, len(text), 3500):  # 긴 메시지는 나눠서 전송
        r = requests.post(url, json={"text": text[i:i + 3500]}, timeout=10)
        if r.status_code != 200:
            print("Slack 전송 실패:", r.status_code, r.text)


# ---------------------------------------------------------------- 시세 조회
def num(s):
    return float(str(s).replace(",", "").replace("+", ""))


def gate_get(path, **params):
    r = requests.get(GATE + path, params=params, headers=UA, timeout=10)
    r.raise_for_status()
    return r.json()


def gate_candles(pair, interval, limit):
    # [시각, 거래대금, 종가, 고가, 저가, 시가, 거래량, 마감여부]
    rows = gate_get("/spot/candlesticks", currency_pair=pair, interval=interval, limit=limit)
    return sorted(rows, key=lambda r: int(r[0]))


def fetch_coin(a):
    t = gate_get("/spot/tickers", currency_pair=a["pair"])[0]
    return {"price": num(t["last"]), "day_pct": num(t["change_percentage"]), "open": True}


def yf_daily(sym, tz):
    import yfinance as yf

    h = yf.Ticker(sym).history(period="5d", interval="1d", auto_adjust=False)
    if h is None or len(h) < 2:
        return None
    price, prev = float(h["Close"].iloc[-1]), float(h["Close"].iloc[-2])
    last_date = h.index[-1].date()
    return price, (price / prev - 1) * 100, last_date == datetime.now(tz).date()


def kr_session_now():
    n = datetime.now(KST)
    return n.weekday() < 5 and (9, 0) <= (n.hour, n.minute) <= (15, 30)


def us_session_now():
    n = datetime.now(NY)
    return n.weekday() < 5 and (9, 30) <= (n.hour, n.minute) <= (16, 0)


def fetch_kr(a):
    code = a["code"]
    try:  # 네이버 실시간 시세
        r = requests.get(
            f"https://polling.finance.naver.com/api/realtime/domestic/stock/{code}",
            headers=UA, timeout=10,
        )
        d = r.json()["datas"][0]
        price = num(d["closePrice"])
        if price > 0:
            status = d.get("marketStatus")
            is_open = (status == "OPEN") if status else kr_session_now()
            if not a.get("name_set") and d.get("stockName"):
                a["name"] = d["stockName"]
            return {"price": price, "day_pct": num(d["fluctuationsRatio"]), "open": is_open}
    except Exception:
        pass
    for sfx in (".KS", ".KQ"):  # 실패 시 야후 파이낸스 (약 20분 지연)
        try:
            res = yf_daily(code + sfx, KST)
        except Exception:
            res = None
        if res:
            price, pct, today = res
            return {"price": price, "day_pct": pct, "open": today and kr_session_now()}
    raise RuntimeError("국내주식 시세 조회 실패")


def fetch_us(a):
    res = yf_daily(a["symbol"], NY)
    if not res:
        raise RuntimeError("미국주식 시세 조회 실패")
    price, pct, today = res
    return {"price": price, "day_pct": pct, "open": today and us_session_now()}


# ---------------------------------------------------------------- 종목 목록
def build_assets(cfg):
    out = []
    for c in cfg.get("coins") or []:
        sym = str(c["symbol"]).upper()
        out.append({"id": f"coin:{sym}", "name": sym, "market": "coin",
                    "pair": c.get("pair", f"{sym}_USDT").upper(), "cfg": c})
    for c in cfg.get("kr_stocks") or []:
        code = str(c["code"]).zfill(6)
        out.append({"id": f"kr:{code}", "name": c.get("name", code), "name_set": "name" in c,
                    "market": "kr", "code": code, "cfg": c})
    for c in cfg.get("us_stocks") or []:
        sym = str(c["symbol"]).upper()
        out.append({"id": f"us:{sym}", "name": c.get("name", sym), "market": "us",
                    "symbol": sym, "cfg": c})
    return out


FETCH = {"coin": fetch_coin, "kr": fetch_kr, "us": fetch_us}


def fmt(market, p):
    if market == "kr":
        return f"{p:,.0f}원"
    if market == "us":
        return f"${p:,.2f}"
    return (f"{p:,.2f}" if p >= 1 else f"{p:.6g}") + " USDT"


def pct(v):
    return f"{v:+.2f}%"


# ---------------------------------------------------------------- 알림 규칙
def check_targets(a, q, st, out):
    price = q["price"]
    for kind in ("above", "below"):
        tv = a["cfg"].get(kind)
        if tv is None:
            continue
        for t in (tv if isinstance(tv, list) else [tv]):
            t = float(t)
            key = f"{a['id']}:{kind}:{t}"
            armed = st["armed"].get(key, True)
            hit = price >= t if kind == "above" else price <= t
            if hit and armed:
                icon, word = ("🎯⬆️", "돌파") if kind == "above" else ("🎯⬇️", "이탈")
                out.append(f"{icon} *{a['name']}* 목표가 {fmt(a['market'], t)} {word} "
                           f"→ 현재 {fmt(a['market'], price)} (일간 {pct(q['day_pct'])})")
                st["armed"][key] = False
            elif not hit and not armed:
                back = price < t * (1 - HYST) if kind == "above" else price > t * (1 + HYST)
                if back:
                    st["armed"][key] = True


def check_coin_spike(a, q, cfg, st, out):
    sp = cfg.get("spike") or {}
    window = int(a["cfg"].get("spike_window_min", sp.get("window_min", 60)))
    thr = float(a["cfg"].get("spike_pct", sp.get("pct", 5)))
    cool = int(sp.get("cooldown_min", 60)) * 60
    rows = gate_candles(a["pair"], "5m", window // 5 + 1)
    if not rows:
        return
    base = num(rows[0][5])
    if base <= 0:
        return
    chg = (q["price"] / base - 1) * 100
    if abs(chg) < thr:
        return
    key = f"{a['id']}:spike:{'up' if chg > 0 else 'down'}"
    if time.time() - st["cool"].get(key, 0) < cool:
        return
    st["cool"][key] = time.time()
    icon = "🚀" if chg > 0 else "🩸"
    word = "급등" if chg > 0 else "급락"
    out.append(f"{icon} *{a['name']}* {window}분간 {pct(chg)} {word} "
               f"→ {fmt('coin', q['price'])} (24h {pct(q['day_pct'])})")


def check_coin_volume(a, cfg, st, out):
    mult = cfg.get("volume_surge")
    if not mult:
        return
    rows = gate_candles(a["pair"], "1h", 26)
    if len(rows) < 26:
        return
    last, prev = rows[-2], rows[-26:-2]  # 직전 1시간(마감봉) vs 그 전 24시간 평균
    avg = sum(num(r[1]) for r in prev) / len(prev)
    lv = num(last[1])
    if avg <= 0 or lv < float(mult) * avg or st["vol"].get(a["id"]) == last[0]:
        return
    st["vol"][a["id"]] = last[0]
    o, c = num(last[5]), num(last[2])
    out.append(f"📊 *{a['name']}* 거래량 급증: 직전 1시간 거래대금이 평소의 {lv / avg:.1f}배 "
               f"(1시간 {pct((c / o - 1) * 100 if o else 0)}) → {fmt('coin', c)}")


def check_stock_levels(a, q, cfg, st, out):
    levels = sorted(float(x) for x in a["cfg"].get("day_levels", cfg.get("stock_day_levels", [5, 10, 15, 20])))
    tz = KST if a["market"] == "kr" else NY
    today = datetime.now(tz).date().isoformat()
    rec = st["levels"].get(a["id"])
    if not rec or rec.get("date") != today:
        rec = {"date": today, "up": 0, "down": 0}
    d = q["day_pct"]
    side = "up" if d > 0 else "down"
    reached = max([lv for lv in levels if abs(d) >= lv], default=0)
    if reached > rec[side]:
        rec[side] = reached
        icon = "🔺" if d > 0 else "🔻"
        out.append(f"{icon} *{a['name']}* 전일 대비 {pct(d)} ({'+' if d > 0 else '-'}{reached:g}% 돌파) "
                   f"→ {fmt(a['market'], q['price'])}")
    st["levels"][a["id"]] = rec


# ---------------------------------------------------------------- 정기 리포트
def report_due(cfg, st, now):
    for h in cfg.get("report_hours_kst") or []:
        h = int(h)
        key = f"{now.date().isoformat()}:{h}"
        if h <= now.hour < h + 1 and key not in st["reports"]:
            st["reports"] = {k: v for k, v in st["reports"].items() if k.startswith(now.date().isoformat())}
            st["reports"][key] = 1
            return True
    return False


def build_report(rows, now):
    names = {"coin": "🪙 코인 (Gate.io)", "kr": "🇰🇷 국내주식", "us": "🇺🇸 미국주식"}
    lines = [f"*📋 시세 리포트* {now:%m/%d %H:%M} KST"]
    for m in ("coin", "kr", "us"):
        grp = [(a, q) for a, q in rows if a["market"] == m]
        if not grp:
            continue
        lines.append(f"\n*{names[m]}*")
        for a, q in grp:
            label = "24h " if m == "coin" else ("" if q["open"] else "장마감 ")
            s = f"• {a['name']}  {fmt(m, q['price'])}  ({label}{pct(q['day_pct'])})"
            avg, qty = a["cfg"].get("avg_price"), a["cfg"].get("qty")
            if avg:
                r = (q["price"] / float(avg) - 1) * 100
                s += f"  | 수익률 {pct(r)}"
                if qty:
                    s += f" ({'+' if r >= 0 else ''}{fmt(m, (q['price'] - float(avg)) * float(qty))})"
            lines.append(s)
    return "\n".join(lines)


# ---------------------------------------------------------------- 메인
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    cfg, st, now = load_config(), load_state(), datetime.now(KST)
    alerts, rows = [], []

    for a in build_assets(cfg):
        try:
            q = FETCH[a["market"]](a)
            st["fail"][a["id"]] = 0
            rows.append((a, q))
            check_targets(a, q, st, alerts)
            if a["market"] == "coin":
                check_coin_spike(a, q, cfg, st, alerts)
                check_coin_volume(a, cfg, st, alerts)
            elif q["open"]:
                check_stock_levels(a, q, cfg, st, alerts)
        except Exception as e:
            n = st["fail"].get(a["id"], 0) + 1
            st["fail"][a["id"]] = n
            print(f"[오류] {a['id']}: {e}")
            if n == 3:  # 3회 연속 실패 시 한 번만 알림
                alerts.append(f"⚠️ *{a['name']}* 시세 조회가 연속 실패 중입니다. 종목코드/심볼을 확인해주세요. ({e})")

    if mode == "test":
        post("✅ 가격 알림 봇 연결 테스트 성공")
    if alerts:
        post("\n".join(alerts))
    if mode in ("report", "test") or report_due(cfg, st, now):
        if rows:
            post(build_report(rows, now))
    save_state(st)


if __name__ == "__main__":
    main()
