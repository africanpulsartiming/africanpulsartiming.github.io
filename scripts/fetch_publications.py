#!/usr/bin/env python3
"""Build publications.json for the APT website from NASA ADS.

Usage:
    export ADS_API_TOKEN=...        # from ui.adsabs.harvard.edu -> Settings -> API Token
    python3 scripts/fetch_publications.py

Reads people.json (members; optional "orcid" field per person) and
scripts/pub_overrides.json (manual fixes), writes:
    publications.json          - rendered by publications.html
    scripts/review_2023.md     - Oct-Dec 2023 papers for manual decision
    scripts/review_matches.md  - name-matched (non-ORCID) papers to sanity check
"""
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
PEOPLE = ROOT / "people.json"
OVERRIDES = ROOT / "scripts" / "pub_overrides.json"
OUT = ROOT / "publications.json"
REVIEW_2023 = ROOT / "scripts" / "review_2023.md"
REVIEW_MATCHES = ROOT / "scripts" / "review_matches.md"
REVIEW_TOPIC = ROOT / "scripts" / "review_topic.md"

API = "https://api.adsabs.harvard.edu/v1/search/query"
START = "2024-01"          # APT founded 2024
BORDER_START = "2023-10"   # earlier papers are listed for review only
LEAD_POSITION = 10         # group paper only if an APT member is within the first N authors

# Website scope: pulsars, PTAs, FRBs, gravitational waves and compact objects.
# Matched against title + abstract + keywords; non-matching papers are listed in
# scripts/review_topic.md (rescue one with "include" in pub_overrides.json).
TOPIC = re.compile(r"pulsar|\bPTAs?\b|timing array|fast radio burst|\bFRBs?\b|gravitational[- ]wave"
                   r"|neutron star|magnetar|millisecond|\bMSPs?\b|nanohertz|\bnHz\b|Hellings"
                   r"|stochastic (?:gravitational|background)|compact object", re.I)
MAX_SHOWN_AUTHORS = 8

FIELDS = ("bibcode,title,author,author_count,pubdate,year,pub,bibstem,volume,issue,"
          "page,doi,identifier,doctype,property,orcid_pub,orcid_user,orcid_other,aff,abstract,keyword")

# Affiliation keywords that confirm an initials-only author match ("Ma, Y.").
# Per-member extras go in pub_overrides.json -> "aff_keywords".
DEFAULT_AFF = ["south africa", "nigeria"]

# Restrict name-based queries to relevant research literature.
BASE_FILTER = "collection:(astronomy OR physics) doctype:(article OR eprint OR inproceedings)"


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z ]", "", s.lower().replace("-", " ")).strip()


def ads_name(full_name):
    """'Innocent O. Eya' -> 'Eya, Innocent O.'"""
    parts = full_name.split()
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def split_name(ads_author):
    """'Ma, Yin-Zhe' -> ('ma', 'yinzhe', False); 'Ma, Y. Z.' -> ('ma', 'yz', True)"""
    last, _, first = ads_author.partition(",")
    tokens = norm(first).split()
    initials_only = all(len(t) == 1 for t in tokens)
    return norm(last).replace(" ", ""), "".join(tokens), initials_only


def author_matches(ads_author, aff, member, trusted=False):
    """Is this author entry the APT member? Returns 'name', 'aff', 'manual' or None.

    trusted=True (bibcodes listed under "include" in pub_overrides.json) accepts
    initials-only matches even when ADS has no affiliation for the author."""
    last, first, initials_only = split_name(ads_author)
    for n in member["ads_names"]:
        mlast, mfirst, _ = split_name(n)
        if last != mlast or not first:
            continue
        if not initials_only:
            # full given name present: require it to agree (allowing extra middle names)
            if first.startswith(mfirst) or mfirst.startswith(first):
                return "name"
        elif first[0] == mfirst[0]:
            if trusted:
                return "manual"
            aff = norm(aff or "")
            if any(k in aff for k in member["aff_keys"]):
                return "aff"
    return None


def query(token, q):
    docs, start = [], 0
    while True:
        r = requests.get(API, headers={"Authorization": f"Bearer {token}"},
                         params={"q": q, "fl": FIELDS, "rows": 200, "start": start,
                                 "sort": "date desc"}, timeout=60)
        if r.status_code == 429:
            sys.exit("ADS rate limit reached; try again later.")
        r.raise_for_status()
        resp = r.json()["response"]
        docs += resp["docs"]
        start += len(resp["docs"])
        if start >= resp["numFound"] or not resp["docs"]:
            return docs
        time.sleep(0.3)


def arxiv_id(doc):
    for ident in doc.get("identifier", []):
        m = re.match(r"(?:arXiv:)?(\d{4}\.\d{4,5})$", ident)
        if m:
            return m.group(1)
    return None


def member_positions(doc, members, trusted=False):
    """Return {member name: (author index, how)}; how is 'orcid', 'name' or 'aff'."""
    found = {}
    authors = doc.get("author", [])
    orcids = [set() for _ in authors]
    for key in ("orcid_pub", "orcid_user", "orcid_other"):
        for i, o in enumerate(doc.get(key, [])[:len(authors)]):
            if o and o != "-":
                orcids[i].add(o)
    affs = doc.get("aff", [])
    for m in members:
        for i in range(len(authors)):
            if m["orcid"] and m["orcid"] in orcids[i]:
                found[m["name"]] = (i, "orcid")
                break
        else:
            for i, a in enumerate(authors):
                how = author_matches(a, affs[i] if i < len(affs) else "", m, trusted)
                if how:
                    found[m["name"]] = (i, how)
                    break
    # Members with very common names only count alongside a named APT co-author
    for m in members:
        if m["require"] and m["name"] in found and found[m["name"]][1] != "orcid":
            if not any(r in found for r in m["require"]):
                del found[m["name"]]
    return found


def journal_ref(doc):
    if doc.get("doctype") == "eprint" or doc.get("bibstem", [""])[0] == "arXiv":
        return ""
    ref = doc.get("pub", "")
    if doc.get("volume"):
        ref += f", {doc['volume']}"
    if doc.get("page"):
        ref += f", {doc['page'][0]}"
    return ref


def main():
    token = os.environ.get("ADS_API_TOKEN")
    if not token:
        sys.exit("Set ADS_API_TOKEN first.")

    people = json.loads(PEOPLE.read_text())
    ov = json.loads(OVERRIDES.read_text()) if OVERRIDES.exists() else {}
    exclude = set(ov.get("exclude", []))
    include = set(ov.get("include", []))
    force_collab = set(ov.get("collab", []))
    force_group = set(ov.get("group", []))
    extra_names = ov.get("ads_names", {})
    extra_aff = ov.get("aff_keywords", {})
    require = ov.get("require_coauthors", {})

    members = []
    for p in people:
        if p.get("active", True) is False:
            continue  # former member: not queried, not highlighted
        names = extra_names.get(p["name"], [ads_name(p["name"])])
        members.append({
            "name": p["name"],
            "orcid": p.get("orcid", "").strip(),
            "ads_names": names,
            "require": require.get(p["name"], []),
            "aff_keys": [norm(k) for k in DEFAULT_AFF + extra_aff.get(p["name"], [])
                         + [p.get("institution", "").split(",")[-1]] if norm(k)],
        })

    papers = {}       # bibcode -> doc
    for m in members:
        # exact full-name matches, plus initials-only forms restricted (server side)
        # to papers with a matching affiliation, plus ORCID
        aff_q = " OR ".join(f'"{k}"' for k in m["aff_keys"])
        terms = [f'=author:"{n}"' for n in m["ads_names"]]
        # (skip huge particle-physics consortia, which make "Ma, Y."-style queries explode)
        terms += [f'(author:"{n}" aff:({aff_q}) collection:astronomy author_count:[1 TO 500])'
                  for n in m["ads_names"]]
        if m["orcid"]:
            terms.append(f'orcid:"{m["orcid"]}"')
        q = f"({' OR '.join(terms)}) pubdate:[{BORDER_START} TO 9999-12] {BASE_FILTER}"
        docs = query(token, q)
        print(f"{m['name']:<22} {len(docs):>4} ADS records", file=sys.stderr)
        for d in docs:
            papers.setdefault(d["bibcode"], d)
        time.sleep(0.3)

    # Force-included bibcodes not found by the queries
    missing = [b for b in include if b not in papers]
    if missing:
        q = "bibcode:(" + " OR ".join(f'"{b}"' for b in missing) + ")"
        for d in query(token, q):
            papers[d["bibcode"]] = d

    # Merge duplicates (e.g. separate arXiv and journal records) by arXiv id
    by_arxiv = {}
    for bib, d in list(papers.items()):
        ax = arxiv_id(d)
        if not ax:
            continue
        if ax in by_arxiv:
            other = by_arxiv[ax]
            keep, drop = (bib, other) if papers[other].get("doctype") == "eprint" else (other, bib)
            papers.pop(drop, None)
            by_arxiv[ax] = keep
        else:
            by_arxiv[ax] = bib

    out, border, weak, off_topic = [], [], [], []
    for bib, d in papers.items():
        if bib in exclude:
            continue
        if "ERRATUM" in d.get("property", []) or d.get("title", [""])[0].lower().startswith("erratum"):
            continue
        pos = member_positions(d, members, trusted=bib in include)
        if not pos and bib not in include:
            continue  # query hit but no APT author identified in the author list
        n_auth = d.get("author_count", len(d.get("author", [])))
        if bib in force_collab:
            section = "collaboration"
        elif bib in force_group:
            section = "group"
        elif any(i < LEAD_POSITION for i, _ in pos.values()):
            section = "group"
        else:
            section = "collaboration"

        pubdate = d.get("pubdate", "")[:7]
        authors = d.get("author", [])
        apt_idx = {i for i, _ in pos.values()}
        shown = [{"name": a, "apt": i in apt_idx} for i, a in enumerate(authors[:MAX_SHOWN_AUTHORS])]
        ax = arxiv_id(d)
        entry = {
            "bibcode": bib,
            "title": d.get("title", [""])[0],
            "authors": shown,
            "author_count": n_auth,
            "apt_members": sorted(pos, key=lambda n: pos[n][0]),
            "_match": {n: how for n, (_, how) in pos.items()},
            "journal": journal_ref(d),
            "pubdate": pubdate,
            "year": int(d.get("year", pubdate[:4] or 0)),
            "refereed": "REFEREED" in d.get("property", []),
            "section": section,
            "ads": f"https://ui.adsabs.harvard.edu/abs/{bib}/abstract",
            "doi": f"https://doi.org/{d['doi'][0]}" if d.get("doi") else None,
            "arxiv": f"https://arxiv.org/abs/{ax}" if ax else None,
        }
        text = " ".join([entry["title"], d.get("abstract", ""), " ".join(d.get("keyword", []))])
        if bib not in include and not TOPIC.search(text):
            if pubdate >= START:
                off_topic.append(entry)
            continue
        if pubdate < START and bib not in include:
            border.append(entry)
            continue
        out.append(entry)
        if pos and all(how == "aff" for _, how in pos.values()):
            weak.append(entry)

    out.sort(key=lambda e: (e["pubdate"], e["bibcode"]), reverse=True)
    border.sort(key=lambda e: e["pubdate"], reverse=True)
    public = [{k: v for k, v in e.items() if not k.startswith("_")} for e in out]
    OUT.write_text(json.dumps({
        "generated": time.strftime("%Y-%m-%d"),
        "papers": public,
    }, indent=1, ensure_ascii=False) + "\n")

    def apt_list(e):
        return ", ".join(f"{n} ({e['_match'].get(n, 'manual')})" for n in e["apt_members"])

    def md(entries, heading, note):
        lines = [f"# {heading}\n", note + "\n"]
        for e in entries:
            lines.append(f"- [ ] **{e['pubdate']}** [{e['title']}]({e['ads']})  \n"
                         f"  {e['authors'][0]['name'] if e['authors'] else ''}"
                         f"{' et al.' if e['author_count'] > 1 else ''} ({e['author_count']} authors) — "
                         f"APT: {apt_list(e)} — {e['section']}  \n"
                         f"  `{e['bibcode']}`\n")
        return "\n".join(lines)

    REVIEW_2023.write_text(md(border, "Borderline papers (Oct–Dec 2023)",
        "Not shown on the website. To include one, add its bibcode to `include` in scripts/pub_overrides.json."))
    REVIEW_MATCHES.write_text(md(weak, "Weak matches to check",
        "APT authorship here rests only on initials + affiliation (e.g. 'Ma, Y.' at a South African "
        "institute). Add false positives to `exclude` in scripts/pub_overrides.json, or add the "
        "member's ORCID to people.json."))

    off_topic.sort(key=lambda e: e["pubdate"], reverse=True)
    REVIEW_TOPIC.write_text(md(off_topic, "Off-topic papers (not shown)",
        "No mention of pulsars, PTAs, FRBs, gravitational waves or compact objects in the title, "
        "abstract or keywords. To show one anyway, add its bibcode to `include` in scripts/pub_overrides.json."))

    n_group = sum(e["section"] == "group" for e in out)
    print(f"\n{len(out)} papers ({n_group} group, {len(out) - n_group} collaboration); "
          f"{len(off_topic)} off-topic dropped; {len(border)} borderline 2023; {len(weak)} weak matches to review.", file=sys.stderr)
    counts = {m["name"]: 0 for m in members}
    for e in out:
        for n in e["apt_members"]:
            counts[n] += 1
    for n, c in counts.items():
        print(f"  {n:<22} {c}", file=sys.stderr)


if __name__ == "__main__":
    main()
