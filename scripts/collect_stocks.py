"""관심종목 자동 데이터 수집 (1단계: 가격·차트·목표주가·실적)
- 입력 : watchlist.json (저장소 루트)
- 출력 : data/stocks.json
- 종목/항목별로 실패를 격리합니다. 한 종목의 가격 수집이 통째로 실패하면 이전 값을 유지합니다.
"""
import json, math, time, datetime, pathlib, re, urllib.request, urllib.parse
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
def get_price(t):
    h = t.history(period="5y", auto_adjust=False).dropna(subset=["Close"])
    if len(h) < 5:
        raise ValueError(f"가격 데이터 부족({len(h)})")
    vol = [int(x) for x in h["Volume"].fillna(0)]
    return {
        "px": {"d": [day(i) for i in h.index], "v": [round(float(x), 2) for x in h["Close"]]},
        "vol": vol[-1],
        "avgvol": int(sum(vol[-20:]) / len(vol[-20:])),
        "asof": day(h.index[-1]),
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
    df = t.get_earnings_dates(limit=8)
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
    except Exception:
        pass
    try:
        ud = t.upgrades_downgrades
        rows = []
        if ud is not None and not ud.empty:
            for idx, r in ud.sort_index(ascending=False).head(8).iterrows():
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


# ---------- 메인 ----------
def main():
    import yfinance as yf
    warn = []
    wl = json.loads(pathlib.Path("watchlist.json").read_text(encoding="utf-8"))["tickers"]
    old = {}
    p = pathlib.Path("data/stocks.json")
    if p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8")).get("stocks", {})
        except Exception:
            pass

    stocks, order = {}, []
    for w in wl:
        sym = w["sym"].strip()
        order.append(sym)
        t = yf.Ticker(sym)
        s = {"sym": sym, "name": w.get("name") or sym}

        pr = retry(lambda: get_price(t), f"{sym} 가격", warn)
        if pr is None:
            if sym in old:
                stocks[sym] = old[sym]
                warn.append(f"{sym}: 가격 수집 실패 -> 이전 값 유지(기준 {old[sym].get('asof')})")
            else:
                warn.append(f"{sym}: 가격 수집 실패, 이전 값도 없음")
            time.sleep(2)
            continue
        s.update(pr)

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

        stocks[sym] = s
        time.sleep(2)

    now = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    out = {"meta": {"updated": now, "warnings": warn}, "order": order, "stocks": stocks}
    pathlib.Path("data").mkdir(exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("saved", now, list(stocks), warn)


if __name__ == "__main__":
    main()
