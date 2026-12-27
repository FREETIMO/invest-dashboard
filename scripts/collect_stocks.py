"""관심종목 자동 데이터 수집 (1단계: 가격·차트·목표주가·실적)
- 입력 : watchlist.json (저장소 루트)
- 출력 : data/stocks.json
- 종목/항목별로 실패를 격리합니다. 한 종목의 가격 수집이 통째로 실패하면 이전 값을 유지합니다.
"""
import json, math, os, time, datetime, pathlib, re, html, urllib.request, urllib.error, urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

KST = datetime.timezone(datetime.timedelta(hours=9))


def num(x, nd=None):
    try:
        if x is None:
            return None
        f = float(x)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, nd) if nd is not None else f
    except (TypeError, ValueError):
        return None


def day(ts):
    try:
        return ts.strftime("%Y-%m-%d")
    except Exception:
        return str(ts)[:10]


def retry(fn, what, warn, tries=3):
    last = ""
    for a in range(tries):
        try:
            return fn()
        except Exception as e:
            last = f"{type(e).__name__} {str(e)[:80]}"
            time.sleep(4 * (a + 1))        # 야후 요청 제한(429) 대비
    warn.append(f"{what} 실패: {last}")
    return None


# ---------- 항목별 수집 ----------
def expected_asof():
    """미국 정규장 마감 기준 '있어야 할' 최신 일봉 날짜(휴장일은 반영하지 않음)"""
    try:
        from zoneinfo import ZoneInfo
        n = datetime.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return None
    d = n.date()
    if n.weekday() >= 5 or (n.hour, n.minute) < (16, 30):
        d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d.isoformat()


def get_price(t, old_asof=None):
    h = t.history(period="5y", auto_adjust=False).dropna(subset=["Close"])
    exp = expected_asof()
    if exp and len(h) and day(h.index[-1]) < exp:
        # 최신 일봉이 비어 있으면 조회 방식을 바꿔 한 번 더 받아 본다
        try:
            h2 = t.history(period="1mo", interval="1d", auto_adjust=False).dropna(subset=["Close"])
            if len(h2) and day(h2.index[-1]) > day(h.index[-1]):
                print(f"  [{t.ticker}] 대체 조회로 최신 일봉 확보: {day(h2.index[-1])}")
                h = h2.combine_first(h) if False else h.combine_first(h2)
        except Exception as e:
            print(f"  [{t.ticker}] 대체 조회 실패: {e}")
    print(f"  [{t.ticker}] 마지막 일봉:", [(day(i), round(float(v), 2)) for i, v in zip(h.index[-3:], h['Close'].iloc[-3:])], f"예상 기준일 {exp}")
    if len(h) < 5:
        raise ValueError(f"가격 데이터 부족({len(h)})")
    # 야후가 최신 일봉을 비우거나(NaN) 늦게 올리면 asof가 이전 값보다 과거로 후퇴함 -> 실패로 보고 재시도/이전 값 유지
    if old_asof and day(h.index[-1]) < old_asof:
        raise ValueError(f"야후 최신 일봉 누락(받은 기준 {day(h.index[-1])} < 기존 {old_asof})")
    vol = [int(x) for x in h["Volume"].fillna(0)]
    return {
        "px": {"d": [day(i) for i in h.index], "v": [round(float(x), 2) for x in h["Close"]],
               # 장중 고가·저가(일봉 꼬리): 52주 범위·고점 대비 판정용. 값이 비어 있으면 종가로 대체
               "hi": [round(float(x), 2) for x in h["High"].fillna(h["Close"])],
               "lo": [round(float(x), 2) for x in h["Low"].fillna(h["Close"])]},
        "vol": vol[-1],
        "vh": vol,                                        # 일별 거래량(가격과 같은 날짜 순서): 거래량 급증 표시용
        "avgvol": int(sum(vol[-20:]) / len(vol[-20:])),
        "asof": day(h.index[-1]),
        "exp": exp,
    }


def get_info(t):
    i = t.info or {}
    sp = num(i.get("shortPercentOfFloat"))
    return {
        "name": i.get("longName") or i.get("shortName"),
        "cur": i.get("currency"),
        "mcap": num(i.get("marketCap")),
        "pe": num(i.get("trailingPE"), 2),
        "fpe": num(i.get("forwardPE"), 2),
        "short": round(sp * 100, 1) if sp is not None else None,   # 유통주식 대비 공매도 비율(%)
        "beta": num(i.get("beta"), 2),
        "ins_pct": round(num(i.get("heldPercentInsiders")) * 100, 1) if num(i.get("heldPercentInsiders")) is not None else None,   # 내부자 보유 비중(%)
        "inst_pct": round(num(i.get("heldPercentInstitutions")) * 100, 1) if num(i.get("heldPercentInstitutions")) is not None else None,   # 기관 보유 비중(%)
        "dtc": num(i.get("shortRatio"), 1),                         # 공매도 상환일수(거래량 대비)
        "sh_short": num(i.get("sharesShort")),                      # 공매도 잔고(주)
        "sh_short_prior": num(i.get("sharesShortPriorMonth")),      # 전월 공매도 잔고
        "sector": i.get("sector"),
        "industry": i.get("industry"),
    }


def get_earn(t):
    q = t.quarterly_income_stmt
    if q is None or q.empty:
        return []

    def row(*names):
        for n in names:
            if n in q.index:
                return q.loc[n]
        return None

    rev = row("Total Revenue", "Operating Revenue")
    ni = row("Net Income", "Net Income Common Stockholders")
    eps = row("Diluted EPS", "Basic EPS")
    out = []
    for col in sorted(q.columns)[-8:]:                  # 오래된 분기 -> 최신 분기
        out.append({
            "q": day(col),
            "rev": num(rev[col]) if rev is not None else None,
            "ni": num(ni[col]) if ni is not None else None,
            "eps": num(eps[col], 2) if eps is not None else None,
        })
    return out


def get_edates(t):
    df = t.get_earnings_dates(limit=20)
    out = []
    if df is None or df.empty:
        return out
    for idx, r in df.iterrows():
        out.append({
            "d": day(idx),
            "est": num(r.get("EPS Estimate"), 2),
            "act": num(r.get("Reported EPS"), 2),
            "sur": num(r.get("Surprise(%)"), 1),
        })
    return out


def get_next_earn(t, edates):
    today = datetime.date.today().isoformat()
    try:
        cal = t.calendar
        ed = cal.get("Earnings Date") if isinstance(cal, dict) else None
        ds = sorted(str(x)[:10] for x in (ed or []) if str(x)[:10] >= today)
        if ds:
            return ds[0]
    except Exception:
        pass
    ds = sorted(e["d"] for e in (edates or []) if e["act"] is None and e["d"] >= today)
    return ds[0] if ds else None


def get_analyst(t):
    out = {}
    try:
        pt = t.analyst_price_targets
        if pt:
            out["pt"] = {k: num(pt.get(k), 2) for k in ("current", "low", "high", "mean", "median")}
    except Exception:
        pass
    try:
        rs = t.recommendations_summary
        if rs is not None and not rs.empty:
            r = rs.iloc[0]                               # 가장 최근(0m)
            out["rec"] = {k: int(r[k]) for k in ("strongBuy", "buy", "hold", "sell", "strongSell") if k in rs.columns}
            # 최근 몇 달(0m, -1m, -2m, -3m) 컨센서스 변화
            out["recs"] = [{"p": str(x.get("period", "")), **{k: int(x[k]) for k in ("strongBuy", "buy", "hold", "sell", "strongSell") if k in rs.columns}}
                           for _, x in rs.head(4).iterrows()]
    except Exception:
        pass
    try:
        ud = t.upgrades_downgrades
        rows = []
        if ud is not None and not ud.empty:
            for idx, r in ud.sort_index(ascending=False).head(40).iterrows():
                rows.append({
                    "d": day(idx),
                    "firm": str(r.get("Firm", "")),
                    "to": str(r.get("ToGrade", "")),
                    "from": str(r.get("FromGrade", "")),
                    "act": str(r.get("Action", "")),
                    "pt": num(r.get("currentPriceTarget"), 2),
                    "ppt": num(r.get("priorPriceTarget"), 2),
                })
        out["ud"] = rows
    except Exception:
        pass
    return out


def merge_ahist(old_a, new_a, today):
    """목표가·의견 수 일별 스냅샷을 쌓는다(야후는 과거 컨센서스 추이를 주지 않으므로 이 사이트가 직접 기록). 같은 날은 덮어쓰고 최대 600개."""
    hist = list((old_a or {}).get("hist") or [])
    pt, rec = (new_a or {}).get("pt") or {}, (new_a or {}).get("rec") or {}
    if pt.get("mean") is None:
        return hist
    snap = {"d": today, "mean": pt.get("mean"), "median": pt.get("median"), "low": pt.get("low"), "high": pt.get("high"),
            "b": (rec.get("strongBuy") or 0) + (rec.get("buy") or 0), "h": rec.get("hold") or 0,
            "s": (rec.get("sell") or 0) + (rec.get("strongSell") or 0)}
    hist = [x for x in hist if x.get("d") != today] + [snap]
    hist.sort(key=lambda x: x["d"])
    return hist[-600:]


def get_rev_est(t):
    """매출 컨센서스(야후): 당분기·다음 분기·올해·내년의 평균/최저/최고 예상과 예상 성장률."""
    df = t.revenue_estimate
    if df is None or getattr(df, "empty", True):
        return []
    out = []
    for per in ("0q", "+1q", "0y", "+1y"):
        if per not in df.index:
            continue
        r = df.loc[per]
        g = num(r.get("growth"))
        n = num(r.get("numberOfAnalysts"))
        item = {"p": per, "avg": num(r.get("avg")), "low": num(r.get("low")), "high": num(r.get("high")),
                "ya": num(r.get("yearAgoRevenue")), "g": round(g * 100, 1) if g is not None else None,
                "n": int(n) if n is not None else None}
        if item["avg"] is not None:
            out.append(item)
    return out


def get_inst(t, keep=10):
    """주요 기관 보유자 상위 N곳(13F, 분기·지연). 증감 = 직전 보고 대비 보유 주식 수 변화율(%)."""
    df = t.institutional_holders
    if df is None or getattr(df, "empty", True):
        return []
    cols = set(df.columns)
    scol = "Shares" if "Shares" in cols else None
    if scol is None:
        return []
    out = []
    for _, r in df.sort_values(scol, ascending=False).head(keep).iterrows():
        pct = num(r.get("pctHeld") if "pctHeld" in cols else None)
        if pct is None and "% Out" in cols:
            pct = num(r.get("% Out"))
        chg = num(r.get("pctChange")) if "pctChange" in cols else None
        out.append({"h": str(r.get("Holder", "")).strip(), "sh": num(r.get(scol)), "v": num(r.get("Value")),
                    "pct": round(pct * 100, 2) if pct is not None else None,
                    "chg": round(chg * 100, 1) if chg is not None else None,
                    "d": day(r.get("Date Reported")) if r.get("Date Reported") is not None else None})
    return out


# ---------- 뉴스 (구글 뉴스 RSS: 제목·링크·출처·날짜만 저장, 본문은 저장하지 않음) ----------
TAGS = [   # 제목 키워드로 하는 단순 자동 분류(참고용). 한 기사에 여러 개 붙을 수 있음
    ("계약", r"\b(contracts?|awards?|awarded|agreements?|partnerships?|selected|backlog|task order|nasa|space force|air force|department of defense|dod|pentagon|launch services)\b"),
    ("실적", r"\b(earnings|revenues?|results|guidance|quarterly|q[1-4]|fiscal|profit|loss(es)?)\b"),
    ("리스크", r"\b(delays?|delayed|postpone[sd]?|scrub(bed)?|anomaly|fail(s|ed|ure)?|lawsuits?|sued|class action|investigation|probe|offering|dilution|dilutive|short seller|short report|going concern|plunge[sd]?|tumble[sd]?|sinks?|slump[sd]?|recall)\b"),
    ("애널리스트", r"\b(price target|upgrade[sd]?|downgrade[sd]?|initiates|analysts?|rating|reiterates?|outperform|overweight)\b"),
]


def tag(title):
    t = title.lower()
    return [name for name, pat in TAGS if re.search(pat, t)]


def parse_rss(xml, days=14, keep=12, now=None):
    utc = datetime.timezone.utc
    now = now or datetime.datetime.now(utc)
    out, seen = [], set()
    for it in ET.fromstring(xml).iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        se = it.find("source")
        source = (se.text or "").strip() if se is not None and se.text else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].rstrip()          # 구글 뉴스는 제목 끝에 ' - 출처'를 붙임
        try:
            dt = parsedate_to_datetime(it.findtext("pubDate"))
            dt = dt.replace(tzinfo=utc) if dt.tzinfo is None else dt.astimezone(utc)
        except Exception:
            continue
        if (now - dt).days > days + 7:
            continue
        key = re.sub(r"\W+", "", title.lower())[:80]
        if not title or not link.startswith("http") or key in seen:
            continue
        seen.add(key)
        out.append({"t": title, "u": link, "s": source, "d": dt.strftime("%Y-%m-%dT%H:%MZ"), "tg": tag(title)})
    out.sort(key=lambda x: x["d"], reverse=True)
    return out[:keep]


def get_news(w, days=14, keep=12):
    q = w.get("q") or '"%s"' % (w.get("name") or w["sym"])      # watchlist.json의 "q"로 검색어를 직접 지정 가능
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": f"{q} when:{days}d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; invest-dashboard)"})
    return parse_rss(urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace"), days, keep)


def get_contract_news(w, days=180, keep=15):
    """계약 관련 보도만 따로 길게(6개월) 수집. 제목에 계약 키워드가 있는 기사만 남김."""
    base = w.get("q") or '"%s"' % (w.get("name") or w["sym"])
    q = f'{base} (contract OR awarded OR agreement OR partnership OR "task order" OR "selected by")'
    items = get_news({**w, "q": q}, days=days, keep=60)
    return [x for x in items if "계약" in x["tg"]][:keep]

# ---------- 리스크 자동 신호 (공매도·희석·현금) ----------
# 기준값은 여기서 조정: (주의 기준, 높음 기준). 현금 여력은 분기 수이고 작을수록 위험.
TH = {"short": (10, 20), "sh_chg": (5, 15), "runway": (8, 4), "offer": (1, 3), "news": (2, 5)}


def _row(df, *names):
    if df is None or getattr(df, "empty", True):
        return None
    for n in names:
        if n in df.index:
            s = df.loc[n].dropna()
            if len(s):
                return s.sort_index(ascending=False)            # 최신 분기가 앞
    return None


def get_fin(t):
    out = {}
    bs, cf = t.quarterly_balance_sheet, t.quarterly_cashflow
    sh = _row(bs, "Ordinary Shares Number", "Share Issued")
    if sh is not None and len(sh) >= 2:
        k = min(4, len(sh) - 1)                                  # 최대 4분기 전과 비교
        out["sh_chg"] = round((float(sh.iloc[0]) / float(sh.iloc[k]) - 1) * 100, 1)
        out["sh_span"] = k
    cash = _row(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents")
    fcf = _row(cf, "Free Cash Flow")
    if cash is not None:
        out["cash"] = float(cash.iloc[0])
    debt = _row(bs, "Total Debt")
    if debt is not None:
        out["debt"] = float(debt.iloc[0])                        # 리스 부채 포함(야후 기준)
    # 분기별 이력(최대 8분기): 현금·부채·잉여현금흐름·발행주식수
    try:
        def cell(df, names, col):
            if df is None or getattr(df, "empty", True) or col not in df.columns: return None
            for nm in names:
                if nm in df.index:
                    v = num(df.loc[nm, col])
                    if v is not None: return v
            return None
        cols = sorted(set(list(bs.columns if bs is not None else []) + list(cf.columns if cf is not None else [])))[-8:]
        hist = []
        for c in cols:
            h = {"q": day(c),
                 "cash": cell(bs, ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"], c),
                 "debt": cell(bs, ["Total Debt"], c),
                 "fcf": cell(cf, ["Free Cash Flow"], c),
                 "sh": cell(bs, ["Ordinary Shares Number", "Share Issued"], c)}
            if any(h[k] is not None for k in ("cash", "debt", "fcf", "sh")): hist.append(h)
        if hist: out["hist"] = hist
    except Exception:
        pass
    if fcf is not None:
        f = [float(x) for x in fcf.iloc[:4]]
        out["fcf_q"] = round(sum(f) / len(f))                    # 분기 평균 FCF (음수 = 현금 소진)
    return out


def _up(v, th):                                                  # 클수록 위험
    return "r" if v >= th[1] else "y" if v >= th[0] else "g"


def build_risk(s):
    I, F, FL = s.get("info") or {}, s.get("fin") or {}, s.get("filings")
    items = []

    def add(k, lv, t, d=""):
        items.append({"k": k, "lv": lv, "t": t, "d": d})

    sp = I.get("short")                                          # 공매도
    if sp is None:
        add("공매도", "n", "데이터 없음")
    else:
        d = []
        if I.get("dtc") is not None: d.append(f"상환일수 {I['dtc']:.1f}일")
        a, b = I.get("sh_short"), I.get("sh_short_prior")
        if a and b: d.append(f"전월 대비 {(a / b - 1) * 100:+.0f}%")
        add("공매도", _up(sp, TH["short"]), f"유통주식의 {sp:.1f}%", " · ".join(d))

    c = F.get("sh_chg")                                          # 주식 수 증가(희석)
    if c is None:
        add("주식 수 증가", "n", "데이터 없음")
    else:
        add("주식 수 증가", _up(c, TH["sh_chg"]), f"{F.get('sh_span', 4)}분기 전 대비 {c:+.1f}%", "발행주식이 늘수록 기존 주주 지분이 희석됩니다")

    fq, cash = F.get("fcf_q"), F.get("cash")                     # 현금 여력(유상증자 가능성)
    if fq is None or cash is None:
        add("현금 여력", "n", "데이터 없음")
    elif fq >= 0:
        add("현금 여력", "g", "최근 4분기 평균 잉여현금흐름 흑자")
    else:
        rq = cash / -fq
        add("현금 여력", "r" if rq < TH["runway"][1] else "y" if rq < TH["runway"][0] else "g",
            f"현재 속도로 약 {rq:.1f}분기", f"현금·단기투자 ${cash / 1e6:,.0f}M · 분기 평균 소진 ${-fq / 1e6:,.0f}M")

    if FL is None:                                               # SEC 공시 기반
        add("증권 발행 공시", "n", "SEC 공시 없음")
        add("공시 위험 항목", "n", "SEC 공시 없음")
    else:
        its = FL.get("items") or []
        fin = [x for x in its if "자금조달" in (x.get("tg") or [])]
        add("증권 발행 공시", _up(len(fin), TH["offer"]), f"6개월간 {len(fin)}건",
            " · ".join(dict.fromkeys(x["ti"] for x in fin))[:90])
        rk = [x for x in its if "리스크" in (x.get("tg") or [])]
        add("공시 위험 항목", "r" if rk else "g", f"6개월간 {len(rk)}건",
            " · ".join(dict.fromkeys(x["ti"] for x in rk))[:90])

    rn = [x for x in (s.get("news") or []) if "리스크" in (x.get("tg") or [])]
    add("리스크 뉴스", _up(len(rn), TH["news"]), f"최근 2주 {len(rn)}건", "제목 키워드(소송·지연·희석 등) 기준 자동 분류")
    return {"items": items, "r": sum(x["lv"] == "r" for x in items), "y": sum(x["lv"] == "y" for x in items)}


def build_val(s):
    """매출 대비 가치평가. PSR = 시가총액 / 최근 4분기 매출, EV = 시가총액 + 총부채 - 현금(·단기투자)."""
    I, F, E = s.get("info") or {}, s.get("fin") or {}, s.get("earn") or []
    mc = I.get("mcap")
    q4 = E[-4:]
    ttm = None
    if len(q4) == 4 and all(e.get("rev") is not None for e in q4):
        try:                                                     # 4개 분기가 연속(약 9개월 이내)일 때만 합산
            span = (datetime.date.fromisoformat(q4[-1]["q"]) - datetime.date.fromisoformat(q4[0]["q"])).days
        except Exception:
            span = 999
        if span <= 300:
            ttm = sum(e["rev"] for e in q4)
    lq = E[-1].get("rev") if E else None
    ann = lq * 4 if lq else None                                 # 최신 분기 연환산(빠르게 크는 회사용)
    out = {"ttm": ttm, "ann": ann, "psr": None, "psr_a": None, "ev": None, "evs": None, "evs_a": None}
    if not mc:
        return out
    if ttm and ttm > 0: out["psr"] = round(mc / ttm, 1)
    if ann and ann > 0: out["psr_a"] = round(mc / ann, 1)
    cash, debt = F.get("cash"), F.get("debt")
    if cash is not None:
        ev = mc + (debt or 0) - cash
        out["ev"], out["debt_na"] = ev, debt is None
        if ev > 0:
            if ttm and ttm > 0: out["evs"] = round(ev / ttm, 1)
            if ann and ann > 0: out["evs_a"] = round(ev / ann, 1)
    return out


# ---------- SEC 공시 (EDGAR) ----------
# SEC는 요청자를 식별하는 User-Agent를 요구합니다. 저장소 Secrets에 SEC_USER_AGENT = "이름 이메일" 형식으로 등록하세요.
SEC_UA = os.environ.get("SEC_USER_AGENT", "").strip()
_ua = SEC_UA.encode("ascii", "ignore").decode("ascii").strip()   # HTTP 헤더는 latin-1만 가능: 한글 등 제거
if SEC_UA and _ua != SEC_UA:
    print("경고: SEC_USER_AGENT에 비ASCII 문자가 있어 제거했습니다. 영문 이름으로 바꾸세요.")
SEC_UA = _ua

ITEMS_KO = {
    "1.01": "중요 계약 체결", "1.02": "중요 계약 해지", "1.03": "파산·회생 절차",
    "2.01": "자산 인수·처분 완료", "2.02": "실적 발표", "2.03": "채무 발생", "2.04": "채무 조기상환 사유 발생",
    "2.05": "구조조정 비용", "2.06": "자산 손상", "3.01": "상장 유지 요건 미달 통보", "3.02": "비등록 주식 발행(희석 가능)",
    "3.03": "주주 권리 변경", "4.01": "감사인 변경", "4.02": "재무제표 재작성 필요", "5.01": "지배권 변경",
    "5.02": "임원·이사 변경", "5.03": "정관 변경", "5.07": "주주총회 결과", "7.01": "Reg FD 공시",
    "8.01": "기타 중요 사건", "9.01": "첨부 서류",
}
FORM_KO = {
    "10-Q": "분기보고서(10-Q)", "10-K": "연간보고서(10-K)", "NT 10-Q": "분기보고서 제출 지연 통보", "NT 10-K": "연간보고서 제출 지연 통보",
    "S-1": "증권 신고서(S-1)", "S-3": "증권 신고서(S-3, 선반등록)", "S-3ASR": "증권 신고서(S-3ASR)",
    "SC 13D": "5% 이상 지분 보고(13D)", "SC 13G": "5% 이상 지분 보고(13G)",
    "SCHEDULE 13D": "5% 이상 지분 보고(13D)", "SCHEDULE 13G": "5% 이상 지분 보고(13G)",
    "6-K": "해외기업 수시공시(6-K)", "20-F": "해외기업 연간보고서(20-F)",
}
FORMS_OK = {"8-K", "10-Q", "10-K", "S-1", "S-3", "S-3ASR", "NT 10-Q", "NT 10-K", "SC 13D", "SC 13G",
            "SCHEDULE 13D", "SCHEDULE 13G", "6-K", "20-F"}
RISK_ITEMS = {"1.02", "1.03", "2.04", "2.06", "3.01", "4.01", "4.02"}
_CIK = None


def sec_get(url, data=None, headers=None):
    h = {"User-Agent": SEC_UA or "invest-dashboard (SEC_USER_AGENT not set)"}
    h.update(headers or {})
    time.sleep(0.4)                                      # SEC 권장: 초당 10건 이하
    req = urllib.request.Request(url, data=data, headers=h)
    return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")


def cik_for(sym, w):
    global _CIK
    if w.get("cik"):
        return int(w["cik"])
    if _CIK is None:
        j = json.loads(sec_get("https://www.sec.gov/files/company_tickers.json"))
        _CIK = {v["ticker"].upper(): int(v["cik_str"]) for v in j.values()}
    return _CIK.get(sym.upper())


def get_rpo(cik):
    """회계상 수주잔고(RPO): SEC XBRL 'RevenueRemainingPerformanceObligation'(10-Q·10-K 공시).
    이미 계약했지만 아직 매출로 잡히지 않은 금액. 회사가 실적 발표에서 말하는 '백로그'와 정의가 달라 더 작을 수 있음.
    반환: {"v","asof","form","filed",(+"prev","prev_asof")} / 공시 항목이 없으면 {"v": None}. 네트워크 오류는 예외."""
    url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{int(cik):010d}/us-gaap/RevenueRemainingPerformanceObligation.json"
    try:
        js = json.loads(sec_get(url))
    except urllib.error.HTTPError as e:
        if e.code == 404: return {"v": None}
        raise
    rows = [r for r in ((js.get("units") or {}).get("USD") or [])
            if r.get("val") is not None and r.get("end") and str(r.get("form", "")).startswith(("10-K", "10-Q"))]
    if not rows: return {"v": None}
    by = {}
    for r in rows:                                               # 같은 기준일은 가장 늦게 제출된 값(정정 반영)
        if r["end"] not in by or r.get("filed", "") >= by[r["end"]].get("filed", ""): by[r["end"]] = r
    ends = sorted(by); last = by[ends[-1]]
    out = {"v": last["val"], "asof": last["end"], "form": last.get("form"), "filed": last.get("filed")}
    for k in reversed(ends[:-1]):                                # 직전 값: 약 한 분기(60일) 이상 앞선 기준일
        if (datetime.date.fromisoformat(last["end"]) - datetime.date.fromisoformat(k)).days >= 60:
            out["prev"], out["prev_asof"] = by[k]["val"], k
            break
    out["hist"] = [{"e": k, "v": by[k]["val"]} for k in ends[-12:]]   # 최근 12개 기준일(분기·연말) 이력
    return out


# ---------- 회사 발표 백로그: 실적 발표 보도자료(8-K 2.02의 첨부 문서)에서 문장으로 읽기 ----------
_BL_UNIT = {"billion": 1e9, "b": 1e9, "million": 1e6, "m": 1e6}
_NUM = r"\$\s?([\d][\d,]*(?:\.\d+)?)\s*(billion|million|B|M)\b"
_BL1 = re.compile(r"backlog[^.$]{0,90}?" + _NUM, re.I)                       # 'backlog of $1.7 billion', 'backlog increased 13% to $1.7 billion'
_BL2 = re.compile(_NUM + r"\s+(?:of\s+|in\s+)?(?:record\s+|total\s+|firm\s+)*backlog", re.I)   # '$1.7 billion backlog'
_PRV = re.compile(r"(?:from|versus|vs\.?|compared (?:to|with))\s+" + _NUM, re.I)       # 'up from $1.5 billion'


def _amt(n, u):
    return float(n.replace(",", "")) * _BL_UNIT[u.lower()]


def parse_backlog(doc_html):
    """보도자료 본문에서 처음 나오는 백로그 금액(과 같은 문장의 '직전 값')을 찾는다. 못 찾으면 None. 회사마다 문장 형식이 달라 틀리거나 비어 있을 수 있음."""
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", doc_html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = re.sub(r"\s+", " ", html.unescape(t))
    ms = [m for m in (_BL1.search(t), _BL2.search(t)) if m]
    if not ms: return None
    m = min(ms, key=lambda x: x.start())
    out = {"v": _amt(m.group(1), m.group(2)), "sn": t[max(0, m.start() - 40): m.end() + 170].strip()}
    pm = _PRV.search(t, m.end(), m.end() + 170)
    if pm: out["prev"] = _amt(pm.group(1), pm.group(2))
    return out


def _bl_hist(o):
    """저장된 백로그에 이력(hist)이 없으면 현재 값(과 직전 값)으로 시작점을 만든다. o가 없거나 값이 없으면 그대로."""
    if not o or o.get("v") is None or o.get("hist"): return o
    h = []
    if o.get("prev") is not None and o.get("prev_d"): h.append({"d": o["prev_d"], "v": o["prev"]})
    if o.get("d"): h.append({"d": o["d"], "v": o["v"]})
    return {**o, "hist": h}


def get_backlog(fl, old):
    """최근 실적 발표 8-K의 첨부 문서(보도자료)에서 백로그를 읽는다. 같은 공시는 다시 읽지 않고 이전 결과를 쓴다.
    반환: {"v","sn",("prev"),"d"(발표일),"u"(공시 주소)} / 못 찾으면 {"v": None,...} / 최근 실적 공시가 없으면 이전 값(old)."""
    ev = next((i for i in fl["items"] if str(i["f"]).startswith("8-K") and "2.02" in i["it"]), None)
    if not ev: return _bl_hist(old)
    if old and old.get("u") == ev["u"]: return _bl_hist(old)
    m = re.search(r"/data/(\d+)/(\d{18})/([^/]+)$", ev["u"])
    if not m: return _bl_hist(old)
    cik, acc, prim = m.groups()
    base = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/"
    idx = json.loads(sec_get(base + "index.json"))
    names = [x["name"] for x in (idx.get("directory") or {}).get("item", []) if str(x.get("name", "")).lower().endswith((".htm", ".html"))]
    cand = [n for n in names if re.search(r"(?i)ex[-_]?99", n)] or [n for n in names if n != prim and not re.match(r"(?i)r\d+\.htm", n)]
    res = None
    for n in cand[:3]:
        res = parse_backlog(sec_get(base + n))
        if res: break
    out = {"u": ev["u"], "d": ev["d"], **(res or {"v": None})}
    if "prev" not in out and old and old.get("v") is not None:     # 문장에 직전 값이 없으면 이전에 저장해 둔 값을 직전 값으로
        out["prev"], out["prev_d"] = old["v"], old.get("d")
    hist = list((_bl_hist(old) or {}).get("hist") or [])             # 이전까지 쌓은 이력 + 이번 값
    if out.get("v") is not None and not any(h["d"] == out["d"] for h in hist):
        hist.append({"d": out["d"], "v": out["v"]})
    out["hist"] = sorted(hist, key=lambda h: h["d"])[-12:]
    return out


def filing_tags(form, items):
    t = []
    if any(i in ("1.01", "1.02", "2.01") for i in items): t.append("계약")
    if form.startswith(("10-Q", "10-K")) or "2.02" in items: t.append("실적")
    if form.startswith(("S-1", "S-3", "424B")) or any(i in ("2.03", "3.02") for i in items): t.append("자금조달")
    if form.startswith("NT") or any(i in RISK_ITEMS for i in items): t.append("리스크")
    return t


def marker_kind(base, items):
    """차트 마커 분류: 계약(8-K 1.01) / 발행(S-1·S-3·424B) / 리스크(NT·위험 항목). 해당 없으면 None."""
    if base.startswith(("S-1", "S-3", "424B")):
        return "발행"
    if base.startswith("NT") or any(i in RISK_ITEMS for i in items):
        return "리스크"
    if base == "8-K" and "1.01" in items:
        return "계약"
    return None


def marker_title(base, items):
    if base == "8-K":
        return " · ".join(ITEMS_KO.get(x, x) for x in items if x != "9.01") or "8-K 공시"
    if base.startswith("424B"):
        return "증권 발행 설명서(424B)"
    return FORM_KO.get(base, base)


DIL_DAYS = 400


def dil_kind(form, base, items):
    """증자·희석 관련 공시 분류. supp=증권 발행 설명서(424B5·424B4: 실제 발행·ATM), shelf=선반등록(S-3),
    s1=S-1(신규 발행 또는 기존 주주 매도용), priv=비등록 주식 발행(8-K 3.02). 424B3·424B7 등 재판매용은 제외."""
    if base.startswith("424B"):
        return "supp" if base in ("424B5", "424B4") else None
    if base in ("S-3", "S-3ASR"): return "shelf"
    if base == "S-1": return "s1"
    if base == "8-K" and "3.02" in items: return "priv"
    return None


def _strip_html(doc_html):
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", doc_html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", html.unescape(t))


def _usd(g1, g2):
    v = float(g1.replace(",", ""))
    u = (g2 or "").lower()
    return v * (1e9 if u == "billion" else 1e6 if u == "million" else 1)


def analyze_dil(doc_html):
    """증권 신고서·발행 설명서 앞부분에서 ATM 여부·규모·발행가·주식 수를 글자로 읽는다(추정). 못 읽으면 항목을 비운다."""
    t = _strip_html(doc_html)[:60000]
    out = {"atm": bool(re.search(r"at[- ]the[- ]market|sales agreement|equity distribution agreement", t, re.I)),
           "resale": bool(re.search(r"selling (?:stock|share)holders?", t, re.I)
                          and re.search(r"not receive any (?:of the )?proceeds", t, re.I))}
    snip = None
    m = re.search(r"up to (?:an aggregate (?:offering price |amount )?of )?\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion)?", t, re.I)
    if m and _usd(m.group(1), m.group(2)) >= 1e6:
        out["amt"] = _usd(m.group(1), m.group(2)); snip = m
    else:
        m = re.search(r"(?:aggregate (?:offering|gross) (?:price|proceeds)|gross proceeds) of (?:approximately |up to )?\$\s?(\d[\d,]*(?:\.\d+)?)\s*(million|billion)?", t, re.I)
        if m and _usd(m.group(1), m.group(2)) >= 1e6:
            out["amt"] = _usd(m.group(1), m.group(2)); snip = m
    m = re.search(r"(\d[\d,]{6,})\s+shares of (?:our )?(?:Class A )?common stock", t, re.I)
    if m:
        v = int(m.group(1).replace(",", ""))
        if v >= 100000:
            out["sh"] = v
            snip = snip or m
    m = re.search(r"(?:public offering price|offering price|price) of \$\s?(\d+\.\d+) per share", t, re.I) or re.search(r"\$\s?(\d+\.\d+) per share", t)
    if m:
        v = float(m.group(1))
        if 0.05 <= v <= 10000: out["px"] = v
    if snip:
        a = max(0, snip.start() - 70)
        out["x"] = t[a: snip.end() + 150].strip()[:230]
    return out


def add_dilution(fl, old, warn, max_docs=3):
    """희석 공시 중 가장 최근 발행 설명서(120일 이내)와 선반등록·S-1(400일 이내)의 본문을 읽어 규모를 덧붙인다. 같은 공시는 다시 읽지 않는다."""
    L = fl.get("dil") or []
    oldm = {e.get("u"): e for e in (old or []) if e.get("u")}
    today = datetime.date.today()
    picks = []
    for kinds, days in ((("supp",), 120), (("shelf", "s1"), DIL_DAYS)):
        lim = (today - datetime.timedelta(days=days)).isoformat()
        e = next((x for x in L if x["k"] in kinds and x["d"] >= lim), None)
        if e: picks.append(e)
    n = 0
    for e in picks:
        o = oldm.get(e["u"])
        if o and o.get("an"):
            for k in ("atm", "resale", "amt", "sh", "px", "x", "an"):
                if k in o: e[k] = o[k]
            continue
        if n >= max_docs: continue
        n += 1
        try:
            e.update(analyze_dil(sec_get(e["u"])))
            e["an"] = 1
        except Exception as ex:
            warn.append(f"증자 공시 본문 읽기 실패({e['d']} {e['f']}): {type(ex).__name__} {str(ex)[:60]}")
    return L


def parse_filings(j, cik, today=None, days=180, keep=20):
    today = today or datetime.date.today()
    r = j["filings"]["recent"]
    n = len(r["accessionNumber"])
    its = r.get("items") or [""] * n
    docs = r.get("primaryDocument") or [""] * n
    cut = (today - datetime.timedelta(days=days)).isoformat()
    c90 = (today - datetime.timedelta(days=90)).isoformat()
    out, f4, f4docs, evs, dil = [], 0, [], [], []
    dcut = (today - datetime.timedelta(days=DIL_DAYS)).isoformat()
    for i in range(n):
        form, d = r["form"][i], r["filingDate"][i]
        if form == "4":
            if d >= c90:
                f4 += 1                                  # 내부자 거래 신고 건수
                if len(f4docs) < 40:                     # 거래 내용 분석용(최신순)
                    f4docs.append((d, r["accessionNumber"][i].replace("-", ""), docs[i]))
            continue
        base = form.split("/")[0]                        # 10-K/A -> 10-K
        if not (base in FORMS_OK or base.startswith("424B")):
            continue
        items = [x.strip() for x in (its[i] or "").split(",") if x.strip()]
        acc = r["accessionNumber"][i].replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{docs[i]}"
        dk = dil_kind(form, base, items)
        if dk and d >= dcut and len(dil) < 15:
            dil.append({"d": d, "f": form, "k": dk, "u": url})
        mk = marker_kind(base, items)
        if mk and len(evs) < 80:                         # 가격 차트 마커용(최근 공시 범위 전체, 제목·링크만)
            evs.append({"d": d, "k": mk, "ti": marker_title(base, items), "u": url})
        if d < cut:
            continue
        if base == "8-K":
            ti = " · ".join(ITEMS_KO.get(x, x) for x in items if x != "9.01") or "8-K 공시"
        elif base.startswith("424B"):
            ti = "증권 발행 설명서(424B)"
        else:
            ti = FORM_KO.get(base, base)
        if form.endswith("/A"): ti += " (정정)"
        out.append({"d": d, "f": form, "it": items, "ti": ti, "tg": filing_tags(base, items), "u": url})
    out.sort(key=lambda x: x["d"], reverse=True)
    evs.sort(key=lambda x: x["d"])
    dil.sort(key=lambda x: x["d"], reverse=True)
    return {"cik": cik, "f4": f4, "f4docs": f4docs, "items": out[:keep], "ev": evs, "dil": dil,
            "page": f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&owner=include&count=40"}


def excerpt(doc_html, item, n=300):
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", doc_html)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = re.sub(r"\s+", " ", html.unescape(t))
    m = re.search(r"Item\s*" + re.escape(item) + r"\.?\s*[^.]{0,90}?\.\s*", t, re.I)   # 'Item 1.01 제목.' 다음 본문
    if not m:
        return None
    x = t[m.end(): m.end() + n + 60].strip()
    if len(x) < 40:
        return None
    if len(x) > n:
        x = x[:n].rsplit(" ", 1)[0] + "…"
    return x


def add_excerpts(fl, warn, max_docs=5):
    today = datetime.date.today().isoformat()
    done = 0
    for it in fl["items"]:
        if done >= max_docs: break
        pick = next((i for i in ("1.01", "1.02", "2.01") if i in it["it"]), None)
        if it["f"] != "8-K" or not pick or it["d"] < (datetime.date.today() - datetime.timedelta(days=90)).isoformat():
            continue
        done += 1
        try:
            x = excerpt(sec_get(it["u"]), pick)
            if x: it["x"] = x
        except Exception as e:
            warn.append(f"공시 본문 발췌 실패({it['d']}): {type(e).__name__} {str(e)[:60]}")


def get_filings(sym, w):
    cik = cik_for(sym, w)
    if not cik:
        raise ValueError("SEC CIK를 찾지 못함(미국 상장사가 아니거나 티커 불일치)")
    return parse_filings(json.loads(sec_get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")), cik)


# ---------- 내부자 거래 방향 (Form 4: 공개시장 매수 P / 매도 S) ----------
INS_MAX = 30                                                     # 최근 90일 중 분석할 Form 4 최대 건수


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_form4(xml_text):
    root = ET.fromstring(xml_text.lstrip("\ufeff").strip())

    def tx(node, path):
        e = node.find(path) if node is not None else None
        return (e.text or "").strip() if e is not None and e.text else ""

    owner = tx(root, "reportingOwner/reportingOwnerId/rptOwnerName")
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    flag = lambda k: tx(rel, k).lower() in ("1", "true")
    role = tx(rel, "officerTitle") or ("이사" if flag("isDirector") else "10% 주주" if flag("isTenPercentOwner") else "")
    p10 = tx(root, "aff10b5One").lower() in ("1", "true")      # 10b5-1 사전 계획 거래 표시(2023년 이후 서식)
    out = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        out.append({
            "n": owner, "r": role, "p10": p10,
            "d": tx(t, "transactionDate/value")[:10],
            "c": tx(t, "transactionCoding/transactionCode"),
            "sh": _f(tx(t, "transactionAmounts/transactionShares/value")),
            "px": _f(tx(t, "transactionAmounts/transactionPricePerShare/value")),
        })
    return out


def summarize_insider(txs, n4, fails=0):
    ps = [x for x in txs if x["c"] in ("P", "S")]
    merged = {}                                                  # 같은 날·같은 사람·같은 구분은 합산
    for x in ps:
        m = merged.setdefault((x["d"], x["n"], x["c"], x["p10"]), {**x, "sh": 0.0, "v": 0.0})
        m["sh"] += x["sh"] or 0
        m["v"] += (x["sh"] or 0) * (x["px"] or 0)
    rows = sorted(merged.values(), key=lambda m: m["d"], reverse=True)
    for m in rows:
        m["px"] = round(m["v"] / m["sh"], 2) if m["sh"] else None
        m["sh"], m["v"] = round(m["sh"]), round(m["v"])
    buy, sell = [m for m in rows if m["c"] == "P"], [m for m in rows if m["c"] == "S"]
    return {
        "n4": n4, "fail": fails,
        "buy_n": len(buy), "buy_v": sum(m["v"] for m in buy), "buy_sh": sum(m["sh"] for m in buy), "buy_who": len({m["n"] for m in buy}),
        "sell_n": len(sell), "sell_v": sum(m["v"] for m in sell), "sell_sh": sum(m["sh"] for m in sell), "sell_who": len({m["n"] for m in sell}),
        "sell_p10": sum(1 for m in sell if m["p10"]),
        "other": sum(1 for x in txs if x["c"] not in ("P", "S")),   # 세금 상계(F)·주식 보상(A)·옵션 행사(M) 등
        "list": [{"d": m["d"], "n": m["n"], "r": m["r"], "c": m["c"], "sh": m["sh"], "px": m["px"], "p10": m["p10"]} for m in rows[:12]],
    }


def get_insider(cik, docs4, n4, warn):
    txs, fails = [], 0
    use = docs4[:INS_MAX]
    for d, acc, doc in use:
        fn = doc.split("/")[-1]                                  # xsl 렌더링 경로를 떼면 원본 XML
        if not fn.lower().endswith(".xml"):
            continue
        try:
            txs += parse_form4(sec_get(f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{fn}"))
        except Exception:
            fails += 1
    if use and fails == len(use):
        raise ValueError("Form 4 문서를 하나도 읽지 못함")
    if fails:
        warn.append(f"Form 4 {fails}/{len(use)}건 읽기 실패(나머지만 집계)")
    return summarize_insider(txs, n4, fails)


# ---------- 정부 계약 (USAspending.gov, 연방 계약 수주) ----------
def parse_gov(resp, queries, keep=10):
    STOP = {"inc", "llc", "corp", "co", "the", "ltd", "lp"}
    toks = [[t for t in re.findall(r"[a-z0-9]+", q.lower()) if t not in STOP] for q in queries]
    out, seen = [], set()
    for r in resp.get("results", []):
        rn = re.findall(r"[a-z0-9]+", (r.get("Recipient Name") or "").lower())
        if not any(t and all(x in rn for x in t) for t in toks):
            continue                                     # 수신자명이 검색어와 다른(우연히 걸린) 결과 제외
        aid = r.get("Award ID")
        if aid in seen: continue
        seen.add(aid)
        gid = r.get("generated_internal_id")
        ag = " / ".join(x for x in (r.get("Awarding Agency"), r.get("Awarding Sub Agency")) if x)
        out.append({"id": aid, "r": r.get("Recipient Name"), "amt": num(r.get("Award Amount")), "s": r.get("Start Date"),
                    "e": r.get("End Date"), "ag": ag, "ds": (r.get("Description") or "")[:160],
                    "u": f"https://www.usaspending.gov/award/{gid}" if gid else None})
    out.sort(key=lambda x: x["s"] or "", reverse=True)
    return out[:keep]


def get_gov(w, years=3):
    qs = w.get("gov_q") or [w.get("name") or w["sym"]]   # 자회사 명의 계약이면 watchlist.json의 gov_q로 지정
    today = datetime.date.today()
    seen, out = set(), []
    for q in qs:
        body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": [q],
                            "time_period": [{"start_date": (today - datetime.timedelta(days=365 * years)).isoformat(),
                                             "end_date": today.isoformat()}]},
                "fields": ["Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date",
                           "Awarding Agency", "Awarding Sub Agency", "Description"],
                "sort": "Start Date", "order": "desc", "limit": 25, "page": 1}
        req = urllib.request.Request("https://api.usaspending.gov/api/v2/search/spending_by_award/",
                                     data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        for g in parse_gov(json.loads(urllib.request.urlopen(req, timeout=40).read().decode()), qs, keep=25):
            if g["id"] not in seen:
                seen.add(g["id"]); out.append(g)
    out.sort(key=lambda x: x["s"] or "", reverse=True)
    return out[:10]


# ---------- 메인 ----------
SNAP_KEYS = ("px", "pt_mean", "pt_low", "pt_high", "rec_buy", "rec_hold", "rec_sell", "rec_n",
             "rev_0q", "rev_0y", "rev_1y", "short", "inst_pct", "ins_pct", "mcap", "cash", "debt")


def make_snap(s):
    """오늘 값 한 줄(야후가 과거 이력을 주지 않는 값들만). None은 생략."""
    A, I, F = s.get("analyst") or {}, s.get("info") or {}, s.get("fin") or {}
    pt, rec = A.get("pt") or {}, A.get("rec") or {}
    rv = {r.get("p"): r.get("avg") for r in (s.get("rev_est") or [])}
    buy = (rec.get("strongBuy") or 0) + (rec.get("buy") or 0) if rec else None
    sell = (rec.get("sell") or 0) + (rec.get("strongSell") or 0) if rec else None
    n = sum(rec.get(k) or 0 for k in ("strongBuy", "buy", "hold", "sell", "strongSell")) if rec else None
    px = (s.get("px") or {}).get("v") or []
    o = {"px": px[-1] if px else None, "pt_mean": pt.get("mean"), "pt_low": pt.get("low"), "pt_high": pt.get("high"),
         "rec_buy": buy, "rec_hold": rec.get("hold") if rec else None, "rec_sell": sell, "rec_n": n,
         "rev_0q": rv.get("0q"), "rev_0y": rv.get("0y"), "rev_1y": rv.get("+1y"),
         "short": I.get("short"), "inst_pct": I.get("inst_pct"), "ins_pct": I.get("ins_pct"), "mcap": I.get("mcap"),
         "cash": F.get("cash"), "debt": F.get("debt")}
    return {k: v for k, v in o.items() if v is not None}


def save_history(fresh, today, path="data/history.json"):
    """날짜별 스냅샷 누적(같은 날짜는 덮어씀). fresh = {종목: 종목 데이터} (이번에 새로 수집된 것만)."""
    hp = pathlib.Path(path)
    hist = {"v": 1, "days": []}
    if hp.exists():
        try:
            h = json.loads(hp.read_text(encoding="utf-8"))
            if isinstance(h.get("days"), list):
                hist = h
        except Exception:
            pass
    snap = {sym: make_snap(s) for sym, s in fresh.items()}
    snap = {k: v for k, v in snap.items() if v}
    day_ = next((x for x in hist["days"] if x.get("d") == today), None)
    if day_ is None:
        day_ = {"d": today, "s": {}}
        hist["days"].append(day_)
    day_["s"].update(snap)                                   # 실패한 종목은 그날 값이 비어 있음
    hist["days"].sort(key=lambda x: x["d"])
    hp.parent.mkdir(exist_ok=True)
    hp.write_text(json.dumps(hist, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return len(hist["days"])


def main():
    import yfinance as yf
    warn = []
    if not SEC_UA:
        warn.append("SEC_USER_AGENT 미설정: SEC가 요청을 거부할 수 있습니다(저장소 Secrets에 '이름 이메일' 형식으로 등록)")
    wl = json.loads(pathlib.Path("watchlist.json").read_text(encoding="utf-8"))["tickers"]
    old = {}
    p = pathlib.Path("data/stocks.json")
    if p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8")).get("stocks", {})
        except Exception:
            pass

    stocks, order, fresh = {}, [], {}
    for w in wl:
        sym = w["sym"].strip()
        order.append(sym)
        t = yf.Ticker(sym)
        s = {"sym": sym, "name": w.get("name") or sym}
        if w.get("kind"):
            s["kind"] = w["kind"]          # 예: "bond" = 채권 ETF(시나리오 기본값을 좁게)

        oa = (old.get(sym) or {}).get("asof")
        pr = retry(lambda: get_price(t, oa), f"{sym} 가격", warn)
        if pr is None:
            if sym in old:
                stocks[sym] = old[sym]
                warn.append(f"{sym}: 가격 수집 실패 -> 이전 값 유지(기준 {old[sym].get('asof')})")
            else:
                warn.append(f"{sym}: 가격 수집 실패, 이전 값도 없음")
            time.sleep(2)
            continue
        exp = pr.pop("exp", None)
        s.update(pr)
        if exp and pr["asof"] < exp:
            warn.append(f"{sym}: 최신 일봉이 예상({exp})보다 과거({pr['asof']}) - 야후 지연 또는 휴장일일 수 있음")

        info = retry(lambda: get_info(t), f"{sym} 기본정보", warn)
        s["info"] = info or {}
        if info and info.get("name") and not w.get("name"):
            s["name"] = info["name"]

        e = retry(lambda: get_earn(t), f"{sym} 분기 실적", warn)
        s["earn"] = e or []
        ed = retry(lambda: get_edates(t), f"{sym} 실적 발표일", warn, tries=2)
        s["edates"] = ed or []
        s["next_earn"] = get_next_earn(t, ed)
        s["analyst"] = get_analyst(t)
        try:
            oa = (old.get(sym) or {}).get("analyst") or {}
            if not s["analyst"].get("pt") and oa.get("pt"):            # 이번 수집 실패 시 이전 값 유지
                s["analyst"] = {**oa, **{k: v for k, v in s["analyst"].items() if v}}
                warn.append(f"{sym}: 애널리스트 일부 실패 -> 이전 값 유지")
            s["analyst"]["hist"] = merge_ahist(oa, s["analyst"], datetime.datetime.now(KST).strftime("%Y-%m-%d"))
        except Exception:
            s["analyst"]["hist"] = ((old.get(sym) or {}).get("analyst") or {}).get("hist") or []
        for key, fn_, what in (("rev_est", get_rev_est, "매출 컨센서스"), ("inst", get_inst, "기관 보유자")):
            v = retry(lambda: fn_(t), f"{sym} {what}", warn, tries=2)
            if v is None or (not v and (old.get(sym) or {}).get(key)):
                prev = (old.get(sym) or {}).get(key)
                s[key] = prev or []
                if prev: warn.append(f"{sym}: {what} 없음/실패 -> 이전 값 유지")
            else:
                s[key] = v
        # 기관 보유자 직전 분기 목록(신규 진입·이탈 비교용): 보고 기준일이 바뀌면 이전 목록을 inst_prev로 넘긴다
        try:
            oi = (old.get(sym) or {}).get("inst") or []
            op = (old.get(sym) or {}).get("inst_prev") or []
            dmax = lambda L: max([x.get("d") or "" for x in L] or [""])
            if s.get("inst") and oi and dmax(s["inst"]) > dmax(oi): s["inst_prev"] = oi
            else: s["inst_prev"] = op
        except Exception as e:
            s["inst_prev"] = []
        nw = retry(lambda: get_news({**w, "name": s["name"]}), f"{sym} 뉴스", warn, tries=2)
        if nw is None:                                   # 실패(빈 목록은 정상으로 취급)
            prev = (old.get(sym) or {}).get("news")
            s["news"] = prev or []
            if prev:
                warn.append(f"{sym}: 뉴스 실패 -> 이전 값 유지")
        else:
            s["news"] = nw
        if not s["analyst"].get("pt"):
            warn.append(f"{sym}: 목표주가 없음(커버리지 부족일 수 있음)")

        cn = retry(lambda: get_contract_news({**w, "name": s["name"]}), f"{sym} 계약 뉴스", warn, tries=2)
        if cn is None:
            s["cnews"] = (old.get(sym) or {}).get("cnews")
            if s["cnews"]: warn.append(f"{sym}: 계약 뉴스 실패 -> 이전 값 유지")
        else:
            s["cnews"] = cn
        fl = retry(lambda: get_filings(sym, w), f"{sym} SEC 공시", warn, tries=2)
        if fl is None:
            s["filings"] = (old.get(sym) or {}).get("filings")
            if s["filings"]: warn.append(f"{sym}: SEC 공시 실패 -> 이전 값 유지")
        else:
            add_excerpts(fl, warn)
            try:
                fl["dil"] = add_dilution(fl, ((old.get(sym) or {}).get("filings") or {}).get("dil"), warn)
            except Exception as e:
                warn.append(f"{sym}: 증자 공시 분석 실패 {type(e).__name__}")
            d4 = fl.pop("f4docs", [])
            ins = retry(lambda: get_insider(fl["cik"], d4, fl["f4"], warn), f"{sym} 내부자 거래", warn, tries=1) if d4 else summarize_insider([], 0)
            fl["ins"] = ins if ins is not None else ((old.get(sym) or {}).get("filings") or {}).get("ins")
            s["filings"] = fl
        ck = ((s.get("filings") or {}).get("cik"))
        if not ck:
            try: ck = cik_for(sym, w)
            except Exception: ck = None
        if ck:
            rp = retry(lambda: get_rpo(ck), f"{sym} 수주잔고(RPO)", warn, tries=2)
            if rp is None:
                s["rpo"] = (old.get(sym) or {}).get("rpo")
                if s["rpo"] is not None: warn.append(f"{sym}: 수주잔고 실패 -> 이전 값 유지")
            else:
                s["rpo"] = rp
        if isinstance(s.get("filings"), dict) and s["filings"].get("items") is not None:
            bl = retry(lambda: get_backlog(s["filings"], (old.get(sym) or {}).get("bl")), f"{sym} 회사 발표 백로그", warn, tries=2)
            if bl is None:
                s["bl"] = (old.get(sym) or {}).get("bl")
                if s["bl"] is not None: warn.append(f"{sym}: 회사 발표 백로그 실패 -> 이전 값 유지")
            else:
                s["bl"] = bl
        gv = retry(lambda: get_gov({**w, "name": s["name"]}), f"{sym} 정부 계약", warn, tries=2)
        if gv is None:
            s["gov"] = (old.get(sym) or {}).get("gov")
            if s["gov"] is not None: warn.append(f"{sym}: 정부 계약 실패 -> 이전 값 유지")
        else:
            s["gov"] = gv

        fn = retry(lambda: get_fin(t), f"{sym} 재무(주식 수·현금)", warn, tries=2)
        s["fin"] = fn if fn is not None else (old.get(sym) or {}).get("fin") or {}
        s["val"] = build_val(s)
        s["risk"] = build_risk(s)

        stocks[sym] = s
        fresh[sym] = s
        time.sleep(2)

    # 비교 기준 지수·ETF(상대강도 차트용): S&P 500, 우주 ETF
    old_b = {}
    try: old_b = json.loads(p.read_text(encoding="utf-8")).get("bench", {}) if p.exists() else {}
    except Exception: pass
    bench = {}
    for key, sym_, nm in (("SPY", "SPY", "S&P 500 (SPY)"), ("QQQ", "QQQ", "나스닥 100 (QQQ)"), ("UFO", "UFO", "우주 ETF (UFO)")):
        b = retry(lambda: get_price(yf.Ticker(sym_)), f"비교 {sym_}", warn, tries=2)
        if b is not None:
            bench[key] = {"name": nm, "d": b["px"]["d"], "v": b["px"]["v"]}
        elif key in old_b:
            bench[key] = old_b[key]; warn.append(f"비교 {sym_}: 실패 -> 이전 값 유지")
        time.sleep(2)

    now = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    out = {"meta": {"updated": now, "warnings": warn}, "order": order, "stocks": stocks, "bench": bench}
    pathlib.Path("data").mkdir(exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    failed = [f"{x} 가격" for x in order if x not in fresh]
    if "SPY" not in bench: failed.append("비교지수 SPY")
    pathlib.Path("data/health_stocks.json").write_text(json.dumps({"run": now, "ok": not failed, "failed": failed}, ensure_ascii=False), encoding="utf-8")
    try:
        nd = save_history(fresh, datetime.datetime.now(KST).strftime("%Y-%m-%d"))
        print("history days:", nd)
    except Exception as e:
        warn.append(f"스냅샷 누적 실패: {e}")
        out["meta"]["warnings"] = warn
        p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("saved", now, list(stocks), warn)


if __name__ == "__main__":
    main()
