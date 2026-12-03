"""Stage 1 of trend detection: turn the raw archive into independent *units*.

    python3 scripts/wrangle.py            # writes analysis/units.jsonl, prints diagnostics
    python3 scripts/wrangle.py --test

Why: raw counts mix real interest with (a) one asker repeating a prompt or an agent
running a templated batch, (b) boilerplate instructions ("verify these claims...") that say
nothing about the science, (c) text cut at 280 chars so the topic is sometimes invisible.
A unit = one near-duplicate cluster, split into episodes when >24h apart. Trend tests
(stage 3) count units, never raw rows. Stdlib only.
"""
import argparse
import collections
import datetime as dt
import glob
import json
import os
import re
import unicodedata

STOP = set("""
a an and are as at be by can do does for from has have how i in into is it its me my of on or
our that the their them these this those to was what when where which who why will with you your
find give list provide write explain describe paper papers study studies research article articles
review using use used based about between more most also than other such some any all each
including include please need want make like should could would there they new one two three
""".split())
GAP = dt.timedelta(hours=24)  # same prompt re-asked after this long = a new episode
JACCARD = 0.6
SKELETON_DF = 6  # a word 4-gram seen in >= this many units is template/boilerplate
CAP = 32  # the feed shows at most 32 answers


def clean(s):
    s = unicodedata.normalize("NFKC", s).lower()
    s = re.sub(r"https?://\S+|10\.\d{4,9}/\S+", " ", s)  # urls, DOIs
    s = re.sub(r"\(?\b(?:19|20)\d{2}\b\)?|\d+", " ", s)  # years, numbers
    return re.sub(r"[\W_]+", " ", s).strip()


def shingles(words):
    return {tuple(words[i:i + 3]) for i in range(len(words) - 2)} or {tuple(words)}


def clusters(texts):
    """Union-find over pairs with word-3-shingle Jaccard >= JACCARD (inverted index)."""
    sh = [shingles(t.split()) for t in texts]
    parent = list(range(len(texts)))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    index = collections.defaultdict(list)
    for i, s in enumerate(sh):
        cand = collections.Counter(j for g in s for j in index[g])
        for j in cand:
            if len(s & sh[j]) / len(s | sh[j]) >= JACCARD:
                parent[find(i)] = find(j)
        for g in s:
            index[g].append(i)
    return [find(i) for i in range(len(texts))]


def units(rows):
    """rows: dicts with key, t (datetime), text (clean). Returns list of unit dicts."""
    root = clusters([r["text"] for r in rows])
    groups = collections.defaultdict(list)
    for r, g in zip(rows, root):
        groups[g].append(r)
    out = []
    for members in groups.values():
        members.sort(key=lambda r: r["t"])
        ep = [members[0]]
        for r in members[1:]:
            if r["t"] - ep[-1]["t"] > GAP:
                out.append(ep)
                ep = []
            ep.append(r)
        out.append(ep)
    res = [dict(t=ep[0]["t"], n=len(ep), keys=[r["key"] for r in ep], text=ep[0]["text"],
                raw=ep[0]["raw"], labels=sorted({l for r in ep for l in r["labels"]}),
                dois=sorted({d for r in ep for d in r.get("dois", [])}))
           for ep in out]
    res.sort(key=lambda u: u["t"])
    # skeleton = word 4-grams repeated across many distinct units; residual = everything else
    df = collections.Counter(g for u in res for g in {tuple(u["text"].split()[i:i + 4])
                                                      for i in range(len(u["text"].split()) - 3)})
    skel = {g for g, c in df.items() if c >= SKELETON_DF}
    for u in res:
        w = u["text"].split()
        covered = set()
        for i in range(len(w) - 3):
            if tuple(w[i:i + 4]) in skel:
                covered.update(range(i, i + 4))
        # family = the longest contiguous run of skeleton words (>= 8 words) = a shared prompt
        # template. Short common phrases ("state of the art") never form a family.
        run, best, start, bstart = 0, 0, 0, 0
        for i in range(len(w) + 1):
            if i in covered:
                if run == 0:
                    start = i
                run += 1
            else:
                if run > best:
                    best, bstart = run, start
                run = 0
        u["family"] = " ".join(w[bstart:bstart + 8]) if best >= 8 else None
        u["content"] = " ".join(x for i, x in enumerate(w) if i not in covered and x not in STOP)
        u["content_visible"] = len(u["content"].split()) >= 3
        u["truncated"] = len(u["raw"]) >= 279
        u["has_doi"] = bool(re.search(r"10\.\d{4,9}/", u["raw"]))
    return res, skel


def load():
    rows = []
    for p in sorted(glob.glob("data/*.json")):
        for k, q in json.load(open(p, encoding="utf-8")).items():
            ts = q["answered_at_utc"] or q["first_seen_utc"]
            rows.append(dict(key=k, raw=q["question"], labels=q["topics"], first_seen=q["first_seen_utc"],
                             t=dt.datetime.fromisoformat(ts.replace("Z", "+00:00")), text=clean(q["question"]),
                             dois=[p["doi"] for p in q.get("papers") or [] if p.get("doi")]))
    return rows


def test():
    t0 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    mk = lambda i, h, s: dict(key=str(i), t=t0 + dt.timedelta(hours=h), text=clean(s), raw=s, labels=[])
    rows = [mk(0, 0, "Effect of graphene oxide on bacterial membranes in water treatment 2020"),
            mk(1, 1, "effect of graphene oxide on bacterial membranes in water treatment"),  # dup -> same unit
            mk(2, 60, "Effect of graphene oxide on bacterial membranes in water treatment"),  # >24h -> new episode
            mk(3, 2, "Does coffee change sleep latency in adults")]
    us, _ = units(rows)
    assert sorted(u["n"] for u in us) == [1, 1, 2], us
    assert clean("see 10.1016/j.x.2020.1 and https://a.b/c, 2021!") == "see and"
    print("ok")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    if ap.parse_args().test:
        test()
        raise SystemExit
    rows = load()
    us, skel = units(rows)
    os.makedirs("analysis", exist_ok=True)
    with open("analysis/units.jsonl", "w", encoding="utf-8") as f:
        for u in us:
            f.write(json.dumps({**u, "t": u["t"].isoformat()}, ensure_ascii=False) + "\n")
    n = len(us)
    pct = lambda x: f"{100 * x / n:.0f}%"
    print(f"rows {len(rows)} -> units {n}  (multi-row units: {sum(u['n'] > 1 for u in us)})")
    print(f"content visible: {pct(sum(u['content_visible'] for u in us))}   truncated at 280: "
          f"{pct(sum(u['truncated'] for u in us))}   has DOI: {pct(sum(u['has_doi'] for u in us))}")
    fam = collections.Counter(u["family"] for u in us if u["family"])
    print(f"template families: {len(fam)} covering {sum(fam.values())} units "
          f"=> independent askers ~{n - sum(fam.values()) + len(fam)}")
    for f, c in fam.most_common(8):
        print(f"  {c:>3} units  {f}")
    print("\nbiggest repeated units:")
    for u in sorted(us, key=lambda u: -u["n"])[:8]:
        print(f"  x{u['n']:<3} {u['t'].date()}  {u['text'][:90]}")
    print("\ntop skeleton 4-grams (eyeball for science phrases wrongly caught):")
    df = collections.Counter(g for u in us for g in {tuple(u["text"].split()[i:i + 4])
                                                      for i in range(len(u["text"].split()) - 3)} if g in skel)
    for g, c in df.most_common(25):
        print(f"  {c:>3}  {' '.join(g)}")
    # scrape batches at the feed cap: older answers may have scrolled off unseen
    b = collections.Counter(r["first_seen"] for r in rows)
    print("\nscrapes at feed cap (possible loss before):", sorted(k for k, v in b.items() if v >= CAP))
    d = collections.Counter(u["t"].date() for u in us)
    print("units/day:", {str(k)[5:]: v for k, v in sorted(d.items())})
