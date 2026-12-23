import json,sys,os,re,urllib.request,datetime as dt
# usage: python3 pf.py IN_DIR OUT_DIR  (IN_DIR has config.json plan.json ledger.json = sheet values arrays)
I,O=sys.argv[1],sys.argv[2];os.makedirs(O,exist_ok=True)
def rows(n):
    v=json.load(open(f"{I}/{n}.json"));v=v.get("values",v) if isinstance(v,dict) else v
    if not v:return []
    h=[str(x).strip() for x in v[0]];out=[]
    for r in v[1:]:
        if not any(str(c).strip() for c in r):continue
        d={h[i]:(str(r[i]).strip().lstrip("'") if i<len(r) else "") for i in range(len(h))};out.append(d)
    return out
def f(x,d=0.0):
    try:return float(str(x).replace(",",""))
    except:return d
def nd(s):
    s=str(s).strip().replace(".","-").replace("/","-");p=s.split("-")
    return f"{int(p[0]):04d}-{int(p[1]):02d}-{int(p[2]):02d}" if len(p)>=3 and p[0].isdigit() else ""
C={r["key"]:r["value"] for r in rows("config")}
QW,TW,CUT,BUF=f(C.get("qqq_w",.7)),f(C.get("tqqq_w",.3)),f(C.get("trend_cut",.5)),f(C.get("buffer",.03))
ST,SMAX,BAND=f(C.get("stock_target",.2)),f(C.get("stock_max",.3)),f(C.get("band",.10))
START=nd(C.get("start","2026-12-21")) or "2026-12-21"
# 국내 나스닥100 ETF 기본 4종 + config index_kr (6자리 코드만, 숫자로 바뀐 값은 무시)
KRIDX={"379810","368590","133690","367380"}|{x for x in re.split(r"[^0-9]+",str(C.get("index_kr",""))) if len(x)==6}
def iskr(t):return str(t).isdigit() and len(str(t))==6
def grp(t):return "지수" if t in("QQQ","QQQM","TQQQ") or t in KRIDX else ("현금" if t in("SGOV","CASH") else "개별")
plan=[r for r in rows("plan") if r.get("ticker")];led=[r for r in rows("ledger") if r.get("type")]
for r in plan+led:
    for k in ("date","start","end"):
        if r.get(k):r[k]=nd(r[k])
def yh(t,p1=0):
    u=f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?period1={p1}&period2=9999999999&interval=1d&events=div,split"
    for i in range(3):
        try:
            d=json.load(urllib.request.urlopen(urllib.request.Request(u,headers={"User-Agent":"Mozilla/5.0"}),timeout=60))["chart"]["result"][0];break
        except Exception as e:
            if i==2:raise
    q=d["indicators"]["quote"][0]["close"];a=(d["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q
    o={};tz=dt.timezone(dt.timedelta(hours=-5));m=d.get("meta") or {}
    for t_,c,ac in zip(d["timestamp"],q,a):
        k=dt.datetime.fromtimestamp(t_,tz).strftime("%Y-%m-%d")
        if c is None:
            # 마지막 일봉 종가가 비어 있으면 같은 날의 현재가(regularMarketPrice)로 채움
            rp,rt=m.get("regularMarketPrice"),m.get("regularMarketTime")
            if rp and rt and dt.datetime.fromtimestamp(rt,tz).strftime("%Y-%m-%d")==k:c=ac=rp
            else:continue
        o[k]=(c,ac if ac is not None else c)
    # 미국장이 아직 안 끝났으면(동부 16:15 전) 오늘 일봉은 확정 전이라 뺌 → 추세·신호는 확정 종가로만 판단
    now=dt.datetime.now(tz)
    if not str(t).endswith(".KS") and t!="KRW=X" and o and max(o)==now.strftime("%Y-%m-%d") and (now.hour,now.minute)<(16,15):
        del o[max(o)]
    return o
Q=yh("QQQ");dates=sorted(Q);qa=[Q[d][1] for d in dates]
two=int((dt.datetime.now()-dt.timedelta(days=800)).timestamp())
six=int((dt.datetime.now()-dt.timedelta(days=365*6+30)).timestamp())   # 관심 종목: 최근 6년(기준 5년 + 고점 1년)
TQ=yh("TQQQ",two);VX=yh("^VIX",two);FX=yh("KRW=X",two)
def last(m,d):
    ks=[k for k in m if k<=d]
    return m[max(ks)][0] if ks else None
# trend state machine (rule D): over full history
st=1;S=[];MA=[]
for i,d in enumerate(dates):
    ma=sum(qa[i-199:i+1])/200 if i>=199 else None;MA.append(ma)
    if ma:
        if st==1 and qa[i]<ma*(1-BUF):st=0
        elif st==0 and qa[i]>ma*(1+BUF):st=1
    S.append(st)
D=dates[-1];today_state=S[-1];prev_state=S[-2]
tw_now=TW if today_state==1 else TW*(1-CUT)
tickers=sorted({r["ticker"].upper() for r in plan+led if r.get("ticker")}|{"QQQ","TQQQ"})
P={"QQQ":Q,"TQQQ":TQ}
for t in tickers:
    if t not in P:
        try:P[t]=yh(t+".KS" if iskr(t) else t,two)
        except Exception:P[t]={}
tdays=[d for d in dates if d>="2024-01-01"]
# estimated 주식모으기 buys
est=[]
for p in plan:
    s,e=p.get("start") or START,p.get("end") or "9999-12-31";fr=(p.get("freq") or "daily").lower();dy=int(f(p.get("day"),1))
    amt=f(p.get("amount_krw"));t=p["ticker"].upper()
    if amt<=0:continue
    seen=set()
    for d in tdays:
        if d<s or d>e or d>D:continue
        w=dt.date.fromisoformat(d)
        if fr=="weekly":
            k=w.isocalendar()[:2]
            if k in seen or w.isoweekday()<dy:continue
        elif fr=="monthly":
            k=(w.year,w.month)
            if k in seen or w.day<dy:continue
        else:k=d
        seen.add(k)
        px=last(P.get(t,{}),d);fx=last(FX,d)
        if px and fx:est.append({"date":d,"type":"plan_buy","ticker":t,"shares":amt/px if iskr(t) else amt/fx/px,"price_usd":px,"amount_krw":amt})
# holdings: latest snapshot per ticker, then trades after it
H={};real={}
evs=sorted([dict(r,shares=f(r.get("shares")),price_usd=f(r.get("price_usd")),amount_krw=f(r.get("amount_krw"))) for r in led if r["type"] in("buy","sell","snapshot")]+est,key=lambda r:(r["date"],0 if r["type"]=="snapshot" else 1))
snapd={}
for r in evs:
    if r["type"]=="snapshot":snapd[r["ticker"].upper()]=max(snapd.get(r["ticker"].upper(),""),r["date"])
for r in evs:
    t=r["ticker"].upper();h=H.setdefault(t,{"sh":0.0,"cu":0.0,"ck":0.0})
    sd=snapd.get(t,"")
    if r["type"]=="snapshot":
        if r["date"]==sd:H[t]={"sh":r["shares"],"cu":r["shares"]*r["price_usd"],"ck":r["amount_krw"] or r["shares"]*r["price_usd"]*(1 if iskr(t) else (last(FX,r["date"]) or 0))}
        continue
    if r["type"]=="plan_buy" and sd and r["date"]<=sd:continue
    if r["type"]!="plan_buy" and sd and r["date"]<sd:continue
    ak=r["amount_krw"] or r["shares"]*r["price_usd"]*(1 if iskr(t) else (last(FX,r["date"]) or 0))
    if r["type"] in("buy","plan_buy"):h["sh"]+=r["shares"];h["cu"]+=r["shares"]*r["price_usd"];h["ck"]+=ak
    else:
        fr_=r["shares"]/h["sh"] if h["sh"] else 0;bk=h["ck"]*fr_
        y=r["date"][:4]
        if not iskr(t):real[y]=real.get(y,0)+ak-bk   # ISA(국내 상장 ETF) 매도는 해외주식 공제와 무관해서 제외
        h["sh"]-=r["shares"];h["cu"]*=1-fr_;h["ck"]-=bk
fx=last(FX,D) or 0
hold=[]
TS=[r for r in rows("toss") if r.get("symbol")] if os.path.exists(f"{I}/toss.json") else []
tdate=max([nd(r.get("date")) for r in TS] or [""])
SRC="추정 (주식모으기 설정 기준)"
if tdate and tdate>=(dt.date.fromisoformat(D)-dt.timedelta(days=6)).isoformat():
    SRC=f"토스 실제 보유 ({tdate}) + ISA 기록";H={k:v for k,v in H.items() if iskr(k)}
    tsy={r["symbol"].upper() for r in TS}
    H={k:v for k,v in H.items() if k not in tsy}
    for r in TS:
        if nd(r.get("date"))!=tdate:continue
        q=f(r.get("quantity"));val=f(r.get("value"));buy=f(r.get("purchase"));usd=(r.get("currency") or "").upper()=="USD"
        if q<=0:continue
        sym=r["symbol"].upper();k=fx if usd else 1
        if sym=="CASH":
            if val>0:hold.append({"ticker":r.get("name") or "현금","group":"현금","shares":"","avg_usd":"","price_usd":"","value_krw":round(val*k),"cost_krw":round(val*k),"pl_krw":0,"pl_pct":"","usd":val if usd else 0})
            continue
        hold.append({"usd":val if sym=="SGOV" else 0,"ticker":sym if usd else (r.get("name") or sym),"group":grp(sym),"shares":round(q,4),"avg_usd":round(buy/q,2),"price_usd":round(val/q,2),"value_krw":round(val*k),"cost_krw":round(buy*k),"pl_krw":round((val-buy)*k),"pl_pct":round((val/buy-1)*100,2) if buy else ""})
for t,h in H.items():
    if h["sh"]<=1e-9:continue
    px=last(P.get(t,{}),D);v=h["sh"]*px*(1 if iskr(t) else fx) if px else 0
    nm=next((r.get("note") for r in led if r.get("ticker","").upper()==t and r.get("note")),"") if iskr(t) else ""
    hold.append({"ticker":(nm or t) if iskr(t) else t,"group":grp(t),"shares":round(h["sh"],4),"avg_usd":round(h["cu"]/h["sh"],2),"price_usd":round(px,2) if px else "","value_krw":round(v),"cost_krw":round(h["ck"]),"pl_krw":round(v-h["ck"]),"pl_pct":round((v/h["ck"]-1)*100,2) if h["ck"] else ""})
tot=sum(h["value_krw"] for h in hold);cost=sum(h["cost_krw"] for h in hold)
idx=sum(h["value_krw"] for h in hold if h["group"]=="지수");tq=sum(h["value_krw"] for h in hold if h["ticker"]=="TQQQ")
cashv=sum(h["value_krw"] for h in hold if h["group"]=="현금");stk=tot-idx-cashv
# 개별 종목용 대기 자금 = 토스 달러 현금 + SGOV (원화 현금은 따로 표시)
sgov_usd=sum((h.get("usd") or (h["value_krw"]/fx if fx else 0)) for h in hold if h["ticker"]=="SGOV")
usd_cash=sum(h.get("usd",0) for h in hold if h["group"]=="현금" and h["ticker"]!="SGOV")
krw_cash=sum(h["value_krw"] for h in hold if h["group"]=="현금" and h["ticker"]!="SGOV" and not h.get("usd"))
war_usd=usd_cash+sgov_usd
for h in hold:
    h["weight_pct"]=round(h["value_krw"]/tot*100,1) if tot else 0
    h["target_pct"]=round(tw_now*(1-ST)*100,1) if h["ticker"]=="TQQQ" else ""
hold.sort(key=lambda h:-h["value_krw"])
tqp=tq/idx if idx else None;stp=stk/tot if tot else 0
acts=[];y=D[:4];ry=real.get(y,0);ry_kr=0;ry_usd="";RZN=""
# 토스 거래내역으로 계산한 실현손익(realized 탭)이 있으면 그것을 씀: 해외(US)는 양도세 공제 대상, 국내(KR)는 따로 표시
RZ=[r for r in rows("realized") if r.get("year")] if os.path.exists(f"{I}/realized.json") else []
if RZ:
    ry=sum(f(r.get("realized_krw")) for r in RZ if r["year"]==y and r.get("market")=="US")
    ry_kr=sum(f(r.get("realized_krw")) for r in RZ if r["year"]==y and r.get("market")=="KR")
    ry_usd=sum(f(r.get("realized_usd_avg")) for r in RZ if r["year"]==y and r.get("market")=="US")
    RZN=" · ".join(sorted({n for r in RZ if r["year"]==y for n in str(r.get("note","")).split(" · ") if n}))
if today_state!=prev_state:
    tgt=tw_now*idx;move=tq-tgt
    if today_state==0:acts.append(f"추세 이탈: TQQQ 약 {abs(move)/10000:,.0f}만원어치를 팔아 QQQM으로 옮기고, 지수 적립 비율을 1배 {round((1-tw_now)*100)} : TQQQ {round(tw_now*100)}로 바꾸세요.")
    else:acts.append(f"추세 회복: QQQM(또는 신규 적립금) 약 {abs(move)/10000:,.0f}만원어치를 팔아 TQQQ로 옮기고, 지수 적립 비율을 1배 {round((1-tw_now)*100)} : TQQQ {round(tw_now*100)}로 바꾸세요.")
# 리밸런싱: 팔지 않고 새 돈으로만 목표 비율에 맞추는 금액 (세금 없음)
rb_flag,rb_tk,rb_krw=0,"",0
if tqp is not None and abs(tqp-tw_now)>BAND:
    rb_flag=1
    if tqp<tw_now:
        rb_tk="TQQQ";rb_krw=round((tw_now*idx-tq)/(1-tw_now),-4);how=f"토스에서 TQQQ 약 {rb_krw/10000:,.0f}만원 추가 매수"
    else:
        rb_tk="1배";rb_krw=round(tq/tw_now-idx,-4);how=f"ISA에서 국내 나스닥100 ETF(또는 토스 QQQM) 약 {rb_krw/10000:,.0f}만원 추가 매수"
    acts.append(f"리밸런싱: 지수 안 TQQQ 비중 {tqp*100:.0f}% (목표 {tw_now*100:.0f}%). 팔지 않고 맞추려면 {how}. 한 번에 사기 부담되면 주식모으기에서 {'TQQQ' if rb_tk=='TQQQ' else '1배'} 쪽 금액을 늘려 천천히 맞춰도 돼요.")
if stp>SMAX:acts.append(f"개별 종목 비중 {stp*100:.0f}% (상한 {SMAX*100:.0f}%). 개별 종목 추가 매수를 멈추세요.")
# ---- 관심 종목: 종목별 하락 기준 (최근 5년 하락폭 분포의 하위 25%·10%, 데이터 2년 미만이면 -25%·-40%) ----
WL=[r for r in rows("watchlist") if r.get("ticker") and str(r.get("active","Y")).strip().upper()!="N"] if os.path.exists(f"{I}/watchlist.json") else []
room=max(0,SMAX*tot-stk);sig=[["ticker","memo","price","high_12m","dd_pct","tier1_pct","tier2_pct","tier1_price","tier2_price","tier","new","suggest_usd","data_days","note","from_cash_usd","from_sgov_usd"]]
last_ev=""
for w_ in WL:
    t=w_["ticker"].strip().upper()
    try:
        W=yh(t+".KS" if iskr(t) else t,six);wd=sorted(W);wp=[W[d][1] for d in wd];wr=[W[d][0] for d in wd]
    except Exception:
        sig.append([t,w_.get("memo",""),"","","","","","","","","","","","찾을 수 없는 종목","",""]);continue
    if len(wp)<30:sig.append([t,w_.get("memo",""),"","","","","","","","","","",len(wp),"데이터 부족","",""]);continue
    hi=[max(wp[max(0,j-251):j+1]) for j in range(len(wp))];ddl=[wp[j]/hi[j]-1 for j in range(len(wp))]
    look=sorted(ddl[-1260:])
    if len(wp)>=504:t1=look[int(len(look)*0.25)];t2=look[int(len(look)*0.10)];note=""
    else:t1,t2,note=-0.25,-0.40,"상장 2년 미만이라 기본 기준(-25%·-40%) 사용"
    tier=lambda x:2 if x<=t2 else (1 if x<=t1 else 0)
    tn,tp=tier(ddl[-1]),tier(ddl[-2])
    for j in range(1,len(ddl)):
        if tier(ddl[j])>tier(ddl[j-1]):last_ev=max(last_ev,wd[j])
    new=int(tn>tp);r_=wr[-1]/wp[-1]
    sug=round(min(war_usd*(0.25 if tn==1 else 0.5),room/fx if fx else 0),0) if tn else ""
    fc=round(min(sug,usd_cash),0) if tn else "";fs=round(sug-fc,0) if tn else ""   # 달러 현금 먼저, 모자라면 SGOV 매도
    sig.append([t,w_.get("memo",""),round(wr[-1],2),round(hi[-1]*r_,2),round(ddl[-1]*100,1),round(t1*100,1),round(t2*100,1),round(hi[-1]*(1+t1)*r_,2),round(hi[-1]*(1+t2)*r_,2),tn,new,sug,len(wp),note,fc,fs])
    if new:
        how=("개별 종목 상한(30%)에 걸려 이번엔 보류하세요" if not sug else
             f"약 ${sug:,.0f} 매수 검토 — "+(f"달러 현금 ${fc:,.0f}" if fc else "")+(" + " if fc and fs else "")+(f"SGOV ${fs:,.0f}어치를 팔아 마련" if fs else (" 사용" if fc else ""))
             +(" (개별 종목 상한에 걸려 금액을 줄였어요)" if sug<war_usd*(0.25 if tn==1 else 0.5)-1 else ""))
        acts.append(f"매수 신호 {t} {tn}차: 12개월 고점 대비 {ddl[-1]*100:.0f}% (기준 {(t1 if tn==1 else t2)*100:.0f}%). {how}")
if stp>=SMAX and any(r[10]==1 for r in sig[1:]):acts.append("개별 종목 비중이 상한이라 매수 신호가 나와도 추가 매수는 보류하세요.")
vx=[last(VX,d) for d in dates[-2:]]
if vx[0] is not None and vx[1] is not None and vx[1]>=35 and vx[0]<35:acts.append(f"시장 폭락 신호: VIX {vx[1]:.0f}. 관심 종목 매수 기회를 확인하세요.")
days_since=(dt.date.fromisoformat(D)-dt.date.fromisoformat(last_ev)).days if last_ev else ""
i=len(dates)-1;ma=MA[i]
status=[{"date":D,"trend":"정상 (TQQQ 30%)" if today_state==1 else "이탈 (TQQQ 15%)","trend_state":today_state,"changed":int(today_state!=prev_state),"qqq":round(Q[D][0],2),"ma200":round(ma,2),"gap_pct":round((qa[i]/ma-1)*100,2),"exit_below":round(ma*(1-BUF)*Q[D][0]/qa[i],2),"reenter_above":round(ma*(1+BUF)*Q[D][0]/qa[i],2),"vix":round(last(VX,D) or 0,2),"usdkrw":round(fx,1),"total_krw":round(tot),"cost_krw":round(cost),"pl_krw":round(tot-cost),"pl_pct":round((tot/cost-1)*100,2) if cost else "","tqqq_in_index_pct":round(tqp*100,1) if tqp is not None else "","tqqq_target_pct":round(tw_now*100,1),"stock_pct":round(stp*100,1),"stock_target_pct":round(ST*100),"realized_ytd_krw":round(ry),"realized_kr_krw":round(ry_kr),"realized_usd_avg":round(ry_usd,2) if ry_usd!="" else "","realized_note":RZN,"tax_room_krw":round(max(0,2500000-ry)),"actions":" / ".join(acts) or "할 일 없음","source":SRC,"cash_krw":round(cashv),"cash_pct":round(cashv/tot*100,1) if tot else 0,"war_usd":round(war_usd,2),"days_since_signal":days_since,"usd_cash":round(usd_cash,2),"krw_cash":round(krw_cash),"sgov_usd":round(sgov_usd,2),"rebal_flag":rb_flag,"rebal_buy":rb_tk,"rebal_buy_krw":rb_krw}]
mk=[["date","qqq","tqqq","vix","usdkrw","ma200","gap_pct","trend_state"]]
for j in range(max(0,len(dates)-400),len(dates)):
    d=dates[j];r=Q[d][0]/qa[j]
    mk.append(["'"+d,round(Q[d][0],2),round(last(TQ,d) or 0,2),round(last(VX,d) or 0,2),round(last(FX,d) or 0,1),round(MA[j]*r,2) if MA[j] else "",round((qa[j]/MA[j]-1)*100,2) if MA[j] else "",S[j]])
def tab(lst):
    if not lst:return []
    k=list(lst[0]);return [k]+[[("'"+str(x[c]) if c=="date" else x[c]) for c in k] for x in lst]
hk=["ticker","group","shares","avg_usd","price_usd","value_krw","cost_krw","pl_krw","pl_pct","weight_pct","target_pct"]
ml=open(f"{I}/market_last.txt").read().strip() if os.path.exists(f"{I}/market_last.txt") else ""
new=[r for r in mk[1:] if r[0].lstrip("'")>ml]
json.dump(mk if not ml else new,open(f"{O}/market.json","w"),ensure_ascii=False,separators=(",",":"))
json.dump([hk]+[[h[k] for k in hk] for h in hold],open(f"{O}/holdings.json","w"),ensure_ascii=False)
json.dump(tab(status),open(f"{O}/status.json","w"),ensure_ascii=False)
json.dump(sig,open(f"{O}/signals.json","w"),ensure_ascii=False)
w=dt.date.fromisoformat(D)
al={"date":D,"trend_changed":today_state!=prev_state,"actions":acts,"status":status[0],"holdings":hold,"weekly":dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoweekday()==6,"plan_buys_today":[e for e in est if e["date"]==D],"new_signals":[r for r in sig[1:] if r[10]==1]}
json.dump(al,open(f"{O}/alerts.json","w"),ensure_ascii=False,indent=1)
print(json.dumps({k:al[k] for k in("date","trend_changed","actions")},ensure_ascii=False));print(json.dumps(status[0],ensure_ascii=False))
