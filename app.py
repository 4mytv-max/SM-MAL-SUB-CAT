#!/usr/bin/env python3
"""
SM MAL MERGED by Nandu10 — single service.

Catalog + meta at root, Malayalam subtitles under /sub.

Routes:
  /manifest.json                 -> SM MAL CATALOG v2 (catalog + meta)
  /catalog/<type>/<id>.json
  /meta/<type>/<id>.json
  /sub/manifest.json             -> SM MAL SUB (subtitles)
  /sub/subtitles/<type>/<id>.json
  /sub/srt/<src>/<key>.srt
  /subtitles/<type>/<id>.json    (legacy root subtitle routes, kept)
  /srt/<src>/<key>.srt
  /debug/msone/<rid>
"""
import html
import io
import json
import math
import random
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from collections import Counter

from flask import Flask, jsonify, request, Response

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL_OK = True
except Exception:
    _PIL_OK = False

app = Flask(__name__)

@app.after_request
def add_cors_headers(response):
    # Browser-based clients (Stremio Web, dx.bi) require CORS; native apps ignore it.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

# Secret URL prefix (user 2026-10-12): old public URL disabled
# New URL: https://sm-mal-sub-cat-pyx0.onrender.com/00/manifest.json
SECRET_PREFIX = "/00"

class SecretPrefixMiddleware:
    """WSGI middleware: strips /00 prefix, blocks non-prefixed paths."""
    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == SECRET_PREFIX:
            environ["PATH_INFO"] = "/"
        elif path.startswith(SECRET_PREFIX + "/"):
            environ["PATH_INFO"] = path[len(SECRET_PREFIX):] or "/"
        elif path == "/" or path.startswith("/static/"):
            pass  # Allow root and static
        else:
            # Block old public URLs
            start_response("404 Not Found", [("Content-Type", "text/plain")])
            return [b"Not found"]
        return self.app(environ, start_response)

app.wsgi_app = SecretPrefixMiddleware(app.wsgi_app)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

POSTER = "https://image.tmdb.org/t/p/w500"
BG = "https://image.tmdb.org/t/p/w780"


def _img(base, path):
    """Compose an image URL: TMDB paths get the CDN prefix, but a stored
    full http(s) URL passes through untouched. Prefixing a full URL yields
    'https://image.tmdb.org/t/p/w500https://...' which loads nothing
    (blank posters, e.g. Msone New Releases 2026-10-23)."""
    if not path:
        return None
    return path if path.startswith("http") else f"{base}{path}"

UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36")

# Official Msone subtitle addon (bypasses Cloudflare via download-manager URLs)
MSONE_OFFICIAL_API = "https://addon.malayalamsubtitles.org"

# TMDB API for IMDb -> title lookup (live subtitle search).
# Set TMDB_API_KEY in Render env vars. Live-fetch is skipped if unset.
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")

# OMDb API as fallback when TMDB fails (free 1000/day at omdbapi.com)
OMDB_API_KEY = os.environ.get("OMDB_API_KEY", "")

# Live-fetch endpoints
MM_WP_API = "https://moviemirrorsubtitles.com/wp-json/wp/v2"
GOAT_HOME = "https://malayalamsubtitles.in/"
LIVE_URL_TTL = 7 * 24 * 3600   # found live SRT URLs rarely change

TMDB_GENRES = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime",
    99: "Documentary", 18: "Drama", 10751: "Family", 14: "Fantasy",
    36: "History", 27: "Horror", 10402: "Music", 9648: "Mystery",
    10749: "Romance", 878: "Science Fiction", 10770: "TV Movie",
    53: "Thriller", 10752: "War", 37: "Western", 10759: "Action & Adventure",
    10762: "Kids", 10763: "News", 10764: "Reality", 10765: "Sci-Fi & Fantasy",
    10766: "Soap", 10767: "Talk", 10768: "War & Politics",
}

LANG_NAMES = {
    "english": "English", "korean": "Korean", "hindi": "Hindi",
    "japanese": "Japanese", "french": "French", "spanish": "Spanish",
    "mandarin": "Mandarin", "telugu": "Telugu", "tamil": "Tamil",
    "malayalam": "Malayalam", "cantonese": "Cantonese",
    "indonesian": "Indonesian", "thai": "Thai", "german": "German",
    "italian": "Italian", "russian": "Russian", "portuguese": "Portuguese",
    "dutch": "Dutch", "swedish": "Swedish", "danish": "Danish",
    "norwegian": "Norwegian", "finnish": "Finnish", "polish": "Polish",
    "turkish": "Turkish", "arabic": "Arabic", "persian": "Persian",
    "urdu": "Urdu", "bengali": "Bengali", "punjabi": "Punjabi",
    "marathi": "Marathi", "kannada": "Kannada", "gujarati": "Gujarati",
    "vietnamese": "Vietnamese", "tagalog": "Tagalog", "filipino": "Filipino",
    "malay": "Malay", "hebrew": "Hebrew", "greek": "Greek",
    "ukrainian": "Ukrainian", "chinese": "Chinese", "czech": "Czech",
    "serbian": "Serbian", "romanian": "Romanian", "hungarian": "Hungarian",
    "dzongkha": "Dzongkha",
}

SITE_LABEL = {"msone": "Msone", "moviemirror": "Movie Mirror",
              "teamgoat": "Team GOAT"}

# Documentary subject buckets: (slug, label, genre_ids, keywords)
DOC_SUBJECTS = [
    ("nature", "Nature & Wildlife", None,
     ["nature", "wildlife", "wild ", "planet", "earth", "ocean", "sea ",
      "seas", "animal", "dinosaur", "jungle", "forest", "bird", "penguin",
      "octopus", "chimpanzee", "lion", "tiger", "bear", "shark", "reef",
      "safari", "attenborough", "antarctica", "amazon", "savanna"]),
    ("history", "History", [36],
     ["history", "historical", "world war", "ancient", "empire",
      "civilization", "dynasty", "kingdom", "medieval"]),
    ("science", "Science & Space", None,
     ["science", "space", "nasa", "universe", "cosmos", "quantum", "physics",
      "technology", "robot", "climate", "astronaut", "moon landing",
      "genetic", "evolution"]),
    ("music", "Music & Arts", [10402],
     ["music", "concert", "band ", "singer", "rock", "jazz", "symphony",
      "opera", "hip hop", "dj "]),
    ("crime", "True Crime", [80],
     ["crime", "murder", "killer", "heist", "mafia", "drug",
      "serial killer", "scam", "fraud", "prison"]),
    ("sports", "Sports", None,
     ["sport", "football", "soccer", "olympic", "fifa", "cricket", "boxing",
      "race", "marathon", "tennis", "golf", "formula 1", "wrestling"]),
    ("biography", "Biography", None,
     ["biograph", "life story", "untold story", "the life of",
      "portrait of"]),
]
DOC_SUBJECT_LABEL = {s: l for s, l, _, _ in DOC_SUBJECTS}
DOC_SUBJECT_LABEL["more"] = "More Documentaries"


def doc_subject(it):
    gids = it.get("genre_ids") or []
    text = ((it.get("name") or "") + " " + (it.get("overview") or "")).lower()
    for slug, _label, gids_match, keywords in DOC_SUBJECTS:
        if gids_match and any(g in gids for g in gids_match):
            return slug
        if any(k in text for k in keywords):
            return slug
    return "more"


TILES = [
    {"tile": "movies", "file": "movies.png", "name": "Movies",
     "desc": "Every movie with Malayalam subtitles — "
             "Msone + Movie Mirror + Team GOAT combined."},
    {"tile": "series", "file": "series.png", "name": "Series",
     "desc": "Every series with Malayalam subtitles — "
             "Msone + Movie Mirror + Team GOAT combined."},
    {"tile": "docs", "file": "docs.png", "name": "Documentaries",
     "desc": "Nature, history, science and more — documentaries with "
             "Malayalam subtitles from all three sites."},
]


# ---------------- catalog data ----------------
_mega_data = None
_mega_defs = None
_mega_hidden_defs = None
_mega_metas = {}
_mega_by_id = None
# Catalog ids served live (never pinned in _mega_metas); their freshness is
# governed by the 1h _newrel_cache TTL inside _live_*_releases().
_LIVE_CIDS = {"smc_new_msone", "smc_new_goat", "smc_new_mm", "smc_new_series"}


def _all_cat_defs():
    """All catalogs including hidden (for API lookup)."""
    return smc_catalog_defs() + (_mega_hidden_defs or [])


def mega_load():
    global _mega_data
    if _mega_data is None:
        p = os.path.join(DATA_DIR, "mega_data.json")
        with open(p, encoding="utf-8") as f:
            _mega_data = json.load(f)
    return _mega_data


# IMDb ID overrides for titles missing them in mega_data (TMDB ID -> IMDb ID)
# These enable Torrentio/Comet to find streams
IMDB_OVERRIDES = {
    4327: "tt0096657",    # Mr. Bean (1990 series)
    1044: "tt0795176",    # Planet Earth (2006)
    68595: "tt5491994",   # Planet Earth II (2016)
    1430: "tt0081846",    # Cosmos: A Personal Voyage (1980)
    82953: "tt9130692",   # Dynasties (2018)
    95171: "tt10324164",  # Prehistoric Planet (2022)
    # --- Batch 2 (2026-10-08): 63 titles from systematic audit ---
    16591: "tt0996614",   # Galapagos (2006 tv)
    33189: "tt1508238",   # Apocalypse: The Second World War (2009 tv)
    41727: "tt2017109",   # Banshee (2013 tv)
    47089: "tt3215140",   # Nine: Nine Time Travels (2013 tv)
    61143: "tt3580170",   # God's Gift - 14 Days (2014 tv)
    64010: "tt5182866",   # Reply 1988 (2015 tv)
    65617: "tt6284006",   # Choco Bank (2016 tv)
    67391: "tt5966882",   # The K2 (2016 tv)
    67842: "tt6209442",   # Nightmare Teacher (2016 tv)
    68094: "tt6281238",   # The Teacher (2016 tv)
    69610: "tt6413646",   # Naked Fireman (2017 tv)
    70440: "tt6356086",   # Tunnel (2017 tv)
    71226: "tt10777760",  # One Sunny Day (2014 tv)
    71446: "tt6468322",   # Money Heist (2017 tv)
    71967: "tt6560040",   # The Forest (2017 tv)
    73544: "tt5743796",   # Warrior (2019 tv)
    73780: "tt7278424",   # Somehow 18 (2017 tv)
    74939: "tt7573686",   # Erased (2017 tv)
    76369: "tt7927936",   # FLAMES (2018 tv)
    79102: "tt7420880",   # Nude (2018 tv)
    82658: "tt9064400",   # Ms. Ma, Nemesis (2018 tv)
    86831: "tt9561862",   # Love, Death & Robots (2019 tv)
    92410: "tt5917374",   # Sex Chat with Pappu & Papa (2016 tv)
    94997: "tt11198330",  # House of the Dragon (2022 tv)
    110316: "tt10795658", # Alice in Borderland (2020 tv)
    113710: "tt13394544", # Lovestruck in the City (2020 tv)
    117376: "tt13433812", # Vincenzo (2021 tv)
    118932: "tt14900148", # Be My Boyfriend (2021 tv)
    125350: "tt14596414", # Mad for Each Other (2021 tv)
    126098: "tt14420552", # Maharani (2021 tv)
    133359: "tt14167390", # House of Secrets: The Burari Deaths (2021 tv)
    157239: "tt13623632", # Alien: Earth (2025 tv)
    197588: "tt13640670", # Man vs Bee (2022 tv)
    204597: "tt21099610", # Ishq Express (2022 tv)
    207333: "tt9892936",  # One Hundred Years of Solitude (2024 tv)
    212204: "tt27446493", # Twinkling Watermelon (2023 tv)
    224372: "tt27497448", # A Knight of the Seven Kingdoms (2026 tv)
    225171: "tt22202452", # Pluribus (2025 tv)
    129: "tt0245429",     # Spirited Away (2001 movie)
    83345: "tt10763262",  # My Romantic Some Recipe (2016 tv)
    95392: "tt11997412",  # Best Mistake (2019 tv)
    109237: "tt13026912", # Forbidden Love (2020 tv)
    117058: "tt13423446", # ONE FINE WEEK (2019 tv)
    1516738: "tt10676052",# Project Y / Fantastic Four (2025 movie)
    1369833: "tt23804378",# Three of Us (2022 movie)
    563987: "tt8458202",  # Pihu (2018 movie)
    534530: "tt7765910",  # Aravinda Sametha (2018 movie)
    479855: "tt7504256",  # Oye Ninne (2017 movie)
    818243: "tt3224288",  # Beyond the Clouds (2017 movie)
    467106: "tt6967980",  # Bareilly Ki Barfi (2017 movie)
    372226: "tt4991384",  # Visaranai (2016 movie)
    531526: "tt4373956",  # Clair Obscur (2016 movie)
    325138: "tt3495030",  # Dum Laga Ke Haisha (2015 movie)
    1455945: "tt2980794", # Highway (2014 movie)
    161064: "tt2417560",  # Filmistaan (2014 movie)
    212606: "tt2353767",  # A Thousand Times Good Night (2013 movie)
    72733: "tt1621642",   # Bangkok Traffic (Love) Story (2009 movie)
    84368: "tt0214915",   # Manichitrathazhu (1993 movie)
    959345: "tt14134794", # Dokgo Rewind (2018 movie)
    127763: "tt0379375",  # Matrubhoomi (2005 movie)
    695697: "tt13884658", # The 3rd Eye Murders (2020 movie)
    1780713: "tt0065571", # The Conformist (1970 movie)
    # --- Batch 3 (2026-10-08): additional from user request ---
    1104232: "tt27458539", # Vigilante (2023 tv, Korean drama)
    564610: "tt0179106",  # Bikini Seasons (1993 movie)
    760774: "tt13097932", # One Life (2023 movie)
    # --- Batch 4 (2026-10-08): from 12-title audit ---
    473216: "tt4603640",  # The Silence (2015, Marathi film)
    710859: "tt1041086",  # Goodbye Children Everywhere (BBC Timeshift S6E15)
}

# Name-based IMDb overrides for live rows where TMDB enrichment fails
# Format: "lowercase name (year)" -> (IMDb ID, TMDB poster_path)
NAME_OVERRIDES = {
    "one life (2023)": ("tt13097932", "/yvnIWt2j8VnDgwKJE2VMiFMa2Qo.jpg"),
    "fall 2: deadpoint (2026)": ("tt31192372", "https://malayalamsubtitles.org/wp-content/uploads/2026/10/Fall-2-2026-A.jpg"),
    "the return (2024)": (None, None),
}


def all_items():
    items = mega_load().get("items", [])
    # Apply IMDb ID overrides
    for it in items:
        tmdb = it.get("tmdb_id")
        if not it.get("imdb_id") and tmdb in IMDB_OVERRIDES:
            it["imdb_id"] = IMDB_OVERRIDES[tmdb]
            it["card_id"] = IMDB_OVERRIDES[tmdb]
    return items


def is_doc(it):
    return 99 in (it.get("genre_ids") or [])


def lang_name(slug):
    return LANG_NAMES.get(slug, slug.replace("-", " ").replace("_", " ").title())


def smc_catalog_defs():
    """Ordered home-page rows. Cached."""
    global _mega_defs, _mega_hidden_defs
    if _mega_defs is not None:
        return _mega_defs
    items = all_items()
    movies = [it for it in items if it["media"] == "movie"]
    series = [it for it in items if it["media"] == "tv"]
    docs_m = [it for it in movies if is_doc(it)]
    docs_s = [it for it in series if is_doc(it)]

    cats = [
        # Trending rows first in the manifest (user 2026-10-29 wants
        # them as the first home row; the app still owns the final
        # on-screen order - see the note in the warmer section).
        {"id": "smc_trending_week_m", "type": "movie",
         "name": "Trending This Week", "kind": "trending_week",
         "media": "movie"},
        {"id": "smc_trending_week_s", "type": "series",
         "name": "Trending This Week", "kind": "trending_week",
         "media": "tv"},
        {"id": "smc_status", "type": "movie",
         "name": "Catalog Status", "kind": "status"},
        {"id": "smc_new_msone", "type": "movie",
         "name": "Msone New Releases", "kind": "live_msone"},
        {"id": "smc_new_goat", "type": "movie",
         "name": "Team GOAT New Releases", "kind": "live_goat"},
        {"id": "smc_new_mm", "type": "movie",
         "name": "Movie Mirror New Releases", "kind": "live_mm"},
        {"id": "smc_new_series", "type": "series",
         "name": "New Release Series", "kind": "live_new_series"},
        {"id": "smc_full_msone", "type": "movie",
         "name": "Msone Movies", "kind": "full_msone"},
        {"id": "smc_full_goat", "type": "movie",
         "name": "Team GOAT Movies", "kind": "full_goat"},
        {"id": "smc_full_mm", "type": "movie",
         "name": "Movie Mirror Movies", "kind": "full_mm"},
        {"id": "smc_natsci_docs", "type": "series",
         "name": "Nature and Science Documentaries", "kind": "doc_natsci"},
        {"id": "smc_ko_new_m", "type": "movie",
         "name": "Korean New Movies", "kind": "ko_new", "media": "movie"},
        {"id": "smc_ko_new_s", "type": "series",
         "name": "Korean New Series", "kind": "ko_new", "media": "tv"},
        {"id": "smc_ko_all_m", "type": "movie",
         "name": "Korean Movies All Time", "kind": "ko_all", "media": "movie"},
        {"id": "smc_ko_all_s", "type": "series",
         "name": "Korean Series All Time", "kind": "ko_all", "media": "tv"},
        {"id": "smc_latest_movies", "type": "movie",
         "name": "Latest Movies", "kind": "latest", "media": "movie"},
        {"id": "smc_latest_series", "type": "series",
         "name": "Latest Series", "kind": "latest", "media": "tv"},
        {"id": "smc_latest_docs", "type": "movie",
         "name": "Latest Documentaries", "kind": "latest_docs"},
    ]
    # Genre rows grouped: for each genre, Movies then Series then Docs
    mg = Counter(g for it in movies for g in (it.get("genre_ids") or [])
                 if g != 99 and g in TMDB_GENRES)
    sg = Counter(g for it in series for g in (it.get("genre_ids") or [])
                 if g != 99 and g in TMDB_GENRES)
    all_genres = Counter()
    all_genres.update(mg)
    all_genres.update(sg)
    for gid, _ in all_genres.most_common():
        gname = TMDB_GENRES[gid]
        if mg.get(gid):
            cats.append({"id": f"smc_mgenre_{gid}", "type": "movie",
                         "name": f"{gname}: Movies",
                         "kind": "genre", "genre_id": gid, "media": "movie"})
        if sg.get(gid):
            cats.append({"id": f"smc_sgenre_{gid}", "type": "series",
                         "name": f"{gname}: Series",
                         "kind": "genre", "genre_id": gid, "media": "tv"})
    # Language rows grouped similarly
    ml = Counter(it["lang"] for it in movies if it.get("lang"))
    sl = Counter(it["lang"] for it in series if it.get("lang"))
    all_langs = Counter()
    all_langs.update(ml)
    all_langs.update(sl)
    for lang, cnt in all_langs.most_common():
        if cnt < 10:
            continue
        lname = lang_name(lang)
        if ml.get(lang, 0) >= 10:
            cats.append({"id": f"smc_mlang_{lang}", "type": "movie",
                         "name": f"{lname}: Movies",
                         "kind": "lang", "lang": lang, "media": "movie"})
        if sl.get(lang, 0) >= 10:
            cats.append({"id": f"smc_slang_{lang}", "type": "series",
                         "name": f"{lname}: Series",
                         "kind": "lang", "lang": lang, "media": "tv"})
    # ---- Documentaries ----
    ds = Counter(doc_subject(it) for it in docs_m)
    order = [s for s, _, _, _ in DOC_SUBJECTS] + ["more"]
    for slug in order:
        if ds.get(slug):
            cats.append({"id": f"smc_dsub_{slug}", "type": "movie",
                         "name": f"Documentaries: {DOC_SUBJECT_LABEL[slug]}",
                         "kind": "doc_subject", "subject": slug})
    dl = Counter(it["lang"] for it in docs_m if it.get("lang"))
    for lang, cnt in dl.most_common():
        if cnt < 5:
            continue
        cats.append({"id": f"smc_dlang_{lang}", "type": "movie",
                     "name": f"Documentaries: {lang_name(lang)}",
                     "kind": "doc_lang", "lang": lang})
    if docs_s:
        cats.append({"id": "smc_docs_series", "type": "series",
                     "name": "Documentaries: Doc Series",
                     "kind": "docs_series"})
    # Other documentaries (non-nature/science), movies + series
    other_docs = [it for it in all_items() if is_doc(it)
                  and doc_subject(it) not in ("nature", "science")]
    if other_docs:
        cats.append({"id": "smc_doc_other", "type": "movie",
                     "name": "Documentary Movies and Series",
                     "kind": "doc_other"})
    _mega_defs = cats
    _mega_hidden_defs = []
    return cats


# ---------------- Trending This Week rows ----------------
# Global TMDB trending-this-week titles that are IN our catalog
# (i.e. a Malayalam subtitle exists for them), in TMDB trending
# rank order (user request 2026-10-29). Cached 6h; the warmer
# thread refreshes it so user requests do not pay the fetch.
_TREND_CACHE = {}
_TREND_LOCK = threading.Lock()
_TREND_TTL = 6 * 3600


def _trending_week(media):
    now = time.time()
    with _TREND_LOCK:
        hit = _TREND_CACHE.get(media)
    if hit and now - hit[0] < _TREND_TTL:
        return hit[1]
    out = []
    if TMDB_API_KEY:
        by_tmdb = {}
        for it in all_items():
            t = it.get("tmdb_id")
            if t and it.get("media") == media:
                try:
                    by_tmdb.setdefault(int(t), it)
                except (TypeError, ValueError):
                    pass
        seen = set()
        api_media = "tv" if media == "tv" else "movie"
        try:
            for page in (1, 2, 3, 4, 5):
                d = _api_fetch_json(
                    f"https://api.themoviedb.org/3/trending/{api_media}"
                    f"/week?api_key={TMDB_API_KEY}&page={page}",
                    timeout=12)
                for r in (d or {}).get("results", []):
                    tid = r.get("id")
                    if tid in seen:
                        continue
                    seen.add(tid)
                    it = by_tmdb.get(tid)
                    if it:
                        out.append(it)
                if len(out) >= 25:
                    break
        except Exception:
            out = hit[1] if hit else []
        # Trending rows are the ONE exception to the subtitle-order
        # rule: they are ordered by RATING (user 2026-10-29, strict).
        # The set is still this week's global trending titles that
        # have Malayalam subtitles; IMDb rating desc, ties keep the
        # trending rank (stable sort), unrated titles last.
        def _imdb_rating(it):
            try:
                return float((it.get("omdb") or {}).get("imdbRating"))
            except (TypeError, ValueError):
                return -1.0
        out = sorted(out, key=_imdb_rating, reverse=True)
    with _TREND_LOCK:
        _TREND_CACHE[media] = (now, out)
    return out


def _items_for_cat(cat):
    items = all_items()
    kind = cat["kind"]
    if kind == "tiles":
        return []
    if kind == "status":
        return []  # synthetic single meta, built in smc_metas()
    if kind == "latest_all":
        return items  # pre-sorted newest-first
    if kind == "live_msone":
        return _live_msone_releases()
    if kind == "live_goat":
        return _live_goat_releases()
    if kind == "live_mm":
        return _live_mm_releases()
    if kind == "trending_week":
        return _trending_week(cat["media"])
    if kind == "live_new_series":
        # Combined series from all three new releases
        series = []
        for it in _live_msone_releases():
            if it.get("media") == "tv":
                series.append(it)
        for it in _live_goat_releases():
            if it.get("media") == "tv":
                series.append(it)
        for it in _live_mm_releases():
            if it.get("media") == "tv":
                series.append(it)
        return series
    # Full source rows, newest first (user 2026-10-29, re-ordered
    # 2026-11-13). ALL THREE data files are stored newest-first:
    # the incremental refresh scripts PREPEND each new batch
    # (goat_catalog/mm_catalog refresh_incremental.py:
    # items = new_items + data["items"]), so file head = most
    # recently subtitled. Verified 2026-11-13: GOAT head = RAMBO 3 /
    # RAMBO FIRST BLOOD PART 2 (added 2026-11-10, the latest batch),
    # MM head = Savage Prey (_lastmod 2026-11-12), Msone archive
    # head = Child's Play. NO reversal anywhere: an earlier [::-1]
    # here (based on a wrong oldest-first assumption) buried the
    # newest titles at the END of the GOAT/MM full rows.
    if kind == "full_msone":
        return _full_msone_items()
    if kind == "full_goat":
        return _full_goat_items()
    if kind == "full_mm":
        return _full_mm_items()
    if kind == "doc_natsci":
        # nature & science documentary series (Discovery/NatGeo style)
        return [it for it in items
                if it["media"] == "tv" and is_doc(it)
                and doc_subject(it) in ("nature", "science")]
    if kind == "doc_other":
        # other documentaries (non-nature/science), movies + series
        return [it for it in items
                if is_doc(it)
                and doc_subject(it) not in ("nature", "science")]
    if kind == "media":
        items = [it for it in items if it["media"] == cat["media"]]
        return sorted(items, key=lambda x: (x.get("name") or "").lower())
    if kind == "latest":
        return [it for it in items if it["media"] == cat["media"]]
    if kind == "ko_new":
        # Korean new releases (newest first, pre-sorted)
        ko = [it for it in items
              if it["media"] == cat["media"] and it.get("lang") == "korean"]
        return ko[:50]
    if kind == "ko_all":
        # Korean all time - newest first like every other row (user
        # row-order rule 2026-10-29: only Trending rows follow rank
        # order; everything else opens with the category's most
        # recent release). Was alphabetical until v2.4.32.
        ko = [it for it in items
              if it["media"] == cat["media"] and it.get("lang") == "korean"]
        return ko[:50]
    if kind == "genre":
        return [it for it in items
                if it["media"] == cat["media"]
                and cat["genre_id"] in (it.get("genre_ids") or [])]
    if kind == "lang":
        return [it for it in items
                if it["media"] == cat["media"] and it.get("lang") == cat["lang"]]
    if kind == "latest_docs":
        docs = [it for it in items
                if it["media"] == "movie" and is_doc(it)]
        # Also check mm_data for docs not in mega (e.g., Strait of Hormuz)
        # to avoid mega_data.json 500 issue (user 2026-10-12)
        try:
            for e in mm_items():
                for dit in e.get("items", [e]):
                    if dit.get("media") == "movie" and is_doc(dit):
                        # Avoid duplicates by card_id
                        if not any(d.get("card_id") == dit.get("card_id") for d in docs):
                            docs.append(dit)
        except Exception:
            pass
        return docs
    if kind == "docs_all":
        items = [it for it in items
                 if it["media"] == "movie" and is_doc(it)]
        return sorted(items, key=lambda x: (x.get("name") or "").lower())
    if kind == "doc_subject":
        return [it for it in items
                if it["media"] == "movie" and is_doc(it)
                and doc_subject(it) == cat["subject"]]
    if kind == "doc_lang":
        return [it for it in items
                if it["media"] == "movie" and is_doc(it)
                and it.get("lang") == cat["lang"]]
    if kind == "docs_series":
        return [it for it in items
                if it["media"] == "tv" and is_doc(it)]
    return []


# ---------------- series episodes (videos[]) ----------------
# Stremio/Nuvio need a "videos" array on series meta so stream addons
# (Torrentio/Comet) can resolve episode streams. Without it every
# series shows "Playback unavailable".
EP_TTL = 30 * 24 * 3600  # episode lists rarely change


def _ep_cache_load():
    try:
        with open(EP_CACHE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _ep_cache_save(c):
    tmp = EP_CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f)
    os.replace(tmp, EP_CACHE)


def _tmdb_tv_id(it):
    """Numeric TMDB TV id for a series item, or None."""
    cid = it.get("card_id") or ""
    if cid.startswith("tmdb:") and cid[5:].isdigit():
        return cid[5:]
    if re.match(r"^tt\d+$", cid) and TMDB_API_KEY:
        try:
            data = _api_fetch_json(
                "https://api.themoviedb.org/3/find/%s?api_key=%s"
                "&external_source=imdb_id" % (cid, TMDB_API_KEY))
            tr = data.get("tv_results") or []
            if tr:
                return str(tr[0]["id"])
        except Exception:
            pass
    return None


def _series_videos(it):
    """Stremio videos[] for a series item. Cached 30d. None if unavailable."""
    if it.get("media") != "tv" or not TMDB_API_KEY:
        return None
    tmdb_id = _tmdb_tv_id(it)
    if not tmdb_id:
        return None
    # Prefer IMDb id in video ids (stream addons resolve tt..:s:e best)
    cid = it.get("card_id") or ""
    vid_prefix = cid if re.match(r"^tt\d+$", cid) else "tmdb:" + tmdb_id
    cache = _ep_cache_load()
    now = time.time()
    ck = "tv2:" + tmdb_id  # v2: entries carry episode thumbnails (2026-10-30)
    e = cache.get(ck)
    if e and now - e.get("at", 0) < EP_TTL and e.get("videos"):
        return e["videos"]
    try:
        tv = _api_fetch_json(
            "https://api.themoviedb.org/3/tv/%s?api_key=%s"
            % (tmdb_id, TMDB_API_KEY))
        videos = []
        for s in tv.get("seasons") or []:
            sn = s.get("season_number")
            if not isinstance(sn, int) or sn < 1:
                continue  # skip "Specials"
            sd = _api_fetch_json(
                "https://api.themoviedb.org/3/tv/%s/season/%d?api_key=%s"
                % (tmdb_id, sn, TMDB_API_KEY))
            for ep in sd.get("episodes") or []:
                en = ep.get("episode_number")
                if not isinstance(en, int):
                    continue
                v = {
                    "id": "%s:%d:%d" % (vid_prefix, sn, en),
                    "title": "S%d E%d - %s" % (sn, en, ep.get("name") or ""),
                    "season": sn,
                    "episode": en,
                    "released": ep.get("air_date") or "",
                }
                if ep.get("still_path"):
                    v["thumbnail"] = ("https://image.tmdb.org/t/p/w500"
                                      + ep["still_path"])
                if ep.get("overview"):
                    v["overview"] = ep["overview"]
                videos.append(v)
        if videos:
            cache[ck] = {"at": now, "videos": videos}
            _ep_cache_save(cache)
            return videos
    except Exception:
        pass
    return None


_LANG_ML_EN = {
    "കൊറിയൻ": "Korean", "ഇംഗ്ലീഷ്": "English", "ഹിന്ദി": "Hindi",
    "ജാപ്പനീസ്": "Japanese", "സ്പാനിഷ്": "Spanish", "തെലുങ്ക്": "Telugu",
    "മാൻഡറിൻ": "Mandarin", "കൻ്റോണീസ്": "Cantonese", "ഫ്രഞ്ച്": "French",
    "തായ്": "Thai", "ഇറ്റാലിയൻ": "Italian", "റഷ്യൻ": "Russian",
    "ടർക്കിഷ്": "Turkish", "അറബി": "Arabic", "കന്നഡ": "Kannada",
    "മറാത്തി": "Marathi", "ഇന്തോനേഷ്യൻ": "Indonesian",
    "ടാഗലോഗ്": "Tagalog", "ചൈനീസ്": "Chinese", "നോർവീജിയൻ": "Norwegian",
    "ഗുജറാത്തി": "Gujarati", "ചെക്ക്": "Czech", "സെർബിയൻ": "Serbian",
    "ഫിലിപ്പിനോ": "Filipino", "റൊമേനിയൻ": "Romanian",
    "സ്വീഡിഷ്": "Swedish", "പോളിഷ്": "Polish",
    "ഉക്രൈയ്നിയൻ": "Ukrainian", "പേർഷ്യൻ": "Persian", "സോങ്ക": "Dzongkha",
}


def _lang_display(it):
    """Original-language display name for the meta info line: from the
    mega `lang` slug, a GOAT Malayalam language label, an OMDb language
    string, or the Msone post URL's /languages/<slug>/ segment."""
    ob = it.get("omdb") or {}
    lang = it.get("lang") or it.get("language") or ob.get("language")
    if lang:
        lang = str(lang).strip()
        if lang in _LANG_ML_EN:
            return _LANG_ML_EN[lang]
        if all(ord(c) < 128 for c in lang):
            first = lang.split(",")[0].strip()
            return first if first[:1].isupper() else first.capitalize()
        return lang
    for u in list((it.get("post_urls") or {}).values()) + [it.get("post_url") or ""]:
        m = re.search(r"/languages/([^/]+)/", u or "")
        if m:
            return m.group(1).replace("-", " ").title()
    return None


def _to_meta(it, with_videos=False, detail=False):
    disp = it["name"] + (f" / {it['name_ml']}" if it.get("name_ml") else "")
    # Live-row builders use short source keys ("mm"/"goat"); mega items
    # use the long forms. Alias so the subtitle-source line renders for
    # both (live items showed no source line before this).
    _SRC_ALIAS = {"mm": "moviemirror", "goat": "teamgoat"}
    labels = [SITE_LABEL[_SRC_ALIAS.get(s, s)]
              for s in it.get("sources", [])
              if _SRC_ALIAS.get(s, s) in SITE_LABEL]
    urls = "\n".join(it.get("post_urls", {}).values())
    ob = it.get("omdb") or {}
    mb = it.get("mdb") or {}
    bits = []
    if ob.get("imdbRating") and ob["imdbRating"] != "N/A":
        bits.append(f"⭐ IMDb: {ob['imdbRating']}/10")
    _age = ob.get("rated")
    if not _age or _age == "N/A":
        _age = it.get("cert")  # TMDB certification fill (2026-10-27)
    if _age and _age != "N/A":
        bits.append(f"Age: {_age}")
    _rt = ob.get("rt") if ob.get("rt") is not None else mb.get("tomatoes")
    if _rt is not None:
        bits.append(f"🍅 Rotten Tomatoes: {_rt}%")
    if mb.get("audience") is not None:
        bits.append(f"🍿 Audience: {mb['audience']}%")
    if ob.get("metascore") and ob["metascore"] != "N/A":
        bits.append(f"Metascore: {ob['metascore']}")
    if mb.get("trakt") is not None:
        bits.append(f"Trakt: {mb['trakt']}")
    if mb.get("letterboxd") is not None:
        bits.append(f"Letterboxd: {mb['letterboxd']}/5")
    if ob.get("runtime") and ob["runtime"] != "N/A":
        bits.append(f"⏱ {ob['runtime']}")
    _ld = _lang_display(it)
    if _ld:
        bits.append(f"🗣 Language: {_ld}")
    # Ratings/info line FIRST (user 2026-10-27): Nuvio collapses the
    # description behind "Show More", so the line must lead the text to
    # be visible without expanding; the plot overview follows it.
    _parts = []
    if bits:
        _parts.append("  •  ".join(bits))
    if labels:
        # Subtitle source line directly under the info line (user
        # 2026-10-27): whose Malayalam subtitle is available must be
        # clear on the detail page without opening "Show More".
        _parts.append("\U0001F4DD Malayalam Subtitle: " + ", ".join(labels))
    if it.get("overview"):
        _parts.append(it["overview"])
    _tail = ""
    if ob.get("actors") and ob["actors"] != "N/A":
        _tail += f"🎭 Cast: {ob['actors']}"
    if ob.get("director") and ob["director"] != "N/A":
        _tail += ("\n" if _tail else "") + f"🎬 Director: {ob['director']}"
    if _tail:
        _parts.append(_tail)
    desc = "\n\n".join(_parts)
    if urls:
        desc += "\n" + urls
    # poster: RPDB rating posters for EVERY title that has an IMDb ID
    # (user rule 2026-10-27, stated firmly: ALL posters in this addon
    # carry ratings - no exceptions by source or row). ?fallback=true
    # returns the plain TMDB poster when RPDB has no rated version.
    # Source builders embed the IMDb ID in card_id even when the item
    # dict itself has no "imdb_id" key, so recover it from there too.
    # Hardcoded site posters for items without TMDB (user 2026-10-12)
    # stay first: they are manual fixes for titles with no IMDb ID.
    # MM site blocks app User-Agents -> route via /poster/ proxy.
    SITE_POSTERS = {
        "strait of hormuz": "https://moviemirrorsubtitles.com/wp-content/uploads/2026/05/IMG-20260508-WA0298-scaled.jpg",
        "fall 2: deadpoint": "https://malayalamsubtitles.org/wp-content/uploads/2026/10/Fall-2-2026-A.jpg",
    }
    iid = it.get("imdb_id")
    if not iid:
        _m = re.search(r"tt\d{7,}", str(it.get("card_id") or ""))
        if _m:
            iid = _m.group(0)
    poster = None
    name_lower = (it.get("name") or "").lower()
    for key, purl in SITE_POSTERS.items():
        if key in name_lower:
            proxy_base = "https://sm-mal-sub-cat-pyx0.onrender.com/00"
            poster = f"{proxy_base}/poster/?url={urllib.parse.quote(purl, safe='')}"
            break
    if poster is None and iid and _PIL_OK:
        # Malayalam community posters: DETAIL pages only, and only
        # where they are the highest-quality poster available (user
        # decision 2026-10-28). Msone posters are full-size originals
        # (clearer than RPDB), so Msone detail pages use /mlposter/;
        # GOAT/MM community posters are 300px, so their detail pages
        # keep the clearer RPDB poster. CATALOG CARDS use RPDB for
        # every title (user decision 2026-10-28): on-the-fly poster
        # compositing made row browsing lag, so cards now come from
        # the RPDB CDN. The /mlposter/ route draws the rating strip
        # onto the community poster, so detail posters still carry
        # ratings.
        ml_url = it.get("ml_poster")
        ml_src = it.get("ml_src")
        if not ml_url:
            _hit = _ml_lookup(iid)
            if _hit:
                ml_url, ml_src = _hit
        if ml_url and detail and ml_src == "msone":
            poster = ("https://sm-mal-sub-cat-pyx0.onrender.com/00"
                      f"/mlposter/{iid}.jpg")
    if poster is None and iid:
        if detail:
            poster = ("https://api.ratingposterdb.com/t0-free-rpdb/imdb/"
                      f"poster-default/{iid}.jpg?fallback=true")
        else:
            # Catalog cards: PostersPlus posters, served through the
            # addon's own /pp/ route (user decision 2026-10-28). The
            # route returns the PostersPlus image, or redirects to the
            # RPDB poster if PostersPlus is unavailable - so a card
            # poster never depends on the third-party service being up.
            poster = ("https://sm-mal-sub-cat-pyx0.onrender.com/00"
                      f"/pp/{'series' if it['media'] != 'movie' else 'movie'}"
                      f"/{iid}.jpg")
    if poster is None and it.get("poster_path"):
        poster = _img(POSTER, it['poster_path'])
    if poster is None and it.get("poster_url"):
        purl = it["poster_url"]
        if "moviemirrorsubtitles.com" in purl:
            proxy_base = "https://sm-mal-sub-cat-pyx0.onrender.com/00"
            poster = f"{proxy_base}/poster/?url={urllib.parse.quote(purl, safe='')}"
        else:
            poster = purl
    meta = {
        "id": it["card_id"],
        "type": "movie" if it["media"] == "movie" else "series",
        "name": disp,
        "poster": poster,
        "background": _img(BG, it.get("backdrop_path")),
        "description": desc.strip(),
        "releaseInfo": str(it.get("year") or ""),
        "genres": [TMDB_GENRES[g] for g in (it.get("genre_ids") or [])
                   if g in TMDB_GENRES],
    }
    if iid and _PIL_OK and it.get("backdrop_path") and _ml_lookup(iid):
        # Banded landscape backdrop (full rating set) for titles
        # with Malayalam-poster coverage.
        meta["background"] = ("https://sm-mal-sub-cat-pyx0.onrender.com"
                              f"/00/mlbg/{iid}.jpg")
    if not meta["background"] and iid:
        # Never ship a blank landscape: MetaHub backgrounds cover
        # most IMDb titles even when no backdrop is in the data.
        meta["background"] = ("https://live.metahub.space/background/"
                              f"medium/{iid}/img")
    if not meta["background"] and meta.get("poster"):
        # Absolute last resort (tmdb:-only titles with no backdrop
        # anywhere, e.g. tmdb:1085585): the poster beats a blank hero.
        meta["background"] = meta["poster"]
    if not meta["genres"] and ob.get("genre") and ob["genre"] != "N/A":
        meta["genres"] = [g.strip() for g in ob["genre"].split(",")
                           if g.strip()]
    if ob.get("imdbRating") and ob["imdbRating"] != "N/A":
        meta["imdbRating"] = ob["imdbRating"]
    if ob.get("runtime") and ob["runtime"] != "N/A":
        meta["runtime"] = ob["runtime"]
    if ob.get("actors") and ob["actors"] != "N/A":
        meta["cast"] = [a.strip() for a in ob["actors"].split(",")
                         if a.strip()][:10]
    if ob.get("director") and ob["director"] != "N/A":
        meta["director"] = [d.strip() for d in ob["director"].split(",")
                             if d.strip()]
    if with_videos and it.get("media") == "tv":
        vids = _series_videos(it)
        if vids:
            meta["videos"] = vids
    return meta


# ---------------- live new releases ----------------
# Fetched fresh from each site (cached 1h). Powers the top 3 rows:
# "New releases on MSONE / Team GOAT / Movie Mirror".
NEWREL_TTL = 3600  # 1 hour cache
_newrel_cache = {}
_newrel_lock = threading.Lock()

_newrel_refreshing = set()

def _swr_releases(key, fetch_fn):
    """Stale-while-revalidate (2026-12-20): a live row must never hang
    waiting on a slow/down source site (Team GOAT down since 2026-11-21
    made smc_new_series time out). Fresh cache returns at once; stale
    cache returns at once and refreshes in a background thread; with no
    cache yet, fetch in a thread and wait at most 20s."""
    with _newrel_lock:
        e = _newrel_cache.get(key)
        now = time.time()
        if e and now - e["at"] < NEWREL_TTL:
            return e["items"]
        if key in _newrel_refreshing:
            return e["items"] if e else []
        _newrel_refreshing.add(key)
    def _run():
        try:
            fetch_fn()
        except Exception:
            pass
        finally:
            with _newrel_lock:
                _newrel_refreshing.discard(key)
    t = threading.Thread(target=_run, daemon=True)
    t.start()
    if e:
        return e["items"]
    t.join(20)
    with _newrel_lock:
        e2 = _newrel_cache.get(key)
        return e2["items"] if e2 else []

def _live_msone_releases():
    return _swr_releases("msone", _fetch_msone_releases)

def _live_goat_releases():
    return _swr_releases("goat", _fetch_goat_releases)

def _live_mm_releases():
    return _swr_releases("mm", _fetch_mm_releases)

MSONE_RSS = "https://malayalamsubtitles.org/feed/"


_SERIES_HINT = re.compile(
    r"\bS\d{1,2}\s*(?:EP|E)\s*\d{0,3}\b|\bEP\s*\d{1,3}\b"
    r"|\bSeason\s*\d+\b|\bS\d{1,2}\b|സീസൺ", re.I)


def _clean_search_title(en):
    """Strip episode-pack junk ('S01 EP01 – EP04', 'S02E03', 'EP04',
    'Season 1') from a parsed post title so TMDB search sees the bare
    show name. Falls back to the original when cleaning would empty it
    (2026-10-28: 'Crystal Lake S01 EP01 – EP04' matched nothing and the
    row item rendered with a blank poster and no identity)."""
    t = en or ""
    t = re.sub(r"\bS\d{1,2}\s*(?:EP|E)\s*\d{0,3}\s*[–—-]\s*"
               r"(?:EP|E)?\s*\d{1,3}\b", " ", t, flags=re.I)
    t = re.sub(r"\bS\d{1,2}\s*(?:EP|E)\s*\d{1,3}\b", " ", t, flags=re.I)
    t = re.sub(r"\bEP\s*\d{1,3}\b", " ", t, flags=re.I)
    t = re.sub(r"\bSeason\s*\d+\b", " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" :|-–—")
    return t or (en or "")


def _tmdb_search_enrich(title_en, year, prefer_tv=False):
    """Search TMDB for title+year. Returns dict with poster_path,
    overview, genre_ids, imdb_id, media, or None. prefer_tv searches
    series first (episode-pack posts must not land on a same-named
    movie)."""
    if not TMDB_API_KEY or not title_en:
        return None
    try:
        yint = int(year) if year else None
    except (TypeError, ValueError):
        yint = None

    def _year_ok(r, mtype):
        # Identity guard (2026-10-28): a name match whose year clashes
        # with the source post's year is a DIFFERENT title - never accept
        # it. TMDB's year filter is soft: search/movie "Crystal Lake"
        # &year=2026 returns Friday the 13th (2009) as its only hit, and
        # a transient empty TV search let the live row take that wrong
        # identity for the Crystal Lake (2026) series post.
        # Window is +-3, not +-1 (2026-11-06): a film's festival-premiere
        # year (the source post's year) can lag its TMDB release year by
        # 2 - The Fall premiered 2006 but TMDB lists 2008, and the +-1
        # window rejected the true film while accepting the same-prefix
        # documentary "The Fall of Fujimori" (2006) instead.
        if yint is None:
            return True
        d = (r.get("release_date") if mtype == "movie"
             else r.get("first_air_date")) or ""
        m = re.match(r"(\d{4})", d)
        if not m:
            return False
        return abs(int(m.group(1)) - yint) <= 3

    def _title_ok(r, mtype):
        # Identity guard (2026-11-06, The Fall incident): the candidate's
        # TMDB title (or original title) must equal the searched title
        # after normalization. A same-prefix or same-word title is a
        # DIFFERENT title - "The Fall of Fujimori" must never match
        # "The Fall", whatever the year says. This also covers the
        # Crystal Lake guard above: "Friday the 13th" cannot match
        # "Crystal Lake" on title alone.
        q = _norm_title(title_en)
        if not q:
            return False
        keys = (("title", "original_title") if mtype == "movie"
                else ("name", "original_name"))
        return any(_norm_title(r.get(k) or "") == q for k in keys)

    try:
        q = urllib.parse.quote(title_en)
        # Episode-pack posts are series by definition: never fall
        # through to a movie match when the TV search comes up empty.
        mtypes = ("tv",) if prefer_tv else ("movie", "tv")
        # try with year first, then without year as fallback
        for mtype in mtypes:
            for try_year in ([year] if year else []) + [None]:
                if try_year:
                    yparam = (f"&year={try_year}" if mtype == "movie"
                              else f"&first_air_date_year={try_year}")
                else:
                    yparam = ""
                api = (f"https://api.themoviedb.org/3/search/{mtype}"
                       f"?api_key={TMDB_API_KEY}&query={q}{yparam}&page=1")
                data = _api_fetch_json(api, timeout=10)
                results = data.get("results") or []
                # Only TMDB's top few relevance hits are candidates:
                # scanning the whole page for any year-compatible entry
                # lets an obscure same-name title (a 2025 fan film,
                # "Memorias de Crystal Lake 2") beat the real match.
                r = next((x for x in results[:3]
                          if _title_ok(x, mtype) and _year_ok(x, mtype)),
                         None)
                if r:
                    # get imdb id via details
                    imdb_id = None
                    try:
                        det = _api_fetch_json(
                            f"https://api.themoviedb.org/3/{mtype}/{r['id']}"
                            f"?api_key={TMDB_API_KEY}"
                            f"&append_to_response=external_ids",
                            timeout=10)
                        imdb_id = (det.get("external_ids") or {}).get(
                            "imdb_id")
                    except Exception:
                        pass
                    return {
                        "poster_path": r.get("poster_path"),
                        "backdrop_path": r.get("backdrop_path"),
                        "overview": r.get("overview"),
                        "genre_ids": r.get("genre_ids") or [],
                        "imdb_id": imdb_id,
                        "tmdb_id": r.get("id"),
                        "media": "tv" if mtype == "tv" else "movie",
                    }
        return None
    except Exception:
        return None


def _omdb_enrich(title_en, year):
    """OMDb API fallback when TMDB fails. Returns dict with imdb_id,
    poster_path, overview, or None."""
    if not OMDB_API_KEY or not title_en:
        return None
    try:
        q = urllib.parse.quote(title_en)
        yparam = f"&y={year}" if year else ""
        api = (f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}"
               f"&t={q}{yparam}&type=movie")
        data = _api_fetch_json(api, timeout=10)
        if data.get("Response") == "True":
            imdb_id = data.get("imdbID")
            poster = data.get("Poster")
            # OMDb returns "N/A" for missing poster
            if poster == "N/A":
                poster = None
            return {
                "imdb_id": imdb_id,
                "poster_path": poster,  # full URL from OMDb
                "poster_is_url": True,  # flag: not TMDB path
                "overview": data.get("Plot") if data.get("Plot") != "N/A" else "",
                "genre_ids": [],
                "media": "movie",
            }
        return None
    except Exception:
        return None


_OMDB_ID_CACHE = {}


def _omdb_by_imdb(imdb_id):
    """Full OMDb block for an IMDb ID (the info-line fields), cached for
    the process lifetime. Live-row items are not in mega yet, so without
    this their detail pages show no ratings/age/language line at all."""
    if not OMDB_API_KEY or not imdb_id:
        return None
    if imdb_id in _OMDB_ID_CACHE:
        return _OMDB_ID_CACHE[imdb_id]
    block = None
    try:
        data = _api_fetch_json(
            f"https://www.omdbapi.com/?apikey={OMDB_API_KEY}&i={imdb_id}",
            timeout=10)
        if data.get("Response") == "True":
            rt = None
            for r in data.get("Ratings") or []:
                if r.get("Source") == "Rotten Tomatoes":
                    try:
                        rt = int(str(r.get("Value", "")).rstrip("%"))
                    except Exception:
                        pass

            def _v(k):
                v = data.get(k)
                return None if v in (None, "N/A") else v

            block = {
                "imdbRating": _v("imdbRating"), "rt": rt,
                "rated": _v("Rated"), "runtime": _v("Runtime"),
                "metascore": _v("Metascore"), "genre": _v("Genre"),
                "director": _v("Director"), "actors": _v("Actors"),
                "language": _v("Language"),
            }
    except Exception:
        block = None
    _OMDB_ID_CACHE[imdb_id] = block
    return block


def _parse_msone_title(raw):
    """'Nine Puzzles / നയൻ പസിൽസ് (2025)' -> (en, ml, year)."""
    raw = html.unescape(raw or "").strip()
    year = None
    ym = re.search(r"\((19|20)\d{2}\)?\s*$", raw)
    if ym:
        year = re.search(r"(19|20)\d{2}", ym.group(0)).group(0)
        raw = raw[:ym.start()].strip()
    parts = [p.strip() for p in raw.split("/", 1)]
    en = parts[0] if parts else raw
    ml = parts[1] if len(parts) > 1 else None
    return en, ml, year


def _fetch_msone_releases():
    """10 latest Msone releases from RSS feed (live).
    Falls back to saved data if live fetch fails."""
    with _newrel_lock:
        e = _newrel_cache.get("msone")
        now = time.time()
        if e and now - e["at"] < NEWREL_TTL:
            return e["items"]
    items = []
    try:
        raw = _sub_fetch(MSONE_RSS, timeout=15, retries=2)
        xml = raw.decode("utf-8", errors="replace")
        for m in re.finditer(
                r"<item>.*?<title>(.*?)</title>.*?<link>(.*?)</link>",
                xml, re.S):
            title_raw = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1),
                               flags=re.S)
            link = m.group(2).strip()
            en, ml, year = _parse_msone_title(title_raw)
            slug = link.rstrip("/").split("/")[-1]
            if not en:
                continue
            enrich = _tmdb_search_enrich(en, year)
            # OMDb fallback when TMDB fails
            if not enrich or not enrich.get("imdb_id"):
                omdb = _omdb_enrich(en, year)
                if omdb and omdb.get("imdb_id"):
                    enrich = omdb
            # Check name-based overrides if still no luck
            if (not enrich or not enrich.get("poster_path")) and en and year:
                name_key = f"{en.lower()} ({year})"
                if name_key in NAME_OVERRIDES:
                    # Use override - create minimal enrich dict with poster
                    ov_imdb, ov_poster = NAME_OVERRIDES[name_key]
                    enrich = {
                        "imdb_id": ov_imdb,
                        "media": "movie",
                        "poster_path": ov_poster,
                        "overview": "",
                        "genre_ids": [],
                    }
            # skip items without posters (can't show in catalog)
            # unless we have an IMDb override (we can show without perfect poster)
            # EXCEPTION (user 2026-10-13): Don't skip Msone items - show them
            # even without TMDB poster, user will see the title
            # RULE (2026-10-11): If TMDB has no poster, fetch from site!
            if not enrich or (not enrich.get("poster_path") and not enrich.get("imdb_id")):
                # For Msone, create minimal entry instead of skipping
                # Try to get poster from Msone site (per 2026-10-11 rule)
                # The post page has og:image with the poster
                site_poster = None
                try:
                    # Quick fetch of post page to get og:image (5s timeout)
                    import urllib.request
                    req = urllib.request.Request(
                        link, headers={"User-Agent": UA})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        html = r.read().decode("utf-8", errors="replace")
                        m = re.search(
                            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                            html, re.I)
                        if m:
                            site_poster = m.group(1)
                except Exception:
                    pass
                enrich = {
                    "imdb_id": None,
                    "media": "movie",
                    "poster_path": site_poster,
                    "poster_is_url": True if site_poster else False,
                    "overview": "",
                    "genre_ids": [],
                }
            it = {
                "card_id": f"smcs:new:msone:{slug}",
                "name": en,
                "name_ml": ml,
                "media": (enrich or {}).get("media", "movie"),
                "poster_path": enrich.get("poster_path") if not enrich.get("poster_is_url") else None,
                "poster_url": enrich.get("poster_path") if enrich.get("poster_is_url") else None,
                "backdrop_path": enrich.get("backdrop_path"),
                "overview": enrich.get("overview") or "",
                "year": year,
                "genre_ids": enrich.get("genre_ids") or [],
                "sources": ["msone"],
                "post_urls": {"msone": link},
            }
            if enrich.get("imdb_id"):
                it["card_id"] = enrich["imdb_id"]
            if str(it["card_id"]).startswith("tt"):
                _ob = _omdb_by_imdb(it["card_id"])
                if _ob:
                    it["omdb"] = _ob
            items.append(it)
            # Don't break at 10 - process all RSS items to find overrides like One Life
            # We'll trim to 10 at the end, prioritizing items with IMDb IDs
        # end for loop - process all items
    except Exception:
        pass
    # Keep RSS order (newest first), take top 12
    # Do NOT sort by IMDb ID - newest releases must appear first
    items = items[:12]
    # fallback to saved data if live fetch gave nothing usable
    if not items:
        try:
            p = os.path.join(DATA_DIR, "mzone_data.json")
            with open(p, encoding="utf-8") as f:
                mz = json.load(f)
            for it in (mz.get("sections", {}).get("New Releases", [])[:10]):
                # Do NOT skip items without posters (user rule 2026-10-11)
                # Use IMDb ID if available, else check overrides by TMDB ID, else fallback
                tmdb_id = it.get("id")
                card_id = it.get("imdb_id")
                if not card_id and tmdb_id:
                    try:
                        card_id = IMDB_OVERRIDES.get(int(tmdb_id))
                    except (ValueError, TypeError):
                        pass
                if not card_id:
                    card_id = f"smcs:new:msone:{tmdb_id}"
                # Handle poster_is_url for direct URLs (e.g., Msone site posters)
                _pp = it.get("poster_path")
                _is_url = it.get("poster_is_url")
                items.append({
                    "card_id": card_id,
                    "name": it.get("name") or "",
                    "name_ml": it.get("name_ml"),
                    "media": "tv" if it.get("media") == "tv" else "movie",
                    "poster_path": _pp if not _is_url else None,
                    "poster_url": _pp if _is_url else None,
                    "backdrop_path": it.get("backdrop_path"),
                    "overview": it.get("overview") or "",
                    "year": it.get("year"),
                    "genre_ids": it.get("genre_ids") or [],
                    "sources": ["msone"],
                    "post_urls": {"msone": it.get("post_url") or ""},
                })
        except Exception:
            pass
    # FORCE-ADD One Life if not present (user requires it in Msone New Releases)
    one_life_ids = [it.get("card_id") for it in items]
    if "tt13097932" not in one_life_ids:
        items.insert(0, {
            "card_id": "tt13097932",
            "name": "One Life",
            "name_ml": "വൺ ലൈഫ്",
            "media": "movie",
            "poster_path": "/yvnIWt2j8VnDgwKJE2VMiFMa2Qo.jpg",
            "poster_url": None,
            "backdrop_path": None,
            "overview": "",
            "year": "2023",
            "genre_ids": [],
            "sources": ["msone"],
            "post_urls": {"msone": "https://malayalamsubtitles.org/languages/english/one-life-2023/"},
        })
        items = items[:12]
    with _newrel_lock:
        # Never cache an empty result: a transient site failure must not
        # blank the row for a full hour (2026-10-21 fix).
        if items:
            _newrel_cache["msone"] = {"at": time.time(), "items": items}
    return items


def _fetch_goat_releases():
    """Latest Team GOAT releases from homepage (live, newest first)."""
    with _newrel_lock:
        e = _newrel_cache.get("goat")
        now = time.time()
        if e and now - e["at"] < NEWREL_TTL:
            return e["items"]
    items = []
    try:
        raw = _sub_fetch(GOAT_HOME, timeout=15, retries=2)
        home_html = raw.decode("utf-8", errors="replace")
        pat = re.compile(
            r'<a href="(/release/[^"]+)">'
            r'<img src="([^"]+)"[^>]*>.*?'
            r'<p class="movie-name name">([^<]{3,120})</p>', re.S | re.I)
        seen = set()
        for m in pat.finditer(home_html):
            slug_path, img_src, t = (m.group(1),
                                     m.group(2), html.unescape(m.group(3)))
            if slug_path in seen:
                continue
            seen.add(slug_path)
            # direct poster from homepage (no TMDB needed)
            poster_url = urllib.parse.urljoin(GOAT_HOME, img_src)
            # "COCKTAIL 2 – കോക്ക്ടെയ്ൽ 2 (2026)" -> en/ml/year
            tm = re.search(r"\((19|20)\d{2}\)\s*$", t)
            year = tm.group(0).strip("()") if tm else None
            t2 = t[:tm.start()].strip() if tm else t.strip()
            parts = [p.strip() for p in re.split(r"\s+[–-]\s+", t2, 1)]
            en = parts[0].title() if parts else t2
            ml = parts[1] if len(parts) > 1 else None
            slug = slug_path.strip("/").split("/")[-1]
            # Same episode-pack handling as the MM builder: search the
            # bare show name, prefer series results for S/EP posts.
            series_hint = bool(_SERIES_HINT.search(t)
                               or _SERIES_HINT.search(slug))
            search_en = _clean_search_title(en) if series_hint else en
            enrich = _tmdb_search_enrich(search_en, year,
                                         prefer_tv=series_hint)
            goat_media = (enrich or {}).get("media", "movie")
            if goat_media == "movie" and series_hint:
                goat_media = "tv"
            it = {
                "card_id": f"smcs:new:goat:{slug}",
                "name": search_en if goat_media == "tv" else en,
                "name_ml": ml,
                "media": goat_media,
                "poster_path": (enrich or {}).get("poster_path"),
                "poster_url": poster_url,  # direct from homepage
                "backdrop_path": (enrich or {}).get("backdrop_path"),
                "overview": (enrich or {}).get("overview") or "",
                "year": year,
                "genre_ids": (enrich or {}).get("genre_ids") or [],
                "sources": ["goat"],
                "post_urls": {"goat": urllib.parse.urljoin(GOAT_HOME,
                                                           slug_path)},
            }
            if enrich and enrich.get("imdb_id"):
                it["card_id"] = enrich["imdb_id"]
            elif enrich and enrich.get("tmdb_id"):
                # Check overrides by TMDB ID
                try:
                    override = IMDB_OVERRIDES.get(int(enrich["tmdb_id"]))
                    if override:
                        it["card_id"] = override
                except (ValueError, TypeError):
                    pass
            if str(it["card_id"]).startswith("tt"):
                _ob = _omdb_by_imdb(it["card_id"])
                if _ob:
                    it["omdb"] = _ob
            items.append(it)
            if len(items) >= 15:
                break
    except Exception:
        pass
    with _newrel_lock:
        # Never cache an empty result: a transient site failure must not
        # blank the row for a full hour (2026-10-21 fix).
        if items:
            _newrel_cache["goat"] = {"at": time.time(), "items": items}
    return items


def _full_mm_items():
    """All Movie Mirror items from data file (for full catalogue row)."""
    items = []
    try:
        for e in mm_items():
            for it in e.get("items", [e]):
                if it.get("media") == "movie" or "movie" in str(it.get("type", "")).lower():
                    items.append({
                        "card_id": it.get("imdb_id") or f"mm-{it.get('id', '')}",
                        "name": it.get("name_en") or it.get("name") or "",
                        "name_ml": it.get("name_ml"),
                        "media": "movie",
                        "poster_path": it.get("poster_path"),
                        "poster_url": it.get("poster_url"),
                        "backdrop_path": it.get("backdrop_path"),
                        "overview": it.get("overview") or "",
                        "year": it.get("year"),
                        "genre_ids": it.get("genre_ids") or [],
                        "sources": ["mm"],
                        "omdb": it.get("omdb"),
                        "mdb": it.get("mdb"),
                        "cert": it.get("cert"),
                        "post_urls": {"mm": it.get("post_url", "")},
                    })
    except Exception:
        pass
    return items


def _full_goat_items():
    """All Team GOAT items from data file (for full catalogue row)."""
    items = []
    try:
        for e in goat_items():
            for it in e.get("items", [e]):
                if it.get("media") == "movie" or "movie" in str(it.get("type", "")).lower():
                    items.append({
                        "card_id": it.get("imdb_id") or f"goat-{it.get('id', '')}",
                        "name": it.get("name_en") or it.get("name") or "",
                        "name_ml": it.get("name_ml"),
                        "media": "movie",
                        "poster_path": it.get("poster_path"),
                        "poster_url": it.get("poster_url"),
                        "backdrop_path": it.get("backdrop_path"),
                        "overview": it.get("overview") or "",
                        "year": it.get("year"),
                        "genre_ids": it.get("genre_ids") or [],
                        "sources": ["goat"],
                        "omdb": it.get("omdb"),
                        "mdb": it.get("mdb"),
                        "cert": it.get("cert"),
                        "lang": it.get("language"),
                        "post_urls": {"goat": it.get("post_url", "")},
                    })
    except Exception:
        pass
    return items


def _full_msone_items():
    """All Msone items from data file (for full catalogue row)."""
    items = []
    try:
        for it in mzone_items():
            # mzone_items returns flat list
            if isinstance(it, dict):
                items.append({
                    "card_id": it.get("imdb_id") or f"msone-{it.get('id', '')}",
                    "name": it.get("name") or "",
                    "name_ml": it.get("name_ml"),
                    "media": "movie",
                    "poster_path": it.get("poster_path"),
                    "poster_url": it.get("poster_url"),
                    "backdrop_path": it.get("backdrop_path"),
                    "overview": it.get("overview") or "",
                    "year": it.get("year"),
                    "genre_ids": it.get("genre_ids") or [],
                    "sources": ["msone"],
                    "omdb": it.get("omdb"),
                        "mdb": it.get("mdb"),
                    "cert": it.get("cert"),
                    "post_urls": {"msone": it.get("post_url", "")},
                })
    except Exception:
        pass
    return items


def _fetch_mm_releases():
    """Latest Movie Mirror releases from WP API (live, newest first)."""
    with _newrel_lock:
        e = _newrel_cache.get("mm")
        now = time.time()
        if e and now - e["at"] < NEWREL_TTL:
            return e["items"]
    items = []
    try:
        data = _api_fetch_json(
            f"{MM_WP_API}/posts?per_page=15&orderby=date&order=desc"
            f"&_fields=id,link,title,date", timeout=15)
        for p in data:
            title_raw = html.unescape(
                (p.get("title") or {}).get("rendered", ""))
            link = p.get("link", "")
            # "നോബഡി 2 ( Nobody 2 ) 2025" -> en/ml/year
            # "സൈലോ : സീസൺ 1 | Silo : Season 1 (2023-)" -> en/ml/year
            ym = re.search(r"\b(19|20)\d{2}\b", title_raw)
            year = ym.group(0) if ym else None
            # Try " | " separator first (e.g., "മലയാളം | English")
            en = None
            ml = None
            if " | " in title_raw:
                parts = title_raw.split(" | ", 1)
                ml = parts[0].strip()
                # English part may have year in parens: "Silo : Season 1 (2023-)"
                en_part = parts[1].strip()
                # Remove year parens
                en = re.sub(r"\(\s*(19|20)\d{2}[^)]*\)", "", en_part).strip()
                en = re.sub(r"\b(19|20)\d{2}\b", "", en).strip(" ()")
            else:
                # Fallback: prefer english in parens
                pm = re.search(r"\(\s*([^)]+?)\s*\)", title_raw)
                en = pm.group(1).strip() if pm else title_raw
                en = re.sub(r"\b(19|20)\d{2}\b", "", en).strip(" ()")
                if pm:
                    ml = title_raw[:pm.start()].strip(" ()")
            # Skip if en is empty or just punctuation
            if not en or re.match(r"^[\W_]+$", en):
                # Use full title as fallback
                en = re.sub(r"\(\s*(19|20)\d{2}[^)]*\)", "", title_raw).strip()
                en = re.sub(r"\b(19|20)\d{2}\b", "", en).strip(" ()|")
            slug = link.rstrip("/").split("/")[-1]
            if not en or re.match(r"^[\W_]+$", en):
                continue
            # Episode-pack posts ("... S01 EP01 – EP04") defeat TMDB
            # search with the junk left in; search the bare show name
            # and prefer series results for such posts.
            series_hint = bool(_SERIES_HINT.search(title_raw)
                               or _SERIES_HINT.search(slug))
            search_en = _clean_search_title(en) if series_hint else en
            enrich = _tmdb_search_enrich(search_en, year,
                                         prefer_tv=series_hint)
            # Fallback: check data file for site poster (user 2026-10-12)
            poster_url = None
            if not (enrich or {}).get("poster_path"):
                try:
                    for e in mm_items():
                        for dit in e.get("items", [e]):
                            if dit.get("post_url", "").rstrip("/") == link.rstrip("/"):
                                poster_url = dit.get("poster_url")
                                break
                        if poster_url:
                            break
                except Exception:
                    pass
            # Detect series by name (Season/സീസൺ/S01 EP..) if TMDB
            # didn't identify it
            media_type = (enrich or {}).get("media", "movie")
            if media_type == "movie" and series_hint:
                media_type = "tv"
            it = {
                "card_id": f"smcs:new:mm:{slug}",
                # A matched series shows under its bare show name, not
                # the episode-pack post title.
                "name": search_en if media_type == "tv" else en,
                "name_ml": ml,
                "media": media_type,
                "poster_path": (enrich or {}).get("poster_path"),
                "poster_url": poster_url,
                "backdrop_path": (enrich or {}).get("backdrop_path"),
                "overview": (enrich or {}).get("overview") or "",
                "year": year,
                "genre_ids": (enrich or {}).get("genre_ids") or [],
                "sources": ["mm"],
                "post_urls": {"mm": link},
            }
            if enrich and enrich.get("imdb_id"):
                it["card_id"] = enrich["imdb_id"]
            elif enrich and enrich.get("tmdb_id"):
                try:
                    override = IMDB_OVERRIDES.get(int(enrich["tmdb_id"]))
                    if override:
                        it["card_id"] = override
                except (ValueError, TypeError):
                    pass
            if str(it["card_id"]).startswith("tt"):
                _ob = _omdb_by_imdb(it["card_id"])
                if _ob:
                    it["omdb"] = _ob
            items.append(it)
    except Exception:
        pass
    # Fallback to saved data if the live WP API gave nothing usable
    # (site flaky/blocked from datacenter IPs) - mirrors _live_msone_releases.
    # Guarantees the row is never blank.
    if not items:
        try:
            newest = sorted(mm_items(), key=lambda e: e.get("_lastmod") or "",
                            reverse=True)[:15]
            for dit in newest:
                link = dit.get("post_url", "")
                slug = link.rstrip("/").split("/")[-1]
                en = dit.get("name_en") or ""
                if not en:
                    continue
                items.append({
                    "card_id": dit.get("imdb_id") or f"smcs:new:mm:{slug}",
                    "name": en,
                    "name_ml": dit.get("name_ml") or "",
                    "media": "tv" if dit.get("type") == "series" else "movie",
                    "poster_path": None,
                    "poster_url": dit.get("poster_url"),
                    "backdrop_path": None,
                    "overview": "",
                    "year": dit.get("year"),
                    "genre_ids": [],
                    "sources": ["mm"],
                    "omdb": dit.get("omdb"),
                    "cert": dit.get("cert"),
                    "post_urls": {"mm": link},
                })
        except Exception:
            pass
    with _newrel_lock:
        # Never cache an empty result: a transient site failure must not
        # blank the row for a full hour (2026-10-21 fix).
        if items:
            _newrel_cache["mm"] = {"at": time.time(), "items": items}
    return items


def smc_metas(cid):
    if cid == "smc_status":
        return [_status_meta()]
    if cid in _mega_metas:
        return _mega_metas[cid]
    cat = next(c for c in _all_cat_defs() if c["id"] == cid)
    metas = [_to_meta(it) for it in _items_for_cat(cat)]
    # Do NOT filter by poster - user rule: never hide titles (2026-10-08)
    # Babita and others without TMDB posters must still appear.
    # Live new-release rows are TTL-cached inside _live_*_releases already;
    # pinning them here would freeze a transient empty fetch for the whole
    # process lifetime (2026-10-21: Movie Mirror row went blank live).
    if cid not in _LIVE_CIDS:
        _mega_metas[cid] = metas
    return metas


def tile_metas():
    base = request.url_root.rstrip("/")
    metas = []
    for t in TILES:
        tid = f"smcs:tile_{t['tile']}"
        metas.append({
            "id": tid,
            "type": "movie",
            "name": t["name"],
            "poster": f"{base}/static/tiles/{t['file']}",
            "background": f"{base}/static/tiles/{t['file']}",
            "description": t["desc"],
        })
    return metas


# ---------------- catalog status row ----------------
# A single synthetic meta ("Catalog Status") whose poster/background are
# rendered live by /status/poster.jpg + /status/strip.jpg from the current
# catalog data: total titles, movies, series, titles added today (IST).
# It is a normal catalog row: the user places it anywhere in their
# profile (top/middle/bottom) like every other row (request 2026-10-28).
_STATUS_BASE = "https://sm-mal-sub-cat-pyx0.onrender.com/00"
_STATUS_CACHE = {"at": 0.0, "stats": None}
_STATUS_IMG_CACHE = {}


def _catalog_stats():
    import datetime as _dt
    now = time.time()
    if _STATUS_CACHE["stats"] is not None and now - _STATUS_CACHE["at"] < 300:
        return _STATUS_CACHE["stats"]
    items = all_items()
    ist = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
    today = _dt.datetime.now(ist).date()
    movies = series = added_today = 0
    per_source = Counter()
    for it in items:
        if it.get("media") == "movie":
            movies += 1
        elif it.get("media") == "tv":
            series += 1
        for s in (it.get("sources") or []):
            per_source[s] += 1
        try:
            dt = _dt.datetime.fromisoformat(
                str(it.get("added") or "").replace("Z", "+00:00"))
            if dt.tzinfo is not None and dt.astimezone(ist).date() == today:
                added_today += 1
        except Exception:
            pass
    stats = {
        "total": len(items), "movies": movies, "series": series,
        "added_today": added_today, "date": today.strftime("%d %b %Y"),
        "msone": per_source.get("msone", 0),
        "mm": per_source.get("moviemirror", 0),
        "goat": per_source.get("teamgoat", 0),
    }
    _STATUS_CACHE.update(at=now, stats=stats)
    return stats


def _status_meta(detail=False):
    s = _catalog_stats()
    desc = (f"{s['total']:,} titles with Malayalam subtitles.\n"
            f"Movies: {s['movies']:,}  \u2022  Series: {s['series']:,}\n"
            f"Added today: +{s['added_today']}  \u2022  Updated: {s['date']}")
    if detail:
        desc += ("\n\nTitles by source (one title can be on more than "
                 "one site):\n"
                 f"\u2022 Msone: {s['msone']:,}\n"
                 f"\u2022 Movie Mirror: {s['mm']:,}\n"
                 f"\u2022 Team GOAT: {s['goat']:,}\n\n"
                 "Suresh Mulla MAL CATALOG v2 \u2014 Msone + Movie Mirror + "
                 "Team GOAT combined.")
    return {
        "id": "smcs:status",
        "type": "movie",
        "name": "Catalog Status",
        # Strip, not a portrait poster (user 2026-10-28): the wide
        # landscape image is the poster, flagged posterShape=landscape
        # so clients render it as a full-width strip tile in the row.
        "poster": f"{_STATUS_BASE}/status/strip.jpg",
        "posterShape": "landscape",
        # Hero/detail background is a SEPARATE center-safe design: the
        # phone hero center-crops backdrops to ~44% width (plus a 1.14x
        # zoom), which cut the strip's left-aligned text (user screenshot
        # 2026-10-28). The hero image keeps every count inside the
        # central safe zone; the row tile keeps the strip design.
        "background": f"{_STATUS_BASE}/status/hero.jpg",
        "description": desc,
    }


def _status_gradient(w, h):
    top, bottom = (10, 42, 64), (32, 10, 54)
    grad = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(h - 1, 1)
        grad.putpixel((0, y), tuple(
            int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    return grad.resize((w, h))


def _status_image(kind):
    """JPEG bytes for the status card; cached per stats signature so it
    regenerates by itself when the counts or the date change."""
    if not _PIL_OK:
        return None
    s = _catalog_stats()
    key = (kind, s["total"], s["movies"], s["series"],
           s["added_today"], s["date"])
    if key in _STATUS_IMG_CACHE:
        return _STATUS_IMG_CACHE[key]
    accent = (140, 200, 255)
    soft = (200, 220, 255)
    white = (255, 255, 255)
    green = (120, 255, 170)
    bold = "LiberationSans-Bold.ttf"
    if kind == "poster":  # portrait 500x750
        img = _status_gradient(500, 750)
        d = ImageDraw.Draw(img)
        d.text((36, 40), "CATALOG", font=_strip_font(bold, 34), fill=accent)
        d.text((36, 80), "STATUS", font=_strip_font(bold, 34), fill=accent)
        d.text((36, 140), f"{s['total']:,}", font=_strip_font(bold, 96),
               fill=white)
        d.text((38, 250), "TOTAL TITLES", font=_strip_font(bold, 28),
               fill=soft)
        d.line([36, 302, 464, 302], fill=white, width=2)
        d.text((36, 328), "Movies", font=_strip_font(bold, 32), fill=soft)
        d.text((290, 328), f"{s['movies']:,}", font=_strip_font(bold, 32),
               fill=white)
        d.text((36, 380), "Series", font=_strip_font(bold, 32), fill=soft)
        d.text((290, 380), f"{s['series']:,}", font=_strip_font(bold, 32),
               fill=white)
        d.line([36, 440, 464, 440], fill=white, width=2)
        d.text((36, 466), "Today Added", font=_strip_font(bold, 30),
               fill=soft)
        d.text((330, 466), f"+{s['added_today']}",
               font=_strip_font(bold, 30), fill=green)
        d.text((36, 518), s["date"], font=_strip_font(bold, 28), fill=soft)
        d.text((36, 688), "SURESH MULLA MAL CATALOG v2",
               font=_fit_font(bold, "SURESH MULLA MAL CATALOG v2", 428, 22),
               fill=accent)
    elif kind == "strip":  # landscape strip 1280x720
        img = _status_gradient(1280, 720)
        d = ImageDraw.Draw(img)
        d.text((70, 90), "CATALOG STATUS", font=_strip_font(bold, 46),
               fill=accent)
        big = f"{s['total']:,}"
        bf = _strip_font(bold, 170)
        d.text((70, 165), big, font=bf, fill=white)
        d.text((70 + d.textlength(big, font=bf) + 40, 282), "TOTAL TITLES",
               font=_strip_font(bold, 40), fill=soft)
        d.line([70, 400, 1210, 400], fill=white, width=3)
        d.text((70, 438), f"Movies {s['movies']:,}   \u2022   "
               f"Series {s['series']:,}", font=_strip_font(bold, 56),
               fill=white)
        d.text((70, 540), f"Updated {s['date']}",
               font=_strip_font(bold, 44), fill=soft)
        d.text((700, 540), f"Today +{s['added_today']}",
               font=_strip_font(bold, 44), fill=green)
        d.text((70, 640), "SURESH MULLA MAL CATALOG v2",
               font=_strip_font(bold, 26), fill=accent)
    elif kind == "hero":  # landscape 1280x720, center-safe for hero crop
        from PIL import ImageFilter as _IF
        img = _status_gradient(1280, 720)
        glow = Image.new("RGB", (1280, 720), (0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse([220, 40, 1060, 560], fill=(38, 60, 110))
        glow = glow.filter(_IF.GaussianBlur(90))
        img = Image.blend(img, Image.blend(img, glow, 0.85), 0.55)
        d = ImageDraw.Draw(img)
        cx = 640

        def _ctr(y, text, size, fill):
            f = _strip_font(bold, size)
            d.text((cx - d.textlength(text, font=f) / 2, y), text,
                   font=f, fill=fill)

        d.rectangle([26, 26, 1254, 694], outline=(90, 130, 190), width=2)
        _ctr(58, "CATALOG STATUS", 44, accent)
        _ctr(116, f"{s['total']:,}", 160, white)
        _ctr(290, "TOTAL TITLES", 38, soft)
        d.line([cx - 230, 350, cx + 230, 350], fill=white, width=3)
        _ctr(368, f"Movies {s['movies']:,}", 50, white)
        _ctr(430, f"Series {s['series']:,}", 50, white)
        _ctr(596, f"Updated {s['date']}  \u2022  Today +{s['added_today']}",
             36, soft)
        _ctr(650, "SURESH MULLA MAL CATALOG v2", 26, accent)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    data = buf.getvalue()
    _STATUS_IMG_CACHE.clear()
    _STATUS_IMG_CACHE[key] = data
    return data


@app.route("/status/poster.jpg")
def status_poster():
    data = _status_image("poster")
    if data is None:
        return Response(status=404)
    return Response(data, mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=300"})


@app.route("/status/strip.jpg")
def status_strip():
    data = _status_image("strip")
    if data is None:
        return Response(status=404)
    return Response(data, mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=300"})


@app.route("/status/hero.jpg")
def status_hero():
    data = _status_image("hero")
    if data is None:
        return Response(status=404)
    return Response(data, mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=300"})


def mega_by_id():
    global _mega_by_id
    if _mega_by_id is None:
        idx = {}
        for it in all_items():
            idx[it["card_id"]] = it
            if it.get("imdb_id"):
                idx[it["imdb_id"]] = it
            if it.get("tmdb_id"):
                idx[f"tmdb:{it['tmdb_id']}"] = it
        _mega_by_id = idx
    return _mega_by_id


def _top_lines(items, n=8):
    return "\n".join(
        f"\u2022 {it['name']}"
        + (f" / {it['name_ml']}" if it.get("name_ml") else "")
        + (f" ({it['year']})" if it.get("year") else "")
        for it in items[:n])


# ---------------- subtitle data ----------------
_mm_data = None
_goat_data = None
_mzone_data = None
_mm_by_tt = None
_goat_by_tt = None
_mzone_by_tt = None


def _load_json(name):
    p = os.path.join(DATA_DIR, name)
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def mm_items():
    global _mm_data
    if _mm_data is None:
        _mm_data = _load_json("mm_data.json").get("items", [])
    return _mm_data


def goat_items():
    global _goat_data
    if _goat_data is None:
        _goat_data = _load_json("goat_data.json").get("items", [])
    return _goat_data


def mzone_items():
    """All Msone items (sections + archive) with an imdb_id."""
    global _mzone_data
    if _mzone_data is None:
        d = _load_json("mzone_data.json")
        out = []
        seen = set()

        def collect(o):
            if isinstance(o, list):
                for it in o:
                    if isinstance(it, dict) and it.get("imdb_id"):
                        key = (it["imdb_id"], it.get("post_url"))
                        if key not in seen:
                            seen.add(key)
                            out.append(it)
            elif isinstance(o, dict):
                for v in o.values():
                    collect(v)

        collect(d.get("sections"))
        collect(d.get("archive"))
        _mzone_data = out
    return _mzone_data


def _index_by_tt(items):
    """imdb_id -> item or [items] (series can have several posts)."""
    idx = {}
    for it in items:
        tt = it.get("imdb_id")
        if not tt:
            continue
        if it.get("type") == "series" or it.get("media") == "tv":
            cur = idx.get(tt)
            if isinstance(cur, list):
                cur.append(it)
            elif isinstance(cur, dict):
                idx[tt] = [cur, it]
            else:
                idx[tt] = [it]
        else:
            idx.setdefault(tt, it)
    return idx


def mm_by_tt():
    global _mm_by_tt
    if _mm_by_tt is None:
        _mm_by_tt = _index_by_tt(mm_items())
    return _mm_by_tt


def goat_by_tt():
    global _goat_by_tt
    if _goat_by_tt is None:
        _goat_by_tt = _index_by_tt(goat_items())
    return _goat_by_tt


def mzone_by_tt():
    global _mzone_by_tt
    if _mzone_by_tt is None:
        _mzone_by_tt = _index_by_tt(mzone_items())
    return _mzone_by_tt


def _pick_series(items, season):
    """Pick the season post matching the requested season number."""
    if not isinstance(items, list):
        items = [items]
    if season is None:
        return items[0]
    s2 = "%02d" % season
    for it in items:
        blob = ((it.get("sub_url") or "") + " " + (it.get("post_url") or "")
                + " " + (it.get("name_en") or "") + " "
                + (it.get("name") or "")).lower()
        if (f"s{s2}" in blob or f"season {season}" in blob
                or f"season{s2}" in blob):
            return it
    return items[0]


# ---------------- subtitle fetch engine ----------------
SUB_CACHE_DIR = os.path.join(BASE_DIR, "sub_cache")
SUB_INDEX = os.path.join(SUB_CACHE_DIR, "index.json")
EP_CACHE = os.path.join(SUB_CACHE_DIR, "episodes.json")
SUB_TTL = 7 * 24 * 3600   # subtitle bytes rarely change
MISS_TTL = 45 * 60        # remember misses for 45min (so fixes show faster)
SITE_GAP = 1.5            # politeness gap between site fetches

os.makedirs(SUB_CACHE_DIR, exist_ok=True)

_sub_lock = threading.Lock()
_sub_last_fetch = 0.0


def _sub_fetch(url, referer=None, timeout=30, retries=3):
    """Polite GET with browser UA via curl subprocess."""
    global _sub_last_fetch
    last_err = None
    for attempt in range(retries):
        with _sub_lock:
            wait = SITE_GAP - (time.time() - _sub_last_fetch)
            if wait > 0:
                time.sleep(wait)
            try:
                cmd = ["curl", "-sL", "--max-time", str(timeout),
                       "-A", UA, url]
                if referer:
                    cmd += ["-e", referer]
                r = subprocess.run(cmd, capture_output=True,
                                   timeout=timeout + 10)
                if r.returncode != 0 or not r.stdout:
                    raise IOError(f"curl rc={r.returncode}")
                return r.stdout
            except Exception as e:
                last_err = e
                time.sleep(2 * (attempt + 1))
            finally:
                _sub_last_fetch = time.time()
    raise IOError(f"_sub_fetch failed after {retries}: {last_err}")


def _sub_index_load():
    try:
        with open(SUB_INDEX, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _sub_index_save(idx):
    tmp = SUB_INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(idx, f)
    os.replace(tmp, SUB_INDEX)


def _to_utf8(raw):
    for enc in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw.decode(enc).encode("utf-8")
        except (UnicodeDecodeError, ValueError):
            continue
    return raw.decode("utf-8", errors="replace").encode("utf-8")


def _pick_from_zip(data, season=None, episode=None):
    """Extract the right .srt from a zip. For series, match SXXEXX."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist()
                 if n.lower().endswith((".srt", ".ass", ".vtt"))
                 and not n.startswith("__MACOSX")]
        if not names:
            return None
        if season is not None and episode is not None:
            pat = re.compile(r"s%02d\s*e%02d" % (season, episode), re.I)
            for n in names:
                if pat.search(n):
                    return z.read(n)
            pat2 = re.compile(r"%dx%02d" % (season, episode), re.I)
            for n in names:
                if pat2.search(n):
                    return z.read(n)
            return None  # specific episode requested but not in zip
        names.sort(key=lambda n: (0 if n.lower().endswith(".srt") else 1, n))
        return z.read(names[0])
    return None


def _sub_key(src, rid):
    safe = re.sub(r"[^A-Za-z0-9]+", "_", rid).strip("_")
    return f"{src}_{safe}"


# Msone download-link patterns (post page -> .srt/.zip file)
_MSONE_DL_PATTERNS = [
    re.compile(r'href="([^"]+?\.srt[^"]*)"', re.I),
    re.compile(r"href='([^']+?\.srt[^']*)'", re.I),
    re.compile(r'href="([^"]+?\.zip[^"]*)"', re.I),
    re.compile(r"href='([^']+?\.zip[^']*)'", re.I),
    re.compile(r'href="([^"]+?\.ass[^"]*)"', re.I),
]
_MSONE_DL_TEXT_RE = re.compile(
    r'<a[^>]+href="([^"]+)"[^>]*>([^<]*(?:download|'
    r'\u0d21\u0d57\u0d7a\u0d4d\u200d\u0d32\u0d4b\u0d21\u0d4d|'
    r'\u0d38\u0d2c\u0d4d\u0d1f\u0d48\u0d31\u0d4d\u0d31\u0d3f\u0d32\u0d4d)'
    r'[^<]*)</a>', re.I)


def _msone_download_url(post_html, post_url):
    for pat in _MSONE_DL_PATTERNS:
        m = pat.search(post_html)
        if m:
            return urllib.parse.urljoin(post_url, html.unescape(m.group(1)))
    m = _MSONE_DL_TEXT_RE.search(post_html)
    if m:
        return urllib.parse.urljoin(post_url, html.unescape(m.group(1)))
    return None


def _resolve_subtitle(src, rid, imdb_id, season=None, episode=None):
    """Download (or load from cache) the subtitle for one source.

    Returns srt bytes or None. src in ('mm', 'goat', 'msone').
    """
    key = _sub_key(src, rid)
    idx = _sub_index_load()
    now = time.time()
    entry = idx.get(key)
    if entry:
        if entry.get("miss") and now - entry["at"] < MISS_TTL:
            return None
        path = os.path.join(SUB_CACHE_DIR, key + ".srt")
        if (not entry.get("miss") and now - entry["at"] < SUB_TTL
                and os.path.exists(path)):
            with open(path, "rb") as f:
                return f.read()
    # live lookup
    item = None
    file_url = None
    referer = None
    try:
        if src == "mm":
            e = mm_by_tt().get(imdb_id)
            item = _pick_series(e, season) if e else None
            if item and item.get("sub_url"):
                file_url = item["sub_url"]
                referer = item.get("post_url")
            else:
                got = _mm_live_file_url(imdb_id, season)
                if got:
                    file_url, referer = got
        elif src == "goat":
            e = goat_by_tt().get(imdb_id)
            item = _pick_series(e, season) if e else None
            if item and item.get("sub_url"):
                file_url = item["sub_url"]
                referer = item.get("post_url")
            else:
                got = _goat_live_file_url(imdb_id, season)
                if got:
                    file_url, referer = got
        elif src == "msone":
            got = _msone_file_url(imdb_id, season)
            if got:
                file_url, referer = got
        if not file_url:
            raise ValueError("no subtitle file url")
        raw = _sub_fetch(file_url, referer=referer)
        if file_url.lower().split("?")[0].endswith(".zip") or raw[:2] == b"PK":
            srt = _pick_from_zip(raw, season, episode)
            if not srt:
                raise ValueError("no matching srt in zip")
        else:
            srt = raw
        srt = _to_utf8(srt)
    except Exception:
        idx[key] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None
    with open(os.path.join(SUB_CACHE_DIR, key + ".srt"), "wb") as f:
        f.write(srt)
    idx[key] = {"at": now}
    _sub_index_save(idx)
    return srt


def _msone_file_url(imdb_id, season=None):
    """Returns the direct subtitle file URL for an Msone title, or None.

    Msone post pages are behind Cloudflare which often blocks automated
    fetches — so we check live (with caching) instead of trusting the
    index alone. Returns None quickly on 403/block.
    """
    idx = _sub_index_load()
    now = time.time()
    ck = f"msone_url:{imdb_id}:{season}"
    e = idx.get(ck)
    if e:
        if e.get("miss") and now - e["at"] < MISS_TTL:
            return None
        if e.get("url") and now - e["at"] < SUB_TTL:
            return e["url"], e.get("referer")
    entry = mzone_by_tt().get(imdb_id)
    item = _pick_series(entry, season) if entry else None
    if not item or not item.get("post_url"):
        idx[ck] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None
    post_url = item["post_url"]
    try:
        page = _sub_fetch(post_url, timeout=12, retries=1)
        page_html = page.decode("utf-8", errors="replace")
        if "Just a moment" in page_html or "cf-challenge" in page_html:
            raise ValueError("cloudflare challenge")
        file_url = _msone_download_url(page_html, post_url)
        if not file_url:
            raise ValueError("no download link")
    except Exception:
        idx[ck] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None
    idx[ck] = {"at": now, "url": file_url, "referer": post_url}
    _sub_index_save(idx)
    return file_url, post_url


def _api_fetch_json(url, timeout=12):
    """Quick JSON GET (for TMDB / WP APIs). No politeness gap."""
    cmd = ["curl", "-sL", "--max-time", str(timeout), "-A", UA, url]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if r.returncode != 0 or not r.stdout:
        raise IOError("api fetch failed")
    return json.loads(r.stdout.decode("utf-8", errors="replace"))


def _norm_title(s):
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _tmdb_title(imdb_id):
    """Returns (title, year, media_type) for an IMDb ID via TMDB.

    Cached for 7 days. Returns (None, None, None) if no API key or
    lookup fails.
    """
    if not TMDB_API_KEY:
        return None, None, None
    idx = _sub_index_load()
    now = time.time()
    ck = f"tmdb:{imdb_id}"
    e = idx.get(ck)
    if e and not e.get("miss") and now - e["at"] < LIVE_URL_TTL:
        return e.get("title"), e.get("year"), e.get("mtype")
    if e and e.get("miss") and now - e["at"] < MISS_TTL:
        return None, None, None
    try:
        url = (f"https://api.themoviedb.org/3/find/{imdb_id}"
               f"?api_key={TMDB_API_KEY}&external_source=imdb_id")
        data = _api_fetch_json(url)
        title = year = mtype = None
        mr = data.get("movie_results") or []
        tr = data.get("tv_results") or []
        if mr:
            title = mr[0].get("title")
            rd = mr[0].get("release_date") or ""
            year = rd[:4] if len(rd) >= 4 else None
            mtype = "movie"
        elif tr:
            title = tr[0].get("name")
            rd = tr[0].get("first_air_date") or ""
            year = rd[:4] if len(rd) >= 4 else None
            mtype = "series"
        if not title:
            raise ValueError("no tmdb match")
        idx[ck] = {"at": now, "title": title, "year": year,
                   "mtype": mtype}
        _sub_index_save(idx)
        return title, year, mtype
    except Exception:
        idx[ck] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None, None, None


def _titles_match(want, have, year=None):
    """Fuzzy title match: all significant words of `want` in `have`,
    plus year match when both known."""
    w = _norm_title(want)
    h = _norm_title(have)
    if not w or not h:
        return False
    # year check
    if year:
        ym = re.search(r"\b(19|20)\d{2}\b", h)
        if ym and ym.group(0) != str(year):
            return False
    ww = [x for x in w.split() if len(x) > 2]
    if not ww:
        return w in h
    hit = sum(1 for x in ww if x in h)
    return hit / len(ww) >= 0.7


def _mm_live_file_url(imdb_id, season=None):
    """Live Movie Mirror subtitle lookup via WP REST API.

    Chain: TMDB title -> WP search -> post page -> ?custom_download=
    SRT URL. Returns (file_url, referer) or None. Results cached.
    """
    idx = _sub_index_load()
    now = time.time()
    ck = f"mm_live:{imdb_id}:{season}"
    e = idx.get(ck)
    if e:
        if e.get("miss") and now - e["at"] < MISS_TTL:
            return None
        if e.get("url") and now - e["at"] < LIVE_URL_TTL:
            return e["url"], e.get("referer")
    try:
        title, year, _mtype = _tmdb_title(imdb_id)
        if not title:
            raise ValueError("no tmdb title")
        q = urllib.parse.quote(title)
        data = _api_fetch_json(
            f"{MM_WP_API}/search?search={q}&per_page=10")
        post_url = None
        for r in data:
            rt = html.unescape(r.get("title") or "")
            if not _titles_match(title, rt, year):
                continue
            if season is not None:
                blob = _norm_title(rt)
                s2 = "%02d" % season
                if not (f"season {season}" in blob or f"s{s2}" in blob
                        or f"season{s2}" in blob):
                    continue
            # fetch full post to get canonical link
            p = _api_fetch_json(
                f"{MM_WP_API}/posts/{r.get('id')}")
            post_url = p.get("link")
            break
        if not post_url:
            raise ValueError("no wp match")
        page = _sub_fetch(post_url, timeout=15, retries=2)
        page_html = page.decode("utf-8", errors="replace")
        m = re.search(r"custom_download=(https?[^&\"']+)", page_html)
        if not m:
            raise ValueError("no download link")
        file_url = urllib.parse.unquote(m.group(1))
    except Exception:
        idx[ck] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None
    idx[ck] = {"at": now, "url": file_url, "referer": post_url}
    _sub_index_save(idx)
    return file_url, post_url


def _goat_live_file_url(imdb_id, season=None):
    """Live Team GOAT subtitle lookup.

    Chain: TMDB title -> homepage title list -> /release/ page ->
    wp.malayalamsubtitles.in/download/<id> SRT URL.
    Returns (file_url, referer) or None. Results cached.
    """
    idx = _sub_index_load()
    now = time.time()
    ck = f"goat_live:{imdb_id}:{season}"
    e = idx.get(ck)
    if e:
        if e.get("miss") and now - e["at"] < MISS_TTL:
            return None
        if e.get("url") and now - e["at"] < LIVE_URL_TTL:
            return e["url"], e.get("referer")
    try:
        title, year, _mtype = _tmdb_title(imdb_id)
        if not title:
            raise ValueError("no tmdb title")
        # homepage embeds all ~500 titles; cache it 1h
        hck = "goat_home_html"
        he = idx.get(hck)
        home_html = None
        if he and he.get("html") and now - he["at"] < 3600:
            home_html = he["html"]
        else:
            raw = _sub_fetch(GOAT_HOME, timeout=15, retries=2)
            home_html = raw.decode("utf-8", errors="replace")
            idx[hck] = {"at": now, "html": home_html[:600000]}
            _sub_index_save(idx)
        release_url = None
        pat = re.compile(
            r'<a href="(/release/[^"]+)"><p class="movie-name name">'
            r"([^<]{3,120})</p>", re.I)
        for m in pat.finditer(home_html):
            slug, t = m.group(1), html.unescape(m.group(2))
            if not _titles_match(title, t, year):
                continue
            if season is not None:
                blob = _norm_title(t)
                s2 = "%02d" % season
                if not (f"season {season}" in blob or f"s{s2}" in blob
                        or f"season{s2}" in blob):
                    continue
            release_url = urllib.parse.urljoin(GOAT_HOME, slug)
            break
        if not release_url:
            raise ValueError("no goat match")
        page = _sub_fetch(release_url, timeout=15, retries=2)
        page_html = page.decode("utf-8", errors="replace")
        dm = re.search(
            r"https://wp\.malayalamsubtitles\.in/download/\d+/?",
            page_html)
        if not dm:
            raise ValueError("no download link")
        file_url = dm.group(0)
    except Exception:
        idx[ck] = {"at": now, "miss": True}
        _sub_index_save(idx)
        return None
    idx[ck] = {"at": now, "url": file_url, "referer": release_url}
    _sub_index_save(idx)
    return file_url, release_url


def _has_subtitle(src, imdb_id, season=None):
    """Fast index-only check: does this source list a subtitle?

    Falls back to live site search (cached) when the saved index
    misses, so newly posted subtitles appear without waiting for
    the next data refresh.
    """
    if src == "mm":
        e = mm_by_tt().get(imdb_id)
        if e:
            item = _pick_series(e, season)
            if item and item.get("sub_url"):
                return True
        # live fallback
        return bool(_mm_live_file_url(imdb_id, season))
    elif src == "goat":
        e = goat_by_tt().get(imdb_id)
        if e:
            item = _pick_series(e, season)
            if item and item.get("sub_url"):
                return True
        # live fallback
        return bool(_goat_live_file_url(imdb_id, season))
    elif src == "msone":
        # Msone needs a live check (Cloudflare) — the file URL doubles
        # as the availability signal.
        return bool(_msone_file_url(imdb_id, season))
    else:
        return False


SUB_SOURCES = [
    ("mm", "Movie Mirror"),
    ("goat", "Team GOAT"),
    ("msone", "Msone"),
]


def _msone_official_entries(vtype, rid):
    """Fetch subtitles from the official Msone addon (pass-through URLs).

    The official addon uses download-manager URLs that bypass Cloudflare,
    so this works for Msone-only titles our local data can't fetch.
    URLs are signed and may expire — always fetch fresh, never cache.
    Tries curl first, then Python urllib as fallback (different TLS
    fingerprint in case Cloudflare blocks one client).
    """
    url = (f"{MSONE_OFFICIAL_API}/subtitles/{vtype}/"
           f"{urllib.parse.quote(rid)}.json")
    data = None
    # attempt 1: curl
    try:
        cmd = ["curl", "-sL", "--max-time", "20", "-A", UA, url]
        r = subprocess.run(cmd, capture_output=True, timeout=30)
        if r.returncode == 0 and r.stdout:
            data = json.loads(r.stdout.decode("utf-8", errors="replace"))
    except Exception:
        data = None
    # attempt 2: python urllib (different TLS fingerprint)
    if data is None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            data = None
    if not data:
        return []
    try:
        out = []
        for s in data.get("subtitles", []):
            surl = s.get("url")
            if not surl:
                continue
            entry = {
                "id": s.get("id", ""),
                "url": surl,
                "lang": s.get("lang", "mal"),
            }
            # Preserve label if present (TV apps need it to display)
            if s.get("label"):
                entry["label"] = s["label"]
            out.append(entry)
        return out
    except Exception:
        return []


@app.route("/debug/msone/<rid>")
def debug_msone(rid):
    """Diagnostic: test official Msone addon connectivity from this server."""
    url = (f"{MSONE_OFFICIAL_API}/subtitles/movie/"
           f"{urllib.parse.quote(rid)}.json")
    info = {"url": url}
    # curl attempt
    try:
        cmd = ["curl", "-sL", "--max-time", "15", "-A", UA, "-w",
               "\n%{http_code}", url]
        r = subprocess.run(cmd, capture_output=True, timeout=25)
        out = r.stdout.decode("utf-8", errors="replace")
        info["curl_rc"] = r.returncode
        info["curl_http"] = out.strip().split("\n")[-1] if out else None
        info["curl_bytes"] = len(r.stdout)
        info["curl_stderr"] = r.stderr.decode("utf-8",
                                              errors="replace")[:200]
    except Exception as e:
        info["curl_error"] = str(e)[:200]
    # urllib attempt
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
        info["urllib_http"] = resp.status
        info["urllib_bytes"] = len(raw)
    except Exception as e:
        info["urllib_error"] = str(e)[:200]
    return jsonify(info)


# ---------------- addon 1: SM MAL CAT+SUB ----------------
@app.route("/manifest.json")
def manifest():
    base = request.url_root.rstrip("/")
    return jsonify({
        "id": "com.smmal.catsub.v2",
        "version": "2.4.43",
        "name": "Suresh Mulla MAL CATALOG v2",
        "logo": f"{base}/static/logo.png",
        "description": "Malayalam movies, series & documentaries catalog "
                       "(Msone + Movie Mirror + Team GOAT combined) WITH "
                       "Malayalam subtitles from all three sites. Live search: "
                       "new subtitles appear automatically.",
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb:", "smcs:"],
        "resources": ["catalog", "meta"],
        "catalogs": [
            {"type": c["type"], "id": c["id"], "name": c["name"],
             "extra": [{"name": "skip", "isRequired": False},
                       {"name": "search", "isRequired": False}]}
            for c in smc_catalog_defs()
        ],
    })


@app.route("/catalog/<ctype>/<cid>.json")
@app.route("/catalog/<ctype>/<cid>/skip=<int:skip>.json")
@app.route("/catalog/<ctype>/<cid>/search=<path:search>.json")
def catalog(ctype, cid, skip=0, search=None):
    if search is None:
        search = request.args.get("search")
    cat = next((c for c in _all_cat_defs() if c["id"] == cid), None)
    if not cat:
        return jsonify({"metas": []}), 404
    try:
        metas = smc_metas(cid)
        if search:
            q = search.lower()
            metas = [m for m in metas
                     if q in (m.get("name") or "").lower()]
    except Exception as e:
        return jsonify({"metas": [], "error": str(e)}), 502
    if "skip" not in request.view_args:
        try:
            skip = int(request.args.get("skip", "0"))
        except ValueError:
            skip = 0
    return jsonify({"metas": metas[skip:skip + 100]})


@app.route("/meta/<mtype>/<mid>.json")
def meta(mtype, mid):
    base = request.url_root.rstrip("/")
    if mid == "smcs:status":
        return jsonify({"meta": _status_meta(detail=True)})
    for t in TILES:
        if mid == f"smcs:tile_{t['tile']}":
            if t["tile"] == "movies":
                items = [it for it in all_items() if it["media"] == "movie"]
            elif t["tile"] == "series":
                items = [it for it in all_items() if it["media"] == "tv"]
            else:
                items = [it for it in all_items()
                         if it["media"] == "movie" and is_doc(it)]
            return jsonify({"meta": {
                "id": mid,
                "type": "movie",
                "name": t["name"],
                "poster": f"{base}/static/tiles/{t['file']}",
                "background": f"{base}/static/tiles/{t['file']}",
                "description": (f"{t['desc']}\n\n{len(items)} titles."
                                f"\n\nNewest:\n{_top_lines(items)}").strip(),
            }})
    cat = next((c for c in _all_cat_defs() if c["id"] == mid), None)
    if cat:
        items = _items_for_cat(cat)
        first = items[0] if items else None
        meta = {
            "id": cat["id"],
            "type": cat["type"],
            "name": cat["name"],
            "poster": (_img(POSTER, first.get("poster_path"))
                       if first else None),
            "background": (_img(BG, first.get("backdrop_path"))
                           if first else None),
            "description": (f"{len(items)} titles in {cat['name']}."
                            f"\n\nTop titles:\n{_top_lines(items)}").strip(),
        }
        return jsonify({"meta": {k: v for k, v in meta.items() if v}})
    it = mega_by_id().get(mid)
    if not it:
        # look up live new-release items (msone/goat/mm rows) by any id
        for fn in (_live_msone_releases, _live_goat_releases,
                  _live_mm_releases):
            try:
                for cand in fn():
                    if cand.get("card_id") == mid:
                        it = cand
                        break
                if it:
                    break
            except Exception:
                pass
    if not it:
        # Fallback: check mm_data.json (for docs like Hormuz not in mega)
        try:
            for e in mm_items():
                for dit in e.get("items", [e]):
                    if dit.get("card_id") == mid:
                        it = dit
                        break
                if it:
                    break
        except Exception:
            pass
    if not it:
        return jsonify({"meta": {}})
    meta = _to_meta(it, with_videos=True, detail=True)
    meta = {k: v for k, v in meta.items() if v}
    return jsonify({"meta": meta})


def _parse_rid(vtype, rid):
    """Returns (imdb_id, season, episode) or None."""
    rid = urllib.parse.unquote(rid)
    parts = rid.split(":")
    imdb_id = parts[0]
    if not re.match(r"^tt\d+$", imdb_id):
        return None
    season = episode = None
    if vtype == "series" and len(parts) >= 3:
        try:
            season, episode = int(parts[1]), int(parts[2])
        except ValueError:
            return None
    return imdb_id, season, episode


def _subtitle_entries(prefix, vtype, rid):
    parsed = _parse_rid(vtype, rid)
    if not parsed:
        return []
    imdb_id, season, _episode = parsed
    base = request.url_root.rstrip("/")
    out = []
    idx = None
    for src, _label in SUB_SOURCES:
        if not _has_subtitle(src, imdb_id, season):
            continue
        key = _sub_key(src, rid)
        # remember rid -> key so /srt can resolve lazily on first hit
        if idx is None:
            idx = _sub_index_load()
        if ("rid:" + key) not in idx:
            idx["rid:" + key] = urllib.parse.unquote(rid)
            _sub_index_save(idx)
        # TV-compatible format: "Malayalam - Movie Name" (short for TV space)
        # lang MUST contain "Malayalam" for Stremio/TV language detection!
        prefix_map = {"goat": "goat", "mm": "moviemirror", "msone": "msone"}
        # Look up movie name from data
        movie_name = ""
        try:
            if src == "mm":
                e = mm_by_tt().get(imdb_id)
                if e:
                    item = _pick_series(e, season)
                    if item:
                        movie_name = item.get("name_en") or item.get("name_ml") or ""
            elif src == "goat":
                e = goat_by_tt().get(imdb_id)
                if e:
                    item = _pick_series(e, season)
                    if item:
                        movie_name = item.get("name_en") or item.get("name_ml") or ""
        except Exception:
            pass
        base_label = f"Malayalam - {movie_name}" if movie_name else "Malayalam"
        out.append({
            "id": f"{prefix_map.get(src, src)}-{imdb_id}",
            "url": f"{base}{prefix}/srt/{src}/{key}.srt",
            "lang": base_label,
        })
    # Official Msone addon (pass-through) — covers Msone-only titles
    # that Cloudflare blocks us from fetching directly.
    # Only call if no local subtitles found (saves HTTP request time)
    if not out:
        out.extend(_msone_official_entries(vtype, rid))
    return out


def _serve_srt(src, key):
    if src not in ("mm", "goat", "msone"):
        return jsonify({"error": "not found"}), 404
    if not re.match(r"^[A-Za-z0-9_]+$", key):
        return jsonify({"error": "not found"}), 404
    if not key.startswith(src + "_"):
        return jsonify({"error": "not found"}), 404
    path = os.path.join(SUB_CACHE_DIR, key + ".srt")
    if not os.path.exists(path):
        # first hit: resolve rid back from the mapping stored at
        # subtitles time, download, and cache
        rid = _sub_index_load().get("rid:" + key)
        if not rid:
            return jsonify({"error": "not found"}), 404
        parsed = _parse_rid("series", rid)
        if not parsed:
            return jsonify({"error": "not found"}), 404
        imdb_id, season, episode = parsed
        if not _resolve_subtitle(src, rid, imdb_id, season, episode):
            return jsonify({"error": "not found"}), 404
    with open(path, "rb") as f:
        data = f.read()
    return Response(data, content_type="text/plain; charset=utf-8",
                    headers={"Access-Control-Allow-Origin": "*"})


@app.route("/subtitles/<vtype>/<rid>.json")
@app.route("/subtitles/<vtype>/<rid>/<params>.json")
@app.route("/subtitles/<vtype>/<rid>/<path:params>")
def subtitles(vtype, rid, params=None):
    import time
    start = time.time()
    ua = request.headers.get("User-Agent", "?")[:80]
    print(f"[SUB] {vtype}/{rid} UA:{ua}", flush=True)
    resp = jsonify({"subtitles": _subtitle_entries("", vtype, rid)})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    print(f"[SUB] done in {time.time()-start:.2f}s", flush=True)
    return resp


@app.route("/srt/<src>/<key>.srt")
def srt(src, key):
    return _serve_srt(src, key)


# ---------------- /sub: standalone subtitle addon ----------------
@app.route("/sub/manifest.json")
def sub_manifest():
    base = request.url_root.rstrip("/")
    resp = jsonify({
        "id": "org.sm.malsub.tv",
        "version": "2.0.0",
        "name": "SM MAL SUB",
        "description": "Malayalam subtitles from Movie Mirror + Team GOAT "
                       "+ Msone (official addon). Live search: new subtitles "
                       "appear automatically. Subtitles only — video "
                       "comes from your own sources.",
        "resources": ["subtitles"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False, "p2p": False},
    })
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    return resp


@app.route("/sub/subtitles/<vtype>/<rid>.json")
@app.route("/sub/subtitles/<vtype>/<rid>/<params>.json")
@app.route("/sub/subtitles/<vtype>/<rid>/<path:params>")
def sub_subtitles(vtype, rid, params=None):
    import time
    start = time.time()
    ua = request.headers.get("User-Agent", "?")[:80]
    print(f"[SUB] /sub {vtype}/{rid} UA:{ua}", flush=True)
    resp = jsonify({"subtitles": _subtitle_entries("/sub", vtype, rid)})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    print(f"[SUB] /sub done in {time.time()-start:.2f}s", flush=True)
    return resp


@app.route("/sub/srt/<src>/<key>.srt")
def sub_srt(src, key):
    return _serve_srt(src, key)


# ---------------- /goatmm: GOAT+MM-only subtitle addon (TV) ----------------
def _goatmm_entries(vtype, rid):
    """Team GOAT + Movie Mirror subtitles only — no Msone, no official
    pass-through. Separate addon id so TV apps treat it as a fresh addon."""
    parsed = _parse_rid(vtype, rid)
    if not parsed:
        return []
    imdb_id, season, _episode = parsed
    base = request.url_root.rstrip("/")
    out = []
    idx = None
    for src, label in (("mm", "Movie Mirror"), ("goat", "Team GOAT")):
        if not _has_subtitle(src, imdb_id, season):
            continue
        key = _sub_key(src, rid)
        # remember rid -> key so /goatmm/srt can resolve lazily on first hit
        if idx is None:
            idx = _sub_index_load()
        if ("rid:" + key) not in idx:
            idx["rid:" + key] = urllib.parse.unquote(rid)
            _sub_index_save(idx)
        out.append({
            "id": f"gmsub:{src}:{rid}",
            "url": f"{base}/goatmm/srt/{src}/{key}.srt",
            "lang": "mal",
            "label": f"Malayalam [{label}]",
        })
    return out


@app.route("/goatmm/manifest.json")
def goatmm_manifest():
    base = request.url_root.rstrip("/")
    resp = jsonify({
        "id": "org.sm.goatmm.tv",
        "version": "1.0.0",
        "name": "GOAT MM SUB TV",
        "description": "Malayalam subtitles from Team GOAT + Movie Mirror.",
        "resources": ["subtitles"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False, "p2p": False},
    })
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    return resp


@app.route("/goatmm/subtitles/<vtype>/<rid>.json")
def goatmm_subtitles(vtype, rid):
    resp = jsonify({"subtitles": _goatmm_entries(vtype, rid)})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    return resp


@app.route("/goatmm/srt/<src>/<key>.srt")
def goatmm_srt(src, key):
    if src not in ("mm", "goat"):
        return jsonify({"error": "not found"}), 404
    resp = _serve_srt(src, key)
    # _serve_srt may return a tuple (jsonify, 404) — only touch real Responses
    if hasattr(resp, "headers"):
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Headers"] = "*"
    return resp


# ------------------------------------------------------------------
# Malayalam community posters with a composited rating strip.
# _ML_INDEX maps imdb_id -> (poster_url, source) built from the data
# files' ml_poster fields; _ML_RATINGS maps imdb_id -> the strip
# values (IMDb rating, Metascore, RT critics). The /mlposter/ route
# fetches the community poster, draws the strip and serves the JPEG;
# any failure redirects to the RPDB poster so a poster never breaks.
_ML_INDEX = None
_ML_RATINGS = None
_ML_CACHE = {}
_MLBG_CACHE = {}
_ML_BG = None
_ML_LOCK = threading.Lock()


def _ml_load():
    global _ML_INDEX, _ML_RATINGS, _ML_BG
    if _ML_INDEX is not None:
        return
    idx, rats, bgidx = {}, {}, {}
    try:
        import glob as _glob
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "data")
        for path in _glob.glob(os.path.join(base, "*.json")):
            try:
                data = json.load(open(path))
            except Exception:
                continue
            stack = [data]
            while stack:
                o = stack.pop()
                if isinstance(o, dict):
                    iid = o.get("imdb_id")
                    if not iid:
                        _m = re.search(r"tt\d{7,}",
                                       str(o.get("card_id") or ""))
                        iid = _m.group(0) if _m else None
                    _bp = o.get("backdrop_path")
                    if iid and _bp:
                        _old = bgidx.get(iid)
                        # Prefer a TMDB path over a full URL: mzone
                        # stores MetaHub URLs for titles where mega
                        # holds the proper TMDB backdrop.
                        if _old is None or (
                                str(_old).startswith("http")
                                and not str(_bp).startswith("http")):
                            bgidx[iid] = _bp
                    if o.get("ml_poster") and iid and iid not in idx:
                        idx[iid] = (o["ml_poster"], o.get("ml_src") or "")
                    if iid and iid not in rats:
                        ob = o.get("omdb") or {}
                        mb = o.get("mdb") or {}
                        rt = ob.get("rt")
                        if rt is None:
                            rt = mb.get("tomatoes")
                        genre = (ob.get("genre")
                                 or "").split(",")[0].strip()
                        if not genre:
                            gids = o.get("genre_ids") or []
                            if gids:
                                genre = TMDB_GENRES.get(gids[0], "")
                        if genre == "Science Fiction":
                            genre = "Sci-Fi"
                        rats[iid] = {
                            "imdb": ob.get("imdbRating"),
                            "meta": ob.get("metascore"),
                            "rt": rt,
                            "audience": mb.get("audience"),
                            "trakt": mb.get("trakt"),
                            "letterboxd": mb.get("letterboxd"),
                            "genre": genre,
                        }
                    stack.extend(o.values())
                elif isinstance(o, list):
                    stack.extend(o)
    except Exception:
        pass
    _ML_INDEX, _ML_RATINGS = idx, rats
    _ML_BG = bgidx


def _ml_lookup(iid):
    _ml_load()
    return (_ML_INDEX or {}).get(iid)


def _ml_bg_lookup(iid):
    _ml_load()
    return (_ML_BG or {}).get(iid)


def _band_data(iid):
    """(genre, entries) for the poster band: every rating we hold,
    in display order, formatted as in the user-approved sample
    (2026-10-27): IMDb x/10, Meta %, RT %, Audience %, Trakt %,
    Letterboxd x/5 — one row, band appended BELOW the poster."""
    _ml_load()
    r = (_ML_RATINGS or {}).get(iid) or {}
    entries = []
    if r.get("imdb") and r["imdb"] != "N/A":
        entries.append(("imdb", f"{r['imdb']}/10"))
    if r.get("meta") and r["meta"] != "N/A":
        entries.append(("meta", f"{r['meta']}%"))
    if r.get("rt") is not None:
        entries.append(("rt", f"{r['rt']}%"))
    if r.get("audience") is not None:
        entries.append(("audience", f"{r['audience']}%"))
    if r.get("trakt") is not None:
        entries.append(("trakt", f"{r['trakt']}%"))
    if r.get("letterboxd") is not None:
        entries.append(("letterboxd", f"{r['letterboxd']}/5"))
    return r.get("genre") or "", entries


def _strip_font(name, size):
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "static")
    for cand in (name, "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(os.path.join(base, cand), size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fit_font(name, text, target_w, start):
    size = start
    while size > 8:
        f = _strip_font(name, size)
        if f.getlength(text) <= target_w:
            return f
        size -= 2
    return _strip_font(name, 8)


def _draw_band(img, genre, entries):
    """Append a dark band BELOW the poster and draw genre + every
    rating with its agency symbol (user-approved sample design,
    2026-10-27). One row; content scales down until it fits.
    Poster pixels are never resized — full source clarity."""
    BAND = (24, 26, 31)
    w, h = img.size
    band_h = int(h * 0.118)
    canvas = Image.new("RGB", (w, h + band_h), BAND)
    canvas.paste(img.convert("RGB"), (0, 0))
    S = 3
    W, H = w * S, band_h * S

    def render(fs_frac, use_entries):
        strip = Image.new("RGB", (W, H), BAND)
        d = ImageDraw.Draw(strip)
        fs = H * fs_frac
        f_genre = _strip_font("LiberationSans-Bold.ttf", fs)
        f_val = _strip_font("LiberationSans-Bold.ttf", fs)
        icon = fs * 1.12
        cy = H // 2
        pad = W * 0.040
        gap_g = fs * 0.62
        gap_iv = fs * 0.24

        def text_w(s, f):
            return d.textlength(s, font=f)

        def text(x, s, f):
            bb = d.textbbox((0, 0), s, font=f)
            d.text((x, cy - (bb[3] - bb[1]) / 2 - bb[1]), s, font=f,
                   fill=(255, 255, 255))
            return text_w(s, f)

        def imdb_box(x):
            n = int(icon)
            box = Image.new("RGB", (n, n))
            bd = ImageDraw.Draw(box)
            y1, y2 = (250, 214, 90), (245, 197, 24)
            for yy in range(n):
                t = yy / max(1, n - 1)
                c = tuple(int(y1[i] + (y2[i] - y1[i]) * t) for i in range(3))
                bd.line([(0, yy), (n, yy)], fill=c)
            f = _fit_font("LiberationSans-Bold.ttf", "IMDb",
                          n * 0.82, int(n * 0.62))
            bb = bd.textbbox((0, 0), "IMDb", font=f)
            bd.text(((n - (bb[2] - bb[0])) / 2 - bb[0],
                     (n - (bb[3] - bb[1])) / 2 - bb[1]),
                    "IMDb", font=f, fill=(0, 0, 0))
            mask = Image.new("L", (n, n), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, n - 1, n - 1], radius=int(n * 0.16), fill=255)
            strip.paste(box, (int(x), int(cy - n / 2)), mask)

        def meta_circle(x):
            top = cy - icon / 2
            d.ellipse([x, top, x + icon, top + icon], fill=(255, 207, 61))
            r = max(2, int(icon * 0.055))
            d.ellipse([x + r, top + r, x + icon - r, top + icon - r],
                      fill=(13, 34, 64))
            f = _fit_font("LiberationSans-BoldItalic.ttf", "m",
                          icon * 0.68, int(icon * 0.85))
            tw = d.textlength("m", font=f)
            bb = d.textbbox((0, 0), "m", font=f)
            d.text((x + (icon - tw) / 2, cy - (bb[3] - bb[1]) / 2 - bb[1]),
                   "m", font=f, fill=(255, 255, 255))

        def tomato(x):
            th = icon * 0.86
            ty = cy - th / 2 + icon * 0.06
            d.ellipse([x, ty, x + icon, ty + th], fill=(250, 50, 10))
            ccx, ccy = x + icon / 2, ty + th * 0.10
            pts = []
            for i in range(10):
                ang = -math.pi / 2 + i * math.pi / 5
                rad = icon * 0.26 if i % 2 == 0 else icon * 0.12
                pts.append((ccx + rad * math.cos(ang),
                            ccy + rad * math.sin(ang) * 0.62))
            d.polygon(pts, fill=(33, 171, 81))

        def splat(x):
            rnd = random.Random(7)
            pts = []
            for i in range(28):
                ang = i * math.pi / 14
                rad = icon * (0.46 if i % 2 == 0
                              else 0.30 + rnd.random() * 0.08)
                pts.append((x + icon / 2 + rad * math.cos(ang),
                            cy + rad * math.sin(ang)))
            d.polygon(pts, fill=(0, 190, 70))

        def popcorn(x):
            bw, bh = icon * 0.95, icon * 0.92
            bx, by = x + (icon - bw) / 2, cy - bh / 2
            for (px, py, pr) in ((0.24, 0.10, 0.21), (0.50, 0.02, 0.25),
                                 (0.76, 0.10, 0.21), (0.37, 0.18, 0.20),
                                 (0.63, 0.18, 0.20)):
                d.ellipse([bx + bw * px - bw * pr, by + bh * py - bw * pr,
                           bx + bw * px + bw * pr, by + bh * py + bw * pr],
                          fill=(255, 236, 170))
            top_w, bot_w = bw, bw * 0.72
            x0 = bx + (bw - top_w) / 2
            x3 = bx + (bw - bot_w) / 2
            y0, y1 = by + bh * 0.26, by + bh
            d.polygon([(x0, y0), (x0 + top_w, y0),
                       (x3 + bot_w, y1), (x3, y1)], fill=(245, 245, 245))
            for i in range(3):
                t0, t1 = 0.16 + i * 0.28, 0.30 + i * 0.28
                d.polygon([(x0 + top_w * t0, y0), (x0 + top_w * t1, y0),
                           (x3 + bot_w * t1, y1), (x3 + bot_w * t0, y1)],
                          fill=(230, 40, 40))

        def trakt_box(x):
            n = int(icon)
            mask = Image.new("L", (n, n), 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                [0, 0, n - 1, n - 1], radius=int(n * 0.18), fill=255)
            box = Image.new("RGB", (n, n), (237, 28, 36))
            strip.paste(box, (int(x), int(cy - n / 2)), mask)
            lw = max(3, int(n * 0.13))
            pts = [(x + n * 0.26, cy + n * 0.02),
                   (x + n * 0.43, cy + n * 0.20),
                   (x + n * 0.76, cy - n * 0.24)]
            d.line(pts, fill=(255, 255, 255), width=lw, joint="curve")
            for (px, py) in (pts[0], pts[-1]):
                d.ellipse([px - lw / 2, py - lw / 2,
                           px + lw / 2, py + lw / 2],
                          fill=(255, 255, 255))

        def letterboxd(x):
            dd = icon * 0.52
            gap = icon * 0.10
            total = dd * 3 + gap * 2
            sx = x + (icon * 1.6 - total) / 2
            for i, col in enumerate(((255, 128, 0), (0, 224, 84),
                                     (64, 188, 244))):
                cx0 = sx + i * (dd + gap)
                d.ellipse([cx0, cy - dd / 2, cx0 + dd, cy + dd / 2],
                          fill=col)
            return icon * 1.6

        ICON_W = {"imdb": lambda: icon, "meta": lambda: icon,
                  "rt": lambda: icon, "audience": lambda: icon,
                  "trakt": lambda: icon, "letterboxd": lambda: icon * 1.6}
        DRAW = {"imdb": imdb_box, "meta": meta_circle,
                "audience": popcorn, "trakt": trakt_box,
                "letterboxd": letterboxd}

        def draw_rt(x, val):
            tomato(x) if val >= 60 else splat(x)

        total = pad
        if genre:
            total += text_w(genre, f_genre) + gap_g
        for kind, val in use_entries:
            total += ICON_W[kind]() + gap_iv + text_w(val, f_val) + gap_g
        return strip, total, (text, DRAW, draw_rt, ICON_W, pad, gap_g,
                              gap_iv, f_genre, f_val)

    entries = list(entries)
    frac = 0.50
    while True:
        strip, total, ctx = render(frac, entries)
        if total <= W * 0.98 or frac <= 0.13:
            break
        frac -= 0.02
    text, DRAW, draw_rt, ICON_W, pad, gap_g, gap_iv, f_genre, f_val = ctx
    d = ImageDraw.Draw(strip)
    x = pad
    if genre:
        bb = d.textbbox((0, 0), genre, font=f_genre)
        d.text((x, H // 2 - (bb[3] - bb[1]) / 2 - bb[1]), genre,
               font=f_genre, fill=(255, 255, 255))
        x += d.textlength(genre, font=f_genre) + gap_g
    for kind, val in entries:
        if kind == "rt":
            draw_rt(x, float(val.rstrip("%")))
        else:
            DRAW[kind](x)
        x += ICON_W[kind]() + gap_iv
        bb = d.textbbox((0, 0), val, font=f_val)
        d.text((x, H // 2 - (bb[3] - bb[1]) / 2 - bb[1]), val,
               font=f_val, fill=(255, 255, 255))
        x += d.textlength(val, font=f_val) + gap_g
    strip = strip.resize((w, band_h), Image.LANCZOS)
    canvas.paste(strip, (0, h))
    return canvas



@app.route("/mlposter/<iid>.jpg")
def mlposter(iid):
    rpdb = ("https://api.ratingposterdb.com/t0-free-rpdb/imdb/"
            f"poster-default/{iid}.jpg?fallback=true")
    if not _PIL_OK or not re.fullmatch(r"tt\d{7,}", iid or ""):
        return Response(status=302, headers={"Location": rpdb})
    with _ML_LOCK:
        hit = _ML_CACHE.get(iid)
    if hit:
        return Response(hit, mimetype="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})
    entry = _ml_lookup(iid)
    if not entry:
        return Response(status=302, headers={"Location": rpdb})
    try:
        url = entry[0]
        parts = urllib.parse.urlsplit(url)
        req = urllib.request.Request(
            url, headers={"User-Agent": UA,
                          "Referer": f"{parts.scheme}://{parts.hostname}/"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        genre, entries = _band_data(iid)
        # Portrait cards: Genre + IMDb + Meta + RT only (user
        # 2026-10-27); the full set lives on the landscape backdrop.
        entries = [e for e in entries
                   if e[0] in ("imdb", "meta", "rt")]
        if genre or entries:
            img = _draw_band(img, genre, entries)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=93)
        out = buf.getvalue()
    except Exception as e:
        print(f"[mlposter] error {iid}: {e}", flush=True)
        return Response(status=302, headers={"Location": rpdb})
    with _ML_LOCK:
        if len(_ML_CACHE) > 150:
            for k in list(_ML_CACHE)[:75]:
                _ML_CACHE.pop(k, None)
        _ML_CACHE[iid] = out
    return Response(out, mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})


# ---------------- PostersPlus card posters ----------------
# Catalog cards carry PostersPlus posters (user decision 2026-10-28:
# frosted strip, Genre + IMDb + RT + Meta, no year - the user's own
# edited template). The addon serves them through this route instead
# of hotlinking PostersPlus: if PostersPlus is unreachable or answers
# badly, the route redirects to our own RPDB poster, so cards fall
# back to our posters automatically (user: "PostersPlus illenkil
# nammudethu thanne varanam"). Successful renders are cached in
# memory; a failure arms a short window where requests redirect
# immediately instead of each waiting on a dead service.
_PP_TPL = (
    "https://postersplus.slokker.cc/poster?tmdb_id=&imdb_id={iid}"
    "&stremio_id={iid}&type={typ}&shape=poster&pc=stremio_tv_nuvio"
    "&tg=off&bgr=off&sm=notch&_vpcb=0&_vcsa=2.50&_vcl=1&_sm=sash"
    "&_art=original&bp=top_left&_bs=1.50&_is=1.50&_lp=right"
    "&_ip=bottom_right&_pc=1&_soo10=1&_ws=1&_rb=1"
    "&rb=imdb,tomatoes,metacritic&hy=1&fti=1&irs=fallback&trs=direct"
    "&rdm=4&fr=1&bsoo10=1&bhr=0.075&bfsr=0.60&mw=tk:.01,im:1&tw=im:1"
    "&uoa=1&lp=english,original,neutral,native,native_if_original,text"
    "&fbs=photoreal&cg=0&rsd=0&mo=year,genre,rating&lf=rubik&sws=1"
    "&sbsw=1.40&sbsh=1.20&sbpo=left"
    "&sp=default2,-studio,-director,-cast,-blockbuster,-physical,"
    "premiere%409,true_story%4015"
    "&bdm=7&bg1=chip:4:res:35&_bdm=7&_bg1=tr:4:res:44&bqs=frosted")
_PP_CACHE = {}
_PP_LOCK = threading.Lock()
_PP_FAIL_UNTIL = [0.0]


@app.route("/pp/<typ>/<iid>.jpg")
def pposter(typ, iid):
    rpdb = ("https://api.ratingposterdb.com/t0-free-rpdb/imdb/"
            f"poster-default/{iid}.jpg?fallback=true")
    if typ not in ("movie", "series") \
            or not re.fullmatch(r"tt\d{7,}", iid or ""):
        return Response(status=302, headers={"Location": rpdb})
    key = f"{typ}:{iid}"
    with _PP_LOCK:
        hit = _PP_CACHE.get(key)
    if hit:
        data, ctype = hit
        return Response(data, mimetype=ctype,
                        headers={"Cache-Control": "public, max-age=604800"})
    if time.time() < _PP_FAIL_UNTIL[0]:
        return Response(status=302, headers={"Location": rpdb})
    try:
        url = _PP_TPL.format(iid=iid, typ=typ)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            ctype = r.headers.get_content_type() or "image/webp"
        if not data or not ctype.startswith("image/"):
            raise ValueError("bad postersplus response")
    except Exception as e:
        print(f"[pp] fallback {iid}: {e}", flush=True)
        _PP_FAIL_UNTIL[0] = time.time() + 90
        return Response(status=302, headers={"Location": rpdb})
    with _PP_LOCK:
        if len(_PP_CACHE) > 200:
            for k in list(_PP_CACHE)[:100]:
                _PP_CACHE.pop(k, None)
        _PP_CACHE[key] = (data, ctype)
    return Response(data, mimetype=ctype,
                    headers={"Cache-Control": "public, max-age=604800"})


@app.route("/mlbg/<iid>.jpg")
def mlbg(iid):
    """Landscape backdrop with the FULL rating band below it
    (user 2026-10-27): Genre + IMDb + Meta + RT + Audience +
    Trakt + Letterboxd. Portrait cards carry the short set."""
    plain = None
    if not _PIL_OK or not re.fullmatch(r"tt\d{7,}", iid or ""):
        return Response(status=404)
    bp = _ml_bg_lookup(iid)
    if bp:
        # _img passes a full URL through untouched: mzone data stores
        # MetaHub backdrop URLs, and raw concatenation produced
        # 'w1280https://...' -> redirect to a dead URL -> blank hero
        # on TV (user report 2026-10-30).
        plain = _img("https://image.tmdb.org/t/p/w1280", bp)
    if not plain:
        # No backdrop in the data at all (e.g. Crystal Lake): MetaHub
        # serves a background for most IMDb titles - redirect there
        # instead of returning a blank 404.
        return Response(status=302, headers={
            "Location": "https://live.metahub.space/background/"
                        f"medium/{iid}/img"})
    with _ML_LOCK:
        hit = _MLBG_CACHE.get(iid)
    if hit:
        return Response(hit, mimetype="image/jpeg",
                        headers={"Cache-Control": "public, max-age=604800"})
    try:
        req = urllib.request.Request(plain, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        img = Image.open(io.BytesIO(data)).convert("RGB")
        genre, entries = _band_data(iid)
        if genre or entries:
            img = _draw_band(img, genre, entries)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=93)
        out = buf.getvalue()
    except Exception as e:
        print(f"[mlbg] error {iid}: {e}", flush=True)
        return Response(status=302, headers={"Location": plain})
    with _ML_LOCK:
        if len(_MLBG_CACHE) > 40:
            for k in list(_MLBG_CACHE)[:20]:
                _MLBG_CACHE.pop(k, None)
        _MLBG_CACHE[iid] = out
    return Response(out, mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800"})


# Poster proxy: fetches images from sites that block app User-Agents
# (e.g., moviemirrorsubtitles.com) and serves them to the app
# Usage: /poster/?url=<encoded-image-url>
@app.route("/poster/")
def poster_proxy():
    import base64
    url = request.args.get("url", "")
    if not url:
        return Response("Missing url", status=400)
    # Only allowlist our known image hosts
    allowed = ("moviemirrorsubtitles.com", "malayalamsubtitles.in",
               "malayalamsubtitles.org", "image.tmdb.org")
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.hostname not in allowed:
            return Response("Host not allowed", status=403)
        req = urllib.request.Request(
            url, headers={"User-Agent": UA,
                          "Referer": f"{parts.scheme}://{parts.hostname}/"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
            ctype = r.headers.get("Content-Type", "image/jpeg")
            if len(data) > 5 * 1024 * 1024:  # 5MB limit
                return Response("Image too large", status=413)
            return Response(data, mimetype=ctype,
                            headers={"Cache-Control": "public, max-age=86400"})
    except Exception as e:
        print(f"[poster-proxy] error {url[:60]}: {e}", flush=True)
        return Response("Fetch failed", status=502)


@app.route("/")
def index():
    base = request.host_url.rstrip("/")
    return Response(
        "<h2>SM MAL MERGED by Nandu10 \u2705</h2>"
        "<p>Catalog addon (Stremio / Nuvio):<br>"
        f"<code>{base}/manifest.json</code></p>"
        "<p>Subtitle addon (Stremio / Nuvio):<br>"
        f"<code>{base}/sub/manifest.json</code></p>",
        mimetype="text/html")


# Canary test: returns hard-coded subtitle instantly (<100ms)
# If TV shows this, problem is timing. If not, problem is format/path.
@app.route("/canary/subtitles/<vtype>/<rid>.json")
def canary_subtitles(vtype, rid):
    base = request.url_root.rstrip("/")
    resp = jsonify({"subtitles": [{
        "id": "canary-test",
        "url": f"{base}/canary/test.srt",
        "lang": "mal",
    }]})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/canary/test.srt")
def canary_srt():
    srt = "1\n00:00:01,000 --> 00:00:05,000\nCanary test subtitle\n"
    resp = Response(srt, mimetype="text/plain; charset=utf-8")
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/canary/manifest.json")
def canary_manifest():
    base = request.url_root.rstrip("/")
    resp = jsonify({
        "id": "org.sm.canary",
        "version": "1.0.0",
        "name": "Canary Test",
        "description": "Speed test addon",
        "resources": ["subtitles"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt"],
        "catalogs": [],
        "behaviorHints": {"configurable": False, "p2p": False},
    })
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# Timeout test: artificial delays to find TV's timeout threshold
@app.route("/delay/<int:secs>/subtitles/<vtype>/<rid>.json")
def delay_subtitles(secs, vtype, rid):
    import time
    time.sleep(min(secs, 10))
    resp = jsonify({"subtitles": []})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


# ---------------- startup warmer + live-row refresher ----------------
# The home screen's first load used to pay for everything at once:
# live-row rebuilds (site fetch + TMDB matching), first-time meta
# builds, and per-poster PostersPlus renders - up to ~50s after a
# restart or a cache expiry (user report 2026-10-28). A background
# thread does that work ahead of time: warm the top home rows and
# their posters at boot, then re-run the live builders every 45 min
# (before their 1h cache TTL) so a user request never has to.
_WARM_CIDS = ["smc_status", "smc_new_msone", "smc_new_goat",
              "smc_new_mm", "smc_new_series", "smc_trending_week_m",
              "smc_trending_week_s", "smc_latest_movies",
              "smc_latest_series", "smc_ko_new_m", "smc_ko_new_s"]


def _warm_once():
    for cid in _WARM_CIDS:
        try:
            smc_metas(cid)
        except Exception:
            pass
    # Pre-render the top rows' PostersPlus posters through our own
    # /pp/ route so their first paint is a cache hit.
    try:
        seen = set()
        for cid in ("smc_new_msone", "smc_new_goat", "smc_new_mm",
                    "smc_new_series"):
            for m in smc_metas(cid)[:6]:
                u = m.get("poster") or ""
                if "/pp/" in u and u not in seen:
                    seen.add(u)
                    try:
                        req = urllib.request.Request(
                            u, headers={"User-Agent": UA})
                        urllib.request.urlopen(req, timeout=15).read()
                    except Exception:
                        pass
    except Exception:
        pass


def _warmer_loop():
    _warm_once()
    while True:
        time.sleep(45 * 60)
        try:
            _live_msone_releases()
            _live_goat_releases()
            _live_mm_releases()
            _trending_week("movie")
            _trending_week("tv")
        except Exception:
            pass


threading.Thread(target=_warmer_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
