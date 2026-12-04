"""Stage 3: which fields are growing, and which topics/methods are emerging.

    python3 scripts/hot.py                      # windows picked from the history available
    python3 scripts/hot.py --recent 7 --baseline 28
    python3 scripts/hot.py --test

Pipeline: units from wrangle.py (near-duplicates merged, template campaigns tagged) ->
concepts from the papers each answer cited (OpenAlex field > subfield > topic + keywords,
cache/openalex.jsonl) -> per concept, count distinct *askers* (pseudo-users, see askers())
in the recent window vs the baseline window just before it. Two tests per concept:

  surge:  recent share of all askers vs baseline share
  within: recent share inside its parent (subfield in field, topic in subfield, keyword in
          field), so a whole field getting busier does not make everything in it look hot

Both use a negative binomial whose overdispersion is fitted per level and test on earlier
windows of the archive itself (empirical null): questions arrive in clumps, Poisson would
over-flag. Benjamini-Hochberg per level and test. Then two report tiers:

  growing   field, subfield   >= MIN_ASKERS askers, q < FDR
  emerging  topic, keyword    >= EMERGING_ASKERS askers on >= EMERGING_DAYS days, q < FDR, and
                              the askers' own text (question + the bot's English search
                              queries) mentions the concept in >= SUPPORT of its units

Keywords are labelled method/subject by a fixed word list (kind()) and get their own
"methods rising within their field" table. Writes reports/hot.json, prints markdown. Stdlib only.
"""
import argparse
import collections
import datetime as dt
import glob
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(__file__))
import wrangle  # noqa: E402

PAPER_SHARE = 0.25  # a unit is "about" a concept if >= this share of its resolved papers are
MIN_ASKERS = 3
MIN_ASKS = 5  # rows (repeats included) before the repetition test runs
EMERGING_ASKERS = 4
EMERGING_DAYS = 3
SUPPORT = 0.5
SESSION = dt.timedelta(hours=72)  # follow-up questions by one person citing the same papers
FDR = 0.1
WINDOWS = ((7, 28), (5, 14), (3, 7))  # (recent, baseline) days, largest that history allows
MIN_NULL = 5  # earlier windows needed to fit overdispersion
GROWING, EMERGING = ("field", "subfield"), ("topic", "keyword")
PARENT = {"subfield": "field", "topic": "subfield", "keyword": "field"}
# Method vocabulary, written once from the keywords this archive actually reports (no LLM at runtime).
# A keyword is a method if one of its words is a technique noun, or it contains a named method phrase.
METHOD_WORDS = set("""tomography imaging microscopy spectroscopy spectrometry nmr chromatography geochronology
sequencing assay assays pcr crispr synthesis deposition printing modeling modelling model models learning
automata simulation simulations algorithm algorithms regression xgboost sensing analysis trial trials
survey surveys qualitative quantitative index ratio stratigraphy correction correcting derivative casting
llm llms ai training procedure procedures interferometry diffraction calorimetry titration electrophoresis
cytometry blotting staining biopsy ultrasound mri elisa genotyping""".split())
METHOD_PHRASES = ("artificial intelligence", "flow chemistry", "analytical chemistry", "eco-scale",
                  "direct ink writing", "signal detection theory", "neural network", "random forest", "deep learning")
GENERIC = set("and of in the for research studies study analysis science sciences general other "
              "applications techniques methods theory".split())


def kind(keyword):
    """"method" or "subject" for an OpenAlex keyword (ponytail: word list; misses rare techniques)."""
    words = set(re.findall(r"[a-z0-9]+", keyword))
    return "method" if words & METHOD_WORDS or any(p in keyword for p in METHOD_PHRASES) else "subject"


def poisson_sf(k, lam):
    """P(X >= k) for X ~ Poisson(lam)."""
    if k <= 0:
        return 1.0
    return max(0.0, 1.0 - sum(math.exp(i * math.log(lam) - lam - math.lgamma(i + 1)) for i in range(k)))


def nb_sf(k, lam, alpha):
    """P(X >= k), X negative binomial with mean lam, variance lam + alpha * lam^2."""
    if k <= 0:
        return 1.0
    if alpha < 1e-6:
        return poisson_sf(k, lam)
    r = 1 / alpha
    lp, lq = math.log(r / (r + lam)), math.log(lam / (r + lam))
    return max(0.0, 1.0 - sum(math.exp(math.lgamma(i + r) - math.lgamma(r) - math.lgamma(i + 1) + r * lp + i * lq)
                              for i in range(k)))


def dispersion(pairs):
    """Moment estimate of alpha in var = lam + alpha * lam^2 from (observed, expected) pairs."""
    num = sum((x - lam) ** 2 - lam for x, lam in pairs)
    den = sum(lam * lam for _, lam in pairs)
    return max(0.0, num / den) if den else 0.0


def bh(pvals):
    """Benjamini-Hochberg q-values, same order as input."""
    order = sorted(range(len(pvals)), key=lambda i: pvals[i])
    q, prev = [0.0] * len(pvals), 1.0
    for rank, i in reversed(list(enumerate(order, 1))):
        prev = min(prev, pvals[i] * len(pvals) / rank)
        q[i] = prev
    return q


TREE = ("field", "subfield", "topic")


def concepts(dois, oa):
    """Concepts a unit is about: {(level, name): ancestors}, ancestors = ((level, name), ...) from the
    field down. A keyword hangs under the field > subfield > topic most of its papers carry."""
    recs = [oa[d] for d in dois if d in oa and not oa[d].get("missing")]
    if not recs:
        return {}
    out, n = {}, len(recs)
    chain = lambda r, depth: tuple((lv, r[lv]) for lv in TREE[:depth])
    for depth, level in enumerate(TREE):
        c = collections.Counter(r[level] for r in recs)
        for name, k in c.items():
            if k / n >= PAPER_SHARE:
                out[(level, name)] = chain(next(r for r in recs if r[level] == name), depth)
    kw = collections.Counter(k for r in recs for k in set(r["keywords"]))
    for k, c in kw.items():
        if c >= 2 and c / n >= PAPER_SHARE:  # one paper's keyword is noise
            home = collections.Counter(chain(r, 3) for r in recs if k in r["keywords"])
            out[("keyword", k)] = home.most_common(1)[0][0]
    return out


def askers(units):
    """Pseudo-user id per unit. Two units are the same asker if they share a template family,
    or carry the same locale, are <= SESSION apart, and cite at least one same paper.
    Measured on this archive: within 6h, same-locale pairs share a DOI 8x more often than
    cross-locale pairs (surely different people), so such links are mostly one person's session.
    ponytail: O(n * pairs-in-window) scan; fine for thousands of units per window."""
    parent = list(range(len(units)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    fam = {}
    order = sorted(range(len(units)), key=lambda i: units[i]["t"])
    for n, i in enumerate(order):
        a = units[i]
        if a.get("family"):
            parent[find(i)] = find(fam.setdefault(a["family"], i))
        da = set(a["dois"])
        for j in order[n + 1:]:
            b = units[j]
            if b["t"] - a["t"] > SESSION:
                break
            if a.get("lang") and a.get("lang") == b.get("lang") and da & set(b["dois"]):
                parent[find(j)] = find(i)
    return [find(i) for i in range(len(units))]


def window(units, who, end, recent, baseline):
    """Per concept, in the recent window (end-recent, end] and the baseline before it: asker sets
    (R, B) and asks (RA, BA: every archived row, repeats included), plus totals."""
    r0 = end - dt.timedelta(days=recent)
    b0 = r0 - dt.timedelta(days=baseline)
    R, B = collections.defaultdict(set), collections.defaultdict(set)
    RA, BA = collections.Counter(), collections.Counter()
    nR, nB, aR, aB, members = set(), set(), 0, 0, collections.defaultdict(list)
    for u, a in zip(units, who):
        if not (b0 < u["t"] <= end) or not u["cs"]:
            continue
        recent_side, n = u["t"] > r0, u.get("n", 1)
        (nR if recent_side else nB).add(a)
        if recent_side:
            aR += n
        else:
            aB += n
        for c in u["cs"]:
            (R if recent_side else B)[c].add(a)
            (RA if recent_side else BA)[c] += n
            if recent_side:
                members[c].append(u)
    return R, B, len(nR), len(nB), RA, BA, aR, aB, members


def expected(R, B, nR, nB, RA, BA, aR, aB, parent_of):
    """{concept: (x, xb, lam_surge, lam_within or None, asks, asks_before, lam_asks)}.
    lam = total now * (concept's baseline share, smoothed by +1/2 and +1 so a zero baseline stays finite)."""
    out = {}
    for c in set(R) | set(B):
        x, xb = len(R.get(c, ())), len(B.get(c, ()))
        lam_w = None
        if c in parent_of:
            pc = parent_of[c]
            lam_w = len(R.get(pc, ())) * (xb + 0.5) / (len(B.get(pc, ())) + 1)
        out[c] = (x, xb, nR * (xb + 0.5) / (nB + 1), lam_w, RA[c], BA[c], aR * (BA[c] + 0.5) / (aB + 1))
    return out


def support(c, members):
    """Share of the concept's recent units whose own text (question + search queries) names it:
    the keyword itself, or for a field/subfield/topic its name or one of its top keywords."""
    if c[0] == "keyword":
        terms = [c[1]]
    else:
        kw = collections.Counter(k[1] for u in members for k in u["cs"] if k[0] == "keyword")
        terms = [k for k, _ in kw.most_common(10)] + [c[1]]
    # ponytail: 5-letter prefix match as a stemmer; fine for English queries
    keys = [{w[:5] for w in wrangle.clean(t).split() if w not in GENERIC} for t in terms]
    keys = [k for k in keys if k]
    hit = sum(any(k <= u["words"] for k in keys) for u in members)
    return hit / len(members) if members else 0.0


def score(units, now, recent, baseline, alpha=None):
    """Rows for every concept with >= MIN_ASKERS recent askers or >= MIN_ASKS recent asks, plus run metadata.
    alpha: overdispersion per (level, test) to use as is (replay); by default fitted on earlier windows."""
    who = askers(units)
    # each concept's place in the tree: the ancestor chain most units give it
    homes = collections.defaultdict(collections.Counter)
    for u in units:
        for c, anc in u["cs"].items():
            homes[c][anc] += 1
    anc_of = {c: h.most_common(1)[0][0] for c, h in homes.items()}
    parent_of = {c: next(a for a in anc if a[0] == PARENT[c[0]]) for c, anc in anc_of.items() if c[0] in PARENT}
    start = min(u["t"] for u in units)
    # empirical null: earlier windows whose recent part does not overlap the one being tested
    pairs = collections.defaultdict(list)
    k, n_null = recent, 0
    while alpha is None and now - dt.timedelta(days=k + recent + baseline) >= start:
        e = expected(*window(units, who, now - dt.timedelta(days=k), recent, baseline)[:8], parent_of)
        for c, (x, _, lam_s, lam_w, a, _, lam_a) in e.items():
            pairs[(c[0], "surge")].append((x, lam_s))
            pairs[(c[0], "asks")].append((a, lam_a))
            if lam_w is not None:
                pairs[(c[0], "within")].append((x, lam_w))
        k, n_null = k + 1, n_null + 1
    fitted = alpha is not None or n_null >= MIN_NULL
    if alpha is None:
        alpha = {key: dispersion(v) for key, v in pairs.items()}
    R, B, nR, nB, RA, BA, aR, aB, members = window(units, who, now, recent, baseline)
    rows = []
    for c, (x, xb, lam_s, lam_w, a, ab, lam_a) in expected(R, B, nR, nB, RA, BA, aR, aB, parent_of).items():
        if x < MIN_ASKERS and a < MIN_ASKS:
            continue
        row = dict(level=c[0], name=c[1], path=" › ".join(n for _, n in anc_of[c] + (c,)),
                   recent=x, baseline=xb, expected=round(lam_s, 2), lift=round(x / lam_s, 2), new=xb == 0,
                   asks=a, asks_before=ab, asks_expected=round(lam_a, 2),
                   days=len({u["t"].date() for u in members[c]}), support=round(support(c, members[c]), 2))
        if fitted:  # repeats are far clumpier than askers: no Poisson fallback, skip until fitted
            row["p_asks"] = nb_sf(a, lam_a, alpha.get((c[0], "asks"), 0.0))
        if x >= MIN_ASKERS:
            row["p_surge"] = nb_sf(x, lam_s, alpha.get((c[0], "surge"), 0.0))
            if lam_w is not None:
                row.update(parent=parent_of[c][1],
                           p_within=nb_sf(x, max(lam_w, 1e-9), alpha.get((c[0], "within"), 0.0)))
        rows.append(row)
    for level in GROWING + EMERGING:
        for key in ("p_surge", "p_within", "p_asks"):
            idx = [i for i, r in enumerate(rows) if r["level"] == level and key in r
                   and (key != "p_asks" or r["asks"] >= MIN_ASKS)]
            for i, q in zip(idx, bh([rows[i][key] for i in idx])):
                rows[i]["q" + key[1:]] = q
    for r in rows:
        sig = min(r.get("q_surge", 1.0), r.get("q_within", 1.0)) < FDR
        r["flag"] = sig and (r["level"] in GROWING or (
            r["recent"] >= EMERGING_ASKERS and r["days"] >= min(EMERGING_DAYS, recent) and r["support"] >= SUPPORT))
        # a rise in asks only counts as repetition if repeats make up a real part of it, else it is
        # just the askers rise again (ponytail: fixed 1.5 asks per asker cut)
        r["repeated"] = r.get("q_asks", 1.0) < FDR and r["asks"] >= 1.5 * r["recent"]
    # deepest level first: a flagged concept keeps its own signal only if it is still above expectation
    # once the askers of its flagged descendants are removed, else it is "explained by" them.
    # ponytail: residual tested at p < FDR without a second BH; it only ever demotes already-flagged rows.
    key = {(r["level"], r["name"]): r for r in rows}
    alpha_s = lambda lv: alpha.get((lv, "surge"), 0.0)
    for level in ("keyword",) + TREE[::-1]:
        for c, r in key.items():
            if c[0] != level or not r["flag"]:
                continue
            kids = [d for d, s in key.items() if s.get("own") and c in anc_of[d]]
            r["own"] = True
            if kids:
                r["explained_by"] = [d[1] for d in kids]
                x = len(R[c] - set().union(*(R[d] for d in kids)))
                xb = len(B[c] - set().union(*(B[d] for d in kids)))
                r["own"] = nb_sf(x, nR * (xb + 0.5) / (nB + 1), alpha_s(level)) < FDR
    meta = dict(askers_recent=nR, askers_baseline=nB, asks_recent=aR, asks_baseline=aB, null_windows=n_null, fitted=fitted,
                dispersion={f"{a}/{b}": round(v, 3) for (a, b), v in sorted(alpha.items())})
    return rows, meta


def pick_windows(units, now):
    span = (now - min(u["t"] for u in units)).days
    for recent, baseline in WINDOWS:
        if span - 2 * recent - baseline + 1 >= MIN_NULL:
            return recent, baseline
    return WINDOWS[-1]


def report(rows, meta, recent, baseline):
    print(f"# Hot topics: last {recent}d ({meta['askers_recent']} askers, {meta['asks_recent']} asks) vs previous "
          f"{baseline}d ({meta['askers_baseline']} askers, {meta['asks_baseline']} asks)\n")
    print(f"Askers = pseudo-users (template campaigns and same-locale follow-ups citing the same paper "
          f"count once); asks = every archived question, repeats included. Overdispersion fitted on "
          f"{meta['null_windows']} earlier windows: " + ", ".join(f"{k} {v}" for k, v in meta["dispersion"].items())
          + f". BH q < {FDR}. Each hit is reported at its deepest level; a broader concept appears on its "
          f"own only if it stays significant without the askers of its flagged sub-concepts.\n")
    if meta["null_windows"] < MIN_NULL:
        print(f"> ⚠️ Only {meta['null_windows']} earlier windows: overdispersion not fitted, tests fall back "
              f"towards Poisson and over-flag. Use shorter windows or wait for more history.\n")
    head = "| concept | askers now | before | expected | lift | asks now | before | days | text support | q surge | q within | q asks |"
    fmt = lambda r, k: f"{r[k]:.3f}" if k in r else ""

    def table(sel, order="q_surge"):
        if not sel:
            print("_nothing significant_\n")
            return
        print(head + "\n" + "|---" * 12 + "|")
        for r in sorted(sel, key=lambda r: min(r.get(order, 1), r.get("q_within", 1)))[:20]:
            label = f" ({kind(r['name'])})" if r["level"] == "keyword" else ""
            print(f"| {r['path']}{label}{' 🆕' if r['new'] else ''} | {r['recent']} | {r['baseline']} | "
                  f"{r['expected']} | {r['lift']} | {r['asks']} | {r['asks_before']} | {r['days']} | "
                  f"{r['support']:.0%} | {fmt(r, 'q_surge')} | {fmt(r, 'q_within')} | {fmt(r, 'q_asks')} |")
        print()

    for title, levels in (("Growing", GROWING), ("Emerging", EMERGING)):
        print(f"## {title}: {' & '.join(levels)}\n")
        table([r for r in rows if r["level"] in levels and r.get("own")])
        via = [r for r in rows if r["level"] in levels and r.get("own") is False]
        if via:
            print("Also above expectation, but only through the rows listed: "
                  + "; ".join(f"{r['path']} (via {', '.join(r['explained_by'])})" for r in via) + "\n")
    print("## Methods rising within their field\n")
    table([r for r in rows if r["level"] == "keyword" and kind(r["name"]) == "method" and r.get("q_within", 1) < FDR])
    print("## Asked over and over (repeats counted; may be one or a few people)\n")
    if meta["null_windows"] < MIN_NULL:
        print(f"_skipped: needs {MIN_NULL} earlier windows to fit how clumpy repeats are_\n")
    else:
        table([r for r in rows if r["repeated"]], order="q_asks")


def replay(units):
    """reports/replay.md and reports/replay.json: what the report would have said at the end of each
    past day, using only the questions captured by then (same window rule as the daily run). The noise
    level (overdispersion) is the one fitted on the whole archive, so every day is judged by the same
    standard: it describes how counts wobble, not what is hot, and early days have too little history
    to fit it themselves. The JSON also holds daily askers/asks per concept ever flagged, for index.html."""
    start, last = min(u["t"] for u in units), max(u["t"] for u in units)
    day = start.replace(hour=23, minute=59, second=59) + dt.timedelta(days=WINDOWS[-1][0] + WINDOWS[-1][1])
    out = ["# Hot topics replay\n", "Each day scored with only the questions archived by its end, and the "
           "noise level fitted on the whole archive.\n"]
    noise = {}  # (recent, baseline) -> alpha fitted on the full archive

    def alpha_for(recent, baseline):
        if (recent, baseline) not in noise:
            meta = score(units, last, recent, baseline)[1]
            noise[(recent, baseline)] = {tuple(k.split("/")): v for k, v in meta["dispersion"].items()}
        return noise[(recent, baseline)]

    flags, runs = collections.defaultdict(list), []
    while day < last + dt.timedelta(days=1):
        now = min(day, last)
        seen = [u for u in units if u["t"] <= now]
        recent, baseline = pick_windows(seen, now)
        rows, meta = score(seen, now, recent, baseline, alpha_for(recent, baseline))
        fitted = meta["fitted"]
        runs.append(dict(day=str(now.date()), recent_days=recent, baseline_days=baseline, fitted=fitted,
                         askers=meta["askers_recent"]))
        out.append(f"## {now.date()} ({recent}d vs {baseline}d, {meta['askers_recent']} askers)"
                   f"{'' if fitted else ' ⚠️ unfitted'}\n")
        lines = [f"- **{r['path']}**: {r['baseline']} askers in {baseline}d → {r['recent']} in {recent}d"
                 for r in rows if r.get("own")]
        lines += [f"- repeated: {r['path']}: {r['asks_before']} asks in {baseline}d → {r['asks']} in {recent}d"
                  for r in rows if r["repeated"]]
        out.append("\n".join(lines or ["_nothing_"]) + "\n")
        for r in rows:
            tiers = (["growing" if r["level"] in GROWING else "emerging"] if r.get("own") else []) \
                + (["repeated"] if r["repeated"] else [])
            for tier in tiers:
                flags[(r["level"], r["name"])].append(dict(
                    day=str(now.date()), tier=tier, fitted=fitted, recent=r["recent"], baseline=r["baseline"],
                    expected=r["expected"], asks=r["asks"], asks_before=r["asks_before"],
                    q=round(min(r.get("q_surge", 1), r.get("q_within", 1)) if tier != "repeated" else r["q_asks"], 4),
                    path=r["path"]))
        day += dt.timedelta(days=1)
    with open("reports/replay.md", "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    # daily series: distinct askers and asks per calendar day, for every concept flagged at least once
    who = askers(units)
    days = [str(start.date() + dt.timedelta(days=i)) for i in range((last.date() - start.date()).days + 1)]
    pos = {d: i for i, d in enumerate(days)}
    total = [set() for _ in days]
    ask_sets = {c: [set() for _ in days] for c in flags}
    asks = {c: [0] * len(days) for c in flags}
    for u, a in zip(units, who):
        i = pos[str(u["t"].date())]
        total[i].add(a)
        for c in u["cs"]:
            if c in flags:
                ask_sets[c][i].add(a)
                asks[c][i] += u.get("n", 1)
    concepts = [dict(level=c[0], name=c[1], path=f[-1]["path"], kind=kind(c[1]) if c[0] == "keyword" else None,
                     askers=[len(s) for s in ask_sets[c]], asks=asks[c],
                     flags=[{k: v for k, v in x.items() if k != "path"} for x in f])
                for c, f in flags.items()]
    with open("reports/replay.json", "w", encoding="utf-8") as f:
        json.dump(dict(generated_for=last.isoformat(), days=days, askers=[len(s) for s in total],
                       runs=runs, concepts=concepts), f, ensure_ascii=False)
    # the questions behind those concepts, for the page's explorer (c = indices into concepts)
    ci = {c: i for i, c in enumerate(flags)}
    asker_no = {}
    qs = []
    for u, a in sorted(zip(units, who), key=lambda p: p[0]["t"], reverse=True):
        cs = sorted(ci[c] for c in u["cs"] if c in ci)
        if not cs or "q" not in u:
            continue
        qs.append(dict(t=u["t"].isoformat(timespec="minutes"), url=u["url"], q=u["q"][:600], lang=u.get("lang"),
                       n=u.get("n", 1), a=asker_no.setdefault(a, len(asker_no) + 1), c=cs, queries=u["queries"][:4],
                       papers=[dict(title=t[:200], doi=d) for t, d in u["papers"][:5]]))
    with open("reports/questions.json", "w", encoding="utf-8") as f:
        json.dump(qs, f, ensure_ascii=False, separators=(",", ":"))


def test():
    assert abs(poisson_sf(1, 2.0) - (1 - math.exp(-2))) < 1e-9
    assert abs(nb_sf(4, 2.0, 0.0) - poisson_sf(4, 2.0)) < 1e-12
    assert nb_sf(8, 2.0, 0.5) > poisson_sf(8, 2.0)  # clumped counts: heavier tail
    assert abs(nb_sf(3, 2.0, 1e-4) - poisson_sf(3, 2.0)) < 1e-3
    assert dispersion([(2, 2.0)] * 50) == 0.0 and dispersion([(0, 2.0), (6, 2.0)] * 20) > 0.5
    assert kind("cone-beam computed tomography") == "method" and kind("narcolepsy") == "subject"
    assert kind("emotional intelligence") == "subject" and kind("academic writing") == "subject"
    assert bh([0.01, 0.04, 0.03]) == [0.03, 0.04, 0.04]
    now = dt.datetime(2026, 1, 30, tzinfo=dt.timezone.utc)
    oa = {"a": dict(field="Medicine", subfield="Psychiatry", topic="ADHD", keywords=["methylphenidate"]),
          "b": dict(field="Engineering", subfield="Transport", topic="EV routing", keywords=["vehicle routing"])}
    words = {"a": {"methy"}, "b": {"vehic", "routi"}}
    units = []
    mk = lambda days, doi: units.append(dict(t=now - dt.timedelta(days=days, hours=1), dois=[doi, doi],
                                             family=None, lang=f"x{len(units)}", words=words[doi]))
    for d in range(30):  # steady background: 2 askers a day on each
        for doi in "aabb":
            mk(d, doi)
    for d in range(3):  # burst on EV routing over the last 3 days
        for _ in range(8):
            mk(d, "b")
    for u in units:
        u["cs"] = concepts(u["dois"], oa)
    rows, meta = score(units, now, 3, 7)
    hot = {r["name"]: r for r in rows}
    assert meta["null_windows"] >= MIN_NULL, meta
    assert hot["EV routing"]["flag"] and hot["vehicle routing"]["own"], hot["EV routing"]
    assert hot["vehicle routing"]["path"] == "Engineering › Transport › EV routing › vehicle routing"
    # the burst is reported once, at its deepest level; its ancestors are explained by it
    assert not hot["EV routing"]["own"] and not hot["Engineering"]["own"], hot["Engineering"]
    assert not hot["ADHD"]["flag"] and hot["EV routing"]["support"] == 1.0
    assert not hot["ADHD"]["repeated"]
    for u in units:  # the same ADHD askers each re-asking 10 times over the last 3 days
        if u["dois"][0] == "a" and u["t"] > now - dt.timedelta(days=3):
            u["n"] = 10
    rows, _ = score(units, now, 3, 7)
    hot = {r["name"]: r for r in rows}
    assert hot["ADHD"]["repeated"] and not hot["ADHD"]["flag"], hot["ADHD"]  # intensity, not breadth
    s = [dict(t=now, dois=["a"], lang="es"), dict(t=now + dt.timedelta(hours=5), dois=["a"], lang="es"),
         dict(t=now, dois=["a"], lang="fr")]
    assert len(set(askers(s))) == 2  # same-locale follow-up merged, other locale separate
    print("ok")


def load():
    with open("cache/openalex.jsonl", encoding="utf-8") as f:
        oa = {d["doi"]: d for d in map(json.loads, f)}
    units, _ = wrangle.units(wrangle.load())
    entry = {}
    for path in glob.glob("data/*.json"):
        with open(path, encoding="utf-8") as f:
            entry.update(json.load(f))
    for u in units:
        q = entry[u["keys"][0]]
        u["lang"] = q.get("lang")
        u["q"], u["url"], u["queries"] = q["question"], q["url"], q.get("queries") or []
        u["papers"] = [(p.get("title") or "", p.get("doi")) for p in q.get("papers") or []]
        u["words"] = {w[:5] for w in wrangle.clean(q["question"] + " " + " ".join(q.get("queries") or [])).split()}
        u["cs"] = concepts(u["dois"], oa)
    return units


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--recent", type=int)
    ap.add_argument("--baseline", type=int)
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--replay", action="store_true", help="write reports/replay.md, one entry per past day")
    args = ap.parse_args()
    if args.test:
        test()
        raise SystemExit
    units = load()
    os.makedirs("reports", exist_ok=True)
    if args.replay:
        replay(units)
        raise SystemExit
    now = max(u["t"] for u in units)
    recent, baseline = (args.recent, args.baseline) if args.recent and args.baseline else pick_windows(units, now)
    rows, meta = score(units, now, recent, baseline)
    os.makedirs("reports", exist_ok=True)
    with open("reports/hot.json", "w", encoding="utf-8") as f:
        json.dump(dict(generated_for=now.isoformat(), recent_days=recent, baseline_days=baseline, **meta,
                       concepts=[dict(r, kind=kind(r["name"])) if r["level"] == "keyword" else r for r in rows]),
                  f, ensure_ascii=False, indent=1)
    report(rows, meta, recent, baseline)
