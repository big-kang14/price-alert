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
    for k in ("armed", "cool", "levels", "seen", "fail", "reports"):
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


def gate_candles(a, interval, limit):
    """현물/선물 캔들을 공통 형식 {t,o,h,l,c,qv} 리스트(오래된→최신)로 반환"""
    if a.get("futures"):
        rows = gate_get("/futures/usdt/candlesticks", contract=a["pair"], interval=interval, limit=limit)
        out = [{"t": int(r["t"]), "o": num(r["o"]), "h": num(r["h"]), "l": num(r["l"]),
                "c": num(r["c"]), "qv": num(r.get("sum", 0) or 0)} for r in rows]
    else:
        # [시각, 거래대금, 종가, 고가, 저가, 시가, 거래량, 마감여부]
        rows = gate_get("/spot/candlesticks", currency_pair=a["pair"], interval=interval, limit=limit)
        out = [{"t": int(r[0]), "o": num(r[5]), "h": num(r[3]), "l": num(r[4]),
                "c": num(r[2]), "qv": num(r[1])} for r in rows]
    return sorted(out, key=lambda r: r["t"])


def fetch_coin(a):
    if a.get("futures"):
        t = gate_get("/futures/usdt/tickers", contract=a["pair"])[0]
    else:
        t = gate_get("/spot/tickers", currency_pair=a["pair"])[0]
    return {"price": num(t["last"]), "day_pct": num(t.get("change_percentage") or 0), "open": True}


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
        sym = str(c["symbol"]).upper().lstrip("$")
        if sym.endswith("USDT") and "_" not in sym and len(sym) > 4:
            sym = sym[:-4]  # "$BTCUSDT" 같은 표기 허용
        fut = str(c.get("market", "spot")).lower() in ("futures", "future", "선물")
        out.append({"id": f"coin{'F' if fut else ''}:{sym}", "name": sym + ("(선물)" if fut else ""),
                    "market": "coin", "futures": fut,
                    "pair": str(c.get("pair", f"{sym}_USDT")).upper(), "cfg": c})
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
    return cnum(p) + " USDT"


def cnum(p, ref=None):
    """코인 가격 표기: 가격 크기에 맞춰 소수 자릿수 결정 (ref가 있으면 그 기준으로 통일)"""
    import math
    base = abs(ref if ref else p) or 1
    d = max(2, min(8, 4 - math.floor(math.log10(base)))) if base < 100 else 2
    return f"{p:,.{d}f}"


def hm(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%H:%M")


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


def check_coin_spike(a, cfg, st, out):
    """1분봉 고가·저가 기준: N분 안에 저가→고가 +X% (급등) / 고가→저가 -X% (급락)"""
    sp = cfg.get("spike") or {}
    win = int(a["cfg"].get("spike_window_min", sp.get("window_min", 5)))
    thr = float(a["cfg"].get("spike_pct", sp.get("pct", 5)))
    cool = int(sp.get("cooldown_min", 15)) * 60
    rows = gate_candles(a, "1m", 40)
    if not rows:
        return
    seen = st["seen"].get(a["id"], 0)  # 직전 실행에서 마지막으로 본 1분봉(미완성일 수 있어 다시 봄)
    best = {}
    for j, cj in enumerate(rows):
        if cj["t"] < seen:
            continue
        w = rows[max(0, j - win + 1): j + 1]
        # 같은 1분봉 안에서는 고가·저가 순서를 모르므로 봉 방향(시가→종가)으로 판단
        bull, bear = cj["c"] >= cj["o"], cj["c"] <= cj["o"]
        lows = [(r["l"], r["t"]) for r in w[:-1]] + [((cj["l"] if bull else cj["o"]), cj["t"])]
        highs = [(r["h"], r["t"]) for r in w[:-1]] + [((cj["h"] if bear else cj["o"]), cj["t"])]
        lo_p = min(p for p, _ in lows)
        lo_t = max(t for p, t in lows if p == lo_p)   # 가장 최근 저점
        hi_p = max(p for p, _ in highs)
        hi_t = max(t for p, t in highs if p == hi_p)  # 가장 최근 고점
        cand = []
        if lo_p > 0:
            cand.append(("up", lo_p, cj["h"], lo_t, cj["t"]))
        if hi_p > 0:
            cand.append(("down", hi_p, cj["l"], hi_t, cj["t"]))
        for side, p0, p1, t0, t1 in cand:
            chg = (p1 / p0 - 1) * 100
            if (side == "up" and chg >= thr) or (side == "down" and chg <= -thr):
                if side not in best or abs(chg) > abs(best[side][0]):
                    best[side] = (chg, p0, p1, t0, t1)
    st["seen"][a["id"]] = rows[-1]["t"]
    for side, (chg, p0, p1, t0, t1) in best.items():
        key = f"{a['id']}:spike:{side}"
        if t1 < st["cool"].get(key, 0) + cool:
            continue
        st["cool"][key] = t1
        icon, word = ("🚀", "급등") if side == "up" else ("🩸", "급락")
        out.append(f"{icon} *{a['name']}* {word} {cnum(p0, p1)} > {cnum(p1, p1)} USDT "
                   f"({pct(chg)}) {hm(t0) if t0 == t1 else hm(t0) + '~' + hm(t1)}")


def coin_hourly_report(coins, st, now, force=False):
    """매시 정각 기준: 직전 1시간봉 시가(이전가격) > 종가(현재가격)"""
    key = now.strftime("%Y%m%d%H")
    if not force and st.get("hourly") == key:
        return None
    lines, end_t = [], None
    for a in coins:
        try:
            rows = [r for r in gate_candles(a, "1h", 3) if r["t"] + 3600 <= time.time()]
            r = rows[-1]
            end_t = r["t"] + 3600
            chg = (r["c"] / r["o"] - 1) * 100 if r["o"] else 0
            lines.append(f"• {a['name']}  {cnum(r['o'], r['c'])} > {cnum(r['c'], r['c'])} USDT ({pct(chg)})")
        except Exception as e:
            lines.append(f"• {a['name']}  조회 실패 ({e})")
    st["hourly"] = key
    if not lines:
        return None
    head = f"*📋 코인 시세* {datetime.fromtimestamp(end_t, KST):%m/%d %H:%M}" if end_t else "*📋 코인 시세*"
    return head + "\n" + "\n".join(lines)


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

    assets = build_assets(cfg)
    for a in assets:
        try:
            q = FETCH[a["market"]](a)
            st["fail"][a["id"]] = 0
            rows.append((a, q))
            check_targets(a, q, st, alerts)
            if a["market"] == "coin":
                check_coin_spike(a, cfg, st, alerts)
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
    coins = [a for a in assets if a["market"] == "coin"]
    if coins and cfg.get("coin_hourly_report", True):
        msg = coin_hourly_report(coins, st, now, force=mode in ("report", "test"))
        if msg:
            post(msg)
    stock_rows = [(a, q) for a, q in rows if a["market"] != "coin"]
    if stock_rows and (mode in ("report", "test") or report_due(cfg, st, now)):
        post(build_report(stock_rows, now))
    save_state(st)


if __name__ == "__main__":
    main()
