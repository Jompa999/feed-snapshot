"""Fetch a list of public RSS/Atom/JSON endpoints and keep titles, links, times and public counts.

    python snapshot.py            # reads plan.json, writes data/<YYYY-MM-DD>/<HHMM>.jsonl.gz

Only titles (shortened), links, publish times and public counters are kept: no post bodies, no author fields.
Standard library only.
"""
from __future__ import annotations

import gzip
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (compatible; feed-snapshot/1.0; low volume; +https://github.com/{repo})"
MAX_BODY = 8_000_000


def fill(url: str, now: datetime) -> str:
    def one(m):
        t = now + timedelta(hours=int(m.group(1)))
        return {"iso19": t.strftime("%Y-%m-%dT%H:%M:%S"), "epoch": str(int(t.timestamp())),
                "date": t.strftime("%Y-%m-%d"), "Y": t.strftime("%Y"), "m": t.strftime("%m"),
                "d": t.strftime("%d")}.get(m.group(2), "")
    return re.sub(r"\{T:(-?\d+)h:(\w+)\}", one, url)


def clean(s) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", str(s or "")))
    return re.sub(r"\s+", " ", s).strip()


def iso(v) -> str:
    if not v:
        return ""
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, timezone.utc).isoformat(timespec="seconds")
    v = str(v).strip()
    try:
        return parsedate_to_datetime(v).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        return ""


def rec(title, url, ts="", **m) -> dict:
    return {"t": clean(title)[:220], "u": (url or "").strip(), "ts": ts,
            "m": {k: v for k, v in m.items() if v not in (None, "", 0)}}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def p_feed(text, limit=25):
    root = ET.fromstring(text.encode() if isinstance(text, str) else text)
    out = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        f: dict = {}
        for c in el:
            t = _local(c.tag)
            if t == "link":
                href = c.get("href")
                if href and c.get("rel") in (None, "alternate"):
                    f.setdefault("link", href)
                elif c.text and c.text.strip():
                    f.setdefault("link", c.text.strip())
            elif t == "group":
                st = next((x for x in c.iter() if _local(x.tag) == "statistics"), None)
                if st is not None and st.get("views"):
                    f["views"] = int(st.get("views"))
            elif t in ("title", "pubDate", "published", "updated", "date", "approx_traffic") and t not in f:
                f[t] = c.text or ""
        if not f.get("title"):
            continue
        when = f.get("pubDate") or f.get("published") or f.get("updated") or f.get("date") or ""
        out.append(rec(f["title"], f.get("link", ""), iso(when), views=f.get("views"),
                       traffic=f.get("approx_traffic", "").replace(",", "").replace("+", "").strip()))
        if len(out) >= limit:
            break
    return out


def p_hn(d):
    return [rec(h.get("title") or h.get("story_title") or "", h.get("url") or
                f"https://news.ycombinator.com/item?id={h.get('objectID')}", iso(h.get("created_at")),
                points=h.get("points"), comments=h.get("num_comments"),
                discussion=f"https://news.ycombinator.com/item?id={h.get('objectID')}") for h in d.get("hits", [])]


def p_github(d):
    return [rec(f"{r['full_name']}: {r.get('description') or ''}", r["html_url"], iso(r.get("created_at")),
                stars=r.get("stargazers_count"), language=r.get("language")) for r in d.get("items", [])]


def p_arctic(d):
    return [rec(p.get("title", ""), "https://www.reddit.com" + p.get("permalink", ""), iso(p.get("created_utc")),
                points=p.get("score"), comments=p.get("num_comments"))
            for p in d.get("data", []) if not p.get("removed_by_category") and not p.get("over_18")]


def p_bsky(d):
    out = []
    for p in d.get("posts") or [x.get("post", {}) for x in d.get("feed", [])]:
        r, a = p.get("record", {}), p.get("author", {})
        if r.get("text"):
            out.append(rec(r["text"], f"https://bsky.app/profile/{a.get('did') or a.get('handle')}/post/"
                           + p.get("uri", "").rsplit("/", 1)[-1], iso(r.get("createdAt")), likes=p.get("likeCount"),
                           reposts=p.get("repostCount"), replies=p.get("replyCount")))
    return out


def p_appstore(d):
    out = []
    for rank, e in enumerate(d.get("feed", {}).get("entry", []) or [], 1):
        out.append(rec(e.get("im:name", {}).get("label", ""), e.get("id", {}).get("label", ""),
                       iso(e.get("im:releaseDate", {}).get("label")), rank=rank,
                       app_id=e.get("id", {}).get("attributes", {}).get("im:id", ""),
                       category=e.get("category", {}).get("attributes", {}).get("label", "")))
    return out


def p_hf_papers(d):
    return [rec(p.get("title") or p.get("paper", {}).get("title", ""),
                f"https://huggingface.co/papers/{p.get('paper', {}).get('id', '')}", iso(p.get("publishedAt")),
                upvotes=p.get("paper", {}).get("upvotes")) for p in d or []]


def p_mastodon_links(d):
    return [rec(x.get("title", ""), x.get("url", ""), shares=sum(int(h.get("uses", 0)) for h in x.get("history", [])[:2]))
            for x in d or []]


def p_bilibili(d):
    return [rec(v.get("title", ""), f"https://www.bilibili.com/video/{v.get('bvid', '')}", iso(v.get("pubdate")),
                views=(v.get("stat") or {}).get("view"), likes=(v.get("stat") or {}).get("like"))
            for v in (d.get("data") or {}).get("list", [])]


def p_lobsters(d):
    return [rec(s.get("title", ""), s.get("url") or s.get("short_id_url", ""), iso(s.get("created_at")),
                points=s.get("score"), comments=s.get("comment_count")) for s in d or []]


def p_wiki_top(d, host="en"):
    arts = ((d.get("items") or [{}])[0].get("articles") or [])
    return [rec(a["article"].replace("_", " "), f"https://{host}.wikipedia.org/wiki/{a['article']}",
                views=a.get("views"), rank=a.get("rank"))
            for a in arts[:60] if ":" not in a.get("article", "") and a.get("article") not in ("Main_Page", "-")]


def p_steam(d):
    return [dict(rec(g.get("name", ""), f"https://store.steampowered.com/app/{g.get('id')}",
                     price=(g.get("final_price") or 0) / 100 or None, discount=g.get("discount_percent")), k=key)
            for key in ("top_sellers", "new_releases") for g in (d.get(key) or {}).get("items", [])]


def p_kickstarter(d):
    return [rec(p.get("name", ""), ((p.get("urls") or {}).get("web") or {}).get("project", ""),
                iso(p.get("launched_at")), pledged_usd=round(p.get("usd_pledged") or 0) or None,
                backers=p.get("backers_count"), pct_funded=round(p.get("percent_funded") or 0) or None)
            for p in d.get("projects") or []]


PARSERS = {k[2:]: v for k, v in globals().items() if k.startswith("p_")}


def get(url: str, kind: str, repo: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA.format(repo=repo)})
    for wait in (3, 8, None):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(MAX_BODY)
                break
        except urllib.error.HTTPError as e:
            if e.code not in (422, 429, 503) or wait is None:
                return None, f"HTTP {e.code}"
            time.sleep(wait)
        except Exception as e:  # noqa: BLE001 - one endpoint never stops the rest
            return None, type(e).__name__
    text = raw.decode("utf-8", "replace")
    if kind == "json":
        return json.loads(text), None
    if len(raw) >= MAX_BODY:          # cut a huge feed after its last whole entry so it still parses
        for tag, tail in (("</item>", "</channel></rss>"), ("</entry>", "</feed>")):
            i = text.rfind(tag)
            if i > 0:
                text = text[: i + len(tag)] + tail
                break
    return text, None


def run(now: datetime | None = None, repo: str = "") -> dict:
    now = now or datetime.now(timezone.utc)
    plan = json.loads((ROOT / "plan.json").read_text(encoding="utf-8"))

    def one(r):
        body, err = get(fill(r["url"], now), r.get("kind", "text"), repo)
        if body is None:
            return r["label"], [], err
        name, *args = r["p"]
        try:
            return r["label"], PARSERS[name](body, *args), None
        except Exception as e:  # noqa: BLE001
            return r["label"], [], f"parse {type(e).__name__}"

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(one, plan["reqs"]))
    out = ROOT / "data" / now.strftime("%Y-%m-%d") / f"{now:%H%M}.jsonl.gz"
    out.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with gzip.open(out, "wt", encoding="utf-8") as g:
        for label, recs, _ in res:
            for x in recs:
                if x["t"]:
                    g.write(json.dumps({"l": label, **x}, ensure_ascii=False) + "\n")
                    n += 1
    errors = {label: e for label, _, e in res if e}
    summary = {"at": now.isoformat(timespec="seconds"), "requests": len(res), "ok": len(res) - len(errors),
               "records": n, "errors": dict(sorted(errors.items()))}
    (ROOT / "data" / "latest.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def prune(days: int = 30) -> None:
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    for d in (ROOT / "data").glob("20*"):
        if d.is_dir() and d.name < cut:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()


if __name__ == "__main__":
    s = run(repo=sys.argv[1] if len(sys.argv) > 1 else "")
    prune()
    print(json.dumps({k: v for k, v in s.items() if k != "errors"}), f"errors={len(s['errors'])}")
