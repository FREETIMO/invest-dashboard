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
PER_ETFS = [("S&P 500", "SPY"), ("나스닥 100", "QQQ"), ("다우존스", "DIA"), ("러셀 2000", "IWM"), ("KOSPI 200", "069500.KS")]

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
    today = datetime.date.today(); start = today - datetime.timedelta(days=90)
    fx = json.loads(get(f"https://api.frankfurter.dev/v1/{start}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    krw = {d: r["KRW"] for d, r in fx.items()}; jpy = {d: r["JPY"] for d, r in fx.items()}
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    # 금리
    y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
    data = {
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40)],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40)],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40)]],
        "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
        "y3": tail({k: v for k, v in y3.items() if k in y10}, 60),
        "m3": tail(m3, 1)[0],
    }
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
            data["pe_meta"] = {"asof": str(today), "note": "ETF(SPY·QQQ·DIA·IWM·KODEX 200)의 야후 파이낸스 trailing PER. 지수 자체의 PER과는 계산 방식이 달라 차이가 있을 수 있습니다."}
    except Exception as e: warn.append(f"PER 실패: {type(e).__name__} {str(e)[:120]}")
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

# ---- 지수 PER: S&P 500(multpl 월별 표). KOSPI는 KRX 로그인 필요로 제외 ----
import re

def get_ua(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; invest-dashboard)"})
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")

MONTHS = {m: i + 1 for i, m in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split())}

def parse_multpl(html):
    # 표의 "Mon D, YYYY | 값" 행을 모두 읽는다. 최신 행은 값 앞에 † 가 붙은 현재 추정치
    import html as _h
    text = _h.unescape(re.sub(r"<[^>]+>", " ", html))  # &#x2020; 같은 엔티티 안의 숫자를 값으로 오인하지 않도록 변환
    out = {}
    for mon, day, year, val in re.findall(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4})\D{0,80}?(\d+(?:\.\d+)?)", text):
        if mon in MONTHS:
            out[datetime.date(int(year), MONTHS[mon], int(day))] = float(val)
    return out

def sp500_per():
    import time
    errs = []
    for host in ("www.multpl.com", "multpl.com"):          # 한쪽이 막혀도 다른 주소 시도
        for attempt in range(2):                           # 일시적 오류 대비 재시도
            try:
                rows = parse_multpl(get_ua(f"https://{host}/s-p-500-pe-ratio/table/by-month"))
                if len(rows) < 12: raise ValueError(f"표 파싱 실패({len(rows)}행)")
                last = max(rows); cur = rows[last]
                win = [v for d, v in rows.items() if d >= last - datetime.timedelta(days=3650)]
                if not 3 < cur < 200: raise ValueError(f"비정상 PER {cur}")
                return cur, sum(win) / len(win), last.isoformat(), len(win)
            except Exception as e:
                errs.append(f"{host}#{attempt + 1}: {type(e).__name__} {e}")
                time.sleep(3)
    raise RuntimeError(" / ".join(errs))

def main():
    warn = []
    # 환율 (Frankfurter, 일별)
    today = datetime.date.today(); start = today - datetime.timedelta(days=90)
    fx = json.loads(get(f"https://api.frankfurter.dev/v1/{start}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    krw = {d: r["KRW"] for d, r in fx.items()}; jpy = {d: r["JPY"] for d, r in fx.items()}
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    # 금리
    y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
    data = {
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40)],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40)],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40)]],
        "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
        "y3": tail({k: v for k, v in y3.items() if k in y10}, 60),
        "m3": tail(m3, 1)[0],
    }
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
    # 지수 PER (S&P 500만. KOSPI는 KRX 로그인 필요, 나스닥100·다우·러셀2000은 무료 소스 없음)
    pe, notes = [], []
    for name, fn, note in (("S&P 500", sp500_per, "multpl, 최근 12개월 실적(as reported) 기준, 월별 평균"),):
        try:
            cur, avg, asof, n = fn()
            pe.append([name, round(cur, 2), round(avg, 2)])
            notes.append(f"{name}: 기준 {asof} · {note} (10년 평균, 표본 {n}개)")
        except Exception as e: warn.append(f"{name} PER 실패: {e}")
    if pe: data["pe"] = pe; data["pe_meta"] = {"notes": notes}
    data["meta"] = {"updated": max(krw), "warnings": warn}
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], [m["name"] for m in data.get("market", [])])

if __name__ == "__main__":
    main()
