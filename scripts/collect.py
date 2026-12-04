import csv, io, json, os, bisect, datetime, urllib.request, urllib.parse, pathlib

def get(url):
    return urllib.request.urlopen(url, timeout=30).read().decode()

def fred(sid):
    out = {}
    for row in list(csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"))))[1:]:
        try: out[row[0]] = float(row[1])
        except (ValueError, IndexError): pass
    return out

def tail(d, n): return [d[k] for k in sorted(d)[-n:]]

# ---- 한국 금융투자협회 통계 (공공데이터포털, 무료 키 필요) ----
KEY = os.environ.get("DATA_GO_KR_KEY", "")
BASE = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/"
# (오퍼레이션 이름, 값 필드) - 오류가 나면 포털 '상세기능'에서 이름을 확인해 여기만 고치세요
KOFIA = {
    "deposit": ("getSecuritiesMarketTotalCapitalInfo", "invrDpsgAmt"),  # 투자자예탁금
    "credit":  ("getGrantingOfCreditBalanceInfo", "crdTrFingWhl"),      # 신용거래융자
}

# 평균·표준편차를 구하는 기간(영업일). 1년 = 250, 5년 = 1250. 데이터가 더 짧은 지표는 가진 기간만 사용
WIN_KR = 250   # 투자자예탁금, 신용융자 잔고 (시장 규모가 커져 온 지표라 최근 사이클 위주로)
WIN_US = 1250  # VIX, 하이일드 스프레드 (평균으로 되돌아오는 지표라 길게)
WIN = WIN_US

def kofia(name, days=520):
    op, field = KOFIA[name]
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    out, page = {}, 1
    while True:
        q = urllib.parse.urlencode({"serviceKey": urllib.parse.unquote(KEY), "resultType": "json",
                                    "numOfRows": 1000, "pageNo": page, "beginBasDt": start})
        body = json.loads(get(BASE + op + "?" + q))["response"]["body"]
        items = body["items"]["item"] if isinstance(body.get("items"), dict) else []
        if isinstance(items, dict): items = [items]
        for it in items:
            d = it["basDt"]
            out[f"{d[:4]}-{d[4:6]}-{d[6:]}"] = float(str(it[field]).replace(",", ""))
        if not items or page * 1000 >= int(body.get("totalCount", 0)): break
        page += 1
    return out

# ---- 시장 열기 지표: 점수화 없이 실제 수치와 최근 1년 평균을 그대로 제공 ----
UNIT = 1_000_000_000_000  # 금융투자협회 값은 원 단위(조원 = 값/1조). 뉴스 수치와 안 맞으면 이 숫자만 수정

def indicator(name, series, div, unit, nd, hint, win=None):
    ks = sorted(series)[-(win or WIN):]
    vals = [series[k] / div for k in ks]
    cur, avg = vals[-1], sum(vals) / len(vals)
    std = (sum((v - avg) ** 2 for v in vals) / len(vals)) ** .5
    return {"name": name, "unit": unit, "nd": nd, "hint": hint, "asof": ks[-1],
            "cur": round(cur, 3), "avg": round(avg, 3), "std": round(std, 4), "dev": round((cur / avg - 1) * 100, 1) if avg else None,
            "min": round(min(vals), 3), "max": round(max(vals), 3), "n": len(vals), "years": round(len(vals) / 250, 1),
            "series": [round(v, 3) for v in vals]}

def align(series, dates):
    ks = sorted(series); out = []
    for d in dates:
        i = bisect.bisect_right(ks, d) - 1
        out.append(series[ks[i]] if i >= 0 else None)
    return out

def hlabel(v):
    return "냉각" if v < 25 else "다소 냉각" if v < 40 else "평균 수준" if v <= 60 else "다소 과열" if v <= 75 else "과열"

def composite(src, show=90):
    # src: [(지표 통계 dict, 원본 시계열 dict, 나누는 값, 방향(+1: 많을수록 뜨거움 / -1: 낮을수록 뜨거움))]
    # 점수 = 50 + 25 x (방향 x (값-1년평균)/표준편차), 단 ±2 표준편차에서 자름 -> 0~100, 50 = 1년 평균
    dates = sorted(src[0][1])[-show:]
    def score(st, v, sign):
        if v is None or not st["std"]: return None
        return 50 + 25 * max(-2, min(2, sign * (v - st["avg"]) / st["std"]))
    cols = [[score(st, None if v is None else v / div, sign) for v in align(ser, dates)] for st, ser, div, sign in src]
    total = []
    for i in range(len(dates)):
        v = [c[i] for c in cols if c[i] is not None]
        total.append(sum(v) / len(v) if v else None)
    keep = [i for i, v in enumerate(total) if v is not None]
    if not keep: return None
    last = keep[-1]
    return {"asof": dates[last], "latest": round(total[last], 1), "label": hlabel(total[last]),
            "dates": [dates[i] for i in keep], "series": [round(total[i], 1) for i in keep],
            "parts": [{"name": st["name"], "score": round(c[last]) if c[last] is not None else None}
                      for (st, _, _, _), c in zip(src, cols)]}

# ---- 지수 PER: 야후 파이낸스의 ETF trailing PER(현재값만). 지수 자체 PER과는 차이가 있을 수 있음 ----
PER_ETFS = [("S&P 500", "SPY"), ("나스닥 100", "QQQ"), ("다우존스", "DIA"), ("러셀 2000", "IWM")]

# ---- 시총/GDP (버핏 지표 변형): 연준 자금순환의 비금융 기업 주식 시가총액 ÷ 명목 GDP (분기 데이터, FRED 무료) ----
# 뉴스에 나오는 버핏 지표(Wilshire 5000 기준)와 정의가 달라 수치 자체는 다름 -> 같은 정의 안에서 과거 평균과 비교
def qend(d):  # "2026-04-01"(분기 시작일) -> 그 분기의 마지막 날
    y, m = int(d[:4]), int(d[5:7])
    ny, nm = (y + 1, 1) if m + 3 > 12 else (y, m + 3)
    return datetime.date(ny, nm, 1) - datetime.timedelta(days=1)

def qlabel(d): return f"{d[:4]} Q{(int(d[5:7]) - 1) // 3 + 1}"

def buffett_now(eq_last, last_d, gdp_latest):
    """연준 자료는 분기말 기준이라 늦게 나옴 -> 분기말 이후 VTI(미국 전체 주식 ETF) 가격 변화로 현재까지 보정한 추정치"""
    import yfinance as yf
    qe = qend(last_d)
    t = yf.Ticker("VTI")
    h0 = t.history(start=str(qe - datetime.timedelta(days=7)), end=str(qe + datetime.timedelta(days=1)), auto_adjust=False)["Close"]
    h1 = t.history(period="5d", auto_adjust=False)["Close"]
    if h0.empty or h1.empty: raise ValueError("VTI 가격 없음")
    now = eq_last * float(h1.iloc[-1]) / float(h0.iloc[-1]) / 1000 / gdp_latest * 100
    return round(now, 1), str(h1.index[-1].date())

def buffett(warn):
    eq, gdp = fred("NCBEILQ027S"), fred("GDP")        # 단위: 백만 달러 / 십억 달러(연율)
    ds = [d for d in sorted(eq) if d in gdp and d >= "1952-01-01"]   # 1951년 이전은 연 1회 값뿐이라 제외
    if len(ds) < 100: raise ValueError(f"데이터 부족({len(ds)}개)")
    ratio = [eq[d] / 1000 / gdp[d] * 100 for d in ds]
    cur, last = ratio[-1], ds[-1]
    i_min, i_max = ratio.index(min(ratio)), ratio.index(max(ratio))
    out = {"cur": round(cur, 1), "q": qlabel(last), "qasof": str(qend(last)),
           "avg": round(sum(ratio) / len(ratio), 1), "avg10": round(sum(ratio[-40:]) / len(ratio[-40:]), 1),
           "min": round(ratio[i_min], 1), "min_q": qlabel(ds[i_min]), "max": round(ratio[i_max], 1), "max_q": qlabel(ds[i_max]),
           "pct": round(sum(1 for v in ratio if v < cur) / len(ratio) * 100), "n": len(ratio), "since": ds[0][:4],
           "now": None, "now_asof": None}
    try:
        now, asof = buffett_now(eq[last], last, gdp[max(gdp)])
        if 0.5 * cur < now < 2 * cur: out["now"], out["now_asof"] = now, asof
        else: warn.append(f"시총/GDP 추정치 이상({now}) -> 분기 값만 표시")
    except Exception as e: warn.append(f"시총/GDP 현재 추정 실패(분기 값만 표시): {type(e).__name__} {str(e)[:80]}")
    return out


# ---- 한국 국고채 10년 (한국은행 ECOS 시장금리(일별), 무료 인증키 필요) ----
ECOS = os.environ.get("ECOS_KEY", "")

def ecos_kr10(days=400):
    base = "https://ecos.bok.or.kr/api/"
    # 통계표 817Y002 = 시장금리(일별). 항목코드를 이름("국고채(10년)")으로 찾아서 코드가 바뀌어도 대응
    js = json.loads(get(f"{base}StatisticItemList/{ECOS}/json/kr/1/200/817Y002/"))
    if "StatisticItemList" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "항목 목록 응답 오류"))
    cand = [r for r in js["StatisticItemList"]["row"] if "국고채" in r["ITEM_NAME"] and "10년" in r["ITEM_NAME"]]
    if not cand: raise ValueError("국고채(10년) 항목을 찾지 못함")
    code = cand[0]["ITEM_CODE"]
    end = datetime.date.today(); start = end - datetime.timedelta(days=days)
    js = json.loads(get(f"{base}StatisticSearch/{ECOS}/json/kr/1/500/817Y002/D/{start:%Y%m%d}/{end:%Y%m%d}/{code}"))
    if "StatisticSearch" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "시계열 응답 오류"))
    out = {}
    for r in js["StatisticSearch"]["row"]:
        t, v = r.get("TIME", ""), r.get("DATA_VALUE")
        if len(t) == 8 and v not in (None, ""): out[f"{t[:4]}-{t[4:6]}-{t[6:]}"] = float(v)
    if not out: raise ValueError("관측값 없음")
    return out


def etf_pers():
    import time
    import yfinance as yf  # 워크플로에서 pip install yfinance 필요
    out, errs = [], []
    for name, sym in PER_ETFS:
        last = ""
        for attempt in range(3):                       # 야후는 429(요청 제한)가 잦아 재시도
            try:
                pe = yf.Ticker(sym).info.get("trailingPE")
                if isinstance(pe, (int, float)) and 0 < pe < 300:
                    out.append([name, round(float(pe), 2), sym]); last = ""; break
                last = f"{sym}: trailingPE 값 없음"; break
            except Exception as e:
                last = f"{sym}: {type(e).__name__} {str(e)[:80]}"
                time.sleep(5 * (attempt + 1))
        if last: errs.append(last)
        time.sleep(1)
    return out, errs


def main():
    warn = []
    # 환율 (Frankfurter, 일별)
    today = datetime.date.today()
    def frank(days): return json.loads(get(f"https://api.frankfurter.dev/v1/{today - datetime.timedelta(days=days)}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    try: fx = frank(1830)   # 5년 + 여유. 6개월·1년·5년 차트용
    except Exception as e:
        warn.append(f"환율 5년치 실패(최근 90일만 사용): {type(e).__name__} {str(e)[:80]}")
        fx = frank(90)
    krw = {d: r["KRW"] for d, r in fx.items()}; jpy = {d: r["JPY"] for d, r in fx.items()}
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    ds = sorted(krw)
    if len(ds) > 300:   # 날짜는 세 환율이 공유 -> 한 번만 저장
        data_hist = {"dates": ds, "v": [[round(krw[d], 2) for d in ds], [round(jpy[d], 2) for d in ds], [round(cross[d], 2) for d in ds]]}
    else: data_hist = None
    # 금리
    y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
    data = {
        # 각 항목: [이름, 최신값, 최근 40영업일 값, 그 값들의 날짜]
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40), sorted(krw)[-40:]],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40), sorted(jpy)[-40:]],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40), sorted(cross)[-40:]]],
        "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
        "y3": tail({k: v for k, v in y3.items() if k in y10}, 60),
        "m3": tail(m3, 1)[0],
    }
    if data_hist: data["fx_hist"] = data_hist
    # 한국 국고채 10년 (ECOS 키가 없으면 건너뜀)
    kr = None
    if ECOS:
        try:
            kr = ecos_kr10()
            data["kr10"] = {"v": tail(kr, 60), "asof": max(kr)}
        except Exception as e: warn.append(f"한국 10년물 실패: {type(e).__name__} {str(e)[:120]}")
    else: warn.append("ECOS_KEY 없음: 한국 10년물 제외")
    # 금리 1년 차트용 시리즈(날짜 포함): 미국 10년·3개월·10Y-3M 스프레드, 한국 10년, 한미 금리차
    try:
        def lastyear(d):
            ks = sorted(d); lim = (datetime.date.fromisoformat(ks[-1]) - datetime.timedelta(days=365)).isoformat()
            return {k: d[k] for k in ks if k >= lim}
        def pack(d):
            ks = sorted(d); return {"d": ks, "v": [round(d[k], 3) for k in ks]}
        spd = {k: y10[k] - m3[k] for k in y10 if k in m3}   # 10년물 - 3개월물
        yh = {"us10": pack(lastyear(y10)), "us3m": pack(lastyear(m3)), "spread": pack(lastyear(spd))}
        if kr:
            k1 = lastyear(kr); kd = sorted(k1); us = align(y10, kd)
            yh["kr10"] = pack(k1)
            yh["gap"] = pack({d: k1[d] - u for d, u in zip(kd, us) if u is not None})
        data["yh"] = yh
    except Exception as e: warn.append(f"금리 1년 시리즈 실패: {type(e).__name__} {str(e)[:100]}")
    # 시장 열기 지표 + 종합 점수
    mk, src = [], []
    def add(pos, name, series, div, unit, nd, hint, sign, win):
        st = indicator(name, series, div, unit, nd, hint, win)
        mk.insert(min(pos, len(mk)), st); src.insert(min(pos, len(src)), (st, series, div, sign))
    try:
        vix, hy = fred("VIXCLS"), fred("BAMLH0A0HYM2")
        add(9, "VIX (공포지수)", vix, 1, "", 1, "S&P500 옵션이 예상하는 변동성. 낮을수록 시장이 안심, 높을수록 불안", -1, WIN_US)
        add(9, "하이일드 스프레드", hy, 1, "%p", 2, "위험한 회사채와 국채의 금리 차. 좁을수록 위험을 선호, 넓을수록 회피", -1, WIN_US)
    except Exception as e: warn.append(f"FRED 시장지표 실패: {e}")
    if KEY:
        for pos, name, title, hint in ((0, "deposit", "투자자예탁금", "증시 대기 자금. 많을수록 주식을 살 수 있는 현금이 많다는 뜻"),
                                       (1, "credit", "신용융자 잔고", "빚내서 주식을 산 금액. 많을수록 빚투가 많다는 뜻")):
            try: add(pos, title, kofia(name), UNIT, "조원", 1, hint, +1, WIN_KR)
            except Exception as e: warn.append(f"{title} 실패: {e}")
    else: warn.append("DATA_GO_KR_KEY 없음: 한국 지표 제외")
    if mk: data["market"] = mk
    if src:
        try:
            h = composite(src)
            if h: data["heat"] = h
        except Exception as e: warn.append(f"종합 점수 실패: {e}")
    # 지수 PER (야후 파이낸스 ETF trailing PER, 현재값만)
    try:
        pe, errs = etf_pers()
        warn += [f"PER 실패 {e}" for e in errs]
        if pe:
            data["pe"] = pe
            data["pe_meta"] = {"asof": str(today), "note": "ETF(SPY·QQQ·DIA·IWM)의 야후 파이낸스 trailing PER. 지수 자체의 PER과는 계산 방식이 달라 차이가 있을 수 있습니다."}
    except Exception as e: warn.append(f"PER 실패: {type(e).__name__} {str(e)[:120]}")
    # 시총/GDP (버핏 지표 변형, 분기 데이터)
    try: data["buffett"] = buffett(warn)
    except Exception as e: warn.append(f"시총/GDP 실패: {type(e).__name__} {str(e)[:120]}")
    data["meta"] = {"updated": max(krw), "warnings": warn}
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], [m["name"] for m in data.get("market", [])])

if __name__ == "__main__":
    main()import csv, io, json, os, bisect, datetime, urllib.request, urllib.parse, pathlib

def get(url):
    return urllib.request.urlopen(url, timeout=30).read().decode()

def fred(sid):
    out = {}
    for row in list(csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"))))[1:]:
        try: out[row[0]] = float(row[1])
        except (ValueError, IndexError): pass
    return out

def tail(d, n): return [d[k] for k in sorted(d)[-n:]]

# ---- 한국 금융투자협회 통계 (공공데이터포털, 무료 키 필요) ----
KEY = os.environ.get("DATA_GO_KR_KEY", "")
BASE = "https://apis.data.go.kr/1160100/service/GetKofiaStatisticsInfoService/"
# (오퍼레이션 이름, 값 필드) - 오류가 나면 포털 '상세기능'에서 이름을 확인해 여기만 고치세요
KOFIA = {
    "deposit": ("getSecuritiesMarketTotalCapitalInfo", "invrDpsgAmt"),  # 투자자예탁금
    "credit":  ("getGrantingOfCreditBalanceInfo", "crdTrFingWhl"),      # 신용거래융자
}

# 평균·표준편차를 구하는 기간(영업일). 1년 = 250, 5년 = 1250. 데이터가 더 짧은 지표는 가진 기간만 사용
WIN_KR = 250   # 투자자예탁금, 신용융자 잔고 (시장 규모가 커져 온 지표라 최근 사이클 위주로)
WIN_US = 1250  # VIX, 하이일드 스프레드 (평균으로 되돌아오는 지표라 길게)
WIN = WIN_US

def kofia(name, days=520):
    op, field = KOFIA[name]
    start = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
    out, page = {}, 1
    while True:
        q = urllib.parse.urlencode({"serviceKey": urllib.parse.unquote(KEY), "resultType": "json",
                                    "numOfRows": 1000, "pageNo": page, "beginBasDt": start})
        body = json.loads(get(BASE + op + "?" + q))["response"]["body"]
        items = body["items"]["item"] if isinstance(body.get("items"), dict) else []
        if isinstance(items, dict): items = [items]
        for it in items:
            d = it["basDt"]
            out[f"{d[:4]}-{d[4:6]}-{d[6:]}"] = float(str(it[field]).replace(",", ""))
        if not items or page * 1000 >= int(body.get("totalCount", 0)): break
        page += 1
    return out

# ---- 시장 열기 지표: 점수화 없이 실제 수치와 최근 1년 평균을 그대로 제공 ----
UNIT = 1_000_000_000_000  # 금융투자협회 값은 원 단위(조원 = 값/1조). 뉴스 수치와 안 맞으면 이 숫자만 수정

def indicator(name, series, div, unit, nd, hint, win=None):
    ks = sorted(series)[-(win or WIN):]
    vals = [series[k] / div for k in ks]
    cur, avg = vals[-1], sum(vals) / len(vals)
    std = (sum((v - avg) ** 2 for v in vals) / len(vals)) ** .5
    return {"name": name, "unit": unit, "nd": nd, "hint": hint, "asof": ks[-1],
            "cur": round(cur, 3), "avg": round(avg, 3), "std": round(std, 4), "dev": round((cur / avg - 1) * 100, 1) if avg else None,
            "min": round(min(vals), 3), "max": round(max(vals), 3), "n": len(vals), "years": round(len(vals) / 250, 1),
            "series": [round(v, 3) for v in vals]}

def align(series, dates):
    ks = sorted(series); out = []
    for d in dates:
        i = bisect.bisect_right(ks, d) - 1
        out.append(series[ks[i]] if i >= 0 else None)
    return out

def hlabel(v):
    return "냉각" if v < 25 else "다소 냉각" if v < 40 else "평균 수준" if v <= 60 else "다소 과열" if v <= 75 else "과열"

def composite(src, show=90):
    # src: [(지표 통계 dict, 원본 시계열 dict, 나누는 값, 방향(+1: 많을수록 뜨거움 / -1: 낮을수록 뜨거움))]
    # 점수 = 50 + 25 x (방향 x (값-1년평균)/표준편차), 단 ±2 표준편차에서 자름 -> 0~100, 50 = 1년 평균
    dates = sorted(src[0][1])[-show:]
    def score(st, v, sign):
        if v is None or not st["std"]: return None
        return 50 + 25 * max(-2, min(2, sign * (v - st["avg"]) / st["std"]))
    cols = [[score(st, None if v is None else v / div, sign) for v in align(ser, dates)] for st, ser, div, sign in src]
    total = []
    for i in range(len(dates)):
        v = [c[i] for c in cols if c[i] is not None]
        total.append(sum(v) / len(v) if v else None)
    keep = [i for i, v in enumerate(total) if v is not None]
    if not keep: return None
    last = keep[-1]
    return {"asof": dates[last], "latest": round(total[last], 1), "label": hlabel(total[last]),
            "dates": [dates[i] for i in keep], "series": [round(total[i], 1) for i in keep],
            "parts": [{"name": st["name"], "score": round(c[last]) if c[last] is not None else None}
                      for (st, _, _, _), c in zip(src, cols)]}

# ---- 지수 PER: 야후 파이낸스의 ETF trailing PER(현재값만). 지수 자체 PER과는 차이가 있을 수 있음 ----
PER_ETFS = [("S&P 500", "SPY"), ("나스닥 100", "QQQ"), ("다우존스", "DIA"), ("러셀 2000", "IWM")]

# ---- 시총/GDP (버핏 지표 변형): 연준 자금순환의 비금융 기업 주식 시가총액 ÷ 명목 GDP (분기 데이터, FRED 무료) ----
# 뉴스에 나오는 버핏 지표(Wilshire 5000 기준)와 정의가 달라 수치 자체는 다름 -> 같은 정의 안에서 과거 평균과 비교
def qend(d):  # "2026-04-01"(분기 시작일) -> 그 분기의 마지막 날
    y, m = int(d[:4]), int(d[5:7])
    ny, nm = (y + 1, 1) if m + 3 > 12 else (y, m + 3)
    return datetime.date(ny, nm, 1) - datetime.timedelta(days=1)

def qlabel(d): return f"{d[:4]} Q{(int(d[5:7]) - 1) // 3 + 1}"

def buffett_now(eq_last, last_d, gdp_latest):
    """연준 자료는 분기말 기준이라 늦게 나옴 -> 분기말 이후 VTI(미국 전체 주식 ETF) 가격 변화로 현재까지 보정한 추정치"""
    import yfinance as yf
    qe = qend(last_d)
    t = yf.Ticker("VTI")
    h0 = t.history(start=str(qe - datetime.timedelta(days=7)), end=str(qe + datetime.timedelta(days=1)), auto_adjust=False)["Close"]
    h1 = t.history(period="5d", auto_adjust=False)["Close"]
    if h0.empty or h1.empty: raise ValueError("VTI 가격 없음")
    now = eq_last * float(h1.iloc[-1]) / float(h0.iloc[-1]) / 1000 / gdp_latest * 100
    return round(now, 1), str(h1.index[-1].date())

def buffett(warn):
    eq, gdp = fred("NCBEILQ027S"), fred("GDP")        # 단위: 백만 달러 / 십억 달러(연율)
    ds = [d for d in sorted(eq) if d in gdp and d >= "1952-01-01"]   # 1951년 이전은 연 1회 값뿐이라 제외
    if len(ds) < 100: raise ValueError(f"데이터 부족({len(ds)}개)")
    ratio = [eq[d] / 1000 / gdp[d] * 100 for d in ds]
    cur, last = ratio[-1], ds[-1]
    i_min, i_max = ratio.index(min(ratio)), ratio.index(max(ratio))
    out = {"cur": round(cur, 1), "q": qlabel(last), "qasof": str(qend(last)),
           "avg": round(sum(ratio) / len(ratio), 1), "avg10": round(sum(ratio[-40:]) / len(ratio[-40:]), 1),
           "min": round(ratio[i_min], 1), "min_q": qlabel(ds[i_min]), "max": round(ratio[i_max], 1), "max_q": qlabel(ds[i_max]),
           "pct": round(sum(1 for v in ratio if v < cur) / len(ratio) * 100), "n": len(ratio), "since": ds[0][:4],
           "now": None, "now_asof": None}
    try:
        now, asof = buffett_now(eq[last], last, gdp[max(gdp)])
        if 0.5 * cur < now < 2 * cur: out["now"], out["now_asof"] = now, asof
        else: warn.append(f"시총/GDP 추정치 이상({now}) -> 분기 값만 표시")
    except Exception as e: warn.append(f"시총/GDP 현재 추정 실패(분기 값만 표시): {type(e).__name__} {str(e)[:80]}")
    return out


# ---- 한국 국고채 10년 (한국은행 ECOS 시장금리(일별), 무료 인증키 필요) ----
ECOS = os.environ.get("ECOS_KEY", "")

def ecos_kr10(days=400):
    base = "https://ecos.bok.or.kr/api/"
    # 통계표 817Y002 = 시장금리(일별). 항목코드를 이름("국고채(10년)")으로 찾아서 코드가 바뀌어도 대응
    js = json.loads(get(f"{base}StatisticItemList/{ECOS}/json/kr/1/200/817Y002/"))
    if "StatisticItemList" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "항목 목록 응답 오류"))
    cand = [r for r in js["StatisticItemList"]["row"] if "국고채" in r["ITEM_NAME"] and "10년" in r["ITEM_NAME"]]
    if not cand: raise ValueError("국고채(10년) 항목을 찾지 못함")
    code = cand[0]["ITEM_CODE"]
    end = datetime.date.today(); start = end - datetime.timedelta(days=days)
    js = json.loads(get(f"{base}StatisticSearch/{ECOS}/json/kr/1/500/817Y002/D/{start:%Y%m%d}/{end:%Y%m%d}/{code}"))
    if "StatisticSearch" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "시계열 응답 오류"))
    out = {}
    for r in js["StatisticSearch"]["row"]:
        t, v = r.get("TIME", ""), r.get("DATA_VALUE")
        if len(t) == 8 and v not in (None, ""): out[f"{t[:4]}-{t[4:6]}-{t[6:]}"] = float(v)
    if not out: raise ValueError("관측값 없음")
    return out


def etf_pers():
    import time
    import yfinance as yf  # 워크플로에서 pip install yfinance 필요
    out, errs = [], []
    for name, sym in PER_ETFS:
        last = ""
        for attempt in range(3):                       # 야후는 429(요청 제한)가 잦아 재시도
            try:
                pe = yf.Ticker(sym).info.get("trailingPE")
                if isinstance(pe, (int, float)) and 0 < pe < 300:
                    out.append([name, round(float(pe), 2), sym]); last = ""; break
                last = f"{sym}: trailingPE 값 없음"; break
            except Exception as e:
                last = f"{sym}: {type(e).__name__} {str(e)[:80]}"
                time.sleep(5 * (attempt + 1))
        if last: errs.append(last)
        time.sleep(1)
    return out, errs


def main():
    warn = []
    # 환율 (Frankfurter, 일별)
    today = datetime.date.today()
    def frank(days): return json.loads(get(f"https://api.frankfurter.dev/v1/{today - datetime.timedelta(days=days)}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    try: fx = frank(1830)   # 5년 + 여유. 6개월·1년·5년 차트용
    except Exception as e:
        warn.append(f"환율 5년치 실패(최근 90일만 사용): {type(e).__name__} {str(e)[:80]}")
        fx = frank(90)
    krw = {d: r["KRW"] for d, r in fx.items()}; jpy = {d: r["JPY"] for d, r in fx.items()}
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    ds = sorted(krw)
    if len(ds) > 300:   # 날짜는 세 환율이 공유 -> 한 번만 저장
        data_hist = {"dates": ds, "v": [[round(krw[d], 2) for d in ds], [round(jpy[d], 2) for d in ds], [round(cross[d], 2) for d in ds]]}
    else: data_hist = None
    # 금리
    y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
    data = {
        # 각 항목: [이름, 최신값, 최근 40영업일 값, 그 값들의 날짜]
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40), sorted(krw)[-40:]],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40), sorted(jpy)[-40:]],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40), sorted(cross)[-40:]]],
        "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
        "y3": tail({k: v for k, v in y3.items() if k in y10}, 60),
        "m3": tail(m3, 1)[0],
    }
    if data_hist: data["fx_hist"] = data_hist
    # 한국 국고채 10년 (ECOS 키가 없으면 건너뜀)
    kr = None
    if ECOS:
        try:
            kr = ecos_kr10()
            data["kr10"] = {"v": tail(kr, 60), "asof": max(kr)}
        except Exception as e: warn.append(f"한국 10년물 실패: {type(e).__name__} {str(e)[:120]}")
    else: warn.append("ECOS_KEY 없음: 한국 10년물 제외")
    # 금리 1년 차트용 시리즈(날짜 포함): 미국 10년·3개월·10Y-3Y 스프레드, 한국 10년, 한미 금리차
    try:
        def lastyear(d):
            ks = sorted(d); lim = (datetime.date.fromisoformat(ks[-1]) - datetime.timedelta(days=365)).isoformat()
            return {k: d[k] for k in ks if k >= lim}
        def pack(d):
            ks = sorted(d); return {"d": ks, "v": [round(d[k], 3) for k in ks]}
        spd = {k: y10[k] - y3[k] for k in y10 if k in y3}
        yh = {"us10": pack(lastyear(y10)), "us3m": pack(lastyear(m3)), "spread": pack(lastyear(spd))}
        if kr:
            k1 = lastyear(kr); kd = sorted(k1); us = align(y10, kd)
            yh["kr10"] = pack(k1)
            yh["gap"] = pack({d: k1[d] - u for d, u in zip(kd, us) if u is not None})
        data["yh"] = yh
    except Exception as e: warn.append(f"금리 1년 시리즈 실패: {type(e).__name__} {str(e)[:100]}")
    # 시장 열기 지표 + 종합 점수
    mk, src = [], []
    def add(pos, name, series, div, unit, nd, hint, sign, win):
        st = indicator(name, series, div, unit, nd, hint, win)
        mk.insert(min(pos, len(mk)), st); src.insert(min(pos, len(src)), (st, series, div, sign))
    try:
        vix, hy = fred("VIXCLS"), fred("BAMLH0A0HYM2")
        add(9, "VIX (공포지수)", vix, 1, "", 1, "S&P500 옵션이 예상하는 변동성. 낮을수록 시장이 안심, 높을수록 불안", -1, WIN_US)
        add(9, "하이일드 스프레드", hy, 1, "%p", 2, "위험한 회사채와 국채의 금리 차. 좁을수록 위험을 선호, 넓을수록 회피", -1, WIN_US)
    except Exception as e: warn.append(f"FRED 시장지표 실패: {e}")
    if KEY:
        for pos, name, title, hint in ((0, "deposit", "투자자예탁금", "증시 대기 자금. 많을수록 주식을 살 수 있는 현금이 많다는 뜻"),
                                       (1, "credit", "신용융자 잔고", "빚내서 주식을 산 금액. 많을수록 빚투가 많다는 뜻")):
            try: add(pos, title, kofia(name), UNIT, "조원", 1, hint, +1, WIN_KR)
            except Exception as e: warn.append(f"{title} 실패: {e}")
    else: warn.append("DATA_GO_KR_KEY 없음: 한국 지표 제외")
    if mk: data["market"] = mk
    if src:
        try:
            h = composite(src)
            if h: data["heat"] = h
        except Exception as e: warn.append(f"종합 점수 실패: {e}")
    # 지수 PER (야후 파이낸스 ETF trailing PER, 현재값만)
    try:
        pe, errs = etf_pers()
        warn += [f"PER 실패 {e}" for e in errs]
        if pe:
            data["pe"] = pe
            data["pe_meta"] = {"asof": str(today), "note": "ETF(SPY·QQQ·DIA·IWM)의 야후 파이낸스 trailing PER. 지수 자체의 PER과는 계산 방식이 달라 차이가 있을 수 있습니다."}
    except Exception as e: warn.append(f"PER 실패: {type(e).__name__} {str(e)[:120]}")
    # 시총/GDP (버핏 지표 변형, 분기 데이터)
    try: data["buffett"] = buffett(warn)
    except Exception as e: warn.append(f"시총/GDP 실패: {type(e).__name__} {str(e)[:120]}")
    data["meta"] = {"updated": max(krw), "warnings": warn}
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], [m["name"] for m in data.get("market", [])])

if __name__ == "__main__":
    main()
