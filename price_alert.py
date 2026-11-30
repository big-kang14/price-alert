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
        print("[SLACK 미설정]" + ("" if os.environ.get("CI") else "\n" + text))
        return
    for i in range(0, len(text), 3500):  # 긴 메시지는 나눠서 전송
        r = requests.post(url, json={"text": text[i:i + 3500]}, timeout=10)
        if r.status_code != 200:
            print("Slack 전송 실패:", r.status_code)


def post_blocks(text, blocks):
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        print("[SLACK 미설정]" + ("" if os.environ.get("CI") else "\n" + text + "\n" + json.dumps(blocks, ensure_ascii=False)[:3000]))
        return True
    r = requests.post(url, json={"text": text, "blocks": blocks}, timeout=10)
    if r.status_code != 200:
        print("Slack 블록 전송 실패:", r.status_code, r.text[:200])
        return False
    return True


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


def spike_probe(a, cfg):
    """test 모드 점검용: 최근 40분 1분봉으로 'N분 안 최대 상승/하락'을 실제 알림 로직과 같은 방식으로 계산"""
    sp = cfg.get("spike") or {}
    win = int(a["cfg"].get("spike_window_min", sp.get("window_min", 5)))
    thr = float(a["cfg"].get("spike_pct", sp.get("pct", 5)))
    rows = gate_candles(a, "1m", 40)
    up = down = (0.0, None, None)
    for j, cj in enumerate(rows):
        w = rows[max(0, j - win + 1): j + 1]
        bull, bear = cj["c"] >= cj["o"], cj["c"] <= cj["o"]
        lo = min([r["l"] for r in w[:-1]] + [cj["l"] if bull else cj["o"]])
        hi = max([r["h"] for r in w[:-1]] + [cj["h"] if bear else cj["o"]])
        if lo > 0 and (cj["h"] / lo - 1) * 100 > up[0]:
            up = ((cj["h"] / lo - 1) * 100, lo, cj["h"])
        if hi > 0 and (cj["l"] / hi - 1) * 100 < down[0]:
            down = ((cj["l"] / hi - 1) * 100, hi, cj["l"])
    span = f"{hm(rows[0]['t'])}~{hm(rows[-1]['t'])}" if rows else "-"
    return (f"• {a['name']}  1분봉 {len(rows)}개({span})  {win}분 최대 상승 {pct(up[0])} / 하락 {pct(down[0])}"
            f"  (기준 ±{thr:g}%{' → 알림 대상' if up[0] >= thr or -down[0] >= thr else ''})")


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
    head = "*📈 시세 (1시간)*"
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


# ---------------------------------------------------------------- Gate 보유자산 (조회 전용 키)
def gate_private(path, **params):
    import hashlib, hmac
    from urllib.parse import urlencode
    key, secret = os.environ["GATE_API_KEY"], os.environ["GATE_API_SECRET"]
    query = urlencode(params)
    ts = str(int(time.time()))
    body_hash = hashlib.sha512(b"").hexdigest()
    sign_str = "\n".join(["GET", "/api/v4" + path, query, body_hash, ts])
    sign = hmac.new(secret.encode(), sign_str.encode(), hashlib.sha512).hexdigest()
    proxy = (os.environ.get("GATE_PROXY") or "").strip()  # 고정 IP 프록시(Fixie) — 잔고 조회만 경유
    print(f"[Gate 잔고조회] {path} 프록시={'사용' if proxy else '미사용'}")
    r = requests.get(GATE + path + ("?" + query if query else ""),
                     headers={"KEY": key, "Timestamp": ts, "SIGN": sign, "Accept": "application/json"},
                     proxies={"http": proxy, "https": proxy} if proxy else None, timeout=20)
    if r.status_code != 200:
        try:
            j = r.json()
            msg = " ".join(x for x in (j.get("label"), j.get("message")) if x)
        except Exception:
            msg = ""
        raise RuntimeError(f"Gate {path} {r.status_code} {msg}")
    return r.json()


def portfolio_snapshot(min_usdt=1.0):
    """현물/통합계정 코인별 수량·평가액 + 선물 계정 평가액·포지션 (USDT 기준). 일부 실패해도 나머지는 표시"""
    prices = {t["currency_pair"]: num(t["last"]) for t in gate_get("/spot/tickers")
              if t.get("last") not in (None, "")}
    errs, ok = [], 0
    qty = {}
    try:
        for b in gate_private("/spot/accounts"):
            q = num(b.get("available") or 0) + num(b.get("locked") or 0)
            if q > 0:
                qty[b["currency"]] = qty.get(b["currency"], 0) + q
        ok += 1
    except RuntimeError as e:
        errs.append(f"현물: {e}")
    if not qty:  # 통합계정(Unified) 사용 시
        try:
            u = gate_private("/unified/accounts")
            for cur, b in (u.get("balances") or {}).items():
                q = num(b.get("equity") or 0) or (num(b.get("available") or 0) + num(b.get("freeze") or 0))
                if q > 0:
                    qty[cur] = q
            ok += 1
        except RuntimeError as e:
            errs.append(f"통합계정: {e}")
    spot = {}
    for cur, q in qty.items():
        px = 1.0 if cur in ("USDT", "USDC") else prices.get(f"{cur}_USDT")
        if px is None:
            continue
        v = q * px
        if v >= min_usdt:
            spot[cur] = {"qty": q, "value": v}
    fut = {"equity": 0.0, "upnl": 0.0, "pos": {}}
    try:
        acc = gate_private("/futures/usdt/accounts")
        fut["upnl"] = num(acc.get("unrealised_pnl") or 0)
        fut["equity"] = num(acc.get("total") or 0) + fut["upnl"]
        for p in gate_private("/futures/usdt/positions"):
            size = num(p.get("size") or 0)
            if size == 0:
                continue
            fut["pos"][p["contract"]] = {
                "side": "롱" if size > 0 else "숏", "lev": p.get("leverage") or p.get("cross_leverage_limit") or "",
                "value": num(p.get("value") or 0), "upnl": num(p.get("unrealised_pnl") or 0),
                "entry": num(p.get("entry_price") or 0), "mark": num(p.get("mark_price") or 0),
            }
        ok += 1
    except RuntimeError as e:
        if "USER_NOT_FOUND" in str(e):
            ok += 1  # 선물 계정 미개설
        else:
            errs.append(f"선물: {e}")
    if ok == 0:
        raise RuntimeError(" / ".join(errs))
    total = sum(s["value"] for s in spot.values()) + fut["equity"]
    return {"t": int(time.time()), "total": total, "spot": spot, "fut": fut, "errs": errs}


def money(v, signed=False):
    s = f"{abs(v):,.2f}"
    return (("+" if v >= 0 else "-") if signed else ("-" if v < 0 else "")) + s


def chg_str(a, b):
    if a:
        return f"{pct((b / a - 1) * 100)}, {money(b - a, True)}"
    return money(b - a, True)


def portfolio_lines(cur, prev):
    L = []
    if prev:
        L.append(f"총 {money(prev['total'])} > {money(cur['total'])} USDT ({chg_str(prev['total'], cur['total'])})")
    else:
        L.append(f"총 {money(cur['total'])} USDT (첫 조회 — 다음 조회부터 변화 표시)")
    pspot = (prev or {}).get("spot", {})
    for c, s in sorted(cur["spot"].items(), key=lambda x: -x[1]["value"]):
        q = f"{s['qty']:,.4f}".rstrip("0").rstrip(".")
        if c in pspot:
            p = pspot[c]["value"]
            L.append(f"• {c} {q}  {money(p)} > {money(s['value'])} ({pct((s['value'] / p - 1) * 100) if p else '-'})")
        else:
            L.append(f"• {c} {q}  {money(s['value'])}")
    f, pf = cur["fut"], (prev or {}).get("fut", {})
    if f["equity"] or f["pos"]:
        if pf:
            L.append(f"• 선물계정 {money(pf.get('equity', 0))} > {money(f['equity'])} "
                     f"(평가손익 {money(pf.get('upnl', 0), True)} > {money(f['upnl'], True)})")
        else:
            L.append(f"• 선물계정 {money(f['equity'])} (평가손익 {money(f['upnl'], True)})")
        ppos = pf.get("pos", {}) if pf else {}
        for k, p in f["pos"].items():
            lev = f" {p['lev']}x" if p["lev"] not in ("", "0", 0) else ""
            name = k.replace("_USDT", "")
            if p.get("entry"):
                lev += f"  진입 {cnum(p['entry'])}" + (f" → 현재 {cnum(p['mark'], p['entry'])}" if p.get("mark") else "")
            if k in ppos:
                L.append(f"   └ {name} {p['side']}{lev}  손익 {money(ppos[k]['upnl'], True)} > {money(p['upnl'], True)}")
            else:
                L.append(f"   └ {name} {p['side']}{lev}  손익 {money(p['upnl'], True)}")
    return L


# ---------------------------------------------------------------- 토스증권 보유주식 (공식 Open API, 조회만)
TOSS = "https://openapi.tossinvest.com"


def _proxies():
    p = (os.environ.get("GATE_PROXY") or "").strip()  # 같은 Fixie 고정 IP 사용
    return {"http": p, "https": p} if p else None


def toss_call(method, path, token=None, account=None, **kw):
    h = {"Accept": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if account is not None:
        h["X-Tossinvest-Account"] = str(account)
    print(f"[토스 조회] {path} 프록시={'사용' if _proxies() else '미사용'}")
    r = requests.request(method, TOSS + path, headers=h, proxies=_proxies(), timeout=20, **kw)
    try:
        j = r.json()
    except Exception:
        j = {}
    if r.status_code != 200:
        e = j.get("error") if isinstance(j.get("error"), dict) else {}
        code = e.get("code") or j.get("error") or ""
        raise RuntimeError(f"토스 {path} {r.status_code} {code} {e.get('message') or j.get('error_description') or ''}".strip())
    return j


def toss_token():
    """토큰 발급: ① 본문에 client_id/secret (문서 방식) → 실패 시 ② HTTP Basic 인증 방식"""
    from urllib.parse import urlencode
    cid = os.environ["TOSS_CLIENT_ID"].strip()
    sec = os.environ["TOSS_CLIENT_SECRET"].strip()
    hdr = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    tries = [
        ("body", dict(data=urlencode({"grant_type": "client_credentials", "client_id": cid, "client_secret": sec}))),
        ("basic", dict(data=urlencode({"grant_type": "client_credentials"}), auth=(cid, sec))),
    ]
    errs = []
    for label, kw in tries:
        r = requests.post(TOSS + "/oauth2/token", headers=hdr, proxies=_proxies(), timeout=20,
                          allow_redirects=False, **kw)
        print(f"[토스 토큰] 방식={label} 상태={r.status_code} 프록시={'사용' if _proxies() else '미사용'}")
        try:
            j = r.json()
        except Exception:
            j = {}
        if r.status_code == 200 and j.get("access_token"):
            return j["access_token"]
        if 300 <= r.status_code < 400:
            errs.append(f"{label}: 리다이렉트 {r.status_code} → {r.headers.get('Location', '')[:80]}")
        else:
            errs.append(f"{label}: {r.status_code} {j.get('error', '')} {j.get('error_description', '')}".strip())
    raise RuntimeError("토스 토큰 발급 실패 — " + " | ".join(errs))


def toss_snapshot(st):
    tok = toss_token()
    acc = st.get("toss_account")
    if not acc:  # 계좌번호(accountSeq)는 한 번만 조회해서 저장 → 프록시 사용량 절약
        accs = toss_call("GET", "/api/v1/accounts", tok)["result"] or []
        if not accs:
            raise RuntimeError("토스 계좌가 없습니다")
        acc = next((a for a in accs if a.get("accountType") == "BROKERAGE"), accs[0])["accountSeq"]
        st["toss_account"] = acc
    try:
        res = toss_call("GET", "/api/v1/holdings", tok, acc)["result"]
    except RuntimeError:
        st.pop("toss_account", None)  # 계좌 정보가 바뀐 경우 다음에 다시 조회
        raise
    items = {}
    for it in res.get("items") or []:
        mv = it.get("marketValue") or {}
        items[it["symbol"]] = {
            "name": it.get("name") or it["symbol"], "cur": it.get("currency") or "KRW",
            "qty": num(it.get("quantity") or 0), "value": num(mv.get("amount") or 0),
            "buy": num(mv.get("purchaseAmount") or 0),
        }
    amt = ((res.get("marketValue") or {}).get("amount")) or {}
    total = {"KRW": num(amt.get("krw") or 0), "USD": num(amt.get("usd") or 0)}
    pa = res.get("totalPurchaseAmount") or {}
    buy = {"KRW": num(pa.get("krw") or 0), "USD": num(pa.get("usd") or 0)}
    cash, cash_err = {}, []
    for c in ("KRW", "USD"):  # 매수 가능 현금 (미수 미발생 기준)
        try:
            r = toss_call("GET", "/api/v1/buying-power", tok, acc, params={"currency": c})
            cash[c] = num((r.get("result") or r).get("cashBuyingPower") or 0)
        except RuntimeError as e:
            cash_err.append(f"현금({c}) 조회 실패: {e}")
    pending = {}
    if cash:  # 미체결 매수 주문에 묶인 금액을 현금에 다시 더함
        try:
            r = toss_call("GET", "/api/v1/orders", tok, acc, params={"status": "OPEN"})
            for o in ((r.get("result") or {}).get("orders") or []):
                if str(o.get("side", "")).upper() != "BUY":
                    continue
                c = str(o.get("currency") or ("KRW" if str(o.get("symbol", "")).isdigit() else "USD")).upper()
                left = num(o.get("quantity") or 0) - num(((o.get("execution") or {}).get("filledQuantity")) or 0)
                if o.get("price") not in (None, ""):
                    amt = num(o["price"]) * max(left, 0)
                elif o.get("orderAmount") not in (None, ""):
                    amt = num(o["orderAmount"])  # 금액 기반 미국 시장가 매수
                else:
                    amt = 0
                pending[c] = pending.get(c, 0) + amt
            for c, v in pending.items():
                if c in cash:
                    cash[c] += v
        except RuntimeError as e:
            cash_err.append(f"미체결 주문 조회 실패(현금에 미체결 금액 미포함): {e}")
    return {"t": int(time.time()), "total": total, "buy": buy, "items": items, "cash": cash,
            "pending": pending, "errs": cash_err}


def smoney(v, cur, signed=False):
    sign = ("+" if v >= 0 else "-") if signed else ("-" if v < 0 else "")
    return f"{sign}₩{abs(v):,.0f}" if cur == "KRW" else f"{sign}${abs(v):,.2f}"


def toss_lines(cur, prev):
    L = []
    for c in ("KRW", "USD"):
        v = cur["total"].get(c, 0)
        if not v and not (prev and prev["total"].get(c)):
            continue
        label = "국내" if c == "KRW" else "미국"
        b = cur.get("buy", {}).get(c, 0)
        if b:
            L.append(f"{label} 매수 {smoney(b, c)} · 수익률 {pct((v / b - 1) * 100)} ({smoney(v - b, c, True)})")
        if prev:
            p = prev["total"].get(c, 0)
            ch = f"{pct((v / p - 1) * 100)}, {smoney(v - p, c, True)}" if p else smoney(v - p, c, True)
            L.append(f"{label} 평가 {smoney(p, c)} > {smoney(v, c)} ({ch})")
        else:
            L.append(f"{label} 평가 {smoney(v, c)} (첫 조회 — 다음 조회부터 변화 표시)")
    pit = (prev or {}).get("items", {})
    for sym, it in sorted(cur["items"].items(), key=lambda x: (x[1]["cur"] != "KRW", -x[1]["value"])):
        q = f"{it['qty']:,.4f}".rstrip("0").rstrip(".")
        ret = (f" · 매수 {smoney(it['buy'], it['cur'])} · 수익률 {pct((it['value'] / it['buy'] - 1) * 100)}"
               if it["buy"] else "")
        if sym in pit and pit[sym]["value"]:
            p = pit[sym]["value"]
            L.append(f"• {it['name']} {q}주  {smoney(p, it['cur'])} > {smoney(it['value'], it['cur'])} "
                     f"({pct((it['value'] / p - 1) * 100)}){ret}")
        else:
            L.append(f"• {it['name']} {q}주  {smoney(it['value'], it['cur'])}{ret}")
    if not cur["items"]:
        L.append("보유 종목 없음")
    return L


# ---------------------------------------------------------------- 보유자산 표 (Gate + 토스)
def _w(t):
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in t)


def _table(rows):
    """고정폭 표: 첫 열 왼쪽 정렬, 나머지 오른쪽 정렬"""
    widths = [max(_w(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = []
    for r in rows:
        cells = [r[0] + " " * (widths[0] - _w(r[0]))]
        cells += [" " * (widths[i] - _w(r[i])) + r[i] for i in range(1, len(r))]
        out.append("  ".join(cells).rstrip())
    return "\n".join(out)


def _p(a, b):
    return pct((b / a - 1) * 100) if a else "-"


def _arrow(a, b):
    if not a:
        return ""
    v = (b / a - 1) * 100
    return f"{'▲' if v >= 0 else '▼'} {abs(v):.2f}%"


HEAD = ["종목", "매수금액", "평가금액", "수익률", "이전금액", "현재금액", "등락률"]


def _since(*prevs):
    ts = [p["t"] for p in prevs if p and p.get("t")]
    return f"직전 조회 {datetime.fromtimestamp(max(ts), KST):%m/%d %H:%M} 대비" if ts else "첫 조회"


def render_portfolio(now, g=None, gp=None, t=None, tp=None, errs=()):
    lines = [f"*💰 보유자산* ({_since(gp, tp)})", "```"]
    # 요약
    summ = []
    if g:
        summ.append(["Gate", f"{money(g['total'])} USDT", _arrow(gp and gp.get('total'), g["total"]) or "첫 조회"])
    if t:
        for c, label in (("KRW", "토스 국내"), ("USD", "토스 미국")):
            v = t["total"].get(c, 0) + t.get("cash", {}).get(c, 0)
            if v or (t.get("buy", {}).get(c)):
                pv = (tp["total"].get(c, 0) + (tp.get("cash") or {}).get(c, 0)) if tp else None
                summ.append([label, smoney(v, c), _arrow(pv, v) or "첫 조회"])
    if summ:
        lines.append(_table(summ))
    # Gate 표
    if g:
        rows = [HEAD]
        ps = (gp or {}).get("spot", {})
        for c, x in sorted(g["spot"].items(), key=lambda kv: -kv[1]["value"]):
            pv = ps.get(c, {}).get("value")
            rows.append([c, "-", money(x["value"]), "-", money(pv) if pv else "-", money(x["value"]), _p(pv, x["value"])])
        f, pf = g["fut"], (gp or {}).get("fut", {})
        ppos = pf.get("pos", {}) if pf else {}
        for k, p in f["pos"].items():
            lev = f"{p['lev']}x" if p["lev"] not in ("", "0", 0) else ""
            name = f"{k.replace('_USDT', '')} {p['side']}{lev}"
            buy = p["value"] * p["entry"] / p["mark"] if p.get("entry") and p.get("mark") else 0
            ev = buy + p["upnl"] if buy else 0
            pev = (buy + ppos[k]["upnl"]) if buy and k in ppos else None
            rows.append([name, money(buy) if buy else "-", money(ev) if ev else "-", _p(buy, ev) if buy else "-",
                         money(pev) if pev else "-", money(ev) if ev else "-", _p(pev, ev) if pev else "-"])
        if f["equity"] and not f["pos"]:
            pe = pf.get("equity") if pf else None
            rows.append(["선물계정", "-", money(f["equity"]), "-", money(pe) if pe else "-", money(f["equity"]), _p(pe, f["equity"])])
        if len(rows) > 1:
            lines += ["", "[Gate · USDT]", _table(rows)]
    # 토스 표
    if t:
        rows = [HEAD]
        pit = (tp or {}).get("items", {})
        for c, label in (("KRW", "[국내주식]"), ("USD", "[미국주식]")):
            its = sorted([(k, x) for k, x in t["items"].items() if x["cur"] == c], key=lambda kv: -kv[1]["value"])
            v, b = t["total"].get(c, 0), t.get("buy", {}).get(c, 0)
            if not its and not v:
                continue
            rows.append([label, "", "", "", "", "", ""])
            for sym, it in its:
                pv = pit.get(sym, {}).get("value")
                rows.append([it["name"], smoney(it["buy"], c) if it["buy"] else "-", smoney(it["value"], c),
                             _p(it["buy"], it["value"]), smoney(pv, c) if pv else "-", smoney(it["value"], c), _p(pv, it["value"])])
            pv = tp and tp["total"].get(c)
            rows.append(["주식 합계", smoney(b, c) if b else "-", smoney(v, c), _p(b, v),
                         smoney(pv, c) if pv else "-", smoney(v, c), _p(pv, v)])
            if c in t.get("cash", {}):
                cv, pc = t["cash"][c], ((tp or {}).get("cash") or {}).get(c)
                rows.append(["현금", "-", smoney(cv, c), "-", smoney(pc, c) if pc is not None else "-", smoney(cv, c), _p(pc, cv)])
                if t.get("pending", {}).get(c):
                    rows.append(["└ 미체결 매수 포함", "-", smoney(t["pending"][c], c), "-", "-", "-", "-"])
                tv = v + cv
                ptv = (pv + pc) if (pv is not None and pv is not False and pc is not None) else None
                rows.append(["총자산", "-", smoney(tv, c), "-", smoney(ptv, c) if ptv else "-", smoney(tv, c), _p(ptv, tv)])
        lines += ["", _table(rows) if len(rows) > 1 else "보유 종목 없음"]
    lines.append("```")
    lines += [f"⚠️ {e}" for e in errs]
    return "\n".join(lines)


def portfolio_table_rows(g=None, gp=None, t=None, tp=None):
    """Slack table 블록용 행: [종목, 매수금액, 평가금액, 수익률, 이전금액, 현재금액, 등락률]"""
    rows = [HEAD]
    if g:
        rows.append(["[Gate · USDT]", "", "", "", "", "", ""])
        ps = (gp or {}).get("spot", {})
        for c, x in sorted(g["spot"].items(), key=lambda kv: -kv[1]["value"]):
            pv = ps.get(c, {}).get("value")
            rows.append([c, "-", money(x["value"]), "-", money(pv) if pv else "-", money(x["value"]), _p(pv, x["value"])])
        f, pf = g["fut"], (gp or {}).get("fut", {})
        ppos = pf.get("pos", {}) if pf else {}
        for k, p in f["pos"].items():
            lev = f"{p['lev']}x" if p["lev"] not in ("", "0", 0) else ""
            buy = p["value"] * p["entry"] / p["mark"] if p.get("entry") and p.get("mark") else 0
            ev = buy + p["upnl"] if buy else 0
            pev = (buy + ppos[k]["upnl"]) if buy and k in ppos else None
            rows.append([f"{k.replace('_USDT', '')} {p['side']}{lev}", money(buy) if buy else "-",
                         money(ev) if ev else "-", _p(buy, ev) if buy else "-",
                         money(pev) if pev else "-", money(ev) if ev else "-", _p(pev, ev) if pev else "-"])
        if f["equity"] and not f["pos"]:
            pe = pf.get("equity") if pf else None
            rows.append(["선물계정", "-", money(f["equity"]), "-", money(pe) if pe else "-", money(f["equity"]), _p(pe, f["equity"])])
    if t:
        pit = (tp or {}).get("items", {})
        for c, label in (("KRW", "[국내주식]"), ("USD", "[미국주식]")):
            its = sorted([(k, x) for k, x in t["items"].items() if x["cur"] == c], key=lambda kv: -kv[1]["value"])
            v, b = t["total"].get(c, 0), t.get("buy", {}).get(c, 0)
            if not its and not v:
                continue
            rows.append([label, "", "", "", "", "", ""])
            for sym, it in its:
                pv = pit.get(sym, {}).get("value")
                rows.append([it["name"], smoney(it["buy"], c) if it["buy"] else "-", smoney(it["value"], c),
                             _p(it["buy"], it["value"]), smoney(pv, c) if pv else "-", smoney(it["value"], c), _p(pv, it["value"])])
            pv = tp and tp["total"].get(c)
            rows.append(["주식 합계", smoney(b, c) if b else "-", smoney(v, c), _p(b, v),
                         smoney(pv, c) if pv else "-", smoney(v, c), _p(pv, v)])
            if c in t.get("cash", {}):
                cv, pc = t["cash"][c], ((tp or {}).get("cash") or {}).get(c)
                rows.append(["현금", "-", smoney(cv, c), "-", smoney(pc, c) if pc is not None else "-", smoney(cv, c), _p(pc, cv)])
                if t.get("pending", {}).get(c):
                    rows.append(["└ 미체결 매수 포함", "-", smoney(t["pending"][c], c), "-", "-", "-", "-"])
                tv = v + cv
                ptv = (pv + pc) if (pv is not None and pv is not False and pc is not None) else None
                rows.append(["총자산", "-", smoney(tv, c), "-", smoney(ptv, c) if ptv else "-", smoney(tv, c), _p(ptv, tv)])
    return rows


def portfolio_summary(g=None, gp=None, t=None, tp=None, errs=()):
    L = [f"*💰 보유자산* ({_since(gp, tp)})"]
    if g:
        L.append(f"Gate  *{money(g['total'])} USDT*  {_arrow(gp and gp.get('total'), g['total']) or '첫 조회'}")
    if t:
        for c, label in (("KRW", "토스 국내"), ("USD", "토스 미국")):
            v = t["total"].get(c, 0) + t.get("cash", {}).get(c, 0)
            if v or t.get("buy", {}).get(c):
                pv = (tp["total"].get(c, 0) + (tp.get("cash") or {}).get(c, 0)) if tp else None
                L.append(f"{label}  *{smoney(v, c)}*  {_arrow(pv, v) or '첫 조회'}")
    L += [f"⚠️ {e}" for e in errs]
    return "\n".join(L)


def table_block(rows):
    cell = lambda x: {"type": "raw_text", "text": str(x) if str(x) else " "}
    return {"type": "table",
            "column_settings": [{"align": "left", "is_wrapped": True}] + [{"align": "right"}] * (len(rows[0]) - 1),
            "rows": [[cell(x) for x in r] for r in rows]}


def mrkdwn(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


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
            if a["market"] == "coin" and cfg.get("spike_alerts", True):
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
        probe = []
        for a in assets:
            if a["market"] == "coin":
                try:
                    probe.append(spike_probe(a, cfg))
                except Exception as e:
                    probe.append(f"• {a['name']}  점검 실패 ({e})")
        if probe:
            post("*🔎 급등·급락 점검* (실제 Gate 데이터, 최근 40분)\n" + "\n".join(probe))
        if os.environ.get("GATE_API_KEY"):
            proxy = (os.environ.get("GATE_PROXY") or "").strip()
            try:
                ip = requests.get("https://api.ipify.org", timeout=15,
                                  proxies={"http": proxy, "https": proxy} if proxy else None).text.strip()
                post(f"🔎 Gate 잔고조회 출구 IP: `{ip}` (프록시 {'사용' if proxy else '미사용'})\n"
                     f"→ Gate API 키의 Bind IP 목록에 이 IP가 있어야 합니다.")
            except Exception as e:
                post(f"🔎 프록시 연결 실패: {type(e).__name__} — GATE_PROXY 값을 확인하세요.")
    tag = f"<@{cfg['slack_mention']}> " if cfg.get("slack_mention") else ""
    if alerts:  # 급등·급락만 멘션(휴대폰 알림), 나머지 알림은 그대로
        spk = [x for x in alerts if x.startswith(("🚀", "🩸"))]
        etc = [x for x in alerts if x not in spk]
        if spk:
            post(tag + "\n".join(spk))
        if etc:
            post("\n".join(etc))
    coins = [a for a in assets if a["market"] == "coin"]
    if mode == "check" and coins and cfg.get("spike_alerts", True) and cfg.get("heartbeat", True):
        # 매 체크마다 결과 표시: 급등락이 없어도 '정상 체크됨'을 알림
        spikes = [x for x in alerts if x.startswith(("🚀", "🩸"))]
        failed = [a["name"] for a in coins if st["fail"].get(a["id"], 0) > 0]
        if not spikes:
            msg = f"✅ {now:%H:%M} 체크 · 급등락 없음 ({len(coins) - len(failed)}/{len(coins)}종목)"
            if failed:
                msg += f" · 조회 실패: {', '.join(failed)}"
            post(msg)
    force = mode in ("report", "test")
    hour_key = now.strftime("%Y%m%d%H")
    if force or st.get("hourly") != hour_key:
        parts = []
        hours = cfg.get("portfolio_hours_kst")  # 보유자산 조회 시각(KST). 없으면 N시간 간격
        if hours is not None:
            due = now.hour in [int(h) for h in hours]
        else:
            due = now.hour % int(cfg.get("portfolio_interval_h", 4)) == 0
        pf_block = None
        if force or due:
            g = t = None
            gp, tp, errs = st.get("portfolio"), st.get("toss"), []
            if os.environ.get("GATE_API_KEY") and cfg.get("portfolio", True):
                try:
                    g = portfolio_snapshot(float(cfg.get("portfolio_min_usdt", 1)))
                    errs += [f"Gate 일부 조회 실패 ({e})" for e in g.get("errs", [])]
                    if not force or "portfolio" not in st:
                        st["portfolio"] = g
                except Exception as e:
                    print("[오류] Gate 보유자산:", type(e).__name__)
                    errs.append(f"Gate 조회 실패 ({str(e)[:160]})")
            if os.environ.get("TOSS_CLIENT_ID") and cfg.get("toss_portfolio", True):
                try:
                    t = toss_snapshot(st)
                    errs += [f"토스 {e}" for e in t.get("errs", [])]
                    if not force or "toss" not in st:
                        st["toss"] = t
                except Exception as e:
                    print("[오류] 토스 조회:", type(e).__name__)
                    errs.append(f"토스 조회 실패 ({str(e)[:160]})")
            if g or t or errs:
                pf_block = (portfolio_summary(g, gp, t, tp, errs),
                            portfolio_table_rows(g, gp, t, tp) if (g or t) else None,
                            render_portfolio(now, g, gp, t, tp, errs))
        if coins and cfg.get("coin_hourly_report", True):
            msg = coin_hourly_report(coins, st, now, force=True)
            if msg:
                parts.append(msg)
        st["hourly"] = hour_key
        head = f"{tag}*🕐 {now:%m/%d %H}:00 정기 알림*"
        if pf_block:
            summary, trows, fallback = pf_block
            blocks = [mrkdwn(head + "\n\n" + summary)]
            if trows and len(trows) > 1:
                blocks.append(table_block(trows))
            if parts:
                blocks.append(mrkdwn("\n\n".join(parts)))
            if not post_blocks(head, blocks):  # 표 블록을 못 쓰는 경우 기존 텍스트 표로
                post(head + "\n\n" + "\n\n".join([fallback] + parts))
        elif parts:
            post(head + "\n\n" + "\n\n".join(parts))
    stock_rows = [(a, q) for a, q in rows if a["market"] != "coin"]
    if stock_rows and (mode in ("report", "test") or report_due(cfg, st, now)):
        post(build_report(stock_rows, now))
    save_state(st)


if __name__ == "__main__":
    main()
