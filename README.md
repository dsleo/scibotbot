# scibotbot

An append-only archive of the questions answered on [sci-bot.ru](https://sci-bot.ru), the "réponses récentes" feed. A GitHub Actions job runs every 10 minutes, records newly answered questions in day-partitioned files under [`data/`](data/), and commits only when something new appears. Git history then doubles as a timeline of the archive.

![Scrape status](https://github.com/dsleo/scibotbot/actions/workflows/scrape.yml/badge.svg)

## How it works

- [`.github/workflows/scrape.yml`](.github/workflows/scrape.yml) is scheduled every 10 minutes, and also runs on push and on manual dispatch. GitHub's scheduler is best-effort, so actual runs are less frequent than scheduled, and the site's feed shows only the latest 32 answers, so a long enough gap between runs permanently loses questions.
- [`scripts/scrape.py`](scripts/scrape.py) (Playwright, headless Chromium) loads `https://sci-bot.ru` once with the French and once with the English interface, waits for the WebSocket-driven feed to render, and extracts the items. For each question not yet archived it also opens the question's page to get the full text, the search queries the bot generated, and the papers it cited. Answer text, abstracts and authors are not kept. If a page fails to load, that question is skipped and retried on the next run.
- [`scripts/merge.py`](scripts/merge.py) checks every existing key across `data/`, adds new questions to today's file (UTC), and writes it back deterministically (`indent=2`, `sort_keys=True`, `ensure_ascii=False`).
- Entries are never removed or rewritten. A question that scrolls off the live feed stays in the archive.
- If the site is down, in maintenance, or returns nothing, the job leaves the archive unchanged and does not commit.
- If another run pushes first, the job resets to the new `main`, re-merges the same scrape, and retries (up to 3 attempts).

## Layout

One file per UTC day, named by the day the question was first captured: `data/YYYY-MM-DD.json`. Each file is a JSON object keyed by the question's URL path (for example `/some-slug-1a2b3c4d`). Each value has:

| Field | Type | Description |
| --- | --- | --- |
| `url` | string | Absolute URL of the question's page on sci-bot.ru. |
| `question` | string | The question text as shown in the feed. |
| `answered_at_utc` | string or null | ISO-8601 UTC timestamp of the answer, from the feed's `data-when` attribute. |
| `topics` | array of strings | Topic labels shown next to the question, such as `"Biomedicine"`. French-interface labels are translated to English. |
| `lang` | string, optional | Locale the site stored with the question (`og:locale` on its page), independent of the interface used to scrape. Usually the asker's language, but not always the language of the text (an English question can carry `vi`). Absent on entries the backfill could not fetch. |
| `queries` | array of strings, optional | Search queries the bot generated for the question. |
| `papers` | array of objects, optional | Papers cited in the answer: `title`, `year`, `doi`. |
| `first_seen_utc` | string | ISO-8601 UTC time when this archive first captured the question. Its date matches the file name. |

Example (`data/2026-11-16.json`):

```json
{
  "/function-of-convergent-orbits-in-2c9e5ad8": {
    "answered_at_utc": "2026-11-16T12:48:31.624Z",
    "first_seen_utc": "2026-11-16T13:02:11Z",
    "question": "function of convergent orbits in primates",
    "topics": ["Biomedicine"],
    "url": "https://sci-bot.ru/function-of-convergent-orbits-in-2c9e5ad8"
  }
}
```

`first_seen_utc` records when this archive saw the question, not when it was asked or answered. `question` is the full text from the question's page when available; older entries hold the feed text, which the site cuts at 280 characters.

## Querying the data

Count all archived questions:

```bash
jq -s 'map(length) | add' data/*.json
```

List questions with their topics, across all days:

```bash
jq -rs 'add | to_entries[] | .value | "\(.answered_at_utc)\t\(.topics | join(", "))\t\(.question)"' data/*.json
```

Python:

```python
import glob
import json

archive = {}
for path in glob.glob("data/*.json"):
    with open(path, encoding="utf-8") as f:
        archive.update(json.load(f))

biomed = [q["question"] for q in archive.values() if "Biomedicine" in q["topics"]]
print(len(biomed), "biomedicine questions")
```

To see when each day's data was added, use Git history:

```bash
git log --format='%h %ad' --date=iso -- data/
```

## Development

The extraction script lives inline in [`.github/workflows/scrape.yml`](.github/workflows/scrape.yml); when sci-bot.ru changes its markup, update the `a.recent-answered-q` selectors there. To re-run the merge locally, save a scrape as `latest.json` in the repo root and run `python3 scripts/merge.py`.

## Hot topics report

`.github/workflows/hot.yml` runs daily and writes `reports/hot.md` and `reports/hot.json`:

1. `scripts/openalex.py` maps every cited DOI to its OpenAlex field > subfield > topic and keywords (`cache/openalex.jsonl`).
2. `scripts/hot.py` counts distinct askers per concept in the recent window and the baseline window before it. Near-duplicates, template campaigns and same-locale follow-ups that cite the same paper count as one asker. It tests each concept against all askers and against its parent, using a negative binomial whose overdispersion is fitted on earlier windows of the archive, and applies Benjamini–Hochberg. A fixed word list marks keywords that are methods, which get their own "methods rising within their field" table.
   - **Growing:** fields and subfields.
   - **Emerging:** topics and keywords, which also need ≥4 askers on ≥3 days, and the askers' own question or search queries must name the concept.
   - **Asked over and over:** the same test on asks (every question, repeats included), so heavy re-asking by a few people shows up separately from broad interest.

   Every hit is shown with its path (field › subfield › topic › keyword) at its deepest level. A broader concept is listed on its own only if it stays significant after removing the askers of its flagged sub-concepts.

The windows grow automatically from 3 days vs 7 up to 7 days vs 28 as the archive gets longer. The repeats test only runs once there are enough earlier windows to fit how clumpy repeats are.

`reports/replay.md` (`python3 scripts/hot.py --replay`) shows what the report would have said at the end of each past day, using only the data archived by then and the noise level (overdispersion) fitted on the whole archive, so every day is judged by the same standard. It also writes `reports/replay.json`, which `reports/index.html` charts as one time series per flagged subject, with its growing, emerging and repeated days marked (`python3 -m http.server -d reports`, then open http://localhost:8000). Below the charts, the page lists the archived questions behind each subject (`reports/questions.json`: question, the bot's searches, cited papers, pseudo-asker), filterable by day and text. It is published at https://dsleo.github.io/scibotbot/ by `.github/workflows/pages.yml`, which redeploys after every daily report run.
