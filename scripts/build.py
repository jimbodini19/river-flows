#!/usr/bin/env python3
"""
Rebuild index.html in place with fresh gauge, reservoir, and Toccoa data.

Data sources (fetched directly over HTTPS, no browser needed):
  - USGS NWIS Instantaneous Values (IV)  -> current CFS + water temp C
  - USGS NWIS Daily Values (DV)          -> 30-day daily-flow sparklines
  - BOR Hydromet daily.pl (per station)  -> Yakima-basin BOR gauges (QD daily mean: cfs + 30-day sparkline)
                                           and Cle Elum / Rimrock outflow (QD) + storage (AF)
  - TVA RestApi (Blue Ridge / BRDG1)     -> Toccoa generation schedule + tailwater discharge

Design notes:
  - index.html is the single source of truth for the gauge list, the RESERVOIRS list,
    and the TOCCOA_* block. We only rewrite per-item DATA VALUES (cfs/tempC/spark30,
    reservoir outflow/storage/series, Toccoa schedule/discharge) plus the page timestamp.
    Everything else (FISHABILITY/FLOAT maps, render logic, filters) is preserved verbatim.
  - We only OVERWRITE a value when we have fresh data for it. If a fetch fails or a source
    returns nothing, the prior value is kept (no regression to null / no-data).
"""

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
    PT = ZoneInfo("America/Los_Angeles")
except Exception:  # pragma: no cover
    PT = None

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "..", "index.html")

USGS_IV = "https://waterservices.usgs.gov/nwis/iv/"
USGS_DV = "https://waterservices.usgs.gov/nwis/dv/"
BOR_DAILY = "https://www.usbr.gov/pn-bin/daily.pl"
TVA_GEN = "https://www.tva.com/RestApi/generation-releases/BRDG1"
TVA_OBS = "https://www.tva.com/RestApi/observed-data/BRDG1"

# USGS sends this number when a gauge has no reading (ice, equipment trouble).
# Only this exact value means "missing": real flows can be negative on tidal gauges.
USGS_NO_DATA = -999999

UA = {"User-Agent": "river-flows-refresh/1.0 (+https://jimbodini19.github.io/river-flows/)"}
TVA_HEADERS = dict(UA)
TVA_HEADERS["X-Requested-With"] = "XMLHttpRequest"
TVA_HEADERS["Accept"] = "application/json, text/plain, */*"


def http_get(url, retries=3, timeout=45, headers=None):
    last = None
    hdrs = headers or UA
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa
            last = e
            sys.stderr.write(f"fetch attempt {attempt+1} failed for {url[:80]}...: {e}\n")
    sys.stderr.write(f"GIVING UP on {url[:80]}...: {last}\n")
    return None


# ---------- parse the gauge list out of index.html ----------

def parse_gauges(html):
    """Return list of dicts: {id, source, borLabel}. Order preserved."""
    gauges = []
    for m in re.finditer(r"\{\s*id:\s*'([^']+)',\s*source:\s*'(usgs|bor)'", html):
        gid, source = m.group(1), m.group(2)
        bl = None
        if source == "bor":
            lm = re.search(
                r"id:\s*'" + re.escape(gid) + r"'.*?borLabel:\s*'((?:[^'\\]|\\.)*)'",
                html,
            )
            if lm:
                bl = lm.group(1).replace("\\'", "'")
        gauges.append({"id": gid, "source": source, "borLabel": bl})
    return gauges


# ---------- USGS ----------

def chunk(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def fetch_usgs_current(site_ids):
    """siteCode -> {cfs: float|None, temp: float|None}. Last real value per parameter;
    None when the gauge reported only USGS_NO_DATA, so the card shows "No data"."""
    out = {}
    for grp in chunk(site_ids, 8):
        url = (USGS_IV + "?sites=" + ",".join(grp)
               + "&period=PT2H&parameterCd=00060,00010&format=json")
        body = http_get(url)
        if not body:
            continue
        try:
            j = json.loads(body)
        except Exception as e:
            sys.stderr.write(f"USGS IV parse error: {e}\n")
            continue
        for ts in j.get("value", {}).get("timeSeries", []):
            site = ts["sourceInfo"]["siteCode"][0]["value"]
            pc = ts["variable"]["variableCode"][0]["value"]
            vals = ts["values"][0]["value"] if ts.get("values") else []
            if not vals:
                continue
            nums = []
            for v in vals:
                try:
                    nums.append(float(v["value"]))
                except Exception:
                    pass
            if not nums:
                continue
            real = [n for n in nums if n != USGS_NO_DATA]
            last = real[-1] if real else None
            key = {"00060": "cfs", "00010": "temp"}.get(pc)
            if key:
                rec = out.setdefault(site, {})
                if last is not None or key not in rec:
                    rec[key] = last
    return out


def fetch_usgs_sparklines(site_ids):
    """siteCode -> [int,...] daily mean flow, last ~30 days."""
    today = datetime.now(PT) if PT else datetime.utcnow()
    start = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    end = today.strftime("%Y-%m-%d")
    url = (USGS_DV + "?sites=" + ",".join(site_ids)
           + f"&startDT={start}&endDT={end}&parameterCd=00060&statCd=00003&format=json")
    body = http_get(url)
    out = {}
    if not body:
        return out
    try:
        j = json.loads(body)
    except Exception as e:
        sys.stderr.write(f"USGS DV parse error: {e}\n")
        return out
    for ts in j.get("value", {}).get("timeSeries", []):
        site = ts["sourceInfo"]["siteCode"][0]["value"]
        vals = ts["values"][0]["value"] if ts.get("values") else []
        arr = []
        for v in vals:
            try:
                n = float(v["value"])
            except Exception:
                continue
            if n != USGS_NO_DATA:
                arr.append(int(round(n)))
        if len(arr) >= 3:
            out[site] = arr
    return out


# ---------- BOR gauges (daily.pl per station: QD daily mean flow) ----------

def fetch_bor_station(station):
    """station = BOR CBTT code (gauge id, e.g. 'YUMW'). Returns
    {cfs, spark, updated} from the last ~33 days of daily mean flow (QD),
    or None. The newest day is usually blank until finalized, so the card
    shows the latest finalized daily mean (normally yesterday)."""
    today = datetime.now(PT) if PT else datetime.utcnow()
    start = today - timedelta(days=33)
    url = (BOR_DAILY + f"?station={station}&format=csv"
           + f"&year={start.year}&month={start.month}&day={start.day}"
           + f"&year={today.year}&month={today.month}&day={today.day}"
           + "&pcode=QD")
    body = http_get(url)
    if not body:
        return None
    toks = [t for t in re.split(r"\s+", body) if "," in t]
    vals, last = [], None
    for t in toks:
        if not re.match(r"\d{4}-\d{2}-\d{2},", t):
            continue
        f = t.split(",")
        if len(f) > 1 and f[1].strip():
            try:
                vals.append(float(f[1]))
                last = f[0]
            except Exception:
                pass
    if not vals:
        sys.stderr.write(f"BOR gauge {station}: no QD values\n")
        return None
    return {"cfs": round(vals[-1]),
            "spark": [int(round(v)) for v in vals[-30:]],
            "updated": last}


def fetch_bor(bor_gauges):
    """gauge id -> {cfs, spark, updated}. Keyed by BOR station code (the gauge id).
    Replaces the old yakstats.txt label match, which compared only the first 8
    letters of each label, so every 'Yakima River ...' gauge got the first
    Yakima line's value (Horlick, Roza, Parker all showed Easton's ~186 cfs)."""
    out = {}
    for g in bor_gauges:
        d = fetch_bor_station(g["id"])
        if d:
            out[g["id"]] = d
    return out


# ---------- BOR reservoirs (daily.pl per station: QD outflow + AF storage) ----------

def fetch_reservoir(station):
    """
    station = 'CLE' | 'RIM'. Returns dict with outflow, outflow30, storageAF,
    storagePrevAF, updated (YYYY-MM-DD of last QD reading), or None on failure.
    daily.pl returns plain CSV: header 'DateTime,<sta>_qd,<sta>_af' then dated rows.
    Latest day is often blank until finalized, so blank values are dropped.
    """
    today = datetime.now(PT) if PT else datetime.utcnow()
    start = today - timedelta(days=33)
    url = (BOR_DAILY + f"?station={station}&format=csv"
           + f"&year={start.year}&month={start.month}&day={start.day}"
           + f"&year={today.year}&month={today.month}&day={today.day}"
           + "&pcode=QD&pcode=AF")
    body = http_get(url)
    if not body:
        return None
    toks = [t for t in re.split(r"\s+", body) if "," in t]
    header = next((t for t in toks if t.startswith("DateTime")), None)
    if not header:
        sys.stderr.write(f"reservoir {station}: no header in daily.pl response\n")
        return None
    cols = header.split(",")
    sl = station.lower()
    qd_i = cols.index(sl + "_qd") if (sl + "_qd") in cols else -1
    af_i = cols.index(sl + "_af") if (sl + "_af") in cols else -1
    if qd_i < 0:
        sys.stderr.write(f"reservoir {station}: no QD column\n")
        return None
    qd, af, last_qd_date = [], [], None
    for t in toks:
        if not re.match(r"\d{4}-\d{2}-\d{2},", t):
            continue
        f = t.split(",")
        if qd_i < len(f) and f[qd_i].strip():
            try:
                qd.append(int(round(float(f[qd_i]))))
                last_qd_date = f[0]
            except Exception:
                pass
        if 0 <= af_i < len(f) and f[af_i].strip():
            try:
                af.append(int(round(float(f[af_i]))))
            except Exception:
                pass
    if not qd:
        sys.stderr.write(f"reservoir {station}: no QD values\n")
        return None
    res = {"outflow": qd[-1], "outflow30": qd[-30:], "updated": last_qd_date}
    if len(af) >= 1:
        res["storageAF"] = af[-1]
    if len(af) >= 2:
        res["storagePrevAF"] = af[-2]
    return res


def fetch_reservoirs(html):
    """Find reservoir ids in the RESERVOIRS array and fetch each. id -> data dict."""
    ids = re.findall(r"\{\s*id:\s*'(CLE|RIM)'", html)
    out = {}
    for sid in ids:
        d = fetch_reservoir(sid)
        if d:
            out[sid] = d
    return out


# ---------- TVA Toccoa / Blue Ridge ----------

def fetch_toccoa():
    """Returns {updated, discharge, gen:[{day,time,gen}]} or None on failure."""
    gen_body = http_get(TVA_GEN, headers=TVA_HEADERS)
    obs_body = http_get(TVA_OBS, headers=TVA_HEADERS)
    if not gen_body or not obs_body:
        return None
    try:
        gen = json.loads(gen_body)
        obs = json.loads(obs_body)
    except Exception as e:
        sys.stderr.write(f"TVA parse error: {e}\n")
        return None
    if not isinstance(gen, list) or not isinstance(obs, list) or not gen or not obs:
        return None
    gens = []
    for g in gen:
        day = (g.get("Day") or "").strip()
        tm = re.sub(r"\s*EDT\s*$", "", (g.get("Time") or "")).strip()
        try:
            gv = int(float(g.get("Generators", "0")))
        except Exception:
            gv = 0
        if day and tm:
            gens.append({"day": day, "time": tm, "gen": gv})
    if not gens:
        return None
    last = obs[-1]
    disch_raw = str(last.get("AverageHourlyDischarge", "")).replace(",", "").strip()
    try:
        disch = int(round(float(disch_raw)))
    except Exception:
        return None
    day = (last.get("Day") or "").strip()
    tm = (last.get("Time") or "").strip()
    try:
        mm, dd, _yy = day.split("/")
        upd = f"{int(mm)}/{int(dd)} {tm}"
    except Exception:
        upd = (day + " " + tm).strip()
    return {"updated": upd, "discharge": disch, "gen": gens}


# ---------- rewrite ----------

def fmt_num(v):
    if v is None:
        return "null"
    if abs(v - round(v)) < 1e-9:
        return str(int(round(v)))
    return ("%.2f" % v).rstrip("0").rstrip(".")


def scrub_no_data(line):
    """Clear USGS_NO_DATA values already saved on a gauge line, for when a gauge
    drops out of the feed and nothing fresh overwrites them."""
    nd = re.escape(str(USGS_NO_DATA))
    line = re.sub(r"\b(cfs|tempC):\s*" + nd + r"(?![\d.])", r"\1: null", line)

    def clean(m):
        vals = [x.strip() for x in m.group(1).split(",") if x.strip()]
        return "spark30: [" + ",".join(x for x in vals if x != str(USGS_NO_DATA)) + "]"

    if str(USGS_NO_DATA) in line:
        line = re.sub(r"spark30:\s*\[([^\]]*)\]", clean, line, count=1)
    return line


def build_html(html, gauges, usgs_cur, usgs_spark, bor):
    lines = html.split("\n")
    by_id = {g["id"]: g for g in gauges}

    def rewrite_line(line):
        m = re.search(r"id:\s*'([^']+)'", line)
        if not m:
            return line
        gid = m.group(1)
        g = by_id.get(gid)
        if not g:
            return line
        if g["source"] == "usgs":
            cur = usgs_cur.get(gid, {})
            if "cfs" in cur:
                line = re.sub(r"cfs:\s*(?:null|-?\d+(?:\.\d+)?)",
                              "cfs: " + fmt_num(cur["cfs"]), line, count=1)
            if "temp" in cur:
                line = re.sub(r"tempC:\s*(?:null|-?\d+(?:\.\d+)?)",
                              "tempC: " + fmt_num(cur["temp"]), line, count=1)
            arr = usgs_spark.get(gid)
            if arr:
                line = re.sub(r"spark30:\s*\[[^\]]*\]",
                              "spark30: [" + ",".join(str(x) for x in arr) + "]",
                              line, count=1)
            line = scrub_no_data(line)
        else:  # bor
            d = bor.get(gid)
            if d:
                line = re.sub(r"cfs:\s*(?:null|-?\d+(?:\.\d+)?)",
                              "cfs: " + fmt_num(d["cfs"]), line, count=1)
                if d.get("spark"):
                    line = re.sub(r"spark30:\s*\[[^\]]*\]",
                                  "spark30: [" + ",".join(str(x) for x in d["spark"]) + "]",
                                  line, count=1)
        return line

    lines = [rewrite_line(ln) for ln in lines]
    html = "\n".join(lines)
    return html


def rewrite_reservoirs(html, res):
    """res: {id: {outflow, outflow30, storageAF, storagePrevAF, updated}}."""
    if not res:
        return html
    dates = [v["updated"] for v in res.values() if v.get("updated")]
    if dates:
        newdate = max(dates)
        html = re.sub(r"(const RES_UPDATED = ')[^']*(';)",
                      lambda m: m.group(1) + newdate + m.group(2), html, count=1)
    for sid, v in res.items():
        m = re.search(r"\{\s*id:\s*'" + re.escape(sid) + r"'.*?outflow30:\s*\[[^\]]*\]\s*\}",
                      html, re.S)
        if not m:
            continue
        block = m.group(0)
        nb = block
        if "outflow" in v:
            nb = re.sub(r"outflow:\s*-?\d+", "outflow: %d" % v["outflow"], nb, count=1)
        if "storageAF" in v:
            nb = re.sub(r"storageAF:\s*-?\d+", "storageAF: %d" % v["storageAF"], nb, count=1)
        if "storagePrevAF" in v:
            nb = re.sub(r"storagePrevAF:\s*-?\d+",
                        "storagePrevAF: %d" % v["storagePrevAF"], nb, count=1)
        if v.get("outflow30"):
            nb = re.sub(r"outflow30:\s*\[[^\]]*\]",
                        "outflow30: [" + ",".join(str(x) for x in v["outflow30"]) + "]",
                        nb, count=1)
        html = html.replace(block, nb, 1)
    return html


def rewrite_toccoa(html, t):
    if not t:
        return html
    html = re.sub(r"(const TOCCOA_UPDATED = ')[^']*(';)",
                  lambda m: m.group(1) + t["updated"] + m.group(2), html, count=1)
    html = re.sub(r"(const TOCCOA_DISCHARGE = )\d+",
                  lambda m: m.group(1) + str(t["discharge"]), html, count=1)
    rows = ",\n".join(
        "  { day: '%s', time: '%s', gen: %d }" % (g["day"], g["time"].replace("'", ""), g["gen"])
        for g in t["gen"])
    new_block = "const TOCCOA_GEN = [\n" + rows + ",\n];"
    html = re.sub(r"const TOCCOA_GEN = \[.*?\];", lambda m: new_block, html, count=1, flags=re.S)
    return html


def stamp_time(html):
    now = datetime.now(PT) if PT else datetime.utcnow()
    stamp = now.strftime("%B %-d, %Y at %-I:%M %p PT")
    return re.sub(r'(<div class="meta" id="meta">Updated: )[^<]*(</div>)',
                  lambda mm: mm.group(1) + stamp + mm.group(2), html, count=1)


def main():
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    gauges = parse_gauges(html)
    usgs_ids = [g["id"] for g in gauges if g["source"] == "usgs"]
    bor_gauges = [g for g in gauges if g["source"] == "bor"]
    sys.stderr.write(f"Parsed {len(gauges)} gauges ({len(usgs_ids)} USGS, {len(bor_gauges)} BOR)\n")

    usgs_cur = fetch_usgs_current(usgs_ids)
    usgs_spark = fetch_usgs_sparklines(usgs_ids)
    bor = fetch_bor(bor_gauges)
    reservoirs = fetch_reservoirs(html)
    toccoa = fetch_toccoa()
    sys.stderr.write(
        f"Fetched: {len(usgs_cur)} USGS current, {len(usgs_spark)} sparklines, "
        f"{len(bor)} BOR gauges, {len(reservoirs)} reservoirs, "
        f"toccoa={'yes' if toccoa else 'no'}\n")

    if not any([usgs_cur, usgs_spark, bor, reservoirs, toccoa]):
        sys.stderr.write("No data fetched from any source; leaving index.html unchanged.\n")
        return 0

    new_html = build_html(html, gauges, usgs_cur, usgs_spark, bor)
    new_html = rewrite_reservoirs(new_html, reservoirs)
    new_html = rewrite_toccoa(new_html, toccoa)
    new_html = stamp_time(new_html)
    with open(INDEX, "w", encoding="utf-8") as f:
        f.write(new_html)
    sys.stderr.write("index.html updated.\n")
    return 0


def selftest():
    """Offline test of the rewrite logic (no network)."""
    with open(INDEX, encoding="utf-8") as f:
        html = f.read()
    gauges = parse_gauges(html)
    assert len(gauges) >= 30, gauges
    usgs_ids = [g["id"] for g in gauges if g["source"] == "usgs"]
    gid = usgs_ids[0]
    cur = {gid: {"cfs": 1234.0, "temp": 11.1}}
    spark = {gid: [1, 2, 3, 4, 5]}
    out = build_html(html, gauges, cur, spark, {})
    assert "cfs: 1234" in out
    assert "tempC: 11.1" in out
    assert "spark30: [1,2,3,4,5]" in out
    other = usgs_ids[1]
    assert re.search(r"id: '" + other + r"'.*cfs: \d", out)

    # USGS no-data: parsed as missing, falls back to the last real reading, never saved
    def ts(site, pc, vals):
        return {"sourceInfo": {"siteCode": [{"value": site}]},
                "variable": {"variableCode": [{"value": pc}]},
                "values": [{"value": [{"value": v} for v in vals]}]}

    nd = str(USGS_NO_DATA)
    a, b = usgs_ids[0], usgs_ids[1]
    fake = json.dumps({"value": {"timeSeries": [
        ts(a, "00060", [nd, nd]), ts(a, "00010", [nd]),
        ts(b, "00060", ["55", nd])]}})
    fake_dv = json.dumps({"value": {"timeSeries": [ts(a, "00060", ["7", nd, "8", "9", nd])]}})
    real_get = globals()["http_get"]
    try:
        globals()["http_get"] = lambda *_a, **_k: fake
        c = fetch_usgs_current([a, b])
        globals()["http_get"] = lambda *_a, **_k: fake_dv
        sp = fetch_usgs_sparklines([a, b])
    finally:
        globals()["http_get"] = real_get
    assert c == {a: {"cfs": None, "temp": None}, b: {"cfs": 55.0}}, c
    assert sp == {a: [7, 8, 9]}, sp
    ln = re.search(r"\{ id: '" + a + r"'.*", build_html(html, gauges, c, sp, {})).group(0)
    assert "cfs: null" in ln and "tempC: null" in ln and "spark30: [7,8,9]" in ln, ln
    # already saved, and the gauge returns nothing new
    old = "{ id: '%s', cfs: -999999, tempC: -999999, spark30: [4,5,-999999,6] }" % a
    assert build_html(old, gauges, {}, {}, {}) == \
        "{ id: '%s', cfs: null, tempC: null, spark30: [4,5,6] }" % a

    # BOR gauge rewrite keyed by station id, cfs + sparkline
    bor_ids = [g["id"] for g in gauges if g["source"] == "bor"]
    bd = {bor_ids[0]: {"cfs": 4321, "spark": [9, 8, 7], "updated": "2026-12-31"}}
    outb = build_html(html, gauges, {}, {}, bd)
    bl = re.search(r"\{ id: '" + bor_ids[0] + r"'.*", outb).group(0)
    assert "cfs: 4321" in bl and "spark30: [9,8,7]" in bl, bl
    bl2 = re.search(r"\{ id: '" + bor_ids[1] + r"'.*", outb).group(0)
    assert "cfs: 4321" not in bl2, "BOR value leaked to another gauge"

    # reservoir rewrite
    res = {"CLE": {"outflow": 9999, "outflow30": [7, 8, 9], "storageAF": 111111,
                   "storagePrevAF": 222222, "updated": "2026-12-31"}}
    out2 = rewrite_reservoirs(out, res)
    assert "const RES_UPDATED = '2026-12-31';" in out2, "RES_UPDATED not rewritten"
    cle = re.search(r"\{\s*id:\s*'CLE'.*?outflow30:\s*\[[^\]]*\]\s*\}", out2, re.S).group(0)
    assert "outflow: 9999" in cle and "storageAF: 111111" in cle and \
           "storagePrevAF: 222222" in cle and "outflow30: [7,8,9]" in cle, cle
    # RIM left untouched (we only passed CLE)
    rim = re.search(r"\{\s*id:\s*'RIM'.*?outflow30:\s*\[[^\]]*\]\s*\}", out2, re.S).group(0)
    assert "outflow: 9999" not in rim

    # toccoa rewrite
    tt = {"updated": "12/31 9 PM EDT", "discharge": 4242,
          "gen": [{"day": "12/31/2026", "time": "1 AM - Noon", "gen": 0},
                  {"day": "12/31/2026", "time": "Noon - 7 PM", "gen": 1}]}
    out3 = rewrite_toccoa(out2, tt)
    assert "const TOCCOA_UPDATED = '12/31 9 PM EDT';" in out3
    assert "const TOCCOA_DISCHARGE = 4242;" in out3
    assert "{ day: '12/31/2026', time: 'Noon - 7 PM', gen: 1 }" in out3
    print("selftest OK:", len(gauges), "gauges; reservoir + toccoa rewrite verified")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        selftest()
    else:
        sys.exit(main())
