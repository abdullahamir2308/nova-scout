"""Harvest Overture Maps places for a b2b tenant: its categories x its locations, places with a website.

    pip install duckdb
    python n8n/b2b/overture_harvest.py --tenant <id> --release 2026-11-19.0 [--out PATH] [--work DIR]
    python n8n/b2b/overture_harvest.py --tenant <id> --print-sql          # the query only, nothing downloaded

The research-site harvest's shape (n8n/sites/open_sources/extract_overture.py), generalised: Overture
publishes its places theme as GeoParquet on a public S3 bucket, no key; DuckDB reads only the columns asked
for, one file at a time, and a finished file is never read again (resumable, in --work). The tenant's
`lead_sources` entry `{type: overture, categories: [...], locations: [...]}` decides what is kept:
`taxonomy.primary` in the categories, `addresses[1].country` one of the locations' ISO codes (a
"City, Country" location also matches the locality), a website, and not closed. E-mails and phones are
never read: no contact ever comes from a directory (Master Ref Section 9, Workflow 3b).

Writes <tenant dir>/overture_places.json (the file ingestOverture01 reads; mounted read-only into the
tenant's n8n). Licences: each row keeps its sources' dataset:licence pairs (`src`), stored per lead in
b2b_lead_sources.overture_licences -- CDLA Permissive 2.0 / Apache 2.0 / CC0 per provider; attribute the
Overture Maps Foundation.
"""
import argparse
import io
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import b2b_build as B  # noqa: E402

BUCKET = "overturemaps-us-west-2"
CATEGORY_RE = re.compile(r"^[a-z0-9_]{2,60}$")


def overture_source(t):
    srcs = [s for s in t["lead_sources"] if s["type"] == "overture"]
    if not srcs:
        raise SystemExit("tenant %s has no overture lead source" % t["id"])
    return srcs[0]


def resolve_locations(locations, iso2=None, clocks=None):
    """["Germany", "Rotterdam, Netherlands"] -> [{"iso2": "DE", "country": "Germany", "city": None}, ...]."""
    iso2 = iso2 or B.iso2_map()
    by_name = {v.lower(): k for k, v in iso2.items()}
    out = []
    for loc in locations:
        parts = [p.strip() for p in str(loc).split(",") if p.strip()]
        if not parts:
            raise ValueError("empty location")
        code = by_name.get(parts[-1].lower())
        if not code:
            raise ValueError("location %r: %r is not a country Section 12 has a clock for" % (loc, parts[-1]))
        out.append({"iso2": code, "country": iso2[code], "city": ", ".join(parts[:-1]) or None})
    return out


def build_query(parquet_key, categories, locations):
    for c in categories:
        if not CATEGORY_RE.match(c):
            raise ValueError("category %r is not an Overture taxonomy key" % c)
    cats = ", ".join("'%s'" % c for c in categories)
    codes = ", ".join(sorted({"'%s'" % l["iso2"] for l in locations}))
    return """SELECT id, names.primary AS name, taxonomy.primary AS cat, websites[1] AS website,
       addresses[1].locality AS locality, addresses[1].region AS region, addresses[1].country AS country,
       operating_status, [s.dataset || ':' || coalesce(s.license, '') FOR s IN sources] AS src
  FROM read_parquet('s3://%s/%s')
 WHERE websites IS NOT NULL AND len(websites) > 0
   AND taxonomy.primary IN (%s)
   AND addresses[1].country IN (%s)""" % (BUCKET, parquet_key, cats, codes)


def keep(record, categories, locations):
    """The same filters, in Python, on one flattened record (also what the ingest workflow re-applies)."""
    if not record.get("website") or record.get("cat") not in categories:
        return False
    if record.get("operating_status") not in (None, "open"):
        return False
    for l in locations:
        if record.get("country") == l["iso2"] and (
                not l["city"] or str(record.get("locality") or "").strip().lower() == l["city"].lower()):
            return True
    return False


def flatten(rows, columns):
    cols = ["id", "name", "cat", "website", "locality", "region", "country", "operating_status", "src"]
    out = []
    for r in rows:
        d = dict(zip(columns, r))
        out.append({k: (list(d[k]) if k == "src" and d.get(k) is not None else d.get(k)) for k in cols})
    return out


def harvest(release, categories, locations, work):
    import duckdb  # only here: tests never need it
    import urllib.request
    os.makedirs(work, exist_ok=True)
    listing = urllib.request.urlopen(
        "https://%s.s3.amazonaws.com/?list-type=2&prefix=release/%s/theme=places/" % (BUCKET, release)).read().decode()
    keys = re.findall(r"<Key>([^<]+\.parquet)</Key>", listing)
    if not keys:
        raise SystemExit("no places files for release %s" % release)
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2'; SET memory_limit='2GB'; SET threads=2;")
    records = []
    for i, k in enumerate(keys):
        dest = os.path.join(work, "part%02d.json" % i)
        if not os.path.exists(dest):
            t = time.time()
            cur = con.execute(build_query(k, categories, locations))
            part = flatten(cur.fetchall(), [d[0] for d in cur.description])
            with io.open(dest + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(part, fh, ensure_ascii=False)
            os.replace(dest + ".tmp", dest)
            print("%d/%d %d rows %ds" % (i + 1, len(keys), len(part), time.time() - t), flush=True)
        with io.open(dest, encoding="utf-8") as fh:
            records += json.load(fh)
    return [r for r in records if keep(r, categories, locations)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--release")
    ap.add_argument("--out")
    ap.add_argument("--work")
    ap.add_argument("--print-sql", action="store_true")
    a = ap.parse_args()
    t = B.tenantlib.load(a.tenant)
    src = overture_source(t)
    locs = resolve_locations(src["locations"])
    if a.print_sql:
        print(build_query("release/<RELEASE>/theme=places/type=place/<part>.parquet", src["categories"], locs))
        return 0
    if not a.release:
        raise SystemExit("--release is required (an Overture release, e.g. 2026-11-19.0)")
    out = a.out or os.path.join(t["_dir"], B.OVERTURE_FILE)
    work = a.work or os.path.join(t["_dir"], ".overture-work-" + a.release)
    places = harvest(a.release, src["categories"], locs, work)
    with io.open(out + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(places, fh, ensure_ascii=False, indent=0)
    os.replace(out + ".tmp", out)
    print("%d places -> %s" % (len(places), out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
