"""Bounded, read-only diagnostics. Public pilot is limited to Koolo."""
import datetime as dt
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from time import sleep
import xml.etree.ElementTree as ET

PROPERTY = "sc-domain:koolo.app"
SITEMAP = "https://koolo.app/sitemap.xml"
INSPECT = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"
CAP = 20
# Reserve daily slots only for canonical core URLs actually present in the sitemap.
CORE_URLS = tuple("https://koolo.app" + prefix + path
                  for prefix in ("", "/en")
                  for path in ("/", "/learn/", "/chat/", "/explore/", "/teacher/"))

def extended_windows(end, length):
    start = end - dt.timedelta(days=length-1)
    return [(start,end),(start-dt.timedelta(days=length),start-dt.timedelta(days=1))]

def long_periods(token, site, today, query):
    end = today - dt.timedelta(days=4)
    result = {}
    for length in (28,90):
        periods = []
        for start, stop in extended_windows(end,length):
            groups = {}
            for name, dims in (("total",[]),("date",["date"])):
                groups[name] = query(token,site,start,stop,dims)
            periods.append({"start":str(start),"end":str(stop),"groups":groups})
        result[str(length)] = periods
    return result

def koolo_url(value):
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and url.netloc == "koolo.app"
                and not url.fragment and not url.query)
    except ValueError:
        return False

def sitemap_urls(xml):
    root = ET.fromstring(xml)
    if root.tag.split("}")[-1] != "urlset":
        raise ValueError("Expected sitemap urlset")
    urls = []
    for entry in root:
        if entry.tag.split("}")[-1] != "url":
            continue
        for child in entry:
            if child.tag.split("}")[-1] == "loc":
                loc = (child.text or "").strip()
                if koolo_url(loc):
                    urls.append(loc)
    return sorted(set(urls))

class SitemapRedirectError(ValueError):
    pass

class NoSitemapRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SitemapRedirectError("Unexpected sitemap redirect")

def load_sitemap(open_request=None, pause=sleep):
    # Identify this actual audit client; never impersonate Googlebot.
    if open_request is None:
        open_request = build_opener(NoSitemapRedirect()).open
    req = Request(SITEMAP, headers={
        "User-Agent": "Crew-Production-SEO-Smoke/1.0",
        "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.1",
    })
    for attempt in range(3):
        try:
            with open_request(req, timeout=12) as response:
                if response.geturl() != SITEMAP:
                    raise SitemapRedirectError("Unexpected sitemap redirect")
                payload = response.read(2_000_001)
            break
        except HTTPError as exc:
            if attempt == 2 or exc.code not in (429, 500, 502, 503, 504):
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        pause(2 ** attempt)
    if len(payload) > 2_000_000:
        raise ValueError("Sitemap too large")
    return sitemap_urls(payload)

def sample(urls,today,cap=CAP):
    if cap <= 0:
        return []
    urls = list(dict.fromkeys(urls))
    available = set(urls)
    fixed = [url for url in CORE_URLS if url in available][:cap]
    remainder = [url for url in urls if url not in set(fixed)]
    slots = min(cap-len(fixed), len(remainder))
    if not slots:
        return fixed
    offset = today.toordinal()*slots % len(remainder)
    return fixed + [remainder[(offset+i)%len(remainder)] for i in range(slots)]

def inspect_url(token,site,url):
    body = {"inspectionUrl":url,"siteUrl":site,"languageCode":"en-US"}
    req = Request(INSPECT,data=json.dumps(body).encode(),method="POST",
                  headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urlopen(req,timeout=12) as response:
        result = json.load(response).get("inspectionResult",{}).get("indexStatusResult",{})
    if not result:
        return {"url":url,"status":"unknown"}
    return {"url":url,"status":"observed","verdict":result.get("verdict","VERDICT_UNSPECIFIED"),
            "coverage":result.get("coverageState"),"last_crawl":result.get("lastCrawlTime"),
            "canonical_matches": (result["googleCanonical"] == url) if result.get("googleCanonical") else None}

def inspect_sample(token,site,today,load=load_sitemap,inspect=inspect_url):
    if site != PROPERTY:
        return {"status":"unsupported_property","rows":[]}
    try:
        urls = load()
    except (OSError,ValueError,ET.ParseError) as exc:
        # Fixed diagnostic values only; no response bodies, tokens or URLs in logs.
        if isinstance(exc, HTTPError):
            reason = "http_" + str(exc.code)
        elif isinstance(exc, SitemapRedirectError):
            reason = "unexpected_redirect"
        elif isinstance(exc, ET.ParseError):
            reason = "invalid_xml"
        elif isinstance(exc, ValueError):
            reason = "invalid_sitemap"
        else:
            reason = "network_error"
        print("Sitemap inspection unavailable: " + reason)
        return {"status":"sitemap_unavailable","date":str(today),
                "sitemap_error":reason,"rows":[]}
    rows = []
    targets = sample(urls,today)
    for url in targets:
        try:
            rows.append(inspect(token,site,url))
        except HTTPError as exc:
            rows.append({"url":url,"status":"unknown","http_status":exc.code})
            if exc.code in (401,403,429):
                break
        except (OSError,ValueError):
            rows.append({"url":url,"status":"unknown"})
    return {"status":"sampled" if rows else "no_urls","date":str(today),
            "eligible":len(urls),"planned":len(targets),"rows":rows,
            "limitation":"Core URLs in the sitemap daily, remaining slots rotate; not full coverage or live test."}

def new_query_candidates(current,previous):
    a = current["groups"]["query"]
    b = previous["groups"]["query"]
    if a["possibly_truncated"] or b["possibly_truncated"] or not b["rows"]:
        return None
    prior = {tuple(r["keys"]) for r in b["rows"]}
    return [r for r in a["rows"] if tuple(r["keys"]) not in prior]
