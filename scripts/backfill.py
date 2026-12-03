"""Add lang, queries, papers and the full question to archived entries that lack them
(everything captured before scrape.py fetched question pages). Additive only: it never
changes an existing field except replacing a feed-truncated question with its longer full text.

    python3 scripts/backfill.py fetch backfill.jsonl   # resumable; appends one line per page
    python3 scripts/backfill.py apply backfill.jsonl   # writes the results into data/*.json

Keep the cache outside data/. Re-run fetch to retry pages that failed.
"""
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))


def archive():
    for path in sorted(glob.glob("data/*.json")):
        with open(path, encoding="utf-8") as f:
            yield path, json.load(f)


def cached(cache):
    if not os.path.exists(cache):
        return {}
    with open(cache, encoding="utf-8") as f:
        return {d["key"]: d for d in map(json.loads, f)}


def fetch(cache):
    from playwright.sync_api import sync_playwright  # only fetch needs a browser
    from scrape import PAUSE, detail
    done = cached(cache)
    todo = [k for _, day in archive() for k, v in day.items() if "papers" not in v and k not in done]
    print(f"{len(todo)} to fetch, {len(done)} cached", flush=True)
    failed = 0
    with sync_playwright() as pw, open(cache, "a", encoding="utf-8") as out:
        browser = pw.chromium.launch()
        for i, key in enumerate(todo, 1):
            time.sleep(PAUSE)
            d = detail(browser, "en", key)  # interface language does not affect the stored fields
            if d is None:
                failed += 1
                continue
            out.write(json.dumps({"key": key, **d}, ensure_ascii=False) + "\n")
            out.flush()
            if i % 50 == 0:
                print(f"{i}/{len(todo)} ({failed} failed)", flush=True)
        browser.close()
    print(f"done: {len(todo) - failed} fetched, {failed} failed (re-run to retry)")


def apply(cache):
    done = cached(cache)
    changed = 0
    for path, day in archive():
        touched = False
        for k, v in day.items():
            d = done.get(k)
            if d is None or "papers" in v:
                continue
            v["lang"], v["queries"], v["papers"] = d["lang"], d["queries"], d["papers"]
            if len(d["question"]) > len(v["question"]):
                v["question"] = d["question"]
            touched = True
            changed += 1
        if touched:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(day, f, indent=2, ensure_ascii=False, sort_keys=True)
                f.write("\n")
    print(f"enriched {changed} entries")


if __name__ == "__main__":
    {"fetch": fetch, "apply": apply}[sys.argv[1]](sys.argv[2])
