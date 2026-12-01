#!/usr/bin/env python3
"""Export the repository's documents to Confluence, and import Confluence pages back.

Commands
  build   Convert every page in docs/confluence/pages.json into docs/confluence/build/<key>/:
            page.storage.xhtml  Confluence storage format (used by `push`, or the REST API)
            page.wiki.txt       Confluence wiki markup (editor: + > Markup > Confluence wiki)
            page.docx           Word file (Confluence: Create > Import > Word)
            attachments/        images and files to attach to the page
  push    Create or update the page tree in a Confluence Cloud space, upload attachments.
  pull    Download the page tree from Confluence into docs/confluence/pulled/<key>/
          (page.md + page.storage.xhtml + attachments/) for review and merge into the repo.

Requirements: Python 3.9+, pandoc (https://pandoc.org) on PATH. No Python packages needed.

Confluence settings (environment variables, Confluence Cloud):
  CONFLUENCE_URL        e.g. https://your-site.atlassian.net
  CONFLUENCE_EMAIL      Atlassian account email
  CONFLUENCE_API_TOKEN  API token from https://id.atlassian.com/manage-profile/security/api-tokens
  CONFLUENCE_SPACE_KEY  target space key, e.g. AIVOICE
  CONFLUENCE_PARENT_ID  optional: page ID to place the tree under (default: space root)

Examples
  python3 tools/confluence.py build
  python3 tools/confluence.py push --dry-run
  python3 tools/confluence.py push
  python3 tools/confluence.py pull
"""
import argparse
import base64
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONF_DIR = ROOT / "docs" / "confluence"
MANIFEST = CONF_DIR / "pages.json"
BUILD = CONF_DIR / "build"
PULLED = CONF_DIR / "pulled"

# Confluence code macro languages (others are mapped or shown as plain text)
CODE_LANGS = {"bash", "sql", "powershell", "py", "js", "java", "xml", "yml", "css", "diff", "ruby", "php",
              "perl", "scala", "groovy", "cpp", "c#", "vb", "text", "json"}
LANG_MAP = {"sh": "bash", "shell": "bash", "console": "bash", "python": "py", "yaml": "yml", "javascript": "js",
            "kusto": "sql", "kql": "sql", "hcl": "text", "terraform": "text", "csharp": "c#", "ps1": "powershell"}
ADMONITIONS = {"note": "note", "warning": "warning", "summary": "info", "info": "info", "tip": "tip"}
GENERATED_NOTE = ("This page is generated from the ai-voice-platform Git repository "
                  "({src}). Edit the source and re-publish, or pull changes back with tools/confluence.py pull.")


# --------------------------------------------------------------------------- helpers
def load_pages():
    return json.loads(MANIFEST.read_text())["pages"]


def pandoc(args, text=None):
    if not shutil.which("pandoc"):
        sys.exit("pandoc not found on PATH - install it from https://pandoc.org/installing.html")
    r = subprocess.run(["pandoc", *args], input=text, capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"pandoc failed: {r.stderr}")
    return r.stdout


def strip_title(md):
    """Remove the first H1 (Confluence shows the page title) and return (title, body)."""
    m = re.match(r"\s*#\s+(.+?)\n", md)
    return (m.group(1).strip(), md[m.end():]) if m else (None, md)


def collect_images(md, src_dir):
    """Rewrite Markdown images to bare file names and return {name: path} to attach."""
    found = {}

    def repl(m):
        alt, target = m.group(1), m.group(2).split()[0]
        if re.match(r"https?://", target):
            return m.group(0)
        p = (src_dir / target).resolve()
        if not p.exists():
            print(f"  ! image not found: {target}", file=sys.stderr)
            return m.group(0)
        name = p.name
        if name in found and found[name] != p:  # same name, different file
            name = f"{p.parent.name}-{p.name}"
        found[name] = p
        return f"![{alt}]({name})"

    return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", repl, md), found


# --------------------------------------------------------------------------- Markdown -> storage
def cdata(text):
    return "<![CDATA[" + text.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def to_storage(md_body, toc, source_rel):
    out = pandoc(["-f", "gfm", "-t", "html5", "--wrap=none", "--no-highlight"], md_body)

    # images -> attachment images
    def img(m):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(0)))
        src = html.unescape(attrs.get("src", ""))
        alt = html.escape(html.unescape(attrs.get("alt", "")), quote=True)
        if re.match(r"https?://", src):
            return f'<ac:image ac:alt="{alt}"><ri:url ri:value="{html.escape(src, quote=True)}"/></ac:image>'
        return (f'<ac:image ac:alt="{alt}" ac:width="1000">'
                f'<ri:attachment ri:filename="{html.escape(src, quote=True)}"/></ac:image>')
    out = re.sub(r"<img\b[^>]*/?>", img, out)

    # code blocks -> code macro
    def code(m):
        lang = (m.group(1) or m.group(2) or "").lower()
        lang = LANG_MAP.get(lang, lang)
        lang = lang if lang in CODE_LANGS else ("text" if lang else "")
        body = html.unescape(m.group(3))
        params = f'<ac:parameter ac:name="language">{lang}</ac:parameter>' if lang else ""
        return (f'<ac:structured-macro ac:name="code">{params}'
                f"<ac:plain-text-body>{cdata(body)}</ac:plain-text-body></ac:structured-macro>")
    out = re.sub(r'<pre(?: class="(\w+)")?><code(?: class="(?:language-)?(\w+)")?>(.*?)</code></pre>',
                 code, out, flags=re.S)

    # "> **Note:** ..." blockquotes -> note / warning / info macros
    def admon(m):
        inner = m.group(1)
        k = re.match(r"\s*<p><strong>(\w+):?</strong>:?\s*", inner)
        kind = ADMONITIONS.get(k.group(1).lower()) if k else None
        if not kind:
            return m.group(0)
        inner = "<p>" + inner[k.end():]
        return (f'<ac:structured-macro ac:name="{kind}"><ac:rich-text-body>{inner}'
                f"</ac:rich-text-body></ac:structured-macro>")
    out = re.sub(r"<blockquote>(.*?)</blockquote>", admon, out, flags=re.S)

    # tidy pandoc table markup Confluence does not need
    out = re.sub(r"<colgroup>.*?</colgroup>", "", out, flags=re.S)
    out = re.sub(r'\s(?:style|class)="[^"]*"', "", out)
    out = re.sub(r"<(/?)(?:section|div)[^>]*>", "", out)
    out = out.replace("<table>", '<table data-layout="full-width">')

    header = ""
    if toc:
        header += ('<ac:structured-macro ac:name="toc"><ac:parameter ac:name="maxLevel">2</ac:parameter>'
                   "</ac:structured-macro>")
    footer = (f'<ac:structured-macro ac:name="info"><ac:rich-text-body><p>'
              f"{html.escape(GENERATED_NOTE.format(src=source_rel))}</p></ac:rich-text-body></ac:structured-macro>")
    return header + out + footer


def check_xhtml(xhtml, key):
    wrapped = ('<root xmlns:ac="http://atlassian.com/content" xmlns:ri="http://atlassian.com/resource/identifier">'
               + re.sub(r"&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)(\w+);",
                        lambda m: html.unescape(m.group(0)), xhtml) + "</root>")
    try:
        ET.fromstring(wrapped)
    except ET.ParseError as e:
        sys.exit(f"[{key}] generated storage format is not well-formed XHTML: {e}")


# --------------------------------------------------------------------------- Markdown -> wiki markup
def to_wiki(md_body, toc):
    wiki = pandoc(["-f", "gfm", "-t", "jira", "--wrap=none", "--no-highlight"], md_body)
    wiki = re.sub(r"\\([()])", r"\1", wiki)  # pandoc escapes parentheses; Confluence does not need it
    wiki = re.sub(r"^(?:>|bq\.)\s*\*(Note|Warning|Summary|Info|Tip):?\*:?\s*(.*)$",
                  lambda m: "{%s}%s{%s}" % (ADMONITIONS[m.group(1).lower()], m.group(2),
                                            ADMONITIONS[m.group(1).lower()]), wiki, flags=re.M)
    return ("{toc:maxLevel=2}\n\n" if toc else "") + wiki


# --------------------------------------------------------------------------- build
def build(args):
    pages = load_pages()
    if BUILD.exists():
        shutil.rmtree(BUILD)
    for p in pages:
        src = ROOT / p["source"]
        md = src.read_text()
        _, body = strip_title(md)
        body, images = collect_images(body, src.parent)
        d = BUILD / p["key"]
        (d / "attachments").mkdir(parents=True)
        for name, path in images.items():
            shutil.copy2(path, d / "attachments" / name)
        for a in p.get("attachments", []):
            shutil.copy2(ROOT / a, d / "attachments" / Path(a).name)
        storage = to_storage(body, p.get("toc"), p["source"])
        check_xhtml(storage, p["key"])
        (d / "page.storage.xhtml").write_text(storage)
        (d / "page.wiki.txt").write_text(to_wiki(body, p.get("toc")))
        # Word: keep the H1 title, resolve images from the source folder
        pandoc(["-f", "gfm", "-t", "docx", f"--resource-path={src.parent}", "-o", str(d / "page.docx")],
               re.sub(r"!\[([^\]]*)\]\(([^)]+)\)",
                      lambda m: f"![{m.group(1)}]({(src.parent / m.group(2)).resolve()})"
                      if not re.match(r"https?://", m.group(2)) else m.group(0), md))
        n_att = len(list((d / "attachments").iterdir()))
        print(f"  built {p['key']:<17} -> {d.relative_to(ROOT)}  ({n_att} attachments)")
    (BUILD / "pages.json").write_text(MANIFEST.read_text())
    print(f"Build complete: {len(pages)} pages in {BUILD.relative_to(ROOT)}")


# --------------------------------------------------------------------------- Confluence REST client
class Confluence:
    def __init__(self, dry_run=False):
        self.dry = dry_run
        self.url = os.environ.get("CONFLUENCE_URL", "").rstrip("/")
        self.space_key = os.environ.get("CONFLUENCE_SPACE_KEY", "")
        email, token = os.environ.get("CONFLUENCE_EMAIL", ""), os.environ.get("CONFLUENCE_API_TOKEN", "")
        missing = [n for n, v in [("CONFLUENCE_URL", self.url), ("CONFLUENCE_SPACE_KEY", self.space_key),
                                  ("CONFLUENCE_EMAIL", email), ("CONFLUENCE_API_TOKEN", token)] if not v]
        if missing and not dry_run:
            sys.exit("Missing environment variables: " + ", ".join(missing))
        self.auth = "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
        self.space_id = None

    def req(self, method, path, body=None, headers=None, raw=False):
        h = {"Authorization": self.auth, "Accept": "application/json"}
        data = None
        if body is not None and not isinstance(body, bytes):
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        elif isinstance(body, bytes):
            data = body
        h.update(headers or {})
        r = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                payload = resp.read()
                return payload if raw else (json.loads(payload) if payload else {})
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path} -> HTTP {e.code}: {e.read().decode(errors='replace')[:500]}")
        except urllib.error.URLError as e:
            sys.exit(f"Cannot reach {self.url}: {e.reason}")

    def space(self):
        if self.space_id is None:
            res = self.req("GET", f"/wiki/api/v2/spaces?keys={urllib.parse.quote(self.space_key)}")["results"]
            if not res:
                sys.exit(f"Space {self.space_key} not found or not accessible")
            self.space_id = res[0]["id"]
        return self.space_id

    def find_page(self, title):
        q = urllib.parse.urlencode({"space-id": self.space(), "title": title, "body-format": "storage"})
        res = self.req("GET", f"/wiki/api/v2/pages?{q}")["results"]
        return res[0] if res else None

    def get_page(self, page_id):
        return self.req("GET", f"/wiki/api/v2/pages/{page_id}?body-format=storage")

    def upsert(self, title, storage, parent_id):
        existing = None if self.dry and not self.url else self.find_page(title)
        if self.dry:
            print(f"  [dry-run] {'update' if existing else 'create'} page '{title}' (parent {parent_id or 'space root'})")
            return existing["id"] if existing else f"<new:{title}>"
        if existing:
            body = {"id": existing["id"], "status": "current", "title": title,
                    "body": {"representation": "storage", "value": storage},
                    "version": {"number": existing["version"]["number"] + 1,
                                "message": "Published from ai-voice-platform repository"}}
            if parent_id:
                body["parentId"] = parent_id
            self.req("PUT", f"/wiki/api/v2/pages/{existing['id']}", body)
            print(f"  updated '{title}' (v{body['version']['number']})")
            return existing["id"]
        body = {"spaceId": self.space(), "status": "current", "title": title,
                "body": {"representation": "storage", "value": storage}}
        if parent_id:
            body["parentId"] = parent_id
        page = self.req("POST", "/wiki/api/v2/pages", body)
        print(f"  created '{title}' (id {page['id']})")
        return page["id"]

    def upload(self, page_id, path):
        if self.dry:
            print(f"    [dry-run] attach {path.name}")
            return
        boundary = uuid.uuid4().hex
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"minorEdit\"\r\n\r\ntrue\r\n".encode(),
            (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
             f"Content-Type: application/octet-stream\r\n\r\n").encode() + path.read_bytes() + b"\r\n",
            f"--{boundary}--\r\n".encode(),
        ]
        # v1 attachment endpoint: PUT creates or adds a new version of a same-named attachment
        self.req("PUT", f"/wiki/rest/api/content/{page_id}/child/attachment", b"".join(parts),
                 {"X-Atlassian-Token": "no-check", "Content-Type": f"multipart/form-data; boundary={boundary}"})
        print(f"    attached {path.name}")

    def attachments(self, page_id):
        return self.req("GET", f"/wiki/api/v2/pages/{page_id}/attachments?limit=250")["results"]

    def download(self, att, dest):
        link = att.get("downloadLink") or att["_links"]["download"]
        data = self.req("GET", "/wiki" + link if not link.startswith("/wiki") else link, raw=True)
        dest.write_bytes(data)


# --------------------------------------------------------------------------- push
def push(args):
    if not BUILD.exists() or args.rebuild:
        build(args)
    c = Confluence(dry_run=args.dry_run)
    ids = {}
    for p in load_pages():
        d = BUILD / p["key"]
        parent = ids.get(p["parent"]) if p["parent"] else os.environ.get("CONFLUENCE_PARENT_ID")
        if p["parent"] and p["parent"] not in ids:
            sys.exit(f"Parent '{p['parent']}' of '{p['key']}' must come earlier in pages.json")
        page_id = c.upsert(p["title"], (d / "page.storage.xhtml").read_text(), parent)
        ids[p["key"]] = page_id
        for f in sorted((d / "attachments").iterdir()):
            c.upload(page_id, f)
    print("Push complete." if not args.dry_run else "Dry run complete - nothing was changed.")


# --------------------------------------------------------------------------- pull (Confluence -> repo)
def storage_to_html(xhtml):
    def code(m):
        lang = re.search(r'<ac:parameter ac:name="language">(\w+)</ac:parameter>', m.group(0))
        body = re.search(r"<!\[CDATA\[(.*?)\]\]>", m.group(0), flags=re.S)
        txt = html.escape(body.group(1) if body else "")
        return f'<pre><code class="language-{lang.group(1) if lang else ""}">{txt}</code></pre>'
    x = re.sub(r'<ac:structured-macro ac:name="code"[^>]*>.*?</ac:structured-macro>', code, xhtml, flags=re.S)
    x = re.sub(r'<ac:structured-macro ac:name="toc"[^>]*>.*?</ac:structured-macro>', "", x, flags=re.S)
    x = re.sub(r'<ac:structured-macro ac:name="info"[^>]*><ac:rich-text-body><p>This page is generated.*?'
               r"</ac:structured-macro>", "", x, flags=re.S)

    def admon(m):
        kind = {"info": "Summary", "note": "Note", "warning": "Warning", "tip": "Tip"}[m.group(1)]
        inner = re.sub(r"^\s*<p>", f"<p><strong>{kind}:</strong> ", m.group(2), count=1)
        return f"<blockquote>{inner}</blockquote>"
    x = re.sub(r'<ac:structured-macro ac:name="(info|note|warning|tip)"[^>]*>(?:<ac:parameter[^>]*>.*?</ac:parameter>)*'
               r"<ac:rich-text-body>(.*?)</ac:rich-text-body></ac:structured-macro>", admon, x, flags=re.S)
    def image(m):
        alt = re.search(r'ac:alt="([^"]*)"', m.group(1))
        return f'<img src="attachments/{m.group(2)}" alt="{alt.group(1) if alt else ""}" />'
    x = re.sub(r'<ac:image([^>]*)>\s*<ri:attachment ri:filename="([^"]+)"\s*/>\s*</ac:image>', image, x, flags=re.S)
    x = re.sub(r'<ac:image[^>]*>\s*<ri:url ri:value="([^"]+)"\s*/>\s*</ac:image>', r'<img src="\1" />', x)
    x = re.sub(r'<ac:structured-macro ac:name="status"[^>]*>.*?<ac:parameter ac:name="title">(.*?)</ac:parameter>.*?'
               r"</ac:structured-macro>", r"<strong>\1</strong>", x, flags=re.S)
    # any remaining macro: keep its body text, mark it for review
    x = re.sub(r'<ac:structured-macro ac:name="([\w-]+)"[^>]*>', r"<!-- confluence macro: \1 -->", x)
    x = re.sub(r"</?ac:[\w-]+[^>]*>|</?ri:[\w-]+[^>]*>", "", x)
    return x


def pull(args):
    c = Confluence()
    out = Path(args.out) if args.out else PULLED
    for p in load_pages():
        page = c.find_page(p["title"])
        if not page:
            print(f"  - '{p['title']}' not found in space {c.space_key}, skipped")
            continue
        full = c.get_page(page["id"])
        storage = full["body"]["storage"]["value"]
        d = out / p["key"]
        (d / "attachments").mkdir(parents=True, exist_ok=True)
        (d / "page.storage.xhtml").write_text(storage)
        md = pandoc(["-f", "html", "-t", "gfm", "--wrap=none"], storage_to_html(storage))
        (d / "page.md").write_text(f"# {full['title']}\n\n{md}")
        n = 0
        for att in c.attachments(page["id"]):
            c.download(att, d / "attachments" / att["title"])
            n += 1
        print(f"  pulled '{full['title']}' v{full['version']['number']} -> {d.relative_to(ROOT) if d.is_relative_to(ROOT) else d} ({n} attachments)")
    print(f"Pull complete. Compare with the sources, e.g.:  diff -u {MANIFEST.parent.relative_to(ROOT)}/... "
          f"{out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}/<key>/page.md")


# --------------------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("build", help="convert pages to storage format, wiki markup and Word")
    sp = sub.add_parser("push", help="publish pages and attachments to Confluence")
    sp.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    sp.add_argument("--rebuild", action="store_true", help="run build first")
    pl = sub.add_parser("pull", help="download pages from Confluence to Markdown")
    pl.add_argument("--out", help="output folder (default docs/confluence/pulled)")
    args = ap.parse_args()
    {"build": build, "push": push, "pull": pull}[args.cmd](args)


if __name__ == "__main__":
    main()
