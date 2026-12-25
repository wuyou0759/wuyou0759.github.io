"""Download growth and inflation and write inflation-growth/data.json.

Run by .github/workflows/site.yml every day. To run it yourself:
    python3 scripts/update_quadrants.py

An economy whose new figures are missing or look wrong keeps its old ones. The
problem is printed and the script exits with an error, so the run shows as failed.
If a flagged change turns out to be real, run it again with --accept.
"""
import csv
import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "inflation-growth" / "data.json"
START = 2014        # first year downloaded
MIN_QUARTERS = 48   # ten years of comparison plus the eight quarters drawn
MAX_JUMP = 10       # points: largest believable change from one quarter to the next
MAX_REVISION = 3    # points: largest believable change to a quarter already published

# Name on the page -> OECD code. The order here is the order on the page.
OECD = {
    "United States": "USA", "Japan": "JPN", "Germany": "DEU", "United Kingdom": "GBR",
    "France": "FRA", "Italy": "ITA", "Canada": "CAN", "Euro area": "EA",
    "South Korea": "KOR", "China": "CHN", "India": "IND", "Indonesia": "IDN",
}
SINGAPORE = "Singapore"
NAMES = [*OECD, SINGAPORE]

OECD_URL = ("https://sdmx.oecd.org/public/rest/data/{}?startPeriod={}"
            "&dimensionAtObservation=AllDimensions&format=csv")
OECD_GDP = "OECD.SDD.NAD,DSD_NAMAIN1@DF_QNA_EXPENDITURE_GROWTH_OECD,1.1/Q..{}.S1..B1GQ......GY."
# The OECD is moving countries from the second CPI table to the first, so read both.
OECD_CPI = ["OECD.SDD.TPS,DSD_PRICES_COICOP2018@DF_PRICES_C2018_ALL,1.0/{}.M.N.CPI.PA._T.N.GY",
            "OECD.SDD.TPS,DSD_PRICES@DF_PRICES_ALL,1.0/{}.M.N.CPI.PA._T.N.GY"]
# The OECD's India series is the industrial workers' index, so headline CPI comes from the IMF.
IMF_INDIA_CPI = ("https://api.imf.org/external/sdmx/2.1/data/IMF.STA,CPI/"
                 "IND.CPI._T.YOY_PCH_PA_PT.M?startPeriod={}-01")
SINGSTAT_URL = "https://tablebuilder.singstat.gov.sg/api/table/tabledata/{}"
SINGSTAT_GDP = ("M015942", "GDP In Chained (2015) Dollars")  # seasonally adjusted, in dollars
SINGSTAT_CPI = ("M213781", "All Items")


def download(url, accept="*/*"):
    request = urllib.request.Request(url, headers={"User-Agent": "quadrants-updater/1.0", "Accept": accept})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.read().decode("utf-8-sig")
        except OSError as error:
            refused = isinstance(error, urllib.error.HTTPError) and error.code < 500 and error.code != 429
            if refused or attempt == 2:
                raise
            time.sleep(20 * (attempt + 1))


def oecd(key, start):
    """{economy code: {period: value}} from one OECD table."""
    text = download(OECD_URL.format(key.format("+".join(OECD.values())), start))
    found = {}
    for row in csv.DictReader(io.StringIO(text)):
        if row["OBS_VALUE"]:
            found.setdefault(row["REF_AREA"], {})[row["TIME_PERIOD"]] = float(row["OBS_VALUE"])
    return found


def imf(url):
    """{period: value} from an IMF series, with 2026-M11 rewritten as 2026-11."""
    found = {}
    for item in ET.fromstring(download(url)).iter():
        if item.tag.endswith("Obs") and item.get("OBS_VALUE"):
            found[item.get("TIME_PERIOD").replace("-M", "-")] = float(item.get("OBS_VALUE"))
    return found


def singstat(table, row_name):
    """{period: value}, with periods written the OECD way: 2026-Q3, 2026-11."""
    rows = json.loads(download(SINGSTAT_URL.format(table), "application/json"))["Data"]["row"]
    row = next(r for r in rows if r["rowText"].strip() == row_name)
    found = {}
    for cell in row["columns"]:
        year, part = cell["key"].split()
        if int(year) >= START - 1 and re.fullmatch(r"-?[\d.]+", cell["value"]):
            period = f"Q{part[0]}" if part.endswith("Q") else f"{time.strptime(part, '%b').tm_mon:02d}"
            found[f"{year}-{period}"] = float(cell["value"])
    return found


def year_on_year(levels):
    """Turn quarterly levels into % change from the same quarter a year earlier."""
    growth = {}
    for period, value in levels.items():
        before = levels.get(f"{int(period[:4]) - 1}{period[4:]}")
        if before:
            growth[period] = 100 * (value / before - 1)
    return growth


def quarterly(gdp, cpi):
    """Join the two into quarterly lists from Q1 of START, up to the last complete quarter."""
    growth, inflation = [], []
    for n in range(400):
        year, quarter = START + n // 4, n % 4 + 1
        months = [cpi.get(f"{year}-{m:02d}") for m in range(quarter * 3 - 2, quarter * 3 + 1)]
        have = [v for v in months if v is not None]
        g = gdp.get(f"{year}-Q{quarter}")
        # A month can be missing for good (US, October 2025), so two will do once the quarter is over.
        if g is None or months[2] is None or len(have) < 2:
            break
        growth.append(round(g, 3))
        inflation.append(round(sum(have) / len(have), 3))
    return {"growth": growth, "inflation": inflation}


def problem(new, old, accept):
    """Why the new figures can't be used, or None."""
    count = len(new["growth"])
    if count < MIN_QUARTERS:
        return f"only {count} complete quarters"
    if old and count < len(old["growth"]):
        return f"{len(old['growth']) - count} published quarter(s) disappeared"
    if accept or not old:
        return None
    for kind in ("growth", "inflation"):
        for n, value in enumerate(new[kind]):
            where = f"{kind} in Q{n % 4 + 1} {START + n // 4}"
            if n < len(old[kind]):
                if abs(value - old[kind][n]) > MAX_REVISION:
                    return f"{where} was revised from {old[kind][n]} to {value}"
            elif abs(value - new[kind][n - 1]) > MAX_JUMP:
                return f"{where} jumped from {new[kind][n - 1]} to {value}"
    return None


def main():
    accept = "--accept" in sys.argv
    saved = json.loads(OUT.read_text()) if OUT.exists() else {"economies": {}}
    problems = []

    def attempt(what, get, fallback):
        try:
            return get()
        except Exception as error:  # one source being down must not stop the others
            problems.append(f"{what}: {type(error).__name__}: {error}")
            return fallback

    gdp = attempt("OECD GDP", lambda: oecd(OECD_GDP, f"{START}-Q1"), {})
    tables = [attempt("OECD CPI", lambda key=key: oecd(key, f"{START}-01"), {}) for key in OECD_CPI]
    raw = {}
    for name, code in OECD.items():
        # Use the table with the latest month, if it goes back far enough.
        options = [t[code] for t in tables if f"{START}-01" in t.get(code, {})]
        raw[name] = gdp.get(code, {}), max(options, key=max, default={})
    raw["India"] = raw["India"][0], attempt("India CPI", lambda: imf(IMF_INDIA_CPI.format(START)), {})
    raw[SINGAPORE] = (attempt("Singapore GDP", lambda: year_on_year(singstat(*SINGSTAT_GDP)), {}),
                      attempt("Singapore CPI", lambda: singstat(*SINGSTAT_CPI), {}))

    economies = {}
    for name in NAMES:
        old, new = saved["economies"].get(name), quarterly(*raw[name])
        wrong = problem(new, old, accept)
        if wrong:
            problems.append(f"{name}: {wrong}")
        if not wrong or old:
            economies[name] = old if wrong else new

    if economies != saved["economies"]:
        # One list per line, so each change is easy to read in the history.
        lists = ",\n".join(f'  {json.dumps(name)}: {{\n    "growth": {json.dumps(e["growth"])},\n'
                           f'    "inflation": {json.dumps(e["inflation"])}\n  }}' for name, e in economies.items())
        OUT.write_text(f'{{\n"updated": "{date.today()}",\n"start": {START},\n"economies": {{\n{lists}\n}}\n}}\n')
        print("Updated:", ", ".join(n for n in economies if economies[n] != saved["economies"].get(n)))
    else:
        print("No change.")

    if problems:
        sys.exit("Problems:\n  " + "\n  ".join(problems))


if __name__ == "__main__":
    main()
