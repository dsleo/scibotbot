"""Look up every cited DOI in OpenAlex and cache its topic hierarchy and keywords.

    python3 scripts/openalex.py            # appends new DOIs to cache/openalex.jsonl
    python3 scripts/openalex.py --test

Single-work lookups are free and need no API key. Each cache line:
  {"doi", "topic", "topic_id", "subfield", "field", "domain", "score", "keywords"}
or {"doi", "missing": true} when OpenAlex has no record (never retried).
Stdlib only.
"""
import glob
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

CACHE = "cache/openalex.jsonl"
WORKERS = 5  # stays well under OpenAlex's 10 requests/second
KEYWORD_MIN = 0.5


def compact(doi, w):
    pt = w.get("primary_topic")
    if not pt:
        return {"doi": doi, "missing": True}
    return {
        "doi": doi, "topic": pt["display_name"], "topic_id": pt["id"].rsplit("/", 1)[-1],
        "subfield": pt["subfield"]["display_name"], "field": pt["field"]["display_name"],
        "domain": pt["domain"]["display_name"], "score": round(pt["score"], 3),
        "keywords": [k["display_name"].lower() for k in w.get("keywords") or [] if k["score"] >= KEYWORD_MIN],
    }


def lookup(doi):
    url = ("https://api.openalex.org/works/doi:" + urllib.parse.quote(doi, safe="/")
           + "?select=primary_topic,keywords")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                return compact(doi, json.load(r))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"doi": doi, "missing": True}
            if e.code != 429 and e.code < 500:
                break
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(2 ** attempt)
    return None  # transient failure: not cached, retried next run


def cited_dois():
    dois = set()
    for path in glob.glob("data/*.json"):
        with open(path, encoding="utf-8") as f:
            for q in json.load(f).values():
                dois.update(p["doi"] for p in q.get("papers") or [] if p.get("doi"))
    return dois


def load_cache():
    if not os.path.exists(CACHE):
        return {}
    with open(CACHE, encoding="utf-8") as f:
        return {d["doi"]: d for d in map(json.loads, f)}


def main():
    todo = sorted(cited_dois() - set(load_cache()))
    print(f"{len(todo)} DOIs to look up", flush=True)
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    got = failed = 0
    with open(CACHE, "a", encoding="utf-8") as out, ThreadPoolExecutor(WORKERS) as pool:
        for i, res in enumerate(pool.map(lookup, todo), 1):
            if res is None:
                failed += 1
            else:
                out.write(json.dumps(res, ensure_ascii=False) + "\n")
                got += 1
            if i % 500 == 0:
                out.flush()
                print(f"{i}/{len(todo)}", flush=True)
    print(f"cached {got}, failed {failed} (re-run to retry)")


if __name__ == "__main__":
    if "--test" in sys.argv:
        r = lookup("10.1001/jama.2016.3611")
        assert r["field"] == "Medicine" and "methylphenidate" in r["keywords"], r
        assert lookup("10.0000/does-not-exist")["missing"]
        print("ok")
    else:
        main()
