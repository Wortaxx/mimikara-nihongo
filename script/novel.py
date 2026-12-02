# -*- coding: utf-8 -*-
"""Converts a Japanese light novel (.epub) into one .zip per volume for the app's ラノベ section.

Usage (Anaconda Prompt, inside the script folder):
    python novel.py "E:\\Anime\\LN\\serie\\01 título.epub"
    python novel.py "E:\\Anime\\LN\\serie"                     (every .epub in the folder)
    python novel.py "E:\\Anime\\LN\\serie" --solo 1 2          (only volumes 1 and 2)
    python novel.py "...epub" --rehacer                      (create the .zip again)

For each volume:
 1. Reads the chapters from the book's table of contents (cover, contents page and colophon are skipped),
    with their paragraphs, scene breaks and illustrations.
 2. Uses the book's own furigana (ruby) to read character names correctly everywhere in the book.
 3. Splits the paragraphs into sentences and analyses each one like the anime (words, meanings,
    JLPT grammar, difficulty), plus your Yomitan dictionaries (dict.json) if dicts.sqlite exists.
 4. Writes <project folder>\\paquetes\\novelas\\<series>\\<NN título>.zip   (or into --salida)
"""
import argparse, hashlib, html, json, os, posixpath, re, shutil, sys, time, zipfile
from html.parser import HTMLParser
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import process
try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

SKIP_TOC = re.compile(r"^(表紙|カバー|目次|奥付|口絵|扉|著作権|Contents|Cover|Copyright)", re.I)
IMG_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")

# ---------------------------------------------------------------- epub structure
def has_drm(z):
    """True if the text of the book is encrypted (DRM). Obfuscated fonts alone don't count."""
    if "META-INF/encryption.xml" not in z.namelist(): return False
    enc = z.read("META-INF/encryption.xml").decode("utf-8", "replace")
    return bool(re.search(r'URI="[^"]+\.(x?html?|xml|opf)"', enc, re.I))

def epub_files(z):
    """Returns (metadata, spine [(path, properties)], toc [(path, anchor, title)], cover image path)."""
    cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
    opf_path = re.search(r'full-path="([^"]+)"', cont).group(1)
    opf = z.read(opf_path).decode("utf-8", "replace")
    base = posixpath.dirname(opf_path)
    join = lambda p: posixpath.normpath(posixpath.join(base, html.unescape(p))) if base else posixpath.normpath(html.unescape(p))
    meta = {}
    for k in ("title", "creator", "language"):
        m = re.search(rf"<dc:{k}[^>]*>(.*?)</dc:{k}>", opf, re.S)
        if m: meta[k] = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
    m = re.search(r'<meta[^>]+property="belongs-to-collection"[^>]*>(.*?)</meta>', opf)
    if m: meta["series"] = html.unescape(m.group(1)).strip()
    m = re.search(r'<meta[^>]+property="group-position"[^>]*>(.*?)</meta>', opf) or re.search(r'<meta name="calibre:series_index" content="([^"]+)"', opf)
    if m:
        try: meta["vol"] = int(float(m.group(1)))
        except ValueError: pass
    m = re.search(r'<meta name="calibre:series" content="([^"]+)"', opf)
    if m and "series" not in meta: meta["series"] = html.unescape(m.group(1))
    items = {}
    for it in re.finditer(r"<item\s[^>]*>", opf):
        a = dict(re.findall(r'([\w:-]+)="([^"]*)"', it.group(0)))
        items[a.get("id")] = a
    spine = []
    for ref in re.finditer(r"<itemref\s[^>]*>", opf):
        a = dict(re.findall(r'([\w:-]+)="([^"]*)"', ref.group(0)))
        it = items.get(a.get("idref"))
        if it and "html" in it.get("media-type", ""):
            spine.append((join(it["href"]), it.get("properties", "")))
    cover = None
    for it in items.values():
        if "cover-image" in it.get("properties", ""): cover = join(it["href"])
    if not cover:
        m = re.search(r'<meta name="cover" content="([^"]+)"', opf)
        if m and m.group(1) in items: cover = join(items[m.group(1)]["href"])
    toc = []
    nav = next((it for it in items.values() if "nav" in it.get("properties", "").split()), None)
    if nav:
        npath = join(nav["href"]); ndir = posixpath.dirname(npath)
        doc = z.read(npath).decode("utf-8", "replace")
        m = re.search(r'<nav[^>]*epub:type="toc"[^>]*>(.*?)</nav>', doc, re.S)
        for a in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', m.group(1) if m else doc, re.S):
            href, title = html.unescape(a.group(1)), html.unescape(re.sub(r"<[^>]+>", "", a.group(2))).strip()
            p, _, anc = href.partition("#")
            toc.append((posixpath.normpath(posixpath.join(ndir, p)), anc, title))
    if not toc:
        ncx = next((it for it in items.values() if "ncx" in it.get("media-type", "")), None)
        if ncx:
            npath = join(ncx["href"]); ndir = posixpath.dirname(npath)
            doc = z.read(npath).decode("utf-8", "replace")
            for np_ in re.finditer(r"<navPoint.*?<text>(.*?)</text>.*?<content src=\"([^\"]+)\"", doc, re.S):
                p, _, anc = html.unescape(np_.group(2)).partition("#")
                toc.append((posixpath.normpath(posixpath.join(ndir, p)), anc, html.unescape(np_.group(1)).strip()))
    return meta, spine, toc, cover

class Blocks(HTMLParser):
    """XHTML → blocks: ('p', text, rubies[(start, end, reading, per_char_readings|None)]), ('img', path), ('anchor', id)."""
    BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote"}
    def __init__(self, doc_path):
        super().__init__(convert_charrefs=True)
        self.dir = posixpath.dirname(doc_path); self.out = []; self.buf = []; self.rubies = []
        self.in_rt = 0; self.ruby = None; self.skip = 0; self.had_br = False
    def flush(self):
        text = "".join(self.buf)
        if text.strip() or self.had_br:   # <p><br/></p> = an empty line (scene break); whitespace between tags is not
            self.out.append(("p", text, self.rubies))
        self.buf = []; self.rubies = []; self.had_br = False
    def pos(self): return sum(len(s) for s in self.buf)
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("head", "script", "style", "rp"): self.skip += 1; return
        if a.get("id"): self.out.append(("anchor", a["id"]))
        if tag in self.BLOCK: self.flush()
        elif tag == "br": self.had_br = True
        elif tag == "img" or tag == "image":
            src = a.get("src") or a.get("xlink:href") or a.get("href")
            if src: self.flush(); self.out.append(("img", posixpath.normpath(posixpath.join(self.dir, src))))
        elif tag == "ruby": self.ruby = {"start": self.pos(), "parts": [], "rts": [], "cur": ""}
        elif tag == "rt": self.in_rt += 1; self.rt = ""
        elif tag == "rb": pass
    def handle_startendtag(self, tag, attrs): self.handle_starttag(tag, attrs)
    def handle_endtag(self, tag):
        if tag in ("head", "script", "style", "rp"): self.skip = max(0, self.skip - 1); return
        if tag == "rt" and self.in_rt:
            self.in_rt -= 1
            if self.ruby is not None:
                self.ruby["parts"].append(self.ruby["cur"]); self.ruby["rts"].append(self.rt); self.ruby["cur"] = ""
        elif tag == "ruby" and self.ruby is not None:
            r = self.ruby; self.ruby = None
            end = self.pos()
            reading = "".join(r["rts"])
            per = r["parts"] if r["parts"] and all(len(p) == 1 for p in r["parts"]) and "".join(r["parts"]) == "".join(self.buf)[r["start"]:end] else None
            if reading and end > r["start"]:
                self.rubies.append((r["start"], end, reading, r["rts"] if per else None))
        elif tag in self.BLOCK: self.flush()
    def handle_data(self, data):
        if self.skip: return
        if self.in_rt: self.rt += data; return
        data = data.replace("\r", "").replace("\n", "")
        if self.ruby is not None: self.ruby["cur"] += data
        self.buf.append(data)
    def close(self):
        super().close(); self.flush()

def read_blocks(z, path):
    p = Blocks(path)
    p.feed(z.read(path).decode("utf-8", "replace")); p.close()
    return p.out

# ---------------------------------------------------------------- chapters
def chapters_of(z, spine, toc):
    """Splits the spine into chapters at the table-of-contents entries. Returns [(title, blocks)]."""
    order = [p for p, _ in spine]
    docs = {p: read_blocks(z, p) for p in order}
    marks = []   # (spine index, block index, title)
    for path, anc, title in toc:
        if path not in docs: continue
        si = order.index(path); bi = 0
        if anc:
            bi = next((k for k, b in enumerate(docs[path]) if b[0] == "anchor" and b[1] == anc), 0)
        marks.append((si, bi, title))
    marks.sort()
    if not marks: marks = [(0, 0, "本文")]
    out = []
    for k, (si, bi, title) in enumerate(marks):
        end = marks[k + 1][:2] if k + 1 < len(marks) else (len(order), 0)
        blocks = []
        for s in range(si, end[0] + (1 if end[1] else 0)):
            if s >= len(order): break
            bs = docs[order[s]]
            a = bi if s == si else 0
            b = end[1] if s == end[0] else len(bs)
            blocks += bs[a:b]
        out.append((title, blocks))
    # text before the first chapter (a short prologue or epigraph): goes at the start of the first chapter
    pre = []
    for s in range(0, marks[0][0]):
        p, props = spine[s]
        if re.search(r"cover|toc|caution|colophon|fmatter|nav", p, re.I) or "nav" in props: continue
        pre += docs[order[s]]
    if pre and sum(len(b[1]) for b in pre if b[0] == "p") > 30 and out:
        out[0] = (out[0][0], pre + [("p", "", [])] + out[0][1])
    return [(t, b) for t, b in out if not SKIP_TOC.match(t) and sum(len(x[1].strip()) for x in b if x[0] == "p") > 40]

# ---------------------------------------------------------------- sentences
OPEN, CLOSE = "「『（(【〈《", "」』）)】〉》"
def split_sentences(text):
    """[(start, end)] of the sentences in a paragraph. Splits at 。！？ outside quotes; a quote is only
    split inside when it is very long."""
    out, depth, start, i, n = [], 0, 0, 0, len(text)
    qstart = 0
    while i < n:
        c = text[i]
        if c in OPEN:
            if depth == 0: qstart = i
            depth += 1
        elif c in CLOSE: depth = max(0, depth - 1)
        if c in "。！？!?":
            j = i + 1
            while j < n and text[j] in "。！？!?…‥": j += 1
            while j < n and text[j] in CLOSE and depth > 0: depth -= 1; j += 1
            if depth == 0 or (j - qstart > 90 and j - start > 25):
                if text[start:j].strip(): out.append((start, j))
                while j < n and text[j] in " 　": j += 1
                start = j
            i = j; continue
        i += 1
    if text[start:].strip(): out.append((start, n))
    return out

# ---------------------------------------------------------------- ruby → readings
BIG = str.maketrans("ぁぃぅぇぉっゃゅょゎ", "あいうえおつやゆよわ")
def kana_eq(a, b): return a.translate(BIG) == b.translate(BIG)

def collect_names(chapters, tagger, dic):
    """Names written with furigana in the book (梓川咲太 → あずさがわさくた): {written: reading}.
    Only groups the analyser splits into pieces and the dictionary doesn't know. Surname and given name
    are also added on their own when the furigana is given character by character."""
    names = {}
    seen = {}
    for _, blocks in chapters:
        for b in blocks:
            if b[0] != "p": continue
            text = b[1]
            for (s, e, r, per) in b[2]:
                w = text[s:e]
                if len(w) < 2 or not any(process.has_kanji(c) for c in w): continue
                seen.setdefault((w, r, tuple(per) if per else None), 0)
    def small(w, r, per=None):
        # the furigana of many books writes small kana big (しようこ for しょうこ): if the analyser's reading is
        # the same apart from that, use the analyser's (word by word when the furigana is per character)
        ns = [x for x in tagger(w)]
        rd = lambda x: process.kata2hira(x.feature.kana) if x.feature.kana and x.feature.kana != "*" else ""
        tr = "".join(rd(x) for x in ns)
        if tr and kana_eq(tr, r): return tr
        if not per or len(per) != len(w): return r
        out, k = "", 0
        for x in ns:
            pr = "".join(per[k:k + len(x.surface)]); k += len(x.surface)
            out += rd(x) if rd(x) and kana_eq(rd(x), pr) else pr
        return out
    # honorifics written together with a name in the furigana: 桜島先輩 → the name is 桜島
    HON = [("先輩", "せんぱい"), ("先生", "せんせい"), ("さん", "さん"), ("ちゃん", "ちゃん"), ("君", "くん"), ("様", "さま"), ("くん", "くん")]
    for (w, r, per) in list(seen):
        for hw, hr in HON:
            if w.endswith(hw) and r.endswith(hr) and len(w) > len(hw) + 1:
                seen.pop((w, r, per), None)
                seen.setdefault((w[:-len(hw)], r[:-len(hr)], per[:-len(hw)] if per and hw != "君" and hw != "様" else None), 0)
                break
    for (w, r, per) in seen:
        nodes = [x for x in tagger(w)]
        if not nodes: continue
        f0 = nodes[0].feature
        # one word the analyser already knows: only a person's name is fixed everywhere (日本 にっぽん is not)
        if len(nodes) < 2 and not (f0.pos2 == "固有名詞" and f0.pos3 == "人名"): continue
        if dic.lookup(w, r, w): continue
        names.setdefault(w, small(w, r, per))
        if per and f0.pos3 == "人名" and f0.pos4 == "姓" and len(nodes) >= 2:
            k = len(nodes[0].surface)
            if 0 < k < len(w):
                names.setdefault(w[:k], small(w[:k], "".join(per[:k]), per[:k])); names.setdefault(w[k:], small(w[k:], "".join(per[k:]), per[k:]))
    return names

def token_spans(toks, text):
    spans, cur = [], 0
    for t in toks:
        if t["p"] == "sp":
            spans.append(None); continue
        k = text.find(t["s"], cur)
        if k < 0: spans.append(None); continue
        spans.append((k, k + len(t["s"]))); cur = k + len(t["s"])
    return spans

def set_reading(t, r):
    t["r"] = r
    if process.has_kanji(t["s"]):
        t["f"] = [[a, b] if b else [a] for a, b in process.furi_split(t["s"], r)]

def fix_with_ruby(toks, gram, text, rubies, names, vocab):
    """Applies the book's furigana: names become one token with the right reading; a single word with
    furigana gets that reading (only there)."""
    def merge(a, b, w, r):
        nonlocal toks
        for t in toks[a:b + 1]:
            v = vocab.get(t.get("b"))
            if v is not None:
                v["n"] -= 1
                if v["n"] <= 0: del vocab[t["b"]]
        nt = {"s": w, "p": "pn", "b": w}; set_reading(nt, r)
        toks[a:b + 1] = [nt]
        vocab.setdefault(w, {"r": r, "p": "pn", "g": [], "c": False, "n": 0})["n"] += 1
        d = b - a
        for g in gram:
            for k in (1, 2):
                if g[k] > b: g[k] -= d
                elif g[k] > a: g[k] = a
    # 1. names (longest first), wherever the token boundaries match
    for w in sorted(names, key=len, reverse=True):
        start = 0
        while True:
            k = text.find(w, start)
            if k < 0: break
            start = k + len(w)
            spans = token_spans(toks, text)
            a = next((i for i, sp in enumerate(spans) if sp and sp[0] == k), None)
            b = next((i for i, sp in enumerate(spans) if sp and sp[1] == k + len(w)), None)
            if a is None or b is None or b < a: continue
            if a == b:
                t = toks[a]
                if t["p"] in ("n", "pn", "x"):
                    if t.get("r") != names[w]: set_reading(t, names[w])
                    if t["p"] != "pn":
                        v = vocab.get(t.get("b"))
                        if v is not None and not v.get("g"): v["p"] = "pn"; t["p"] = "pn"
                continue
            if all(toks[i]["p"] in ("n", "pn", "x", "pre", "suf", "v", "adj", "adjna") for i in range(a, b + 1)):
                merge(a, b, w, names[w])
    # 2. a word that has furigana right here
    spans = token_spans(toks, text)
    for (s, e, r, _) in rubies:
        i = next((k for k, sp in enumerate(spans) if sp and sp[0] == s and sp[1] == e), None)
        if i is None: continue
        t = toks[i]
        if t.get("r") and not kana_eq(t["r"], r) and t["s"] not in names:
            set_reading(t, r)
    return toks

# ---------------------------------------------------------------- main
def vol_number(path, meta):
    if meta.get("vol"): return meta["vol"]
    m = re.match(r"\s*(\d{1,3})\b", os.path.basename(path))
    if m: return int(m.group(1))
    m = re.search(r"[（(]?(\d{1,3})[)）]?\s*$", meta.get("title", ""))
    return int(m.group(1)) if m else None

def vol_id(title):
    """A short ID made only of capital letters (NV + 6 letters), always the same for the same book."""
    hx = hashlib.md5(title.encode("utf-8")).hexdigest()[:6]
    return "NV" + "".join(chr(ord("A") + int(c, 16)) for c in hx)

def process_volume(path, args, tagger, dic):
    z = zipfile.ZipFile(path)
    meta, spine, toc, cover = epub_files(z)
    title = meta.get("title") or os.path.splitext(os.path.basename(path))[0]
    series = args.serie or meta.get("series") or (os.path.basename(os.path.dirname(os.path.abspath(path))) if args.carpeta_serie else None)
    vn = vol_number(path, meta)
    vid = args.id or vol_id(title)
    safe = lambda s: re.sub(r'[<>:"/\\|?*]', "", s).strip()
    out_dir = args.salida or os.path.join(PROJECT, "paquetes", "novelas", safe(series or title) or vid)
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, safe(f"{vn:02d} {title}" if vn else title)[:120] + ".zip")
    if os.path.exists(dst) and not args.rehacer:
        print(f"  ya existe, se salta: {os.path.basename(dst)}"); return
    chapters = chapters_of(z, spine, toc)
    if not chapters: print("  (no se encontraron capítulos con texto)"); return
    names = collect_names(chapters, tagger, dic)
    print(f"  {len(chapters)} capítulos · {len(names)} nombres con furigana")
    images, eps = {}, []
    t0 = time.time()
    for n, (ctitle, blocks) in enumerate(chapters, 1):
        cid = f"{vid}_{n:02d}"
        vocab, lines, paras = {}, [], []
        blank = False
        for b in blocks:
            if b[0] == "img":
                if b[1].lower().endswith(IMG_EXT) and b[1] in z.namelist():
                    name = posixpath.basename(b[1]); images[name] = b[1]
                    paras.append(["img", name]); blank = False
                continue
            if b[0] != "p": continue
            raw, rubies = b[1], b[2]
            lead = len(raw) - len(raw.lstrip(" 　\t"))
            text = raw.strip(" 　\t")
            rubies = [(s - lead, e - lead, r, per) for (s, e, r, per) in rubies if s >= lead]
            if not text:
                if paras and paras[-1] != ["br"]: blank = True
                continue
            if re.fullmatch(r"[0-9０-９一二三四五六七八九十◆◇■□＊*※・…\s　]+", text) and len(text) <= 6:
                paras.append(["h", text]); blank = False; continue
            if blank and paras and paras[-1][0] not in ("br", "h", "img"): paras.append(["br"])
            blank = False
            a = len(lines)
            for (s, e) in split_sentences(text):
                st = text[s:e]
                lead2 = len(st) - len(st.lstrip(" 　")); st = st.strip(" 　")
                rb = [(rs - s - lead2, re_ - s - lead2, r, per) for (rs, re_, r, per) in rubies if rs >= s + lead2 and re_ <= e]
                if not re.search(r"[\u3040-\u30ff\u4e00-\u9fff\uff10-\uff5a0-9A-Za-z]", st):
                    if lines and len(st) <= 4: lines[-1]["t"] += st; lines[-1]["tk"].append({"s": st, "p": "sym"}); continue
                toks, gram = process.analyze_text(tagger, dic, st, {}, vocab)
                toks = fix_with_ruby(toks, gram, st, rb, names, vocab)
                lines.append({"id": f"{cid}_{len(lines):04d}", "i": len(lines), "t": st, "tk": toks, "ch": process.chunks(toks),
                              "gr": gram, "dq": st[:1] in "「『", "pa": len(paras)})
            if len(lines) > a: paras.append([a, len(lines) - 1])
        for l in lines:   # re-group after the ruby merges changed token positions
            l["ch"] = process.chunks(l["tk"])
        if not lines: continue
        process.assign_levels(lines, vocab)
        eps.append({"v": 1, "type": "novel", "ep": cid, "book": title, "vol": vid, "vn": vn, "series": series, "author": meta.get("creator"),
                    "chn": n, "title": ctitle, "tlang": None, "paras": paras, "lines": lines, "vocab": vocab,
                    "grammar": process.grammar_dict(lines), "chars": sum(len(l["t"]) for l in lines)})
        print(f"\r  [{n:02d}] {ctitle[:30]}: {len(lines)} frases ({int(time.time() - t0)} s)" + " " * 10)
    # Yomitan dictionaries: once for the whole volume, then the short definitions go back to each chapter
    work = os.path.join(out_dir, "_trabajo", vid); os.makedirs(work, exist_ok=True)
    union = {}
    for e in eps:
        for k, v in e["vocab"].items():
            if k not in union: union[k] = {"r": v["r"], "p": v["p"]}
    from yomi import enrich
    enrich(union, work)
    for e in eps:
        for k, v in e["vocab"].items():
            u = union.get(k, {})
            for f in ("ja", "km", "a", "aa"):
                if f in u: v[f] = u[f]
    cover_name = None
    if cover and cover in z.namelist():
        cover_name = "cover" + os.path.splitext(cover)[1].lower(); images[cover_name] = cover
    for e in eps: e["cover"] = cover_name
    tmp = dst + ".part"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zo:
        for e in eps:
            zo.writestr(f"novel/{e['ep']}.json", json.dumps(e, ensure_ascii=False, separators=(",", ":")))
        if os.path.exists(os.path.join(work, "dict.json")): zo.write(os.path.join(work, "dict.json"), "dict.json")
        for name, src in images.items():
            zo.writestr(f"img/{vid}/{name}", z.read(src))
    os.replace(tmp, dst); shutil.rmtree(work, ignore_errors=True)
    print(f"  listo: {os.path.basename(dst)} — {len(eps)} capítulos, {sum(len(e['lines']) for e in eps)} frases, "
          f"{len(images)} imágenes, {os.path.getsize(dst) / 2**20:.1f} MB")

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("ruta", help="un .epub o una carpeta con varios .epub")
    ap.add_argument("--salida", default=None, help="carpeta donde guardar los .zip")
    ap.add_argument("--serie", default=None, help="nombre de la serie (por defecto, el del epub o el de la carpeta)")
    ap.add_argument("--id", default=None, help="identificador del volumen (solo con un .epub)")
    ap.add_argument("--solo", nargs="*", type=int, help="solo estos números de volumen")
    ap.add_argument("--rehacer", action="store_true", help="vuelve a crear los .zip que ya existen")
    a = ap.parse_args(argv)
    if os.path.isdir(a.ruta):
        files = sorted(os.path.join(a.ruta, f) for f in os.listdir(a.ruta) if f.lower().endswith(".epub"))
        a.carpeta_serie = True
    else:
        files = [a.ruta]; a.carpeta_serie = True
    if not files: raise SystemExit("No hay archivos .epub ahí.")
    import fugashi
    tagger = fugashi.Tagger(); dic = process.Dict(process.DB)
    for f in files:
        try:
            zf = zipfile.ZipFile(f)
            if has_drm(zf):
                print(f"\n{os.path.basename(f)}\n  Tiene DRM (el texto está cifrado) y no se puede leer. Usa un .epub sin DRM."); continue
            meta = epub_files(zf)[0]
        except Exception as e:
            print(f"\n{os.path.basename(f)}\n  No se puede abrir como .epub: {e}"); continue
        vn = vol_number(f, meta)
        if a.solo and vn not in a.solo: continue
        print(f"\n{os.path.basename(f)}")
        t0 = time.time()
        try:
            process_volume(f, a, tagger, dic)
        except Exception as e:
            import traceback; traceback.print_exc()
            print(f"  ERROR: {e}")
        print(f"  ({int(time.time() - t0)} s)")
    print("\nTerminado. Copia los .zip al móvil e impórtalos en la sección ラノベ de la app.")

if __name__ == "__main__":
    main()
