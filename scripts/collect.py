import csv, io, json, datetime, urllib.request, pathlib

def fred(sid):
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
    raw = urllib.request.urlopen(url, timeout=30).read().decode()
    out = {}
    for row in list(csv.reader(io.StringIO(raw)))[1:]:
        try: out[row[0]] = float(row[1])
        except (ValueError, IndexError): pass
    return out

def tail(d, n): return [d[k] for k in sorted(d)[-n:]]

krw, jpy = fred("DEXKOUS"), fred("DEXJPUS")
y10, y3, m3 = fred("DGS10"), fred("DGS3"), fred("DTB3")
cross = {k: krw[k] / jpy[k] * 100 for k in krw if k in jpy}

data = {
  "meta": {"updated": datetime.date.today().isoformat(), "source": "FRED"},
  "fx": [
    ["원/달러", round(tail(krw,1)[0], 2), tail(krw, 40)],
    ["엔/달러", round(tail(jpy,1)[0], 2), tail(jpy, 40)],
    ["엔/원(100엔)", round(tail(cross,1)[0], 2), tail(cross, 40)],
  ],
  "y10": tail({k: v for k, v in y10.items() if k in y3}, 60),
  "y3":  tail({k: v for k, v in y3.items() if k in y10}, 60),
  "m3": tail(m3, 1)[0],
}
pathlib.Path("data").mkdir(exist_ok=True)
pathlib.Path("data/data.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
print("saved", data["meta"])
