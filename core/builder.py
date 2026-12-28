#!/usr/bin/env python3
"""Generador de sitio estático: lee los XML de content/ y produce el HTML de un diario."""
import argparse
import hashlib
import json
import mimetypes
import re
import shutil
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

from jinja2 import Environment, FileSystemLoader, select_autoescape

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

ROOT = Path(__file__).resolve().parent.parent
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
DEFAULT_COLORS = {"accent": "#b3261e", "text": "#1a1a1a", "bg": "#ffffff",
                  "muted": "#6b6b6b", "line": "#e6e6e6"}

# ---------- Limpieza de HTML ----------
ALLOWED = {"p", "br", "strong", "b", "em", "i", "u", "h2", "h3", "h4", "ul", "ol",
           "li", "blockquote", "a", "img", "figure", "figcaption"}
DROP_CONTENT = {"script", "style", "iframe", "noscript", "form", "object", "embed"}
VOID = {"br", "img"}
BLOCK_SEP = {"div", "section", "article", "main", "header", "footer", "tr"}
BLOCK_RE = re.compile(r"<(p|h2|h3|h4|ul|ol|blockquote|figure)>.*?</\1>", re.S)
FOOTER_RE = re.compile(
    r"<p>(?:(?!</p>).)*?(?:appeared first on|se publicó primero en|apareció primero en|"
    r"La entrada .{0,200}? se publicó)(?:(?!</p>).)*?</p>", re.I | re.S)


SIZE_RE = re.compile(r"/(?:s\d+(?:-c)?|w\d+-h\d+(?:-[a-z]+)*)/")


def upgrade_image(url):
    if url and ("googleusercontent.com" in url or "blogspot.com" in url):
        return SIZE_RE.sub("/s1200/", url, count=1)
    return url


class Sanitizer(HTMLParser):
    def __init__(self, blocked_hosts, hero, strip_links=False, drop_images=False):
        super().__init__(convert_charrefs=True)
        self.strip_links = strip_links
        self.drop_images = drop_images
        self.out, self.skip, self.a_stack = [], 0, []
        self.blocked, self.hero, self.hero_dropped = blocked_hosts, hero, False

    def handle_starttag(self, tag, attrs):
        if tag in DROP_CONTENT:
            self.skip += 1
            return
        if tag in BLOCK_SEP:
            if not self.skip:
                self.out.append("\x00")
            return
        if self.skip or tag not in ALLOWED:
            return
        a = dict(attrs)
        if tag == "a":
            if self.strip_links:
                self.a_stack.append(False)
                return
            href = a.get("href") or ""
            host = urlparse(href).netloc.lower().removeprefix("www.")
            ok = href.startswith(("http://", "https://")) and host not in self.blocked
            self.a_stack.append(ok)
            if ok:
                self.out.append(f'<a href="{escape(href, True)}" rel="nofollow noopener" target="_blank">')
        elif tag == "img":
            if self.drop_images:
                return
            src = upgrade_image(a.get("src") or "")
            if not src.startswith(("http://", "https://")):
                return
            if self.hero and src == self.hero and not self.hero_dropped:
                self.hero_dropped = True
                return
            self.out.append(f'<img src="{escape(src, True)}" alt="{escape(a.get("alt") or "", True)}" loading="lazy" referrerpolicy="no-referrer">')
        elif tag == "br":
            self.out.append("<br>")
        else:
            self.out.append(f"<{tag}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in DROP_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if tag in BLOCK_SEP:
            if not self.skip:
                self.out.append("\x00")
            return
        if self.skip or tag not in ALLOWED or tag in VOID:
            return
        if tag == "a":
            if self.a_stack and self.a_stack.pop():
                self.out.append("</a>")
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data))


CREDIT_PREFIX_RE = re.compile(r"Fuentes?:\s*[^<–—\n]{0,80}[–—-]\s*https?://[^\s<]+\s*", re.I)
CREDIT_TRAIL_RE = re.compile(r"(?<=>)(?:<br>|\s)*(?:<a [^>]*>)?Fuentes?(?:</a>)?\s*:?\s*$", re.I)


def drop_credit(html):
    """Quita líneas de crédito tipo 'Fuente: ...' o un 'Fuente' suelto al final."""
    def repl(m):
        plain = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if re.match(r"^fuentes?\b\s*[:\-–—]?", plain, re.I) and len(plain) < 160:
            return ""
        return m.group(0)
    html = CREDIT_PREFIX_RE.sub("", html)
    html = re.sub(r"<p>(.*?)</p>", repl, html, flags=re.S)
    html = CREDIT_TRAIL_RE.sub("", html)
    return html


def paragraphize(html):
    """Asegura párrafos: <br><br>, divs y saltos de línea dobles pasan a ser <p>."""
    html = re.sub(r"(?:<br>\s*){2,}", "\x00", html)
    out, pos = [], 0

    def loose(text):
        for part in re.split(r"\x00+|\n\s*\n", text):
            if re.sub(r"<(?!img)[^>]+>|\s", "", part):  # hay texto o imagen
                out.append(f"<p>{part.strip()}</p>")

    for m in BLOCK_RE.finditer(html):
        loose(html[pos:m.start()])
        block = m.group(0)
        if m.group(1) == "p":
            block = re.sub(r"\x00+", "</p><p>", block)
        else:
            block = block.replace("\x00", "<br>")
        out.append(block)
        pos = m.end()
    loose(html[pos:])
    return "".join(out)


def clean_body(html, blocked_hosts, hero, strip_links=False, remove_credit=False,
               drop_images=False):
    s = Sanitizer(blocked_hosts, hero, strip_links, drop_images)
    s.feed(html or "")
    s.close()
    out = paragraphize("".join(s.out))
    out = FOOTER_RE.sub("", out)
    if remove_credit:
        out = drop_credit(out)
    out = re.sub(r"<(p|figure|li|blockquote)>\s*</\1>", "", out)
    return out.strip()


# ---------- Utilidades ----------
def slugify(text, limit=70):
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^a-z0-9]+", "-", t).strip("-")
    return t[:limit].strip("-") or "nota"


def get_tz(name):
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=-3))


def parse_dt(value, tz):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(tz)
    except Exception:
        return None


def date_str(dt):
    return f"{dt.day} de {MESES[dt.month - 1]} de {dt.year}"


def fetch_album_images(album_url):
    """Lee las imágenes de un perfil/álbum de imgbb (https://i.ibb.co/...)."""
    import urllib.request
    try:
        req = urllib.request.Request(album_url, headers={"User-Agent": "Mozilla/5.0 (compatible; DiarioAgregador/1.0)"})
        page = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
    except Exception as exc:
        print(f"[AVISO] no se pudo leer el álbum {album_url}: {exc}")
        return []
    urls = re.findall(r"https://i\.ibb\.co/[A-Za-z0-9]+/[^\"'\s)<>]+?\.(?:jpe?g|png|webp)", page, re.I)
    return list(dict.fromkeys(urls))


def pick_fallback(art_id, urls):
    """Elección 'aleatoria' pero estable: la misma nota conserva la misma imagen en cada generación."""
    return urls[int(hashlib.sha1(art_id.encode("utf-8")).hexdigest()[:8], 16) % len(urls)] if urls else ""

def reemplazar_frases(texto):
    texto = re.sub(r"Noticias(?:\s|&nbsp;)+Argentinas", "Redacción Mendoza", texto)
    texto = re.sub(r"NOTICIAS(?:\s|&nbsp;)+ARGENTINAS", "REDACCIÓN MENDOZA", texto)
    texto = re.sub(r"\(\s*NA\s*\)", "(RM)", texto)
    texto = re.sub(r"(?<!\w)NA(?=\s*[-–—.]*\s*(?:<br>|</p>|$))", "RM", texto)
    return texto

def load_articles(content_dir, site, blocked_hosts, tz, sources_cfg=None):
    sources_cfg = sources_cfg or {}
    fb_cfg = site.get("fallback_images") or {}
    fb_urls = list(fb_cfg.get("urls", []))
    if fb_cfg.get("album_url"):
        fb_urls = list(dict.fromkeys(fetch_album_images(fb_cfg["album_url"]) + fb_urls))
    allowed = set(site["sources"])
    articles = []
    for path in sorted((content_dir / "articles").rglob("*.xml")):
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError:
            continue
        g = lambda k: (root.findtext(k) or "").strip()
        if g("source") not in allowed:
            continue
        dt = parse_dt(g("published"), tz) or parse_dt(g("first_seen"), tz)
        if not dt:
            continue
        exclude = {slugify(c) for c in site.get("exclude_categories", [])}
        if exclude and any(slugify(c.text) in exclude
                           for c in root.findall("categories/category") if c.text):
            continue  # nota de una sección excluida: no se publica
        ignore = set(site.get("ignore_categories", []))
        cats = [c.text.strip() for c in root.findall("categories/category")
                if c.text and c.text.strip() and c.text.strip() not in ignore]
        cmap = {slugify(k): v for k, v in (site.get("category_map") or {}).items()}
        if cmap:  # renombra/reasigna categorías (para todas las fuentes)
            cats = list(dict.fromkeys(cmap.get(slugify(c), c) for c in cats))
        scfg = sources_cfg.get(g("source"), {})
        forced = (scfg.get("force_category") or "").strip()
        if forced:  # todas las notas de esta fuente van a una sola sección
            cats = [forced]
        category = cats[0] if cats else "General"
        # reglas: una nota de la categoría X con ciertas palabras en el título también se lista en Y
        also_in = []
        title_key = f"-{slugify(g('title'), 400)}-"
        for rule in site.get("also_in_categories", []):
            src_cats = {slugify(c) for c in rule.get("from", [])}
            if src_cats and slugify(category) not in src_cats:
                continue
            target = rule.get("to", "")
            if not target or slugify(target) == slugify(category) or target in also_in:
                continue
            if any(f"-{slugify(k, 80)}-" in title_key for k in rule.get("keywords", [])):
                also_in.append(target)
        show_images = scfg.get("show_images", True)
        image = upgrade_image(g("image")) if show_images else ""
        art_id = root.get("id")
        if not image and fb_urls:
            wanted = {slugify(c) for c in fb_cfg.get("categories", [])}
            if wanted & ({slugify(c.text) for c in root.findall("categories/category") if c.text} | {slugify(c) for c in cats}):
                image = pick_fallback(art_id, fb_urls)
        slug = f"{slugify(g('title'))}-{art_id[:8]}"
        body_html = clean_body(root.findtext("body") or "", blocked_hosts, image,
                               site.get("strip_body_links", False),
                               site.get("remove_source_credit", False),
                               drop_images=not show_images)
        summary = g("summary")
        if site.get("remove_source_credit", False):
            summary = CREDIT_PREFIX_RE.sub("", summary).strip()
        body_html = reemplazar_frases(body_html)
        summary = reemplazar_frases(summary)
        plain = lambda h: re.sub(r"[^a-z0-9]+", "", slugify(re.sub(r"<[^>]+>", " ", h), 400))
        lead_key = plain(summary.rstrip("…. "))[:60]
        show_lead = not (lead_key and plain(body_html).startswith(lead_key))
        title = g("title").upper() if scfg.get("uppercase_titles") else g("title")
        articles.append({
            "id": art_id,
            "show_lead": show_lead,
            "card_summary": scfg.get("card_summary", True),
            "title": reemplazar_frases(title),
            "caps": bool(scfg.get("uppercase_titles")),
            "summary": summary,
            "body": body_html,
            "image": image,
            "category": category,
            "category_url": f"/categoria/{slugify(category)}/",
            "categories": cats,
            "also_in": also_in,
            "dt": dt,
            "iso": dt.isoformat(),
            "date_str": date_str(dt),
            "url": f"/nota/{slug}/",
        })

    articles.sort(key=lambda a: a["dt"], reverse=True)
    return articles


def build_feed(site, articles, domain, limit=30):
    """Feed RSS 2.0 con las últimas notas (texto completo en content:encoded)."""
    def cd(s):
        return "<![CDATA[" + (s or "").replace("]]>", "]]]]><![CDATA[>") + "]]>"

    items = []
    for a in articles[:limit]:
        url = f"https://{domain}{a['url']}"
        enc = ""
        if a["image"]:
            mime = mimetypes.guess_type(a["image"].split("?")[0])[0] or "image/jpeg"
            enc = f'<enclosure url="{escape(a["image"], True)}" type="{mime}" length="0"/>'
        items.append(
            f"<item><title>{cd(a['title'])}</title><link>{url}</link>"
            f'<guid isPermaLink="true">{url}</guid>'
            f"<pubDate>{format_datetime(a['dt'])}</pubDate>"
            f"<category>{cd(a['category'])}</category>"
            f"<description>{cd(a['summary'])}</description>"
            f"<content:encoded>{cd(a['body'])}</content:encoded>{enc}</item>")
    now = format_datetime(datetime.now(timezone.utc))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
            'xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
            f"<title>{escape(site['name'])}</title><link>https://{domain}/</link>"
            f"<description>{escape(site.get('description', ''))}</description>"
            f"<language>{site.get('language', 'es')}</language>"
            f"<lastBuildDate>{now}</lastBuildDate>"
            f'<atom:link href="https://{domain}/feed.xml" rel="self" type="application/rss+xml"/>'
            + "".join(items) + "</channel></rss>")


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True)
    ap.add_argument("--config", default=str(ROOT / "config"))
    ap.add_argument("--content", default=str(ROOT / "content"))
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    cfg = Path(args.config)
    site = json.loads((cfg / "sites" / f"{args.site}.json").read_text(encoding="utf-8"))
    site["colors"] = {**DEFAULT_COLORS, **site.get("colors", {})}
    sources = json.loads((cfg / "sources.json").read_text(encoding="utf-8"))["sources"]
    blocked = {urlparse(s["url"]).netloc.lower().removeprefix("www.") for s in sources}
    tz = get_tz(site.get("timezone", "America/Argentina/Mendoza"))
    base = site.get("base_path", "").rstrip("/")

    out = Path(args.out) if args.out else ROOT / "dist" / site["id"]
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    articles = load_articles(Path(args.content), site, blocked, tz,
                             {s["id"]: s for s in sources})

    by_cat = defaultdict(list)
    by_month = defaultdict(list)
    for a in articles:
        by_cat[a["category"]].append(a)
        for extra in a["also_in"]:  # se lista también en otra sección, sin duplicar la página
            by_cat[extra].append(a)
        by_month[(a["dt"].year, a["dt"].month)].append(a)
    cats_sorted = sorted(by_cat, key=lambda c: -len(by_cat[c]))
    nav = [{"name": c, "url": f"/categoria/{slugify(c)}/"} for c in cats_sorted[: site.get("nav_max", 8)]]

    theme_dir = ROOT / "themes" / site.get("theme", "minimal")
    env = Environment(loader=FileSystemLoader(theme_dir / "templates"),
                      autoescape=select_autoescape(["html"]))
    env.globals.update(site=site, base=base, nav=nav, year=datetime.now(tz).year)

    def render(rel, template, **ctx):
        write(out / rel / "index.html" if rel else out / "index.html",
              env.get_template(template).render(**ctx))

    # Portada
    home_n = site.get("home_count", 24)
    render("", "index.html", articles=articles[:home_n])

    # Notas
    for a in articles:
        related = [x for x in by_cat[a["category"]] if x["id"] != a["id"]][:4]
        render(a["url"].strip("/"), "article.html", a=a, related=related,
               title=a["title"], description=a["summary"], og_image=a["image"])

    # Categorías
    for c in cats_sorted:
        render(f"categoria/{slugify(c)}", "list.html", heading=c,
               articles=by_cat[c][:100], title=c)

    # Archivo
    months = [{"label": f"{MESES[m - 1].capitalize()} {y}", "url": f"/archivo/{y}-{m:02d}/",
               "count": len(by_month[(y, m)])} for (y, m) in sorted(by_month, reverse=True)]
    render("archivo", "archive.html", months=months, title="Archivo")
    for (y, m), items in by_month.items():
        render(f"archivo/{y}-{m:02d}", "list.html",
               heading=f"{MESES[m - 1].capitalize()} {y}", articles=items,
               title=f"Archivo {MESES[m - 1]} {y}")

    # Buscador
    render("buscar", "search.html", title="Buscar")
    index = [{"t": a["title"], "s": a["summary"], "c": a["category"], "u": a["url"],
              "d": a["date_str"], "i": a["image"]} for a in articles]
    write(out / "search.json", json.dumps(index, ensure_ascii=False, separators=(",", ":")))

    # 404, estáticos, dominio, sitemap
    write(out / "404.html", env.get_template("404.html").render(title="No encontrado"))
    shutil.copytree(theme_dir / "static", out / "static")
    domain = site.get("domain", "").strip()
    robots = "User-agent: *\nAllow: /\n"
    if domain:
        write(out / "CNAME", domain + "\n")
        urls = ["/"] + [a["url"] for a in articles] + [m["url"] for m in months]
        urls += [f"/categoria/{slugify(c)}/" for c in cats_sorted]
        sm = "".join(f"<url><loc>https://{domain}{u}</loc></url>" for u in urls)
        write(out / "sitemap.xml",
              '<?xml version="1.0" encoding="UTF-8"?>'
              f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{sm}</urlset>')
        robots += f"Sitemap: https://{domain}/sitemap.xml\n"
        write(out / "feed.xml", build_feed(site, articles, domain))
    write(out / "robots.txt", robots)
    write(out / ".nojekyll", "")

    print(f"{site['name']}: {len(articles)} notas, {len(cats_sorted)} categorías -> {out}")


if __name__ == "__main__":
    main()
