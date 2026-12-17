#!/usr/bin/env python3
"""Rank top Taiwanese Mandarin podcasts by how hard they are for HSK learners.

Stages (each caches its output under work/, so you can re-run any one):
  charts      Apple Podcasts Taiwan top chart -> RSS feed URLs, educational shows removed
  fetch       latest episodes -> a speech sample of each as 16 kHz mono WAV
  transcribe  faster-whisper -> timestamped transcript per sample
  score       jieba + HSK lists -> vocabulary coverage, speech rate, difficulty level
  report      results.csv + report.html

  python pipeline.py all --top 50
"""
import argparse, csv, html, json, re, subprocess, sys, time, urllib.parse, urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
HSK_FILE = ROOT / "data" / "hsk_complete.json"

# Shows matching these are language lessons or children's stories, not native conversation.
# (Apple's general "Education" genre in Taiwan is mostly adult talk shows, so it is kept.)
EDU_GENRES = {"Language Learning", "Kids & Family", "Stories for Kids", "Education for Kids",
              "語言學習", "兒童與家庭", "兒童故事", "兒童教育"}
EDU_WORDS = re.compile(
    r"學英文|學英語|英文|英語|English|學日文|日語|韓文|學中文|華語教學|中文課|Learn Chinese|"
    r"Chinese Lessons?|HSK|單字|口說|聽力|教室|說故事|睡前故事|講給孩子|繪本|學台語",
    re.I)


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "podcast-level-study/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def slug(s):
    return re.sub(r"[^\w]+", "_", s, flags=re.U).strip("_")[:60] or "podcast"


# ---------------------------------------------------------------- charts
def cmd_charts(a):
    # Apple's top-podcasts chart for the storefront (max 200 entries).
    chart = http_json(f"https://itunes.apple.com/{a.country}/rss/toppodcasts/limit={min(a.top_fetch, 200)}/json")
    items = [{"id": e["id"]["attributes"]["im:id"], "name": e["im:name"]["label"],
              "artist": e.get("im:artist", {}).get("label", ""), "url": e["id"]["label"].split("?")[0],
              "genre": e["category"]["attributes"]["label"]} for e in chart["feed"]["entry"]]
    meta = {}
    for i in range(0, len(items), 100):
        ids = ",".join(it["id"] for it in items[i:i + 100])
        for x in http_json(f"https://itunes.apple.com/lookup?id={ids}&country={a.country}").get("results", []):
            meta[str(x.get("collectionId"))] = x
    shows, skipped = [], []
    for rank, it in enumerate(items, 1):
        m = meta.get(it["id"], {})
        genres = [it["genre"]] + [g for g in m.get("genres", []) if g not in (it["genre"], "Podcasts", "Podcast")]
        row = {"rank": rank, "id": it["id"], "name": it["name"], "artist": it["artist"],
               "genres": genres, "feed": m.get("feedUrl"), "url": it["url"]}
        if set(genres) & EDU_GENRES:
            row["skip"] = "genre: " + ", ".join(sorted(set(genres) & EDU_GENRES))
        elif EDU_WORDS.search(it["name"]) or EDU_WORDS.search(it["artist"]):
            row["skip"] = "title looks like a lesson or kids' show"
        elif not HAN.search(it["name"] + it["artist"]):
            row["skip"] = "no Chinese in title (likely not a Mandarin show)"
        elif not row["feed"]:
            row["skip"] = "no public RSS feed"
        (skipped if "skip" in row else shows).append(row)
    shows = shows[:a.top]
    WORK.mkdir(exist_ok=True)
    json.dump({"shows": shows, "skipped": skipped}, open(WORK / "shows.json", "w"), ensure_ascii=False, indent=1)
    print(f"{len(shows)} conversational shows kept, {len(skipped)} skipped -> work/shows.json")
    for s in skipped:
        print(f"  skip #{s['rank']} {s['name']}: {s['skip']}")


# ---------------------------------------------------------------- fetch
def load_shows():
    return json.load(open(WORK / "shows.json"))["shows"]


def ffprobe_ok(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip()) > 30
    except ValueError:
        return False


def download(url, dest, max_bytes=None):
    cmd = ["curl", "-sSL", "--fail", "-A", "Mozilla/5.0 podcast-level-study", "-o", str(dest), "--max-time", "600"]
    if max_bytes:
        cmd += ["-r", f"0-{max_bytes}"]
    subprocess.run(cmd + [url], check=True)


def cmd_fetch(a):
    import feedparser
    for s in load_shows():
        d = WORK / "audio" / f"{s['rank']:03d}_{slug(s['name'])}"
        d.mkdir(parents=True, exist_ok=True)
        try:
            raw = subprocess.run(["curl", "-sSL", "--fail", "--max-time", "60", "-A", "Mozilla/5.0", s["feed"]],
                                 capture_output=True, check=True).stdout
        except subprocess.CalledProcessError as e:
            print(f"! #{s['rank']} {s['name']}: feed failed ({e.returncode}) {urllib.parse.urlsplit(s['feed']).hostname}")
            continue
        feed = feedparser.parse(raw)
        eps = [e for e in feed.entries if any(l.get("type", "").startswith("audio") or l.get("rel") == "enclosure"
                                               for l in e.get("links", []))]
        # skip trailers/very short bonus episodes where the feed says so
        eps = [e for e in eps if e.get("itunes_episodetype", "full") == "full"] or eps
        done = fails = 0
        for i, e in enumerate(eps):
            if done >= a.episodes or fails >= 3:
                break
            enc = next(l["href"] for l in e.links if l.get("type", "").startswith("audio") or l.get("rel") == "enclosure")
            wav = d / f"ep{i}.wav"
            meta = d / f"ep{i}.json"
            if wav.exists():
                done += 1
                continue
            tmp = d / f"ep{i}.src"
            try:
                # Ask for only the first part of the file: an intro skip plus the sample at ~192 kbit/s.
                need = int((a.skip + a.minutes * 60 + 60) * 192_000 / 8)
                download(enc, tmp, need)
                if not ffprobe_ok(tmp):  # e.g. m4a with its index at the end: needs the whole file
                    download(enc, tmp)
                subprocess.run(["ffmpeg", "-v", "fatal", "-y", "-ss", str(a.skip), "-i", str(tmp), "-t", str(a.minutes * 60),
                                "-ac", "1", "-ar", "16000", str(wav)], check=True)
            except subprocess.CalledProcessError:
                print(f"! #{s['rank']} {s['name']} ep{i}: audio failed from {urllib.parse.urlsplit(enc).hostname}")
                fails += 1
                continue
            finally:
                tmp.unlink(missing_ok=True)
            json.dump({"title": e.get("title"), "published": e.get("published"), "audio": enc},
                      open(meta, "w"), ensure_ascii=False)
            done += 1
        print(f"#{s['rank']} {s['name']}: {done} sample(s)")


# ---------------------------------------------------------------- feeds
CONTACT = r"合作|信箱|邀約|聯絡|聯繫|投稿|抖內|贊助|訂閱|追蹤|搜尋|收聽|平台|網站|鏈接|連結|索引|粉絲專頁|經紀|統編|電話|Tel|Mail|LINE|Phone|" \
          r"Inst\w*|IG|Facebook|FB|YouTube|YT|Spotify|Apple|KKBOX|Telegram|TikTok|Discord|Hosting|Powered by|Firstory|SoundOn"
CONTACT_RE = re.compile(CONTACT, re.I)


def clean_feed_text(t, limit=160):
    """A feed's description, minus links, contact details, hosting credits and social-media plugs."""
    import html as h
    t = re.sub(r"<[^>]+>", " ", h.unescape(t or "")).replace("\u2800", " ")
    t = re.sub(r"https?://\S+|\S*@\S+|\+?886[\d-]{8,}|\b0\d[\d-]{7,}\b", " ", t)  # links, emails, handles, phones
    t = re.sub(rf"(?:{CONTACT})[^｜|:：\n]{{0,12}}[｜|:：]\s*[\w.\-]+", " ", t, flags=re.I)  # "IG｜handle", "統編：123"
    # Split into sentences and fragments; drop only the ones that are about contact or platforms.
    parts = re.split(r"\s{2,}|[|｜\n]|(?<=[。！？!?])|\s(?=[#◆🔎📣✉️📧🌐➡🔗♦])", t)
    keep = []
    for p in parts:
        p = p.strip(" -—–·•▫️◆⧉≡🔎📣🎙️✉️📧🌐📝📙🔔➡➠👉🔗♦︎*（(")
        if p and not CONTACT_RE.search(p) and not p.startswith("#") and re.search(r"[\u4e00-\u9fffA-Za-z]", p):
            keep.append(p)
    out = re.sub(r"\s+", " ", " ".join(keep)).strip()
    out = re.sub(r"\s+([。！？，、])", r"\1", out)
    out = re.sub(r"([。！？；])\s+(?=[\u4e00-\u9fff【《「])", r"\1", out).rstrip(" 或")  # undo split spacing
    return out if len(out) <= limit else out[:limit].rstrip("，、 ") + "…"


def cmd_feeds(a):
    import feedparser
    out = {}
    for s in load_shows():
        raw = subprocess.run(["curl", "-sSL", "--max-time", "60", "-A", "Mozilla/5.0", s["feed"]], capture_output=True).stdout
        f = feedparser.parse(raw).feed
        out[str(s["rank"])] = clean_feed_text(f.get("summary") or f.get("subtitle") or "")
    # Hand-picked verbatim excerpts where cleaning left fragments or dropped the description.
    opath = ROOT / "data" / "feed_overrides.json"
    if opath.exists():
        out.update({k: v for k, v in json.load(open(opath)).items() if k in out})
    json.dump(out, open(WORK / "feeds.json", "w"), ensure_ascii=False, indent=1)
    print(f"{len(out)} feed descriptions -> work/feeds.json")


# ---------------------------------------------------------------- transcribe
def read_wav(path):
    """16 kHz mono 16-bit WAV -> float32 array (avoids faster-whisper's PyAV decoder)."""
    import wave, numpy as np
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def cmd_transcribe(a):
    from faster_whisper import WhisperModel
    model = WhisperModel(a.model, device="auto", compute_type="int8")
    for wav in sorted((WORK / "audio").glob("*/ep*.wav")):
        out = wav.with_suffix(".transcript.json")
        if out.exists():
            continue
        t0 = time.time()
        # No initial prompt: Whisper copied a prompt into silent or music stretches ("請用繁體中文" x24).
        # Not conditioning each 30 s window on the last stops repetition loops from carrying over.
        segs, info = model.transcribe(read_wav(wav), language="zh", vad_filter=True, beam_size=a.beam, condition_on_previous_text=False)
        segs = [{"start": s.start, "end": s.end, "text": s.text, "logprob": s.avg_logprob} for s in segs]
        json.dump({"language_prob": info.language_probability, "segments": segs},
                  open(out, "w"), ensure_ascii=False)
        print(f"{wav.parent.name}/{wav.name}: {len(segs)} segments in {time.time() - t0:.0f}s")


# ---------------------------------------------------------------- score
HAN = re.compile(r"[\u3400-\u9fff]")
LEVELS = {"newest": ["1", "2", "3", "4", "5", "6", "7-9"],  # HSK 3.0, 2025 revised word lists
          "new": ["1", "2", "3", "4", "5", "6", "7-9"],     # HSK 3.0, 2021 lists
          "old": ["1", "2", "3", "4", "5", "6"]}            # HSK 2.0
SKIP_POS = {"nr", "nrfg", "nrt", "ns", "nt", "nz", "m", "x", "eng",  # names, places, orgs, numbers
            "y", "e", "o"}  # particles and interjections: 喔 欸 啦 哎哟
PROMPT_ECHO = re.compile(r"以下是台灣的中文\s*Podcast\s*節目|請用繁體中文|繁體中文")


# Taiwanese places jieba doesn't know as names; without this they'd count as "hard words".
TW_PLACES = ("台湾 台北 新北 桃园 台中 台南 高雄 基隆 新竹 苗栗 彰化 南投 云林 嘉义 屏东 宜兰 花莲 台东 "
             "澎湖 金门 马祖 垦丁 淡水 九份 板桥 信义 西门町 士林 北投 阿里山 日月潭 太鲁阁").split()


FALLBACK = {"newest": ["newest", "new", "old"], "new": ["new", "old"], "old": ["old"]}


def load_hsk(scheme):
    """word -> HSK level. Words the scheme's list lacks (this data's 2025 list omits 没, 妈, 有时候 …)
    take their level from the older lists."""
    import jieba
    for w in TW_PLACES:
        jieba.add_word(w, tag="ns")
    top = len(LEVELS[scheme])
    lv = {}
    data = json.load(open(HSK_FILE))
    for sch in FALLBACK[scheme]:
        found = {}
        for w in data:
            ls = [int(l.split("-")[1]) for l in w["level"] if l.startswith(sch + "-")]
            if ls:  # a word can appear once per reading: keep its lowest level
                found[w["simplified"]] = min(min(ls), top, found.get(w["simplified"], 99))
        for k, v in found.items():
            lv.setdefault(k, v)
    # A character outside the lists gets the level of the easiest listed word containing it.
    chars = {}
    for k, v in lv.items():
        for c in k:
            chars[c] = min(v, chars.get(c, 99))
    return lv, chars


def word_level(w, hsk, chars):
    """HSK level of a word; for an unlisted compound, the hardest of its listed parts, else None."""
    if w in hsk:
        return hsk[w]
    if w + "儿" in hsk:
        return hsk[w + "儿"]
    if len(w) == 1:  # usually a fragment jieba split off an unknown word
        return chars.get(w)
    i, best = 0, 0
    while i < len(w):  # greedy longest-match cover of the word with HSK entries
        for j in range(len(w), i, -1):
            if w[i:j] in hsk:
                best = max(best, hsk[w[i:j]]); i = j; break
        else:
            return None
    return best


def score_text(text, duration_s, hsk, chars, nlevels):
    import jieba.posseg as pseg
    import opencc
    # tw2sp: Taiwan Traditional -> mainland Simplified, incl. vocabulary (軟體 -> 软件), to match the HSK lists
    simp = opencc.OpenCC("tw2sp").convert(PROMPT_ECHO.sub("", text))
    tokens, beyond = [], Counter()
    skipped = 0
    for p in pseg.cut(simp):
        w = p.word
        if not HAN.search(w):
            continue
        if p.flag in SKIP_POS and w not in hsk:
            skipped += 1
            continue
        lv = word_level(w, hsk, chars)
        lv = lv if lv is not None else nlevels + 1  # nlevels+1 = beyond HSK
        tokens.append(lv)
        if lv > nlevels:
            beyond[w] += 1
    n = len(tokens) or 1
    cum = [sum(1 for t in tokens if t <= L) / n for L in range(1, nlevels + 2)]

    def level_for(target):  # interpolated level where coverage first reaches target
        prev = 0.0
        for L, c in enumerate(cum, 1):
            if c >= target:
                return round(L - 1 + (target - prev) / max(c - prev, 1e-9), 2)
            prev = c
        return float(nlevels + 1)

    chars = len(HAN.findall(text))
    return {"tokens": len(tokens), "names_numbers_skipped": skipped, "coverage": [round(c, 4) for c in cum],
            "level95": level_for(0.95), "level98": level_for(0.98),
            "chars_per_min": round(chars / (duration_s / 60), 1) if duration_s else None,
            "beyond_hsk": beyond.most_common(15)}


def cmd_score(a):
    hsk, chars = load_hsk(a.scheme)
    nlevels = len(LEVELS[a.scheme])
    shows = {f"{s['rank']:03d}_{slug(s['name'])}": s for s in load_shows()}
    results = []
    for d in sorted((WORK / "audio").glob("*")):
        trs = sorted(d.glob("ep*.transcript.json"))
        if not trs or d.name not in shows:
            continue
        text, dur, lp, eps = "", 0.0, [], []
        for t in trs:
            j = json.load(open(t))
            text += "\n".join(s["text"] for s in j["segments"]) + "\n"
            dur += sum(s["end"] - s["start"] for s in j["segments"])
            lp += [s["logprob"] for s in j["segments"]]
            m = t.with_name(t.name.replace(".transcript.json", ".json"))
            if m.exists():
                eps.append(json.load(open(m)).get("title"))
        han_ratio = len(HAN.findall(text)) / max(len(re.sub(r"\s", "", text)), 1)
        r = score_text(text, dur, hsk, chars, nlevels)
        s = shows[d.name]
        r.update(rank=s["rank"], name=s["name"], artist=s["artist"], genres=s["genres"], url=s["url"],
                 episodes=eps, speech_minutes=round(dur / 60, 1),
                 asr_confidence=round(sum(lp) / max(len(lp), 1), 2), han_ratio=round(han_ratio, 2))
        # Flags: probably not Mandarin (English, Taiwanese Hokkien) or the transcript is unreliable.
        r["flags"] = [f for f, bad in [("mostly non-Chinese text", han_ratio < 0.6),
                                       ("low ASR confidence (Taiwanese/Hakka or noisy?)", r["asr_confidence"] < -0.8),
                                       ("very little speech", dur < 120)] if bad]
        results.append(r)
    results.sort(key=lambda r: (bool(r["flags"]), r["level95"], r["level98"], r["chars_per_min"] or 0))
    json.dump({"scheme": a.scheme, "levels": LEVELS[a.scheme], "results": results},
              open(WORK / "scores.json", "w"), ensure_ascii=False, indent=1)
    print(f"scored {len(results)} shows -> work/scores.json")


# ---------------------------------------------------------------- report
def band(level95, levels):
    n = len(levels)
    if level95 > n:
        return f"Beyond HSK {levels[-1]}"
    return f"HSK {levels[min(int(-(-level95 // 1)), n) - 1]}"


def speed_label(cpm):
    if cpm is None:
        return ""
    return "slow" if cpm < 200 else "moderate" if cpm < 260 else "fast" if cpm < 320 else "very fast"


def cmd_report(a):
    S = json.load(open(WORK / "scores.json"))
    levels, res = S["levels"], S["results"]
    nl = len(levels)
    with open(ROOT / "results.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["chart_rank", "podcast", "host", "suggested_level", "level_95pct", "level_98pct",
                    "chars_per_min", "speed", "pct_beyond_hsk", "tokens", "flags", "top_beyond_hsk_words", "apple_url"])
        for r in res:
            w.writerow([r["rank"], r["name"], r["artist"], band(r["level95"], levels), r["level95"], r["level98"],
                        r["chars_per_min"], speed_label(r["chars_per_min"]), round(100 * (1 - r["coverage"][-2]), 1),
                        r["tokens"], "; ".join(r["flags"]), " ".join(w_ for w_, _ in r["beyond_hsk"][:10]), r["url"]])
    E = html.escape
    dpath = ROOT / "data" / "descriptions.json"  # hand-written from the sampled transcripts
    desc = json.load(open(dpath)) if dpath.exists() else {}
    fpath = WORK / "feeds.json"  # the show's own description, from its RSS feed
    feeds = json.load(open(fpath)) if fpath.exists() else {}
    bands = [f"HSK {l}" for l in levels] + [f"Beyond HSK {levels[-1]}"]
    groups = {b: [r for r in res if band(r["level95"], levels) == b] for b in bands}
    used = [b for b in bands if groups[b]]
    hard = sum(len(groups[b]) for b in bands[nl - 2:])
    easiest = min(res, key=lambda r: r["level95"])
    title = (f"{hard} of Taiwan's top {len(res)} podcasts need HSK {levels[-2]} or above. "
             f"{easiest['name']} is the gentlest way in.")
    ladder = "".join(
        f'<div class=rung><h3>{E(b)}<span>{len(groups[b])} show{"s" * (len(groups[b]) != 1)}</span></h3>'
        + "".join(f'<a class="chip s{min(int(r["level95"]), nl)}" href="#p{r["rank"]}">{E(r["name"])}</a>' for r in groups[b])
        + "</div>" for b in used)
    tpath = ROOT / "data" / "feed_translations.json"  # {rank: {"zh": feed text, "en": translation}}
    trans = json.load(open(tpath)) if tpath.exists() else {}

    def feed_html(rank):
        zh = feeds.get(rank, "")
        if not zh:
            return ""
        t = trans.get(rank, {})
        if t.get("zh") != zh:  # feed changed since it was translated: show the Chinese only
            return f'<div class=f><span>Show\'s own description</span><p lang=zh-Hant>{E(zh)}</p></div>'
        return (f'<div class=f><span>Show\'s own description, translated</span><p>{E(t["en"])}</p>'
                f'<details><summary>Original Chinese</summary><p lang=zh-Hant>{E(zh)}</p></details></div>')

    rows = []
    for r in res:
        cov, prev, segs = r["coverage"], 0, []
        for i, c in enumerate(cov):
            lab = "beyond HSK" if i == nl else "HSK " + levels[i]
            segs.append(f'<i class=l{i} style="width:{100 * (c - prev):.1f}%" title="{lab}: {100 * (c - prev):.1f}%"></i>')
            prev = c
        words = "、".join(E(w_) for w_, _ in r["beyond_hsk"][:8])
        flags = "".join(f'<div class=flag>{E(f)}</div>' for f in r["flags"])
        rows.append(f"""<tr id=p{r['rank']}><td>{r['rank']}</td>
<td><a href="{E(r['url'] or '#')}">{E(r['name'])}</a><div class=sub>{E(r['artist'])} · {E(r['genres'][0] if r['genres'] else '')}</div><p class=d>{E(desc.get(str(r['rank']), ''))}</p>{feed_html(str(r['rank']))}{flags}</td>
<td><b>{band(r['level95'], levels)}</b><div class=sub>95%: {r['level95']} · 98%: {r['level98']}</div></td>
<td>{r['chars_per_min'] or ''}<div class=sub>{speed_label(r['chars_per_min'])}</div></td>
<td><div class=bar>{''.join(segs)}</div></td><td class=w>{words}</td></tr>""")
    legend = "".join(f'<span><i class=l{i}></i>HSK {l}</span>' for i, l in enumerate(levels)) + \
             f'<span><i class=l{nl}></i>Beyond HSK</span>'
    page = f"""<!DOCTYPE html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Taiwan podcasts by HSK level</title>
<meta name="claude:search" content="A ranking of Taiwan's top Apple Podcasts shows by how hard their native Mandarin conversation is for learners, measured against HSK word lists. Shows are grouped on a ladder by suggested HSK level, with a table of vocabulary coverage bars, speaking speed and each show's most frequent words beyond HSK. A listening-difficulty guide for Chinese learners.">
<link rel=preconnect href=https://fonts.googleapis.com><link href="https://fonts.googleapis.com/css2?family=Inter+Tight:wght@600;700&family=Inter:wght@400;600&family=Noto+Sans+TC:wght@400;600&display=swap" rel=stylesheet>
<style>
:root{{color-scheme:light dark;--bg:light-dark(#d5dbe0,#16191c);--panel:light-dark(#fff,#1f2327);--ink:light-dark(#0b0c0d,#eef1f3);--mute:light-dark(#4f5862,#a4adb6);--line:light-dark(#c3cad1,#2e343a);--red:#e8251a}}
:root[data-theme=light]{{color-scheme:light}}:root[data-theme=dark]{{color-scheme:dark}}
*{{box-sizing:border-box;min-width:0}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,"Noto Sans TC",system-ui,sans-serif;overflow-x:clip}}
main{{max-width:1240px;margin:auto;padding:28px 16px 60px}}
h1,h2,h3{{font-family:"Inter Tight","Noto Sans TC",sans-serif;font-weight:700}}
h1{{font-size:clamp(30px,4.6vw,48px);line-height:1.08;margin:0 0 14px;max-width:24ch}}
h2{{font-size:24px;margin:44px 0 6px}}
.lead{{max-width:70ch;color:var(--mute);margin:0 0 26px}}
.ladder{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,210px),1fr));gap:2px;background:var(--line);border:2px solid var(--ink)}}
.rung{{background:var(--panel);padding:14px 14px 18px}}
.rung h3{{margin:0 0 10px;font-size:22px;display:flex;justify-content:space-between;align-items:baseline;gap:8px}}
.rung h3 span{{font:600 13px Inter,sans-serif;color:var(--mute)}}
.chip{{display:block;padding:6px 10px;margin:4px 0;color:#0b0c0d;text-decoration:none;font-size:15px;border-radius:2px}}
.chip:hover,.chip:focus-visible{{outline:2px solid var(--ink)}}
.s4{{background:#fee08b}}.s5{{background:#fdae61}}.s6{{background:#f8845f}}.s7{{background:#e8251a;color:#fff}}.s3,.s2,.s1{{background:#a6d96a}}
.legend{{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:13px;color:var(--mute);margin:10px 0}}
.legend i{{display:inline-block;width:12px;height:12px;vertical-align:-1px;margin-right:5px}}
.scroll{{overflow-x:auto;background:var(--panel);border:2px solid var(--ink)}}
table{{border-collapse:collapse;width:100%;min-width:860px}}
th,td{{padding:10px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}}
th{{font-size:13px;color:var(--mute);font-weight:600}}
td:first-child,td:nth-child(4){{font-variant-numeric:tabular-nums}}
tr:target{{background:light-dark(#fff3d6,#3a2f12)}}
a{{color:inherit}}.sub{{color:var(--mute);font-size:13px}}.w{{font-size:14px;max-width:240px}}
.flag{{color:var(--red);font-size:13px}}
.d{{margin:6px 0 0;font-size:14px;line-height:1.45;max-width:46ch}}
.f{{margin:8px 0 0;padding-left:10px;border-left:3px solid var(--line);font-size:14px;line-height:1.5;color:var(--mute);max-width:46ch}}
.f span{{display:block;font-size:12px;font-weight:600}}.f p{{margin:2px 0 0}}
.f summary{{cursor:pointer;font-size:13px;margin-top:4px;padding:6px 0;min-height:32px}}.f summary:focus-visible{{outline:2px solid var(--ink)}}
.bar{{display:flex;height:16px;width:240px;background:var(--line)}}.bar i{{display:block}}
.l0{{background:#1a9850}}.l1{{background:#66bd63}}.l2{{background:#a6d96a}}.l3{{background:#fee08b}}.l4{{background:#fdae61}}
.l5{{background:#f46d43}}.l6{{background:#d73027}}.l7{{background:#67000d}}
.notes{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));gap:18px 36px;max-width:1100px}}
.notes p{{margin:0}}.notes b{{display:block}}
</style></head><body><main>
<h1>{E(title)}</h1>
<p class=lead>Two 6-minute samples from each show's latest episodes were transcribed and matched word by word to the 2025 HSK lists. A show's level is the one whose vocabulary covers 95% of the words you hear. Language-teaching and children's shows are left out, so this is native conversation.</p>
<div class=ladder>{ladder}</div>
<h2>Every show, easiest first</h2>
<p class=lead>Each English description sums up what was said in the two sampled episodes, so it reflects those episodes rather than the whole show. Below it, in grey, is the show's own description from its podcast feed, translated into English, with the original Chinese one click away. Contact details and links are removed. The bar shows the share of words at each HSK level. The hard-word list is ready-made vocabulary to study before listening. Click a name on the ladder to jump to its row.</p>
<div class=legend>{legend}</div>
<div class=scroll><table><tr><th>Chart #</th><th>Podcast</th><th>Suggested level</th><th>Chars/min</th><th>Words by HSK level</th><th>Most frequent words beyond HSK</th></tr>
{''.join(rows)}</table></div>
<h2>How to read it</h2>
<div class=notes>
<p><b>95% vs 98%</b>At 95% coverage you follow the gist; about 98% is where listening feels comfortable. Both are shown.</p>
<p><b>Speed</b>Characters per minute of speech: under 200 is relaxed, over 300 is rapid. A show can use easy words and still be fast.</p>
<p><b>Taiwan words</b>Taiwan terms are mapped to their mainland HSK equivalents (軟體 → 软件) before matching. Words with no equivalent, such as 酸民 or 夯, count as beyond HSK.</p>
<p><b>Limits</b>Transcripts are automatic and contain some mishearings (挥达 for 辉达), which add a few false "hard words". A few minutes per show is a sample, not the whole show; host-read ads are included.</p>
</div>
</main></body></html>"""
    (ROOT / "report.html").write_text(page)
    print("wrote results.csv and report.html")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stage", choices=["charts", "fetch", "feeds", "transcribe", "score", "report", "all"])
    p.add_argument("--country", default="tw")
    p.add_argument("--top", type=int, default=50, help="conversational shows to keep")
    p.add_argument("--top-fetch", type=int, default=100, help="chart entries to read before filtering")
    p.add_argument("--episodes", type=int, default=2, help="latest episodes sampled per show")
    p.add_argument("--minutes", type=float, default=6, help="sample length per episode")
    p.add_argument("--skip", type=int, default=120, help="seconds skipped at the start (intro, ads)")
    p.add_argument("--model", default="small", help="faster-whisper model: base, small, medium, large-v3")
    p.add_argument("--beam", type=int, default=1, help="Whisper beam size: 1 is fastest, 5 slightly more accurate")
    p.add_argument("--scheme", choices=list(LEVELS), default="newest",
                   help="newest: HSK 3.0 2025 lists; new: HSK 3.0 2021 lists; old: HSK 2.0")
    a = p.parse_args()
    stages = ["charts", "fetch", "feeds", "transcribe", "score", "report"] if a.stage == "all" else [a.stage]
    for s in stages:
        globals()["cmd_" + s](a)


if __name__ == "__main__":
    main()
