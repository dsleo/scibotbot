"""Scrape the sci-bot.ru "réponses récentes" feed in English and French, then fetch the
page of each question not yet archived. Writes latest.json for scripts/merge.py.

Kept per question (only what trend detection needs): full question text, the site's locale for it,
feed topic labels (always in English), answer time, the search queries the bot generated, and the papers it
cited (title, year, DOI). Answer text, abstracts and authors are deliberately not kept.
"""
import glob
import json
import os
import re
import sys
import time

from playwright.sync_api import sync_playwright

BASE = "https://sci-bot.ru"
LANGS = ("fr", "en")  # which feeds to read; a question's own language comes from its page
MAX_DETAIL = 40  # per run; the rest stay in the feed and are picked up next run
PAUSE = 1.0  # seconds between page loads

# The site translates its topic labels in the interface (the i18n table in its JS); store them
# in English so both feeds agree. Labels it does not translate (Psychology, Education, ...) are
# already English and pass through.
TOPICS_EN = {
    "Neurosciences": "Neuroscience", "Biomédecine": "Biomedicine", "Physique": "Physics",
    "Chimie": "Chemistry", "Sciences de la Terre": "Earth science", "Informatique": "Computer science",
    "Économie": "Economics", "Mathématiques": "Mathematics", "Histoire": "History",
    "Littérature": "Literature", "Langue": "Language", "Philosophie": "Philosophy", "Droit": "Law",
    "Sciences humaines": "Humanities", "Général": "General",
}

FEED_JS = """() => Array.from(document.querySelectorAll('a.recent-answered-q[href]')).map((a) => {
  const text = a.querySelector('.recent-answered-q-text');
  const when = a.querySelector('.recent-answered-when');
  const topics = a.querySelector('.recent-answered-topics');
  return {
    href: a.getAttribute('href'),
    question: (text ? text.innerText : a.innerText).trim(),
    answered_at_utc: when ? when.dataset.when : null,
    topics: topics ? topics.innerText.replace(/^\\s*·\\s*/, '').split(',').map((s) => s.trim()).filter(Boolean) : [],
  };
})"""

DETAIL_JS = """() => {
  const q = document.querySelector('.question-box');
  const loc = document.querySelector('meta[name="og:locale"]');
  return {
    lang: loc ? loc.content : null,  // locale the site stored with the question, not the UI's
    question: q ? q.innerText.trim() : null,
    queries: [...new Set(Array.from(document.querySelectorAll('[data-query]')).map((e) => e.getAttribute('data-query')))],
    papers: Array.from(document.querySelectorAll('.paper-card')).map((c) => {
      const t = c.querySelector('.card-title'), a = c.querySelector('.card-authors'), m = c.querySelector('.card-meta');
      return {
        title: t ? t.innerText.trim() : null,
        authors_line: a ? a.innerText : '',
        meta: m ? m.innerText : '',
      };
    }),
  };
}"""


def paper(p):
    year = re.search(r"\b(?:19|20)\d{2}\b", p["authors_line"])
    doi = re.search(r"10\.\d{4,9}/\S+", p["meta"])
    return {"title": p["title"], "year": int(year.group()) if year else None,
            "doi": doi.group().lower().rstrip(".,;") if doi else None}


def archived_keys():
    seen = set()
    for path in glob.glob("data/*.json"):
        with open(path, encoding="utf-8") as f:
            seen.update(json.load(f))
    return seen


def feed(browser, lang):
    ctx = browser.new_context()
    ctx.add_init_script(f"localStorage.setItem('LANGUAGE', '{lang}')")
    page = ctx.new_page()
    try:
        page.goto(BASE, timeout=60000)
        page.wait_for_selector("a.recent-answered-q", timeout=45000)  # hydrates over WebSocket
        active = page.eval_on_selector(".lang-btn.active", "e => e.innerText.trim().toLowerCase()")
        if active != lang:  # never label a feed with a language it is not in
            print(f"::warning::asked for {lang}, page shows {active}; skipping", file=sys.stderr)
            return []
        return [{**i, "topics": [TOPICS_EN.get(t, t) for t in i["topics"]]} for i in page.evaluate(FEED_JS)]
    except Exception as e:
        print(f"::warning::{lang} feed failed: {e}", file=sys.stderr)
        return []
    finally:
        ctx.close()


def detail(browser, lang, href):
    ctx = browser.new_context()
    ctx.add_init_script(f"localStorage.setItem('LANGUAGE', '{lang}')")
    page = ctx.new_page()
    try:
        page.goto(BASE + href, timeout=60000)
        page.wait_for_selector(".answer", timeout=30000)
        d = page.evaluate(DETAIL_JS)
        return {"lang": d["lang"], "question": re.sub(r"^\?\s*", "", d["question"] or ""),
                "queries": d["queries"], "papers": [paper(p) for p in d["papers"]]}
    except Exception as e:
        print(f"::warning::detail failed for {href}: {e}", file=sys.stderr)
        return None
    finally:
        ctx.close()


def main():
    out = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        seen = archived_keys()
        fetched = 0
        for lang in LANGS:
            for item in feed(browser, lang):
                if item["href"] in seen:  # archived already, or in both feeds
                    continue
                seen.add(item["href"])
                if fetched >= MAX_DETAIL:
                    continue
                fetched += 1
                time.sleep(PAUSE)
                d = detail(browser, lang, item["href"])
                if d is None:  # not archived this run, so it is retried next run
                    continue
                if len(d["question"]) > len(item["question"]):
                    item["question"] = d["question"]  # the feed cuts at 280 chars
                item["lang"], item["queries"], item["papers"] = d["lang"], d["queries"], d["papers"]
                out.append(item)
        browser.close()
    with open("latest.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"{len(out)} new question(s) with details")


if __name__ == "__main__":
    main()
