import csv, io, json, os, re, time, bisect, datetime, urllib.request, urllib.parse, pathlib

# 일부 서버(FRED 등)가 파이썬 기본 User-Agent를 403으로 막는 일이 있어 브라우저처럼 보이는 헤더를 보내고, 실패하면 잠깐 쉬었다 다시 시도한다.
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept": "text/csv,text/plain,application/json,*/*", "Accept-Language": "en-US,en;q=0.9"}

def get(url, tries=3):
    last = None
    for i in range(tries):
        try: return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30).read().decode()
        except Exception as e:
            last = e
            if i < tries - 1: time.sleep(3 * (i + 1))
    raise last

def _fred_csv(sid):
    out = {}
    for row in list(csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"))))[1:]:
        try: out[row[0]] = float(row[1])
        except (ValueError, IndexError): pass
    return out

def _fred_txt(sid):      # 같은 데이터의 다른 주소(텍스트 표)
    out = {}
    for ln in get(f"https://fred.stlouisfed.org/data/{sid}.txt").splitlines():
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\S+)", ln)
        if m:
            try: out[m.group(1)] = float(m.group(2))
            except ValueError: pass
    return out

def _fred_api(sid, key):  # 무료 API 키가 있을 때(FRED_API_KEY): 공식 경로라 가장 안정적
    out = {}
    j = json.loads(get(f"https://api.stlouisfed.org/fred/series/observations?series_id={sid}&api_key={key}&file_type=json"))
    for o in j.get("observations", []):
        try: out[o["date"]] = float(o["value"])
        except (ValueError, KeyError): pass
    return out

_fred_fail = 0   # 연속 실패 횟수: 2번 연속 막히면 이번 실행에서는 FRED를 더 시도하지 않는다(시간 낭비 방지)

def fred(sid):
    global _fred_fail
    if _fred_fail >= 2: raise RuntimeError(f"FRED {sid} 건너뜀(앞서 연속 실패)")
    try:
        out = _fred_try(sid); _fred_fail = 0; return out
    except Exception:
        _fred_fail += 1; raise

def _fred_try(sid):
    key = os.environ.get("FRED_API_KEY", "").strip()
    fns = ([lambda: _fred_api(sid, key)] if key else []) + [lambda: _fred_csv(sid), lambda: _fred_txt(sid)]
    errs = []
    for f in fns:
        try:
            out = f()
            if out: return out
            errs.append("빈 응답")
        except Exception as e: errs.append(f"{type(e).__name__} {str(e)[:50]}")
    raise RuntimeError(f"FRED {sid} 실패: " + " / ".join(errs))

def tail(d, n): return [d[k] for k in sorted(d)[-n:]]

def vix_series(warn):
    """VIX: FRED 장기 이력 + 야후 ^VIX 최근 값으로 최신화(FRED는 1일 이상 늦음). 야후 실패 시 FRED만 사용."""
    ser = fred("VIXCLS")
    try:
        import yfinance as yf
        from zoneinfo import ZoneInfo
        h = yf.Ticker("^VIX").history(period="1mo", auto_adjust=False)["Close"].dropna()
        now = datetime.datetime.now(ZoneInfo("America/New_York"))
        for d, v in h.items():
            k = d.strftime("%Y-%m-%d")
            if k == now.strftime("%Y-%m-%d") and (now.hour, now.minute) < (16, 30): continue   # 장중 미완성 값 제외
            ser[k] = float(v)
    except Exception as e:
        warn.append(f"VIX 야후 보강 실패(FRED 값 사용, 1~2일 지연 가능): {type(e).__name__} {str(e)[:60]}")
    return ser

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
    th = thin(series)                                  # 차트용 전체 이력(최근 1년 일별 · 이후 주별 · 5년 이전 월별)
    return {"name": name, "unit": unit, "nd": nd, "hint": hint, "asof": ks[-1],
            "cur": round(cur, 3), "avg": round(avg, 3), "std": round(std, 4), "dev": round((cur / avg - 1) * 100, 1) if avg else None,
            "win": win or WIN, "min": round(min(vals), 3), "max": round(max(vals), 3), "n": len(vals), "years": round(len(vals) / 250, 1),
            "hist": {"d": list(th), "v": [round(v / div, 3) for v in th.values()]}}

def align(series, dates):
    ks = sorted(series); out = []
    for d in dates:
        i = bisect.bisect_right(ks, d) - 1
        out.append(series[ks[i]] if i >= 0 else None)
    return out

def hlabel(v):
    return "냉각" if v < 25 else "다소 냉각" if v < 40 else "평균 수준" if v <= 60 else "다소 과열" if v <= 75 else "과열"

HEAT_DAYS = 1830   # 종합 열기 차트 이력 길이(약 5년)
HEAT_MINOBS = 120  # 지표 하나를 점수에 쓰려면 그 시점까지 최소 이 정도(약 6개월) 관측값이 있어야 함
HEAT_MININD = 2    # 한 시점에 쓸 수 있는 지표가 이 개수 미만이면 그 날은 비움

def heat_history(src):
    """종합 열기 점수의 장기 이력. 각 시점마다 '그 시점까지의 직전 win개 관측'(예탁금·신용융자 1년, VIX·하이일드 5년)의
    평균·표준편차로 점수를 매긴다(미래 정보를 쓰지 않음). 데이터가 없는 구간은 그 지표를 빼고 남은 지표로 평균.
    반환: ({"d","v","n"(그날 쓰인 지표 수)}, [{"name","from"(그 지표가 처음 점수에 쓰인 날)}])"""
    base = []
    for st, ser, div, sign in src:
        ks = sorted(ser); vals = [ser[k] / div for k in ks]
        S, Q = [0.0], [0.0]
        for v in vals: S.append(S[-1] + v); Q.append(Q[-1] + v * v)
        base.append((st, ks, vals, S, Q, sign, st.get("win") or WIN))
    last = max(b[1][-1] for b in base)
    c0 = (datetime.date.fromisoformat(last) - datetime.timedelta(days=HEAT_DAYS)).isoformat()
    dates = [d for d in sorted(base[0][1]) if d >= c0]
    for b in base[1:]:
        dates = sorted(set(dates) | {d for d in b[1] if d >= c0})
    def sc(b, d):
        st, ks, vals, S, Q, sign, win = b
        i = bisect.bisect_right(ks, d)
        if i < HEAT_MINOBS: return None
        if (datetime.date.fromisoformat(d) - datetime.date.fromisoformat(ks[i - 1])).days > 10: return None  # 자료가 끊긴 지표
        j = max(0, i - win); n = i - j
        avg = (S[i] - S[j]) / n; sd = max(0.0, (Q[i] - Q[j]) / n - avg * avg) ** .5
        if not sd: return None
        return 50 + 25 * max(-2, min(2, sign * (vals[i - 1] - avg) / sd))
    out, first, rows = {}, [None] * len(base), {}
    for d in dates:
        v, row = [], []
        for k, b in enumerate(base):
            x = sc(b, d)
            row.append(x)
            if x is not None:
                v.append(x)
                if first[k] is None: first[k] = d
        if len(v) >= HEAT_MININD: out[d] = (sum(v) / len(v), len(v)); rows[d] = row
    if not out: return None, []
    th = thin({d: x[0] for d, x in out.items()})
    return ({"d": list(th), "v": [round(x, 1) for x in th.values()], "n": [out[d][1] for d in th],
             "p": [{"name": b[0]["name"], "v": [None if rows[d][k] is None else round(rows[d][k], 1) for d in th]} for k, b in enumerate(base)]},
            [{"name": b[0]["name"], "from": first[k]} for k, b in enumerate(base)])

def fill_stale(mk, old_mk):
    """이번에 수집한 지표(mk)에 없는 지표는 지난번 값을 같은 자리에 끼워 넣고 stale 표시를 붙인다(화면에서 카드가 통째로 사라지지 않게)."""
    out = [{k: v for k, v in m.items() if k != "stale"} for m in mk]
    have = {m.get("name") for m in out}
    for i, m in enumerate(old_mk or []):
        if m.get("name") and m["name"] not in have:
            out.insert(min(i, len(out)), {**m, "stale": True}); have.add(m["name"])
    return out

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
    hist, cov = heat_history(src)
    return {"asof": dates[last], "latest": round(total[last], 1), "label": hlabel(total[last]),
            "hist": hist, "cov": cov,
            "dates": [dates[i] for i in keep], "series": [round(total[i], 1) for i in keep],
            "parts": [{"name": st["name"], "asof": st.get("asof"), "score": round(c[last]) if c[last] is not None else None}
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
    h0 = t.history(start=str(qe - datetime.timedelta(days=7)), end=str(qe + datetime.timedelta(days=1)), auto_adjust=False)["Close"].dropna()
    h1 = t.history(period="5d", auto_adjust=False)["Close"].dropna()   # 야후가 오늘 행을 NaN으로 줄 때가 있어 제외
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

def ecos_fetch(table, cyc, code, days, page=1000):
    """ECOS 시계열을 페이지로 나눠 가져옴(긴 기간). 첫 페이지 오류는 예외, 이후 페이지 오류는 거기까지만 사용."""
    base = "https://ecos.bok.or.kr/api/"
    end = datetime.date.today(); start = end - datetime.timedelta(days=days)
    out, i = {}, 1
    for _ in range(40):
        js = json.loads(get(f"{base}StatisticSearch/{ECOS}/json/kr/{i}/{i + page - 1}/{table}/{cyc}/{start:%Y%m%d}/{end:%Y%m%d}/{code}"))
        if "StatisticSearch" not in js:
            if i == 1: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "시계열 응답 오류"))
            break
        rows = js["StatisticSearch"]["row"]
        for r in rows:
            t, v = r.get("TIME", ""), r.get("DATA_VALUE")
            if len(t) == 8 and v not in (None, ""): out[f"{t[:4]}-{t[4:6]}-{t[6:]}"] = float(v)
        if len(rows) < page: break
        i += page
    if not out: raise ValueError("관측값 없음")
    return out


def ecos_kr10(days=400):
    base = "https://ecos.bok.or.kr/api/"
    # 통계표 817Y002 = 시장금리(일별). 항목코드를 이름("국고채(10년)")으로 찾아서 코드가 바뀌어도 대응
    js = json.loads(get(f"{base}StatisticItemList/{ECOS}/json/kr/1/200/817Y002/"))
    if "StatisticItemList" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "항목 목록 응답 오류"))
    cand = [r for r in js["StatisticItemList"]["row"] if "국고채" in r["ITEM_NAME"] and "10년" in r["ITEM_NAME"]]
    if not cand: raise ValueError("국고채(10년) 항목을 찾지 못함")
    code = cand[0]["ITEM_CODE"]
    return ecos_fetch("817Y002", "D", code, days)


# ---- 일본 국채 10년 (일본 재무성 공개 CSV, 일별, 키 불필요) ----
JP_BASE = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/"
JP_URLS = [JP_BASE + "historical/jgbcme_all.csv",   # 1974년~ 과거 전체
           JP_BASE + "jgbcme.csv"]                  # 이번 달 최신 (둘을 합쳐서 사용)

def getb(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=60).read().decode("cp932", errors="replace")

def jgb_csv(url):
    rows = list(csv.reader(io.StringIO(getb(url))))
    hi = next(i for i, r in enumerate(rows) if r and r[0].strip().lower().startswith("date"))
    col = [c.strip() for c in rows[hi]].index("10Y")
    out = {}
    for r in rows[hi + 1:]:
        try:
            y, m, d = r[0].strip().split("/")
            out[f"{int(y):04d}-{int(m):02d}-{int(d):02d}"] = float(r[col])
        except (ValueError, IndexError): pass       # 결측("-"), 빈 줄, 안내 문구는 건너뜀
    return out

def jgb10(warn):
    out = {}
    for url in JP_URLS:
        try: out.update(jgb_csv(url))               # 뒤 파일(최신)이 앞 파일 값을 덮어씀
        except Exception as e: warn.append(f"일본 10년물 {url.rsplit('/', 1)[-1]} 실패: {type(e).__name__} {str(e)[:80]}")
    if not out: raise ValueError("두 파일 모두 실패")
    return out


# ---- 원자재: 금·은·WTI 원유 (야후 파이낸스 선물 최근월물 연속 시세, 최근 5년 일별) ----
COMMODITIES = [("금", "GC=F", "USD/온스"), ("은", "SI=F", "USD/온스"), ("WTI 원유", "CL=F", "USD/배럴"), ("구리", "HG=F", "USD/파운드")]
XASSETS = [("달러 인덱스(DXY)", "DX-Y.NYB", "지수"), ("비트코인", "BTC-USD", "USD")]

def commodities(warn, lst=None):
    import time
    import yfinance as yf
    out = []
    for name, sym, unit in (lst or COMMODITIES):
        series, err = None, ""
        for attempt in range(3):                       # 야후는 요청 제한이 잦아 재시도
            try:
                h = yf.Ticker(sym).history(period="max", auto_adjust=False)["Close"].dropna()
                if len(h) > 200:
                    series = {d.strftime("%Y-%m-%d"): float(v) for d, v in h.items()}
                    break
                err = f"{sym}: 데이터 부족({len(h)})"
            except Exception as e:
                err = f"{sym}: {type(e).__name__} {str(e)[:80]}"
            time.sleep(5 * (attempt + 1))
        if series is None and sym == "CL=F":           # WTI만 FRED(미국 에너지정보청) 대체 경로가 있음
            try:
                f = fred("DCOILWTICO"); series = {k: f[k] for k in sorted(f)[-1300:]}
                warn.append("WTI: 야후 실패 -> FRED(EIA) 값 사용(약 1주 지연)")
            except Exception as e: err += f" / FRED {type(e).__name__}"
        if series is None: warn.append(f"원자재 실패 {err}"); continue
        ks = sorted(series)
        rd = lambda v: round(v, 4 if abs(v) < 10 else 2)
        last, prev = rd(series[ks[-1]]), rd(series[ks[-2]])
        th = thin(series)                              # 전체 기간 보관(최근 1년 일별 · 이후 주별 · 5년 이전 월별)
        out.append({"name": name, "unit": unit, "sym": sym, "asof": ks[-1], "last": last, "prev": prev,
                    "d": list(th), "v": [rd(v) for v in th.values()]})
        time.sleep(1)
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


IDX_SYMS = [("S&P 500", "^GSPC"), ("나스닥 종합", "^IXIC"), ("다우존스", "^DJI"), ("러셀 2000", "^RUT")]


def idx_ath(warn):
    """지수 현재값과 사상 최고점(종가 기준, 야후 전체 이력) 대비 하락률."""
    import time
    import yfinance as yf
    out = {}
    for name, sym in IDX_SYMS:
        for attempt in range(3):
            try:
                h = yf.Ticker(sym).history(period="max", auto_adjust=False)["Close"].dropna()
                if len(h) < 20: raise ValueError("데이터 부족")
                hi = h.idxmax()
                last = float(h.iloc[-1])
                out[name] = {"sym": sym, "last": round(last, 2), "ath": round(float(h.max()), 2),
                             "ath_d": hi.strftime("%Y-%m-%d"), "d": h.index[-1].strftime("%Y-%m-%d"),
                             "dd": round((last / float(h.max()) - 1) * 100, 2)}
                break
            except Exception as e:
                if attempt == 2: warn.append(f"지수 최고점 {sym} 실패: {type(e).__name__} {str(e)[:80]}")
                else: time.sleep(5 * (attempt + 1))
        time.sleep(1)
    return out


BRD_SECTORS = [("기술", "XLK"), ("금융", "XLF"), ("헬스케어", "XLV"), ("경기소비재", "XLY"), ("필수소비재", "XLP"), ("에너지", "XLE"),
               ("산업재", "XLI"), ("유틸리티", "XLU"), ("소재", "XLB"), ("부동산", "XLRE"), ("커뮤니케이션", "XLC")]
# 내 관심 테마 ETF: 여기만 고치면 카드의 "내 관심 테마" 목록이 바뀝니다 (이름, 티커)
BRD_THEMES = [("우주", "UFO"), ("항공우주·방산", "ITA"), ("반도체", "SMH")]
# (이름, 분자 ETF, 분모 ETF): 비율이 오르면 분자가 상대적으로 강한 것
BRD_PAIRS = [("시장 폭 · 동일가중 ÷ 시가총액가중", "RSP", "SPY"), ("소형주 ÷ 대형주", "IWM", "SPY"),
             ("성장주 ÷ 가치주", "IWF", "IWD"), ("경기소비재 ÷ 필수소비재", "XLY", "XLP"),
             ("신용 위험선호 · 하이일드 ÷ 국채", "HYG", "IEF"), ("고변동 ÷ 저변동", "SPHB", "SPLV")]
BRD_WIN = {"1w": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 252, "2y": 504, "5y": 1260}
BRD_SHIFT = 21   # "한 달 전 순위"를 만들 때 뒤로 미루는 거래일 수


def _brd_returns(dates, vals, ytd=True, shift=0):
    """(날짜 리스트, 값 리스트) -> 기간별 수익률(%). shift>0이면 그만큼 거래일 전에 끝나는 구간의 수익률."""
    out = {}
    if shift:
        dates, vals = dates[:-shift], vals[:-shift]
    n = len(vals)
    if n < 2: return out
    last = vals[-1]
    for k, w in BRD_WIN.items():
        if n > w: out[k] = round((last / vals[n - 1 - w] - 1) * 100, 2)
    if ytd and not shift:
        y = dates[-1][:4]
        prev = [v for d, v in zip(dates, vals) if d[:4] < y]
        if prev: out["ytd"] = round((last / prev[-1] - 1) * 100, 2)
    return out


def _pct_rank(vals, n):
    """현재 값(vals[-1])이 최근 n개 값 중 몇 % 위치인지(0~100)."""
    w = vals[-n:]
    return round(sum(1 for x in w if x <= vals[-1]) / len(w) * 100)


def breadth(warn):
    """시장 내부: 섹터·테마 ETF 수익률, 이동평균 위치, 대형/소형·성장/가치·시장 폭·위험선호 비율(야후 ETF 총수익 기준, 약 5년 일봉)."""
    import time
    import yfinance as yf
    syms = sorted({s for _, s in BRD_SECTORS} | {s for _, s in BRD_THEMES} | {x for _, a, b in BRD_PAIRS for x in (a, b)})
    px = {}
    for sym in syms:
        for attempt in range(3):
            try:
                h = yf.Ticker(sym).history(period="5y", auto_adjust=True)["Close"].dropna()
                if len(h) < 70: raise ValueError(f"데이터 부족({len(h)})")
                px[sym] = {d.strftime("%Y-%m-%d"): float(v) for d, v in h.items()}
                break
            except Exception as e:
                if attempt == 2: warn.append(f"시장 내부 {sym} 실패: {type(e).__name__} {str(e)[:80]}")
                else: time.sleep(5 * (attempt + 1))
        time.sleep(1)
    if "SPY" not in px: return None
    def series(sym):
        d = sorted(px[sym]); return d, [px[sym][k] for k in d]
    def item(name, sym, ma=False):
        d, v = series(sym)
        o = {"n": name, "sym": sym, "r": _brd_returns(d, v)}
        rp = _brd_returns(d, v, ytd=False, shift=BRD_SHIFT)
        if rp: o["rp"] = rp
        if ma and len(v) >= 200:
            last = v[-1]
            o["m50"] = last > sum(v[-50:]) / 50
            o["m200"] = last > sum(v[-200:]) / 200
            o["dd"] = round((last / max(v[-252:]) - 1) * 100, 2)
        return o
    out = {"asof": max(px["SPY"]), "bm": {"sym": "SPY", "r": _brd_returns(*series("SPY"))}, "sec": [], "thm": [], "pairs": []}
    for name, sym in BRD_SECTORS:
        if sym in px and len(px[sym]) >= 130: out["sec"].append(item(name, sym, True))
    for name, sym in BRD_THEMES:
        if sym in px: out["thm"].append(item(name, sym))
    for name, a, b in BRD_PAIRS:
        if a not in px or b not in px: continue
        ds = sorted(set(px[a]) & set(px[b]))
        if len(ds) < 130: continue
        v = [px[a][k] / px[b][k] for k in ds]
        o = {"n": name, "a": a, "b": b, "r": _brd_returns(ds, v), "d": ds, "v": [round(x, 5) for x in v]}
        o["p2"] = _pct_rank(v, 504)
        if len(v) >= 900: o["p5"] = _pct_rank(v, 1260)
        out["pairs"].append(o)
    # ---- 섹터·테마의 "S&P 500 대비 상대 성과"(마우스 올리면 뜨는 작은 차트용)와 "200일선 위 섹터 수" 추이 ----
    try:
        items = out["sec"] + out["thm"]
        cd = set(px["SPY"])
        for it in items: cd &= set(px[it["sym"]])
        cd = sorted(cd)
        if len(cd) >= 260 and items:
            out["cd"] = cd
            sp = px["SPY"]
            for it in items:
                s = px[it["sym"]]
                it["rs"] = [round(100 * (s[d] / s[cd[0]]) / (sp[d] / sp[cd[0]]), 2) for d in cd]
            secs = [px[it["sym"]] for it in out["sec"]]
            if len(cd) > 210 and secs:
                cum = []
                for s_ in secs:
                    acc, cs = 0.0, [0.0]
                    for d in cd:
                        acc += s_[d]; cs.append(acc)
                    cum.append(cs)
                ns = []
                for i in range(199, len(cd)):
                    ns.append(sum(1 for s_, cs in zip(secs, cum) if s_[cd[i]] > (cs[i + 1] - cs[i - 199]) / 200))
                out["br"] = {"d": cd[199:], "n": ns, "t": len(secs), "sp": [round(sp[d], 2) for d in cd[199:]]}
            for p in out["pairs"]:
                if p["d"] == cd: del p["d"]   # 날짜가 같으면 중복 저장하지 않음(클라이언트가 cd를 씀)
    except Exception as e:
        warn.append(f"시장 내부 추이 계산 실패: {type(e).__name__} {str(e)[:80]}")
    # ---- 빠진 항목(화면에 안내) ----
    miss = [s for s in syms if s not in px]
    for name, a, b in BRD_PAIRS:
        if a in px and b in px and not any(p["a"] == a and p["b"] == b for p in out["pairs"]): miss.append(f"{name}(데이터 부족)")
    if miss: out["miss"] = miss
    return out


IDXM_SYMS = [("S&P 500", "^GSPC"), ("나스닥 종합", "^IXIC"), ("코스피", "^KS11")]

def idx_monthly(warn):
    """기록 탭 분위기 차트에 겹칠 월말 종가(2015년~). 야후 월봉이 아니라 일봉을 월말값으로 직접 묶는다."""
    import time
    import yfinance as yf
    out = {}
    for name, sym in IDXM_SYMS:
        for attempt in range(3):
            try:
                h = yf.Ticker(sym).history(period="max", auto_adjust=False)["Close"].dropna()
                h = h[h.index >= "2015-01-01"] if getattr(h.index, "tz", None) is None else h[h.index.strftime("%Y-%m-%d") >= "2015-01-01"]
                if len(h) < 30: raise ValueError("데이터 부족")
                g = h.groupby(h.index.strftime("%Y-%m")).last()
                out[name] = {"sym": sym, "asof": h.index[-1].strftime("%Y-%m-%d"), "m": list(g.index), "v": [round(float(x), 2) for x in g.values]}
                break
            except Exception as e:
                if attempt == 2: warn.append(f"월별 지수 {sym} 실패: {type(e).__name__} {str(e)[:80]}")
                else: time.sleep(5 * (attempt + 1))
        time.sleep(1)
    return out


# ---- 경기·물가·정책금리 (FRED 무료 + 한국은행 ECOS 기준금리) ----
def monthly_yoy(d):
    return {k: (v / d[f"{int(k[:4]) - 1}{k[4:]}"] - 1) * 100 for k, v in d.items() if f"{int(k[:4]) - 1}{k[4:]}" in d}

def last_n(d, n): return {k: d[k] for k in sorted(d)[-n:]}
def thin(d):
    """긴 시계열 압축: 최근 1년은 일별, 1~5년 전은 주별, 5년 이전은 월별(각 구간의 마지막 관측값)."""
    ks = sorted(d)
    if not ks: return {}
    last = datetime.date.fromisoformat(ks[-1])
    c1, c5 = (last - datetime.timedelta(days=365)).isoformat(), (last - datetime.timedelta(days=1826)).isoformat()
    keep = {}
    for k in ks:
        if k >= c1: g = k
        elif k >= c5:
            y, w, _ = datetime.date.fromisoformat(k).isocalendar(); g = f"w{y}-{w:02d}"
        else: g = "m" + k[:7]
        keep[g] = k
    return {k: d[k] for k in sorted(keep.values())}

def pk(d, nd=2):
    ks = sorted(d); return {"d": ks, "v": [round(d[k], nd) for k in ks]}

def bok_rate(days=9500):
    base = "https://ecos.bok.or.kr/api/"
    js = json.loads(get(f"{base}StatisticItemList/{ECOS}/json/kr/1/100/722Y001/"))
    if "StatisticItemList" not in js: raise ValueError(js.get("RESULT", {}).get("MESSAGE", "항목 목록 응답 오류"))
    cand = [r for r in js["StatisticItemList"]["row"] if "기준금리" in r["ITEM_NAME"]]
    if not cand: raise ValueError("기준금리 항목을 찾지 못함")
    code = cand[0]["ITEM_CODE"]
    return ecos_fetch("722Y001", "D", code, days)

def econ(warn):
    items = []
    def add(t, big, note, ser, nd, unit, zero=None, mult=1):
        it = {"t": t, "big": big, "note": note, "h": pk(ser, nd), "mult": mult, "nd": nd, "unit": unit}
        if zero: it["zero"] = zero
        items.append(it)
    def ym(k): return k[:7]
    for t, sid in (("미국 소비자물가 CPI (전년 대비)", "CPIAUCSL"), ("미국 근원 PCE 물가 (전년 대비)", "PCEPILFE")):
        try:
            lv = fred(sid); y = monthly_yoy(lv); ks = sorted(y); k = ks[-1]
            mom = (lv[k] / lv[sorted(lv)[-2]] - 1) * 100
            add(t, f"{y[k]:.1f}%", f"기준 {ym(k)} · 전월 대비 {mom:+.2f}% · 발표 시차 약 2~4주", thin(y), 1, "%")
        except Exception as e: warn.append(f"{t} 실패: {type(e).__name__} {str(e)[:80]}")
    try:
        u = fred("UNRATE"); k = sorted(u)[-1]
        add("미국 실업률", f"{u[k]:.1f}%", f"기준 {ym(k)} · 오를수록 경기 둔화 신호", thin(u), 1, "%")
    except Exception as e: warn.append(f"실업률 실패: {type(e).__name__} {str(e)[:80]}")
    try:
        pl = fred("PAYEMS"); ks = sorted(pl)
        df = {ks[i]: pl[ks[i]] - pl[ks[i - 1]] for i in range(1, len(ks))}
        k = sorted(df)[-1]
        add("미국 비농업 고용 (전월 대비 증감)", f"{df[k]:+,.0f}천명", f"기준 {ym(k)} · 속보치 이후 수정될 수 있음", thin(df), 0, "천명", "점선 = 0 · 마이너스 = 고용 감소")
    except Exception as e: warn.append(f"비농업 고용 실패: {type(e).__name__} {str(e)[:80]}")
    try:
        rr = fred("DFII10"); k = sorted(rr)[-1]
        add("미국 10년 실질금리 (TIPS)", f"{rr[k]:.2f}%", f"기준 {k} · 물가를 뺀 실제 금리. 높을수록 성장주·금·비트코인에 불리", thin(rr), 2, "%")
    except Exception as e: warn.append(f"실질금리 실패: {type(e).__name__} {str(e)[:80]}")
    try:
        be = fred("T10YIE"); k = sorted(be)[-1]
        add("미국 10년 기대인플레이션 (BEI)", f"{be[k]:.2f}%", f"기준 {k} · 채권시장이 예상하는 향후 10년 평균 물가", thin(be), 2, "%")
    except Exception as e: warn.append(f"기대인플레이션 실패: {type(e).__name__} {str(e)[:80]}")
    try:
        m2 = fred("M2SL"); y = monthly_yoy(m2); k = sorted(y)[-1]
        add("미국 M2 통화량 (전년 대비)", f"{y[k]:+.1f}%", f"기준 {ym(k)} · 시중 통화량 증가율. 오를수록 유동성 확대 · 발표 시차 약 1개월", thin(y), 1, "%", "점선 = 0 · 마이너스 = 통화량 감소", )
    except Exception as e: warn.append(f"M2 실패: {type(e).__name__} {str(e)[:80]}")
    us_hi = None
    try:
        hi, lo = fred("DFEDTARU"), fred("DFEDTARL"); k = sorted(hi)[-1]; us_hi = hi[k]
        add("미국 기준금리 (연준 목표 상단)", f"{hi[k]:.2f}%", f"목표 범위 {lo[sorted(lo)[-1]]:.2f}~{hi[k]:.2f}% · 기준 {k}", thin(hi), 2, "%")
    except Exception as e: warn.append(f"연준 기준금리 실패: {type(e).__name__} {str(e)[:80]}")
    if ECOS:
        try:
            try: b = bok_rate()
            except Exception as e:
                warn.append(f"한국 기준금리 장기 이력 실패(최근 1년만 사용): {type(e).__name__} {str(e)[:80]}"); b = bok_rate(400)
            k = max(b)
            gap = f" · 미국 상단 대비 {b[k] - us_hi:+.2f}%p" if us_hi is not None else ""
            add("한국은행 기준금리", f"{b[k]:.2f}%", f"기준 {k}{gap}", thin(b), 2, "%")
        except Exception as e: warn.append(f"한국 기준금리 실패: {type(e).__name__} {str(e)[:100]}")
    else: warn.append("ECOS_KEY 없음: 한국 기준금리 제외")
    return items


# ---- 경기·물가·유동성 신호 요약의 이력 (data/phase_history.json) ----
# 주의: 화면(index.html)의 PH 설정과 phaseCard 규칙을 그대로 옮긴 것. 한쪽의 기준 숫자를 바꾸면 반드시 다른 쪽도 같이 바꿀 것.
PH_DIR = {"warn": 1.0, "note": 0.5}   # 3개월 변화가 '평소 3개월 변동폭'의 몇 배 이상이면 경고·주의 (방향이 이어질 때)
PHASE_NAMES = [("경기", "장단기 금리차 (10Y−3M)"), ("경기", "실업률 상승폭"), ("경기", "고용 증가 (3개월 평균)"),
               ("경기", "하이일드 스프레드"), ("경기", "VIX (공포지수)"), ("물가·긴축", "CPI (전년 대비)"),
               ("물가·긴축", "근원 PCE (전년 대비)"), ("물가·긴축", "10년 실질금리"),
               ("물가·긴축", "연준 정책금리 방향 (6개월)"), ("유동성", "M2 통화량 (전년 대비)")]
MONTHLY_LAG = 45   # 월간 지표는 발표까지 시차가 있어, 과거 시점을 다시 계산할 때 이만큼(일) 지난 뒤에야 쓸 수 있다고 본다

def _dir_info(d, v, monthly):
    """최근 3개월·1개월 변화와 '평소 3개월 변동폭'(모든 시점의 3개월 변화의 표준편차). index.html의 dirInfo와 같은 계산."""
    n = len(v)
    if n < 20: return None
    D = datetime.date.fromisoformat
    L = D(d[-1]); d3 = datetime.timedelta(days=85 if monthly else 91); d1 = datetime.timedelta(days=27 if monthly else 30)
    at = lambda t: bisect.bisect_right(d, t.isoformat()) - 1
    i3, i1 = at(L - d3), at(L - d1)
    if i3 < 0 or i1 < 0: return None
    ch = []
    for i in range(n):
        j = at(D(d[i]) - d3)
        if j >= 0: ch.append(v[i] - v[j])
    sd = None
    if len(ch) >= 30:
        m = sum(ch) / len(ch); sd = (sum((x - m) ** 2 for x in ch) / len(ch)) ** .5 or None
    return {"d3": v[-1] - v[i3], "d1": v[-1] - v[i1], "sd": sd}

def _dir_level(now, di, floor, sd0, sign=1, fb=None):
    lvl = 0
    if di:
        z = sign * di["d3"] / (di["sd"] or sd0)
        pers = sign * di["d3"] > 0 and sign * di["d1"] > 0
        if pers and z >= PH_DIR["warn"]: lvl = 2
        elif pers and z >= PH_DIR["note"]: lvl = 1
        elif not pers and z >= PH_DIR["warn"]: lvl = 1
    elif fb:
        hit = (lambda t: now >= t) if sign > 0 else (lambda t: now < t)
        lvl = 2 if hit(fb[0]) else 1 if hit(fb[1]) else 0
    if (now >= floor) if sign > 0 else (now < floor): lvl = max(lvl, 1)
    return lvl

def phase_levels(data, asof):
    """asof 날짜까지의 데이터로 지표별 상태(0 양호 / 1 주의 / 2 경고, 데이터 없으면 None)를 PHASE_NAMES 순서로 돌려준다."""
    def cut(h, lag):
        if not h or not h.get("d"): return [], []
        lim = (datetime.date.fromisoformat(asof) - datetime.timedelta(days=lag)).isoformat()
        n = bisect.bisect_right(h["d"], lim)
        return h["d"][:n], h["v"][:n]
    econ = data.get("econ") or []
    def E(key):
        for x in econ:
            if key in x["t"] and x.get("h"): return x["h"]
    def M(key):
        for x in data.get("market") or []:
            if key in x["name"] and x.get("hist"): return x["hist"]
    out = {}
    d, v = cut((data.get("yh") or {}).get("spread"), 1)
    if v: out[0] = 2 if v[-1] < 0 else 1 if v[-1] < 0.5 else 0
    d, v = cut(E("실업률"), MONTHLY_LAG)
    if len(v) >= 15:
        m3 = lambda i: (v[i] + v[i - 1] + v[i - 2]) / 3
        g = m3(len(v) - 1) - min(m3(i) for i in range(max(2, len(v) - 13), len(v) - 1))
        out[1] = 2 if g >= 0.5 else 1 if g >= 0.3 else 0
    d, v = cut(E("비농업"), MONTHLY_LAG)
    if len(v) >= 3:
        a = sum(v[-3:]) / 3; out[2] = 2 if a < 0 else 1 if a < 75 else 0
    d, v = cut(M("하이일드"), 1)
    if v: out[3] = _dir_level(v[-1], _dir_info(d, v, False), 5, 0.5)
    d, v = cut(M("VIX"), 1)
    if v: out[4] = 2 if v[-1] >= 30 else 1 if v[-1] >= 20 else 0
    d, v = cut(E("CPI"), MONTHLY_LAG)
    if v: out[5] = _dir_level(v[-1], _dir_info(d, v, True), 4, 0.4, 1, (4, 3))
    d, v = cut(E("PCE"), MONTHLY_LAG)
    if v: out[6] = _dir_level(v[-1], _dir_info(d, v, True), 3, 0.3, 1, (3, 2.5))
    d, v = cut(E("실질금리"), 1)
    if v: out[7] = _dir_level(v[-1], _dir_info(d, v, False), 2, 0.3)
    d, v = cut(E("미국 기준금리"), 1)
    if len(v) >= 2:
        t0 = (datetime.date.fromisoformat(d[-1]) - datetime.timedelta(days=182)).isoformat()
        i = bisect.bisect_right(d, t0) - 1
        out[8] = 2 if v[-1] - v[max(i, 0)] >= 0.25 else 0
    d, v = cut(E("M2"), MONTHLY_LAG)
    if v: out[9] = _dir_level(v[-1], _dir_info(d, v, True), 0, 1.0, -1, (0, 2))
    return [out.get(i) for i in range(len(PHASE_NAMES))]

def update_phase_history(data, path="data/phase_history.json"):
    """날마다 신호 요약 결과를 한 줄씩 쌓는다. 처음(또는 기록이 6일 미만일 때)에는 최근 3년의 월말 시점을 같은 규칙으로 다시 계산해 채운다."""
    kst = datetime.timezone(datetime.timedelta(hours=9))
    today = datetime.datetime.now(kst).date()
    names = [{"n": n, "g": g} for g, n in PHASE_NAMES]
    days = {}
    try:
        old = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        if [x["n"] for x in old.get("names", [])] == [x["n"] for x in names]:
            days = {x["d"]: x["l"] for x in old.get("days", [])}
    except Exception: pass
    if len(days) < 6:
        first = today.replace(day=1)
        for _ in range(36):
            last = first - datetime.timedelta(days=1); first = last.replace(day=1)
            lv = phase_levels(data, last.isoformat())
            if any(x is not None for x in lv): days[last.isoformat()] = lv
    lv = phase_levels(data, today.isoformat())
    if any(x is not None for x in lv): days[today.isoformat()] = lv
    pathlib.Path(path).write_text(json.dumps({"v": 1, "names": names, "days": [{"d": k, "l": days[k]} for k in sorted(days)]}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len(days)


# ---- 환율: 야후 파이낸스(평일 거의 24시간 시세) 우선, 실패하면 ECB(Frankfurter, 하루 1번 고시)로 대체 ----
def yf_daily(sym, period="max", tries=3):
    """야후 일봉 종가 {날짜: 값}. 요청 제한이 잦아 재시도."""
    import time
    import yfinance as yf
    last = "데이터 없음"
    for a in range(tries):
        try:
            h = yf.Ticker(sym).history(period=period, auto_adjust=False)["Close"].dropna()
            if len(h): return {d.strftime("%Y-%m-%d"): float(v) for d, v in h.items()}
        except Exception as e: last = f"{type(e).__name__} {str(e)[:60]}"
        if a < tries - 1: time.sleep(5 * (a + 1))
    raise ValueError(f"{sym}: {last}")

def fx_clean(d, label, warn):
    """주말·0 이하 값과, 직전 값보다 15% 넘게 튀는 점(야후 오류값)은 버린다."""
    # 야후 환율은 한 주의 첫 봉이 일요일 날짜로 찍히기도 한다(일요일 밤 시장 개장). 월요일 봉이 따로 없으면 그 값을 월요일로 옮기고, 토요일 값은 버린다.
    wk = {k: v for k, v in d.items() if datetime.date.fromisoformat(k).weekday() < 5}
    for k, v in d.items():
        dt = datetime.date.fromisoformat(k)
        if dt.weekday() == 6:
            mon = (dt + datetime.timedelta(days=1)).isoformat()
            if mon not in wk: wk[mon] = v
    d = wk
    out, prev, bad = {}, None, []
    for k in sorted(d):
        v = d[k]
        if not v > 0: continue
        if prev and abs(v / prev - 1) > 0.15: bad.append(k); continue
        out[k] = v; prev = v
    if bad:
        print(f"환율 {label}: 야후 이상값 {len(bad)}개 제외 ->", ", ".join(bad[:10]))      # 로그에는 항상 남김
        cut = (datetime.date.today() - datetime.timedelta(days=60)).isoformat()
        recent = [k for k in bad if k >= cut]
        if recent: warn.append(f"환율 {label}: 최근 60일 안에 야후 이상값 {len(recent)}개 제외 ({', '.join(recent[:3])})")   # 경고는 최근 값이 걸렸을 때만(오래된 오류값은 매번 같아서 소음)
    return out

def fx_yahoo(warn):
    krw = fx_clean(yf_daily("KRW=X"), "원/달러", warn)
    jpy = fx_clean(yf_daily("JPY=X"), "엔/달러", warn)
    ks = sorted(set(krw) & set(jpy))
    if len(ks) < 1000: raise ValueError(f"야후 환율 이력 부족({len(ks)}개)")
    if (datetime.date.today() - datetime.date.fromisoformat(ks[-1])).days > 10: raise ValueError(f"야후 환율 최신값이 너무 오래됨({ks[-1]})")
    return {k: krw[k] for k in ks}, {k: jpy[k] for k in ks}

def fx_ecb(warn, today):
    def frank(days): return json.loads(get(f"https://api.frankfurter.dev/v1/{today - datetime.timedelta(days=days)}..{today}?base=USD&symbols=KRW,JPY"))["rates"]
    try:
        fx = frank(10000)   # 1999년~ 전체(ECB 기준). 6개월·1년·5년·전체 차트용
        try: fx.update(frank(400))   # 최근 구간은 별도로 다시 받아 덮어씀(일별 정밀도)
        except Exception as e: warn.append(f"환율 최근 구간 보강 실패: {type(e).__name__} {str(e)[:60]}")
    except Exception as e:
        warn.append(f"환율 전체 이력 실패(5년으로 대체): {type(e).__name__} {str(e)[:80]}")
        try: fx = frank(1830)
        except Exception as e2:
            warn.append(f"환율 5년치 실패(최근 90일만 사용): {type(e2).__name__} {str(e2)[:80]}")
            fx = frank(90)
    return {d: r["KRW"] for d, r in fx.items()}, {d: r["JPY"] for d, r in fx.items()}

def us_yield_overlay(series, sym, label, warn):
    """FRED 마지막 날짜 이후의 값을 야후 금리 지수(^TNX 10년, ^IRX 3개월)로 이어 붙인다(FRED는 하루쯤 늦음).
    FRED 값이 나오면 다음 실행에서 FRED 값이 우선한다. 장중 미완성 값(미국 동부 16:30 이전)과 주말은 제외. 실패해도 FRED만으로 계속."""
    try:
        from zoneinfo import ZoneInfo
        h = yf_daily(sym, "1mo", tries=2)
        now = datetime.datetime.now(ZoneInfo("America/New_York")); last = max(series)
        for k in sorted(h):
            if k <= last or datetime.date.fromisoformat(k).weekday() >= 5: continue
            if k == now.strftime("%Y-%m-%d") and (now.hour, now.minute) < (16, 30): continue
            v = h[k] / 10 if h[k] > 20 else h[k]          # 예전 표기(수익률 x10) 방어
            if 0 < v < 20: series[k] = v
    except Exception as e:
        warn.append(f"{label} 야후 보강 실패(FRED 값 사용, 하루 지연 가능): {type(e).__name__} {str(e)[:60]}")
    return series

def main():
    warn = []
    # 환율: 야후 우선, 실패 시 ECB
    today = datetime.date.today()
    fx_src = "yahoo"
    try: krw, jpy = fx_yahoo(warn)
    except Exception as e:
        warn.append(f"환율 야후 실패 -> ECB 값 사용(하루 1번 고시): {type(e).__name__} {str(e)[:80]}")
        fx_src = "ecb"; krw, jpy = fx_ecb(warn, today)
    cross = {d: krw[d] / jpy[d] * 100 for d in krw}
    ds = sorted(krw)
    if len(ds) > 300:   # 날짜는 세 환율이 공유 -> 한 번만 저장
        ds = sorted(thin({d: 0 for d in ds}))          # 날짜는 세 환율이 공유 -> 압축한 날짜만 저장
        data_hist = {"dates": ds, "v": [[round(krw[d], 2) for d in ds], [round(jpy[d], 2) for d in ds], [round(cross[d], 2) for d in ds]]}
    else: data_hist = None
    # 금리
    try:
        y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
        y10 = us_yield_overlay(y10, "^TNX", "미국 10년물", warn); m3 = us_yield_overlay(m3, "^IRX", "미국 3개월물", warn)
    except Exception as e:
        warn.append(f"미국 금리 실패(이전 값 유지): {str(e)[:150]}"); y10 = y3 = m3 = None
    data = {
        # 각 항목: [이름, 최신값, 최근 40영업일 값, 그 값들의 날짜]
        "fx": [["원/달러", round(tail(krw, 1)[0], 2), tail(krw, 40), sorted(krw)[-40:]],
               ["엔/달러", round(tail(jpy, 1)[0], 2), tail(jpy, 40), sorted(jpy)[-40:]],
               ["엔/원(100엔)", round(tail(cross, 1)[0], 2), tail(cross, 40), sorted(cross)[-40:]]],
    }
    if y10 and y3 and m3:
        data["y10"] = tail({k: v for k, v in y10.items() if k in y3}, 60)
        data["y3"] = tail({k: v for k, v in y3.items() if k in y10}, 60)
        data["m3"] = tail(m3, 1)[0]
    data["fx_src"] = fx_src
    print("환율 출처:", fx_src, "· 마지막 날짜:", max(krw))   # Actions 로그에서 확인용
    if data_hist: data["fx_hist"] = data_hist
    # 한국 국고채 10년 (ECOS 키가 없으면 건너뜀)
    kr = None
    if ECOS:
        try:
            try: kr = ecos_kr10(9500)
            except Exception as e:
                warn.append(f"한국 10년물 장기 이력 실패(최근 1년만 사용): {type(e).__name__} {str(e)[:80]}"); kr = ecos_kr10(400)
            data["kr10"] = {"v": tail(kr, 60), "asof": max(kr)}
        except Exception as e: warn.append(f"한국 10년물 실패: {type(e).__name__} {str(e)[:120]}")
    else: warn.append("ECOS_KEY 없음: 한국 10년물 제외")
    # 일본 국채 10년 (일본 재무성)
    jp = None
    try:
        jp = jgb10(warn); data["jp10"] = {"v": tail(jp, 60), "asof": max(jp)}
    except Exception as e: warn.append(f"일본 10년물 실패: {e}")
    # 금리 1년 차트용 시리즈(날짜 포함): 미국 10년·3개월·10Y-3M 스프레드, 한국 10년, 한미 금리차
    try:
        if not (y10 and m3): raise RuntimeError("미국 금리 없음")
        def lastyear(d):
            ks = sorted(d); lim = (datetime.date.fromisoformat(ks[-1]) - datetime.timedelta(days=365)).isoformat()
            return {k: d[k] for k in ks if k >= lim}
        def pack(d):
            ks = sorted(d); return {"d": ks, "v": [round(d[k], 3) for k in ks]}
        spd = {k: y10[k] - m3[k] for k in y10 if k in m3}   # 10년물 - 3개월물
        yh = {"us10": pack(thin(y10)), "us3m": pack(thin(m3)), "spread": pack(thin(spd))}
        if kr:
            k1 = thin(kr); kd = sorted(k1); us = align(y10, kd)
            yh["kr10"] = pack(k1)
            yh["gap"] = pack({d: k1[d] - u for d, u in zip(kd, us) if u is not None})
        if jp: yh["jp10"] = pack(thin(jp))
        data["yh"] = yh
    except Exception as e: warn.append(f"금리 1년 시리즈 실패: {type(e).__name__} {str(e)[:100]}")
    # 시장 열기 지표 + 종합 점수
    try: OLD = json.loads(pathlib.Path("data/data.json").read_text(encoding="utf-8"))
    except Exception: OLD = {}
    mk, src = [], []
    def add(pos, name, series, div, unit, nd, hint, sign, win):
        st = indicator(name, series, div, unit, nd, hint, win)
        mk.insert(min(pos, len(mk)), st); src.insert(min(pos, len(src)), (st, series, div, sign))
    try:
        vix, hy = vix_series(warn), fred("BAMLH0A0HYM2")
        add(9, "VIX (공포지수)", vix, 1, "", 1, "S&P500 옵션이 예상하는 변동성. 낮을수록 시장이 안심, 높을수록 불안", -1, WIN_US)
        add(9, "하이일드 스프레드", hy, 1, "%p", 2, "위험한 회사채와 국채의 금리 차. 좁을수록 위험을 선호, 넓을수록 회피", -1, WIN_US)
    except Exception as e: warn.append(f"FRED 시장지표 실패: {e}")
    if KEY:
        for pos, name, title, hint in ((0, "deposit", "투자자예탁금", "증시 대기 자금. 많을수록 주식을 살 수 있는 현금이 많다는 뜻"),
                                       (1, "credit", "신용융자 잔고", "빚내서 주식을 산 금액. 많을수록 빚투가 많다는 뜻")):
            try:
                try: ser = kofia(name, 3700)               # 약 10년 이력(차트 전체 버튼용)
                except Exception as e:
                    warn.append(f"{title} 장기 이력 실패(최근 약 2년만 사용): {type(e).__name__} {str(e)[:60]}"); ser = kofia(name)
                add(pos, title, ser, UNIT, "조원", 1, hint, +1, WIN_KR)
            except Exception as e: warn.append(f"{title} 실패: {e}")
    else: warn.append("DATA_GO_KR_KEY 없음: 한국 지표 제외")
    mk_fresh_n, heat_fresh = len(mk), False
    old_mk = OLD.get("market") or []
    if mk or old_mk:
        data["market"] = fill_stale(mk, old_mk)
        if mk_fresh_n < len(data["market"]):
            warn.append("시장 열기 지표 일부 수집 실패(이전 값 표시): " + ", ".join(m["name"] for m in data["market"] if m.get("stale")))
    if src:
        try:
            h = composite(src)
            if h and len(src) >= len(old_mk):
                data["heat"] = h; heat_fresh = True
            elif h: warn.append("종합 열기 점수: 일부 지표가 빠져 이번 계산은 쓰지 않고 이전 값을 유지")
        except Exception as e: warn.append(f"종합 점수 실패: {e}")
    if not heat_fresh and OLD.get("heat"): data["heat"] = {**OLD["heat"], "stale": True}
    # 지수 PER (야후 파이낸스 ETF trailing PER, 현재값만)
    try:
        pe, errs = etf_pers()
        warn += [f"PER 실패 {e}" for e in errs]
        if pe:
            data["pe"] = pe
            data["pe_meta"] = {"asof": str(today), "note": "ETF(SPY·QQQ·DIA·IWM)의 야후 파이낸스 trailing PER. 지수 자체의 PER과는 계산 방식이 달라 차이가 있을 수 있습니다."}
    except Exception as e: warn.append(f"PER 실패: {type(e).__name__} {str(e)[:120]}")
    # 지수 현재가·사상 최고점 대비
    try:
        ia = idx_ath(warn)
        if ia: data["idx"] = ia
    except Exception as e: warn.append(f"지수 최고점 실패: {type(e).__name__} {str(e)[:120]}")
    # 월별 지수 종가 (기록 탭 분위기 차트용; 일부만 성공해도 저장)
    try:
        im = idx_monthly(warn)
        if im: data["idx_m"] = {**(data.get("idx_m") or {}), **im}
    except Exception as e: warn.append(f"월별 지수 실패: {type(e).__name__} {str(e)[:120]}")
    # 시장 내부(섹터·대형/소형·성장/가치·시장 폭)
    try:
        br = breadth(warn)
        if br and br.get("sec"): data["brd"] = br
    except Exception as e: warn.append(f"시장 내부 실패: {type(e).__name__} {str(e)[:120]}")
    # 경기·물가·정책금리
    try:
        ec = econ(warn)
        if ec: data["econ"] = ec
    except Exception as e: warn.append(f"경기·물가 실패: {type(e).__name__} {str(e)[:120]}")
    # 달러 인덱스·비트코인
    try:
        xa = commodities(warn, XASSETS)
        if xa: data["xa"] = xa
    except Exception as e: warn.append(f"달러·비트코인 실패: {type(e).__name__} {str(e)[:120]}")
    # 원자재 (금·은·WTI·구리)
    try:
        cm = commodities(warn)
        if cm: data["cm"] = cm
    except Exception as e: warn.append(f"원자재 실패: {type(e).__name__} {str(e)[:120]}")
    # 신호 요약 이력(날마다 한 줄씩 누적)
    try:
        pathlib.Path("data").mkdir(exist_ok=True); update_phase_history(data)
    except Exception as e: warn.append(f"신호 요약 이력 실패: {type(e).__name__} {str(e)[:120]}")
    # 시총/GDP (버핏 지표 변형, 분기 데이터)
    try: data["buffett"] = buffett(warn)
    except Exception as e: warn.append(f"시총/GDP 실패: {type(e).__name__} {str(e)[:120]}")
    kst = datetime.timezone(datetime.timedelta(hours=9))
    run = datetime.datetime.now(kst).strftime("%Y-%m-%d %H:%M KST")
    data["meta"] = {"updated": max(krw), "run": run, "warnings": warn}
    # 상태 파일: 핵심 항목이 비었는지 점검(워크플로의 마지막 점검 단계와 화면 경고 배너가 사용)
    need = [("환율", "fx_hist", 1), ("미국 금리", "yh", 1), ("한국 10년물", "kr10", 1), ("일본 10년물", "jp10", 1),
            ("시장 열기 지표", "market", 4), ("종합 열기 점수", "heat", 1), ("지수 PER", "pe", 4),
            ("지수 현재가·최고점", "idx", 4), ("원자재", "cm", 1), ("경제 지표", "econ", 1), ("달러·비트코인", "xa", 1)]
    def _n(v): return len(v) if isinstance(v, (list, dict)) else (1 if v else 0)
    failed = [n for n, k, m in need if (mk_fresh_n if k == "market" else (1 if (k == "heat" and heat_fresh) else 0) if k == "heat" else _n(data.get(k))) < m]
    pathlib.Path("data").mkdir(exist_ok=True)
    pathlib.Path("data/health_macro.json").write_text(json.dumps({"run": run, "ok": not failed, "failed": failed}, ensure_ascii=False), encoding="utf-8")
    pathlib.Path("data").mkdir(exist_ok=True)
    # 이번에 수집하지 못한 항목은 지난번 값을 그대로 유지한다(실패 사실은 위 상태 파일·경고로 따로 알린다).
    try:
        old = json.loads(pathlib.Path("data/data.json").read_text(encoding="utf-8"))
        kept = [k for k in old if k not in data and k not in ("meta",)]
        for k in kept: data[k] = old[k]
        if kept: print("이전 값 유지:", kept)
    except Exception: pass
    pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print("saved", data["meta"], [m["name"] for m in data.get("market", [])])

if __name__ == "__main__":
    main()
