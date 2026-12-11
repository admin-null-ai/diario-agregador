#!/usr/bin/env python3
"""Recolector: lee los feeds RSS configurados y guarda cada noticia como XML.

- Detecta noticias nuevas (por id estable fuente+guid).
- Detecta modificaciones (por hash del contenido) y sube el número de revisión.
- Evita duplicados entre fuentes (por título normalizado).
"""
import argparse
import hashlib
import json
import re
import sys
import unicodedata
import urllib.request
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
import xml.etree.ElementTree as ET

import feedparser

ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "Mozilla/5.0 (compatible; DiarioAgregador/1.0)"
TIMEOUT = 25


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def strip_tags(html):
    text = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", unescape(text)).strip()


def norm_title(title):
    t = unicodedata.normalize("NFKD", title.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", t)


def sha1(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def entry_date(entry, key):
    parsed = entry.get(key + "_parsed")
    if parsed:
        return datetime(*parsed[:6], tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ""


def find_image(entry, body_html):
    for m in entry.get("media_content", []) or []:
        if m.get("url"):
            return m["url"]
    for m in entry.get("media_thumbnail", []) or []:
        if m.get("url"):
            return m["url"]
    for l in entry.get("links", []) or []:
        if l.get("rel") == "enclosure" and "image" in (l.get("type") or ""):
            return l.get("href", "")
    for e in entry.get("enclosures", []) or []:
        if "image" in (e.get("type") or "") and e.get("href"):
            return e["href"]
    m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', body_html or "", re.I)
    return m.group(1) if m else ""


def build_record(source, entry):
    guid = entry.get("id") or entry.get("link") or ""
    title = strip_tags(entry.get("title", ""))
    if not guid or not title:
        return None

    if entry.get("content"):
        body = entry["content"][0].get("value", "")
        summary = strip_tags(entry.get("summary", ""))
    else:
        body = entry.get("summary", "")
        plain = strip_tags(body)
        summary = plain[:220].rsplit(" ", 1)[0] + ("…" if len(plain) > 220 else "")

    record = {
        "id": sha1(f"{source['id']}|{guid}")[:16],
        "source": source["id"],  # interno: nunca se publica
        "guid": guid,
        "link": entry.get("link", ""),  # interno
        "title": title,
        "summary": summary,
        "body": body,
        "image": find_image(entry, body),
        "categories": [strip_tags(t.get("term", "")) for t in entry.get("tags", []) if t.get("term")],
        "published": entry_date(entry, "published") or entry_date(entry, "updated"),
        "updated": entry_date(entry, "updated"),
    }
    record["hash"] = sha1(
        "\x1f".join([record["title"], record["summary"], record["body"], record["image"]])
    )
    return record


def write_xml(path, r):
    root = ET.Element("article", {"id": r["id"], "revision": str(r["revision"])})
    for key in ("guid", "link", "title", "summary", "body", "image",
                "published", "updated", "first_seen", "last_modified", "hash"):
        ET.SubElement(root, key).text = r.get(key, "")
    ET.SubElement(root, "source").text = r["source"]
    cats = ET.SubElement(root, "categories")
    for c in r["categories"]:
        ET.SubElement(cats, "category").text = c
    ET.indent(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default=str(ROOT / "config" / "sources.json"))
    ap.add_argument("--out", default=str(ROOT / "content"))
    args = ap.parse_args()

    out = Path(args.out)
    index_file = out / "index.json"
    index = {"articles": {}, "dups": {}}
    if index_file.exists():
        index = json.loads(index_file.read_text(encoding="utf-8"))

    sources = json.loads(Path(args.sources).read_text(encoding="utf-8"))["sources"]
    stats = {"new": 0, "modified": 0, "duplicates": 0, "errors": 0}

    for source in sources:
        if not source.get("enabled", True):
            continue
        try:
            feed = feedparser.parse(fetch(source["url"]))
        except Exception as exc:
            print(f"[ERROR] {source['id']}: {exc}", file=sys.stderr)
            stats["errors"] += 1
            continue

        for entry in feed.entries:
            r = build_record(source, entry)
            if not r:
                continue
            known = index["articles"].get(r["id"])
            ts = now_iso()

            if known:
                if known["hash"] == r["hash"]:
                    continue
                r["revision"] = known["revision"] + 1
                r["first_seen"] = known["first_seen"]
                r["last_modified"] = ts
                path = out / known["path"]
                write_xml(path, r)
                known.update(hash=r["hash"], revision=r["revision"])
                stats["modified"] += 1
                continue

            dup = sha1(norm_title(r["title"]))
            if dup in index["dups"]:
                stats["duplicates"] += 1
                continue

            r["revision"] = 1
            r["first_seen"] = ts
            r["last_modified"] = ts
            stamp = (r["published"] or ts)[:7].split("-")
            rel = f"articles/{stamp[0]}/{stamp[1]}/{r['id']}.xml"
            write_xml(out / rel, r)
            index["articles"][r["id"]] = {
                "path": rel, "hash": r["hash"], "revision": 1, "first_seen": ts,
            }
            index["dups"][dup] = r["id"]
            stats["new"] += 1

    out.mkdir(parents=True, exist_ok=True)
    index_file.write_text(json.dumps(index, indent=1, sort_keys=True), encoding="utf-8")
    print(json.dumps(stats))


if __name__ == "__main__":
    main()
