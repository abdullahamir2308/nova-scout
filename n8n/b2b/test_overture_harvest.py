"""The Overture harvest on a fixture -- no download, no DuckDB: python n8n/b2b/test_overture_harvest.py

The query the harvest sends, the location parse, the flattening of DuckDB rows, and the keep() filter that
both the harvest and (in JS) the ingest workflow apply, checked on n8n/b2b/fixtures/overture_places.json.
"""
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import overture_harvest as H  # noqa: E402

FAILS = []


def check(name, got, want):
    ok = got == want
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok else "\n       got  %r\n       want %r" % (got, want)))
    if not ok:
        FAILS.append(name)


locs = H.resolve_locations(["Germany", "Rotterdam, Netherlands"])
check("locations resolve to ISO codes, a city kept", locs, [
    {"iso2": "DE", "country": "Germany", "city": None}, {"iso2": "NL", "country": "Netherlands", "city": "Rotterdam"}])
try:
    H.resolve_locations(["Atlantis"])
    check("a country with no clock is refused", "accepted", "refused")
except ValueError:
    check("a country with no clock is refused", "refused", "refused")
try:
    H.resolve_locations(["Russia"])
    check("an excluded jurisdiction is refused (no clock)", "accepted", "refused")
except ValueError:
    check("an excluded jurisdiction is refused (no clock)", "refused", "refused")

q = H.build_query("release/X/theme=places/type=place/part-0.parquet", ["logistics_service", "warehouse"], locs)
check("the query reads one public parquet file", "read_parquet('s3://overturemaps-us-west-2/release/X/theme=places/type=place/part-0.parquet')" in q, True)
check("the query asks for the categories", "taxonomy.primary IN ('logistics_service', 'warehouse')" in q, True)
check("the query asks for the countries", "addresses[1].country IN ('DE', 'NL')" in q, True)
check("the query needs a website", "websites IS NOT NULL AND len(websites) > 0" in q, True)
check("the query never reads e-mails or phones", "emails" not in q and "phones" not in q, True)
try:
    H.build_query("k", ["x'; DROP TABLE y; --"], locs)
    check("a category that is not a taxonomy key is refused", "accepted", "refused")
except ValueError:
    check("a category that is not a taxonomy key is refused", "refused", "refused")

rows = [("id1", "A GmbH", "logistics_service", "https://a.example", "Hamburg", "HH", "DE", "open", ("meta:CDLA",))]
cols = ["id", "name", "cat", "website", "locality", "region", "country", "operating_status", "src"]
check("DuckDB rows flatten to the ingest's records", H.flatten(rows, cols), [
    {"id": "id1", "name": "A GmbH", "cat": "logistics_service", "website": "https://a.example", "locality": "Hamburg",
     "region": "HH", "country": "DE", "operating_status": "open", "src": ["meta:CDLA"]}])

with io.open(os.path.join(HERE, "fixtures", "overture_places.json"), encoding="utf-8") as fh:
    fixture = json.load(fh)
kept = [p["name"] for p in fixture if H.keep(p, ["logistics_service"], locs)]
check("keep(): category, open, location (Rotterdam only in NL)", kept,
      ["Hafen Logistik GmbH", "Maas Cargo BV", "Facebook Only Freight", "Hafen Logistik Branch", "Gmail Movers"])
# (the social / webmail / duplicate domains are the ingest's screens: test_b2b_units.js)

print("\n%d failed" % len(FAILS))
sys.exit(1 if FAILS else 0)
