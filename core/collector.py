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
import time
import unicodedata
import urllib.request
from urllib.parse import urljoin
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
import xml.etree.ElementTree as ET

import feedparser
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "Mozilla/5.0 (compatible; DiarioAgregador/1.0)"
TIMEOUT = 25
MIN_BODY_CHARS = 800      # si el feed trae menos texto, se busca la nota completa
MAX_NEW_FETCHES = 40      # tope de páginas a descargar por ejecución
MAX_TRIES = 3             # intentos de descarga por nota
ENRICH_VERSION = 3        # subir este número fuerza a re-procesar notas ya guardadas
DEFAULT_SELECTORS = [".entry-content", "[itemprop=articleBody]", ".post-body", ".post-content",
                     ".td-post-content", "article"]
JUNK = ["script", "style", "iframe", "noscript", "form", "button", "nav", "aside",
        "[class*=share]", "[class*=related]", "[class*=social]"]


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


SIZE_RE = re.compile(r"/(?:s\d+(?:-c)?|w\d+-h\d+(?:-[a-z]+)*)/")


def upgrade_image(url):
    """Blogger/Google sirven miniaturas (s72-c, s320...): se pide una versión grande."""
    if url and ("googleusercontent.com" in url or "blogspot.com" in url or "bp.blogspot" in url):
        return SIZE_RE.sub("/s1200/", url, count=1)
    return url


def find_image(entry, body_html):
    return upgrade_image(_find_image(entry, body_html))


def _find_image(entry, body_html):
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


def content_hash(r):
    return sha1("\x1f".join([r["title"], r["summary"], r["body"], r["image"]]))


def _img_url(el, page_url):
    if not el:
        return ""
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        v = el.get(attr)
        if v and not v.startswith("data:"):
            return urljoin(page_url, v)
    return ""


def _jsonld_image(soup, page_url):
    def walk(o):
        if isinstance(o, dict):
            img = o.get("image")
            if isinstance(img, str) and img:
                return img
            if isinstance(img, list) and img:
                first = img[0]
                return first if isinstance(first, str) else (first or {}).get("url", "")
            if isinstance(img, dict) and img.get("url"):
                return img["url"]
            for v in o.values():
                r = walk(v)
                if r:
                    return r
        elif isinstance(o, list):
            for v in o:
                r = walk(v)
                if r:
                    return r
        return ""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            found = walk(json.loads(tag.string or ""))
        except Exception:
            continue
        if found:
            return urljoin(page_url, found)
    return ""


def find_page_image(soup, node, source, page_url):
    """Busca la imagen principal: metas, JSON-LD, imagen destacada y, al final, la primera del cuerpo."""
    for attrs in ({"property": "og:image"}, {"name": "twitter:image"}):
        m = soup.find("meta", attrs=attrs)
        if m and m.get("content"):
            return urljoin(page_url, m["content"])
    link = soup.find("link", rel="image_src")
    if link and link.get("href"):
        return urljoin(page_url, link["href"])
    found = _jsonld_image(soup, page_url)
    if found:
        return found
    css_list = ([source["image_selector"]] if source.get("image_selector") else []) + [
        "img.wp-post-image", ".single-featured-image img", ".featured-area img",
        ".post-thumbnail img"]
    for css in css_list:
        found = _img_url(soup.select_one(css), page_url)
        if found:
            return found
    if node:
        return _img_url(node.find("img"), page_url)
    return ""


def extract_page(html, source, page_url):
    """Devuelve (cuerpo_html, imagen) de la página de una nota."""
    soup = BeautifulSoup(html, "html.parser")
    selectors = ([source["content_selector"]] if source.get("content_selector") else []) + DEFAULT_SELECTORS
    node = None
    for css in selectors:
        cand = soup.select_one(css)
        if cand and len(cand.get_text(strip=True)) > 200:
            node = cand
            break
    image = find_page_image(soup, node, source, page_url)
    body = ""
    if node:
        for css in JUNK + source.get("remove_selectors", []):
            for el in node.select(css):
                el.decompose()
        for img in node.find_all("img"):
            url = _img_url(img, page_url)
            if url:
                img["src"] = url
        for a in node.find_all("a"):
            if a.get("href"):
                a["href"] = urljoin(page_url, a["href"])
        body = node.decode_contents()
    return body, image


def enrich(source, r):
    """Descarga la nota completa y completa cuerpo e imagen. True si logró algo."""
    try:
        html = fetch(r["link"]).decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"[AVISO] no se pudo leer {r['link']}: {exc}", file=sys.stderr)
        return False
    body, image = extract_page(html, source, r["link"])
    if image and any(p in image for p in source.get("image_skip_patterns", [])):
        image = ""  # imagen armada con logo: no la usamos
    if body:
        r["body"] = body
    if image and not r["image"]:
        r["image"] = image
    elif image and body and not source.get("keep_feed_image"):
        r["image"] = image
    r["hash"] = content_hash(r)
    return bool(body or image)


def wants_fetch(source, r):
    if not source.get("fetch_full") or not r["link"]:
        return False
    needs_image = source.get("show_images", True) and not r["image"]
    return len(strip_tags(r["body"])) < MIN_BODY_CHARS or needs_image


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

    if len(summary) > 300:  # algunos feeds (Atom) devuelven la nota entera como resumen
        summary = summary[:220].rsplit(" ", 1)[0] + "…"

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
    record["feed_hash"] = content_hash(record)
    record["hash"] = record["feed_hash"]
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
    stats = {"new": 0, "modified": 0, "enriched": 0, "duplicates": 0, "errors": 0}
    fetched = 0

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
            wants = wants_fetch(source, r)

            if known:
                changed = known["hash"] != r["feed_hash"]
                outdated = known.get("ev", 1) < ENRICH_VERSION
                retry = (wants and (not known.get("enriched") or outdated)
                         and (known.get("tries", 0) < MAX_TRIES or outdated)
                         and fetched < MAX_NEW_FETCHES)
                if not changed and not retry:
                    continue
                tries, enriched = known.get("tries", 0), known.get("enriched", False)
                if outdated:
                    tries = 0
                if wants:
                    fetched += 1
                    tries += 1
                    time.sleep(0.5)
                    enriched = enrich(source, r) or enriched
                r["revision"] = known["revision"] + (1 if changed else 0)
                r["first_seen"] = known["first_seen"]
                r["last_modified"] = ts
                write_xml(out / known["path"], r)
                known.update(hash=r["feed_hash"], revision=r["revision"],
                             enriched=enriched, tries=tries, ev=ENRICH_VERSION)
                if changed:
                    stats["modified"] += 1
                else:
                    stats["enriched"] += 1
                continue

            dup = sha1(norm_title(r["title"]))
            if dup in index["dups"]:
                stats["duplicates"] += 1
                continue

            enriched, tries = False, 0
            if wants and fetched < MAX_NEW_FETCHES:
                fetched += 1
                tries = 1
                time.sleep(0.5)
                enriched = enrich(source, r)

            r["revision"] = 1
            r["first_seen"] = ts
            r["last_modified"] = ts
            stamp = (r["published"] or ts)[:7].split("-")
            rel = f"articles/{stamp[0]}/{stamp[1]}/{r['id']}.xml"
            write_xml(out / rel, r)
            index["articles"][r["id"]] = {
                "path": rel, "hash": r["feed_hash"], "revision": 1, "first_seen": ts,
                "enriched": enriched, "tries": tries, "ev": ENRICH_VERSION,
            }
            index["dups"][dup] = r["id"]
            stats["new"] += 1

    out.mkdir(parents=True, exist_ok=True)
    index_file.write_text(json.dumps(index, indent=1, sort_keys=True), encoding="utf-8")
    print(json.dumps(stats))


if __name__ == "__main__":
    main()
