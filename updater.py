import os
import re
import io
import zipfile
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET
import pandas as pd
import requests
import unicodedata
import openpyxl

RETENTION_DAYS_PAST = 3
RETENTION_DAYS_FUTURE = 15

AUTH_URL = "https://epg.tapkit.warnermedia.com/api/security/oauth/token"
BASE_DAILY_URL = "https://epg.tapkit.warnermedia.com/api/daily/shows?feedId={feed_id}&format=xls"
DOWNLOAD_FILE_URL = "https://epg.tapkit.warnermedia.com/api/domain/users/register/downloaded/file"

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_TOKEN = os.environ.get("TMDB_TOKEN", "").strip()

http_session = requests.Session()
http_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*"
})

tmdb_cache = {}
tmdb_show_cache = {}


def clean_unicode(text, preserve_newlines=False):
    if not text:
        return ""
    allowed_controls = {"\n", "\r", "\t"} if preserve_newlines else set()
    cleaned = "".join(
        ch for ch in str(text)
        if ch in allowed_controls or unicodedata.category(ch) not in ("Cf", "Cc", "Co", "Cn")
    )
    cleaned = cleaned.strip()
    if not preserve_newlines:
        cleaned = re.sub(r"^[;,:\s]+", "", cleaned).strip()
    return cleaned


def is_generic_ep_label(val):
    s = clean_unicode(val).lower()
    if not s or s == "nan":
        return True
    return bool(re.match(r"^(episodio|episode|ep\.?|cap[ií]tulo)\s*\d+\b", s))


def extract_part_info(text):
    cleaned = clean_unicode(text)
    if not cleaned:
        return "", ""
    m = re.search(r"[\s\-–—\(\[]*\b(part|parte)\s*(\d+)\b[\)\]]*\s*$", cleaned, flags=re.IGNORECASE)
    if not m:
        return cleaned, ""
    part_num = m.group(2)
    base_title = cleaned[:m.start()].strip(" -–—:/(").strip()
    return base_title, f"Parte {part_num}"


def normalize_title(text):
    cleaned = clean_unicode(text)
    if not cleaned:
        return ""
    nfkd = unicodedata.normalize("NFKD", cleaned)
    no_accent = "".join([c for c in nfkd if not unicodedata.combining(c)])
    clean = no_accent.lower().strip()
    clean = re.sub(r"\bpt\.?\s*(\d+)", r"(\1)", clean)
    clean = re.sub(r"\bpart\.?\s*(\d+)", r"(\1)", clean)
    clean = re.sub(r"[^a-z0-9]", "", clean)
    return clean


def is_generic_synopsis(text):
    s = normalize_title(text)
    if not s or s == "nan":
        return True
    generic_patterns = [
        "conocearobincyburgstarfireravenychicobestia",
        "conocearobincybrogstarfireravenychicobestia",
        "conocearobincybrgstarfireravenychicobestia",
        "conocearobincyborgravenychicobestia",
        "conocearobincyberstarfireravenychicobestia",
        "conocearobincyborgstarfireravenychicobestia",
        "sindudasiguensiendosuperheroesquesalvan",
        "sinopsisnodisponible",
        "nodisponible",
        "sinopsisporconfirmar",
        "porconfirmar",
        "nohaydisponibleunasinopsis",
        "craigysusdosmejoresamigoskelseyjppasanpor",
        "craigysusdosmejoresamigoskelseyypasanpor",
        "craigysusdosmejoresamigoskelseyyjpvivenunaaventura",
        "enlosagrestessuburbiosdelbosque",
    ]
    if any(pat in s for pat in generic_patterns):
        return True
    if "conocearobin" in s and ("cyborg" in s or "starfire" in s or "raven" in s or "bestia" in s):
        return True
    return False


def _tmdb_get(url, headers, params):
    try:
        req_params = dict(params or {})
        req_headers = dict(headers or {})
        if not TMDB_TOKEN and TMDB_API_KEY and "api_key" not in req_params:
            req_params["api_key"] = TMDB_API_KEY
            req_headers.pop("Authorization", None)
        res = http_session.get(url, headers=req_headers, params=req_params, timeout=4)
        if res.status_code == 200:
            return res.json()
    except Exception:
        pass
    return {}


def _get_tmdb_langs(lang="es"):
    if lang == "pt":
        return ["pt-BR"]
    return ["es-MX", "es-ES"]


SERIES_ALIASES = {
    "el mundo de craig": ["Craig of the Creek", "El mundo de Craig"],
    "o mundo de craig": ["Craig of the Creek", "O Mundo de Craig"],
    "los jovenes titanes en accion": ["Teen Titans Go!"],
    "los jóvenes titanes en acción": ["Teen Titans Go!"],
    "el increible mundo de gumball": ["The Amazing World of Gumball"],
    "el increíble mundo de gumball": ["The Amazing World of Gumball"],
    "el maravillosamente extrano mundo de gumball": ["The Wonderfully Weird World of Gumball"],
    "el maravillosamente extraño mundo de gumball": ["The Wonderfully Weird World of Gumball"],
    "un show mas": ["Regular Show"],
    "un show más": ["Regular Show"],
    "escandalosos": ["We Bare Bears"],
    "escandalositos": ["We Bare Bears"],
}


def _resolve_tv_id(series_title, headers, langs_to_try):
    series_title = clean_unicode(series_title)
    cache_key = f"{series_title}|{','.join(langs_to_try)}|tv_id"
    if cache_key in tmdb_show_cache:
        return tmdb_show_cache[cache_key]

    norm_series = normalize_title(series_title)
    search_queries = []
    for alias in SERIES_ALIASES.get(re.sub(r"\s+", " ", re.sub(r"[^a-z0-9áéíóúñ\s]", "", series_title.lower())).strip(), []):
        if alias not in search_queries:
            search_queries.append(alias)
    for q in [series_title, re.sub(r"[:\-].*", "", series_title).strip()]:
        q = clean_unicode(q)
        if q and q not in search_queries:
            search_queries.append(q)

    best_match = None
    best_score = -1

    for tmdb_lang in langs_to_try + ["en-US"]:
        for query in search_queries:
            data = _tmdb_get("https://api.themoviedb.org/3/search/tv", headers, {"query": query, "language": tmdb_lang})
            results = data.get("results") or []
            for item in results[:5]:
                name = clean_unicode(item.get("name") or "")
                orig_name = clean_unicode(item.get("original_name") or "")
                n_name = normalize_title(name)
                n_orig = normalize_title(orig_name)
                n_q = normalize_title(query)
                score = 0
                if norm_series and (n_name == norm_series or n_orig == norm_series):
                    score += 100
                if n_q and (n_name == n_q or n_orig == n_q):
                    score += 80
                if "craig" in norm_series and ("craig" in n_name or "craig" in n_orig):
                    score += 50
                if item.get("first_air_date", "").startswith("2018"):
                    score += 20
                score += min(float(item.get("popularity") or 0) / 10.0, 20)
                if score > best_score:
                    best_score = score
                    best_match = item
            if best_match and best_score >= 140:
                break
        if best_match and best_score >= 140:
            break

    if best_match:
        tv_id = best_match.get("id")
        num_seasons = 10
        if tv_id:
            det = _tmdb_get(f"https://api.themoviedb.org/3/tv/{tv_id}", headers, {})
            if det.get("number_of_seasons"):
                num_seasons = min(int(det["number_of_seasons"]), 15)
        tmdb_show_cache[cache_key] = (tv_id, num_seasons)
        return (tv_id, num_seasons)

    tmdb_show_cache[cache_key] = (None, 0)
    return (None, 0)


def _get_season_episodes_cached(tv_id, season_num, lang_code, headers):
    s_key = f"s|{tv_id}|{season_num}|{lang_code}"
    if s_key in tmdb_cache:
        return tmdb_cache[s_key]
    data = _tmdb_get(f"https://api.themoviedb.org/3/tv/{tv_id}/season/{season_num}", headers, {"language": lang_code})
    eps = data.get("episodes") or []
    tmdb_cache[s_key] = eps
    return eps


def fetch_tmdb_episode_details(series_title, season_str, ep_str, ep_title_en="", ep_title_es="", lang="es"):
    series_title = clean_unicode(series_title)
    ep_title_en = clean_unicode(ep_title_en)
    ep_title_es = clean_unicode(ep_title_es)
    if not series_title or (not TMDB_TOKEN and not TMDB_API_KEY):
        return {}

    langs_to_try = _get_tmdb_langs(lang)
    cache_key = f"{series_title}|{season_str}|{ep_str}|{ep_title_en}|{ep_title_es}|{','.join(langs_to_try)}|ep_details"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    headers = {"accept": "application/json"}
    if TMDB_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_TOKEN}"
    elif TMDB_API_KEY:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"

    tv_id, num_seasons = _resolve_tv_id(series_title, headers, langs_to_try)
    if not tv_id:
        tmdb_cache[cache_key] = {}
        return {}

    s_num = int(float(season_str)) if season_str and str(season_str).replace(".", "", 1).isdigit() else None
    e_num = int(float(ep_str)) if ep_str and str(ep_str).replace(".", "", 1).isdigit() else None

    base_en, _ = extract_part_info(ep_title_en)
    base_es, _ = extract_part_info(ep_title_es)

    raw_candidates = [ep_title_en, ep_title_es, base_en, base_es]
    norm_targets = []
    for t in raw_candidates:
        if t and not is_generic_ep_label(t):
            nt = normalize_title(t)
            if nt and nt not in norm_targets:
                norm_targets.append(nt)

    matched_season = s_num
    matched_ep_num = e_num
    found_by_name = False

    if norm_targets:
        seasons_order = []
        if s_num is not None:
            seasons_order.append(s_num)
        for s in range(1, num_seasons + 1):
            if s not in seasons_order:
                seasons_order.append(s)
        if 0 not in seasons_order:
            seasons_order.append(0)

        for s_check in seasons_order:
            for ref_lang in ["en-US"] + langs_to_try:
                eps_list = _get_season_episodes_cached(tv_id, s_check, ref_lang, headers)
                for idx, ep in enumerate(eps_list, start=1):
                    ep_norm = normalize_title(ep.get("name", ""))
                    if ep_norm and any(ep_norm == nt for nt in norm_targets):
                        matched_season = s_check
                        matched_ep_num = ep.get("episode_number") or idx
                        found_by_name = True
                        break
                if found_by_name:
                    break
            if found_by_name:
                break

        if not found_by_name:
            for s_check in seasons_order:
                for ref_lang in ["en-US"] + langs_to_try:
                    eps_list = _get_season_episodes_cached(tv_id, s_check, ref_lang, headers)
                    for idx, ep in enumerate(eps_list, start=1):
                        ep_norm = normalize_title(ep.get("name", ""))
                        if ep_norm and any((nt in ep_norm or ep_norm in nt) for nt in norm_targets if len(nt) >= 4):
                            matched_season = s_check
                            matched_ep_num = ep.get("episode_number") or idx
                            found_by_name = True
                            break
                    if found_by_name:
                        break
                if found_by_name:
                    break

    best_title = ""
    best_overview = ""
    norm_curr_es = normalize_title(ep_title_es) if ep_title_es and not is_generic_ep_label(ep_title_es) else ""

    if matched_season is None and s_num is not None:
        matched_season = s_num
    if matched_ep_num is None and e_num is not None:
        matched_ep_num = e_num

    if matched_season is not None and matched_ep_num is not None:
        for tmdb_lang in langs_to_try:
            ep_data = _tmdb_get(
                f"https://api.themoviedb.org/3/tv/{tv_id}/season/{matched_season}/episode/{matched_ep_num}",
                headers,
                {"language": tmdb_lang},
            )
            t_name = clean_unicode(ep_data.get("name") or "")
            t_ov = clean_unicode(ep_data.get("overview") or "")

            if not best_title and t_name and not is_generic_ep_label(t_name) and (not norm_curr_es or normalize_title(t_name) != norm_curr_es):
                best_title = t_name
            if not best_overview and t_ov and not is_generic_synopsis(t_ov):
                best_overview = t_ov

            if best_title and best_overview:
                break

        if not best_overview:
            ep_en = _tmdb_get(
                f"https://api.themoviedb.org/3/tv/{tv_id}/season/{matched_season}/episode/{matched_ep_num}",
                headers,
                {"language": "en-US"},
            )
            ov_en = clean_unicode(ep_en.get("overview") or "")
            if ov_en and not is_generic_synopsis(ov_en):
                best_overview = ov_en

    result = {}
    if best_title:
        result["title"] = best_title
    if best_overview:
        result["overview"] = best_overview

    tmdb_cache[cache_key] = result
    return result


def fetch_tmdb_still(series_title, season_str, ep_str, ep_title_en="", ep_title_es="", lang="es"):
    series_title = clean_unicode(series_title)
    ep_title_en = clean_unicode(ep_title_en)
    ep_title_es = clean_unicode(ep_title_es)
    if not series_title:
        return ""

    langs_to_try = _get_tmdb_langs(lang)
    cache_key = f"{series_title}|{season_str}|{ep_str}|{ep_title_en}|{ep_title_es}|still|{','.join(langs_to_try)}"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    if not TMDB_TOKEN and not TMDB_API_KEY:
        return ""

    headers = {"accept": "application/json"}
    if TMDB_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_TOKEN}"
    elif TMDB_API_KEY:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"

    tv_id, num_seasons = _resolve_tv_id(series_title, headers, langs_to_try)
    if not tv_id:
        tmdb_cache[cache_key] = ""
        return ""

    s_num = int(float(season_str)) if season_str and str(season_str).replace(".", "", 1).isdigit() else None
    e_num = int(float(ep_str)) if ep_str and str(ep_str).replace(".", "", 1).isdigit() else None

    base_en, _ = extract_part_info(ep_title_en)
    base_es, _ = extract_part_info(ep_title_es)
    norm_targets = [
        normalize_title(t)
        for t in (ep_title_en, ep_title_es, base_en, base_es)
        if t and not is_generic_ep_label(t)
    ]
    norm_targets = [t for t in norm_targets if t]

    if norm_targets:
        seasons_order = []
        if s_num is not None:
            seasons_order.append(s_num)
        for s in range(1, num_seasons + 1):
            if s not in seasons_order:
                seasons_order.append(s)
        if 0 not in seasons_order:
            seasons_order.append(0)

        for s_check in seasons_order:
            for ref_lang in ["en-US"] + langs_to_try:
                eps_list = _get_season_episodes_cached(tv_id, s_check, ref_lang, headers)
                for ep in eps_list:
                    ep_norm = normalize_title(ep.get("name", ""))
                    if ep_norm and any(ep_norm == nt for nt in norm_targets):
                        still_path = clean_unicode(ep.get("still_path") or "")
                        if still_path:
                            if not still_path.startswith("/"):
                                still_path = "/" + still_path
                            img_url = f"https://media.themoviedb.org/t/p/w500{still_path}"
                            tmdb_cache[cache_key] = img_url
                            return img_url

    if s_num is not None and e_num is not None:
        for tmdb_lang in langs_to_try:
            ep_data = _tmdb_get(
                f"https://api.themoviedb.org/3/tv/{tv_id}/season/{s_num}/episode/{e_num}",
                headers,
                {"language": tmdb_lang},
            )
            still_path = clean_unicode(ep_data.get("still_path") or "")
            if still_path:
                if not still_path.startswith("/"):
                    still_path = "/" + still_path
                img_url = f"https://media.themoviedb.org/t/p/w500{still_path}"
                tmdb_cache[cache_key] = img_url
                return img_url

    tmdb_cache[cache_key] = ""
    return ""


def fetch_tmdb_movie_image(title, alt_title="", lang="es"):
    title = clean_unicode(title)
    alt_title = clean_unicode(alt_title)
    if not (title or alt_title) or (not TMDB_TOKEN and not TMDB_API_KEY):
        return ""

    langs_to_try = _get_tmdb_langs(lang)
    cache_key = f"movie_img|{title}|{alt_title}|{','.join(langs_to_try)}"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    headers = {"accept": "application/json"}
    if TMDB_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_TOKEN}"
    elif TMDB_API_KEY:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"

    queries = []
    for raw_q in [title, alt_title]:
        if not raw_q:
            continue
        q_clean = re.sub(r"\s*\([^)]*\)\s*", " ", raw_q).strip()
        for candidate in (raw_q, q_clean):
            if candidate and candidate not in queries:
                queries.append(candidate)

    for tmdb_lang in langs_to_try + ["en-US"]:
        for q in queries:
            data = _tmdb_get("https://api.themoviedb.org/3/search/movie", headers, {"query": q, "language": tmdb_lang})
            results = data.get("results") or []
            for item in results:
                img_path = clean_unicode(item.get("backdrop_path") or item.get("poster_path") or "")
                if img_path:
                    if not img_path.startswith("/"):
                        img_path = "/" + img_path
                    img_url = f"https://media.themoviedb.org/t/p/w500{img_path}"
                    tmdb_cache[cache_key] = img_url
                    return img_url

    tmdb_cache[cache_key] = ""
    return ""


def is_tmdb_movie(title, alt_title="", lang="es"):
    title = clean_unicode(title)
    alt_title = clean_unicode(alt_title)
    if not (title or alt_title) or (not TMDB_TOKEN and not TMDB_API_KEY):
        return False

    langs_to_try = _get_tmdb_langs(lang)
    cache_key = f"is_movie|{title}|{alt_title}|{','.join(langs_to_try)}"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    headers = {"accept": "application/json"}
    if TMDB_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_TOKEN}"
    elif TMDB_API_KEY:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"

    queries = []
    for raw_q in [title, alt_title]:
        if not raw_q:
            continue
        q_clean = re.sub(r"\s*\([^)]*\)\s*", " ", raw_q).strip()
        for candidate in (raw_q, q_clean):
            if candidate and candidate not in queries:
                queries.append(candidate)

    for tmdb_lang in langs_to_try + ["en-US"]:
        for q in queries:
            data = _tmdb_get("https://api.themoviedb.org/3/search/movie", headers, {"query": q, "language": tmdb_lang})
            results = data.get("results") or []
            if results:
                tmdb_cache[cache_key] = True
                return True

    tmdb_cache[cache_key] = False
    return False


NETWORKS_CONFIG = {
    "CNLA_EPG.xml": {
        "generator_name": "Guia de Programacion Cartoon Network MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/2",
        "type": "daily",
        "feeds": [
            {"feed_id": "CNLA_PAN", "channel_id": "CNLA_PAN.co", "channel_name": "Cartoon Network Panregional", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "CNLA_BR", "channel_id": "CNLA_BR.br", "channel_name": "Cartoon Network Brasil", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
        ],
    },
    "CTOOLA_EPG.xml": {
        "generator_name": "Guia de Programacion Cartoonito MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/1",
        "type": "daily",
        "feeds": [
            {"feed_id": "CTOOLA_PAN", "channel_id": "CTOO_PAN.co", "channel_name": "Cartoonito Panregional", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "CTOOLA_TVEGO", "channel_id": "CTOO_PANTVEGO.co", "channel_name": "Cartoonito Panregional TVEGO", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "CTOOLA_BR", "channel_id": "CTOO_BR.br", "channel_name": "Cartoonito Brasil", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
        ],
    },
    "WARNERLA_EPG.xml": {
        "generator_name": "Guia de Programacion Warner Channel MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/api/networks/warner",
        "type": "daily",
        "feeds": [
            {"feed_id": "WARNERLA_CO", "channel_id": "WARNER_CO.co", "channel_name": "Warner Channel Colombia", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "WARNERLA_MX", "channel_id": "WARNER_MX.mx", "channel_name": "Warner Channel México", "lang": "es", "tz": timezone(timedelta(hours=-6)), "tz_str": "-0600"},
            {"feed_id": "WARNERLA_AR", "channel_id": "WARNER_AR.ar", "channel_name": "Warner Channel Argentina", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "WARNERLA_CH", "channel_id": "WARNER_CL.cl", "channel_name": "Warner Channel Chile", "lang": "es", "tz": timezone(timedelta(hours=-4)), "tz_str": "-0400"},
            {"feed_id": "WARNERLA_VE", "channel_id": "WARNER_VE.ve", "channel_name": "Warner Channel Venezuela", "lang": "es", "tz": timezone(timedelta(hours=-4)), "tz_str": "-0400"},
            {"feed_id": "WARNERLA_AN", "channel_id": "WARNER_AN.co", "channel_name": "Warner Channel Andes", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "WARNERLA_BH", "channel_id": "WARNER_BR.br", "channel_name": "Warner Channel Brasil", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
        ],
    },
    "TNTLA_EPG.xml": {
        "generator_name": "Guia de Programacion TNT MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/14",
        "type": "daily",
        "feeds": [
            {"feed_id": "TNTLA_MX", "channel_id": "TNT_MX.mx", "channel_name": "TNT México", "lang": "es", "tz": timezone(timedelta(hours=-6)), "tz_str": "-0600"},
            {"feed_id": "TNTLA_CO", "channel_id": "TNT_CO.co", "channel_name": "TNT Colombia", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "TNTLA_PAN", "channel_id": "TNT_PAN.co", "channel_name": "TNT Panregional", "lang": "es", "tz": timezone(timedelta(hours=-5)), "tz_str": "-0500"},
            {"feed_id": "TNTLA_BR", "channel_id": "TNT_BR.br", "channel_name": "TNT Brasil HD", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "TNTLA_AR", "channel_id": "TNT_AR.ar", "channel_name": "TNT Argentina", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "TNTLA_CL", "channel_id": "TNT_CL.cl", "channel_name": "TNT Chile", "lang": "es", "tz": timezone(timedelta(hours=-4)), "tz_str": "-0400"},
        ],
    },
    "TNT_SPORTS.xml": {
        "generator_name": "Guia de Programacion TNT Sports MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/api/networks/24",
        "type": "daily",
        "feeds": [
            {"feed_id": "TNTSPO_AR", "channel_id": "TNTSPO_AR.ar", "channel_name": "TNT Sports Argentina", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "CDFH_CL", "channel_id": "CDFH_CL.cl", "channel_name": "TNT Sports HD Chile", "lang": "es", "tz": timezone(timedelta(hours=0)), "tz_str": "+00:00"},
            {"feed_id": "CDFB_CL", "channel_id": "CDFB_CL.cl", "channel_name": "TNT Sports 3 Chile", "lang": "es", "tz": timezone(timedelta(hours=0)), "tz_str": "+00:00"},
            {"feed_id": "CDFP_CL", "channel_id": "CDFP_CL.cl", "channel_name": "TNT Sports 2 Chile", "lang": "es", "tz": timezone(timedelta(hours=0)), "tz_str": "+00:00"},
        ],
    },
    "HBO_EPG.xml": {
        "generator_name": "Guia de Programacion HBO MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/25",
        "type": "daily",
        "feeds": [
            {"feed_id": "HBO_BCO", "channel_id": "HBO_BCO.co", "channel_name": "HBO Caribe", "lang": "es", "tz": timezone(timedelta(hours=-4)), "tz_str": "-0400"},
            {"feed_id": "HBO_CHO", "channel_id": "HBO_CHO.cl", "channel_name": "HBO Chile", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "HBO_BMO", "channel_id": "HBO_BMO.mx", "channel_name": "HBO México", "lang": "es", "tz": timezone(timedelta(hours=-6)), "tz_str": "-0600"},
            {"feed_id": "HBO_PAO", "channel_id": "HBO_PAO.co", "channel_name": "HBO Panregional", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "HBO_BBO", "channel_id": "HBO_BBO.br", "channel_name": "HBO Brasil", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
        ],
    },
    "TOONCAST_EPG.xml": {
        "generator_name": "Guia de Programacion Tooncast MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/api/networks/15",
        "type": "daily",
        "feeds": [
            {"feed_id": "TOONLA_PAN", "channel_id": "TOONLA_PAN.co", "channel_name": "Tooncast Panregional", "lang": "es", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
            {"feed_id": "TOONLA_BR", "channel_id": "TOONLA_BR.br", "channel_name": "Tooncast Brasil", "lang": "pt", "tz": timezone(timedelta(hours=-3)), "tz_str": "-0300"},
        ],
    },
}


def login_and_get_token():
    email = os.environ.get("TAPKIT_EMAIL", "").strip()
    password = os.environ.get("TAPKIT_PASSWORD", "").strip()
    payload = {"grant_type": "password", "scope": "any", "username": email, "password": password}
    res = http_session.post(AUTH_URL, data=payload, timeout=30)
    res.raise_for_status()
    print("[OK] Sesión iniciada y token obtenido exitosamente.")
    return res.json().get("access_token")


def get_target_months():
    now = datetime.now()
    year_curr, month_curr = now.year, now.month
    if month_curr == 12:
        year_next, month_next = year_curr + 1, 1
    else:
        year_next, month_next = year_curr, month_curr + 1
    return [(year_curr, month_curr), (year_next, month_next)]


def standardize_date_str(date_val):
    if not date_val or pd.isna(date_val):
        return ""
    d_str = clean_unicode(date_val).split()[0]
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})|(\d{1,2})[-/](\d{1,2})[-/](\d{4})", d_str)
    if match:
        groups = match.groups()
        if groups[0]:
            y, m, d = int(groups[0]), int(groups[1]), int(groups[2])
        else:
            d, m, y = int(groups[3]), int(groups[4]), int(groups[5])
        return f"{y:04d}-{m:02d}-{d:02d}"
    return d_str


def download_and_load_monthly_metadata(token, network="CNLA", lang="SPA", feed_type="PAN"):
    months = get_target_months()
    combined_dict = {}
    url = "https://epg.tapkit.warnermedia.com/api/epg/tapkitFrontEnd/networksepg/downloadfiles"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "Origin": "https://epg.tapkit.warnermedia.com",
        "Referer": "https://epg.tapkit.warnermedia.com/epg/networks/2",
    }

    for year, month in months:
        month_str = f"{month:02d}"
        files_to_check = [
            f"{network}_{year}_{month_str}_grids_{lang}_{feed_type}.xls",
            f"{network}_{year}_{month_str}_grids_{lang}_TVEGO.xlsx",
        ]

        for filename in files_to_check:
            path = f"network-files/{network}/{year}/{month_str}/grids/{lang}/{filename}"
            payload = [{"name": filename, "path": path}]
            try:
                res = http_session.post(url, json=payload, headers=headers, timeout=20)
                if res.status_code != 200:
                    continue

                content_bytes = io.BytesIO(res.content)
                df_grid = None
                if zipfile.is_zipfile(content_bytes):
                    with zipfile.ZipFile(content_bytes) as z:
                        for z_name in z.namelist():
                            if z_name.endswith((".xlsx", ".xls")):
                                with z.open(z_name) as f:
                                    try:
                                        df_grid = pd.read_excel(f)
                                    except Exception:
                                        df_grid = pd.read_html(f)[0]
                else:
                    try:
                        df_grid = pd.read_excel(content_bytes)
                    except Exception:
                        df_grid = pd.read_html(content_bytes)[0]

                if df_grid is not None:
                    if not any("Program Name" in str(col) or "Schedule Date" in str(col) for col in df_grid.columns):
                        if len(df_grid) > 0 and any("Program Name" in str(val) for val in df_grid.iloc[0].values):
                            df_grid.columns = df_grid.iloc[0]
                            df_grid = df_grid[1:].reset_index(drop=True)

                    for _, row in df_grid.iterrows():
                        date_norm = standardize_date_str(row.get("Schedule Date") or row.get("Date"))
                        start_time = clean_unicode(row.get("Program Start Time") or "")[:5]
                        orig_ep = clean_unicode(row.get("Original Episode Title") or row.get("Episode Title(INGL)") or "").upper()
                        es_title = clean_unicode(row.get("Episode Title(ESPA)") or row.get("Episode Title (ESPA)") or row.get("Episode Title(PORT)") or "")
                        en_title = clean_unicode(row.get("Original Episode Title") or row.get("Episode Title(INGL)") or "")
                        es_desc = clean_unicode(row.get("Episode Sinopsis Prensa(ESPA)") or row.get("Episode Sinopsis Prensa(PORT)") or row.get("Episode Synopsis VOD (ESPA)") or "")
                        year_val = clean_unicode(row.get("Year") or row.get("Año") or "")

                        clean_desc = ""
                        if es_desc and es_desc.lower() != "nan" and not is_generic_synopsis(es_desc):
                            clean_desc = es_desc

                        meta_data = {
                            "title_es": es_title if es_title and es_title.lower() != "nan" and not is_generic_ep_label(es_title) else "",
                            "title_en": en_title if en_title and en_title.lower() != "nan" and not is_generic_ep_label(en_title) else "",
                            "desc": clean_desc,
                            "year": year_val if year_val and year_val.lower() != "nan" and year_val.isdigit() else "",
                        }

                        if date_norm and start_time and orig_ep and orig_ep != "NAN":
                            combined_dict[f"{date_norm}|{start_time}|{orig_ep}"] = meta_data
                        if orig_ep and orig_ep != "NAN" and orig_ep not in combined_dict:
                            combined_dict[orig_ep] = meta_data
            except Exception:
                pass
    return combined_dict


def download_feed_xls(token, feed_cfg, referer_url):
    feed_id = feed_cfg["feed_id"]
    file_id = feed_cfg.get("file_id")
    xls_path = f"{feed_id}_latest.xls"

    headers = {
        "Authorization": f"Bearer {token}",
        "Referer": referer_url,
        "Accept-Language": "es",
    }

    if file_id:
        current_date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        files = {
            "user-token": (None, token),
            "file-id": (None, str(file_id)),
            "downloaded-date": (None, current_date_str),
        }
        res = http_session.post(DOWNLOAD_FILE_URL, headers=headers, files=files, timeout=30)
    else:
        url = BASE_DAILY_URL.format(feed_id=feed_id)
        res = http_session.get(url, headers=headers, timeout=30)

    res.raise_for_status()
    with open(xls_path, "wb") as f:
        f.write(res.content)
    return xls_path


def sanitize_and_parse_xml(file_path, generator_name):
    gen_clean = clean_unicode(generator_name)
    if not os.path.exists(file_path):
        return ET.Element("tv", {"generator-info-name": gen_clean})
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = clean_unicode(f.read(), preserve_newlines=True)
        cleaned_lines = [
            l for l in content.splitlines()
            if l.strip() not in ["JUEVES", "VIERNES", "SÁBADO", "SABADO", "DOMINGO", "LUNES", "MARTES", "MIÉRCOLES", "MIERCOLES"]
        ]
        root = ET.fromstring("\n".join(cleaned_lines))
        for elem in root.iter():
            if elem.text is not None:
                stripped_txt = clean_unicode(elem.text)
                elem.text = stripped_txt if stripped_txt else None
            if elem.tail is not None:
                elem.tail = None
            for k, v in list(elem.attrib.items()):
                elem.attrib[k] = clean_unicode(v)
        return root
    except Exception:
        return ET.Element("tv", {"generator-info-name": gen_clean})


def parse_xmltv_date(date_str, tz_info):
    if not date_str:
        return None
    clean = re.sub(r"[^\d\s\+\-]", "", clean_unicode(date_str))
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", clean)
    if not m:
        return None
    y, mo, d, h, mi, s = map(int, m.groups())
    return datetime(y, mo, d, min(h, 23), min(mi, 59), min(s, 59), tzinfo=tz_info)


def format_xmltv_date(dt, tz_str):
    return dt.strftime(f"%Y%m%d%H%M%S {tz_str}")


def load_excel_schedule(file_path):
    try:
        df = pd.read_excel(file_path, sheet_name=0)
        if any("Program Name" in str(col) or "Schedule Date" in str(col) or "SCHEDULE_DATE" in str(col) for col in df.columns):
            return df
        return pd.read_excel(file_path, header=1, sheet_name=0)
    except Exception:
        return pd.read_html(file_path, header=1)[0]


def find_column(cols_dict, possible_names):
    for name in possible_names:
        if name in cols_dict:
            return cols_dict[name]
    for col_key, col_val in cols_dict.items():
        for name in possible_names:
            if name.lower() in col_key.lower():
                return col_val
    return None


def fetch_tmdb_synopsis(title, lang="es"):
    title = clean_unicode(title)
    if not title or (not TMDB_TOKEN and not TMDB_API_KEY):
        return ""
    headers = {"accept": "application/json"}
    if TMDB_TOKEN:
        headers["Authorization"] = f"Bearer {TMDB_TOKEN}"
    elif TMDB_API_KEY:
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"

    clean = re.sub(r"[:\-].*", "", title).strip()
    for tmdb_lang in _get_tmdb_langs(lang):
        for q in [clean, title]:
            if not q:
                continue
            for endpoint in ("search/tv", "search/movie"):
                data = _tmdb_get(f"https://api.themoviedb.org/3/{endpoint}", headers, {"query": q, "language": tmdb_lang})
                results = data.get("results") or []
                if results:
                    ov = clean_unicode(results[0].get("overview") or "")
                    if ov and not is_generic_synopsis(ov):
                        return ov
    return ""


def _build_wb_datetime(year, month, day, hour, minute, tz_info):
    if not (0 <= minute <= 59):
        return None
    if 0 <= hour <= 23:
        target_day = datetime(year, month, day)
        adj_hour = hour
    elif 24 <= hour <= 29:
        target_day = datetime(year, month, day) + timedelta(days=1)
        adj_hour = hour - 24
    else:
        return None
    return datetime(target_day.year, target_day.month, target_day.day, adj_hour, minute, 0, tzinfo=tz_info)


def process_daily_feed(root, feed_cfg, xls_path, monthly_meta=None, token=None):
    channel_id = clean_unicode(feed_cfg["channel_id"])
    channel_name = clean_unicode(feed_cfg["channel_name"])
    lang = feed_cfg["lang"]
    tz = feed_cfg["tz"]
    tz_str = feed_cfg["tz_str"]

    if not any(ch.attrib.get("id") == channel_id for ch in root.findall("channel")):
        ch_node = ET.SubElement(root, "channel", {"id": channel_id})
        ET.SubElement(ch_node, "display-name").text = channel_name

    df = load_excel_schedule(xls_path)
    cols = {str(c).strip(): c for c in df.columns}

    col_date = find_column(cols, ["Schedule Date", "Date", "Fecha"]) or df.columns[0]
    col_time = find_column(cols, ["Program Start Time", "Title Start Time", "Start Time", "Hora"]) or df.columns[1]
    col_title = find_column(cols, ["Program Name", "Title Name", "Title", "Programa"]) or df.columns[2]
    col_press_title = find_column(cols, ["Press Title (ESPA)", "Press Title (PORT)", "Original Title"])
    col_ep_name = find_column(cols, ["Episode Title(ESPA)", "Episode Title (ESPA)", "Episode Title(PORT)", "Episode Name English", "Episode Name", "Sub-title"])
    col_ep_name_en = find_column(cols, ["Episode Name English", "Original Episode Title", "Episode Title(INGL)"])
    col_ep_num = find_column(cols, ["Episode", "Episode Number", "Episodio"])
    col_season = find_column(cols, ["Season", "Season Number", "Temporada"])
    col_year = find_column(cols, ["Year", "Año"])
    col_desc = find_column(cols, ["Program Sinopsis Prensa(ESPA)", "Program Sinopsis Prensa(PORT)", "Title Synopsis", "Synopsis", "Description"])
    col_ep_desc = find_column(cols, ["Episode Sinopsis Prensa(ESPA)", "Episode Sinopsis Prensa(PORT)", "Episode Synopsis"])
    col_is_new = find_column(cols, ["Is Premiere", "New Episode", "Premiere", "Estreno", "Title Classification", "Y/N"])
    col_genre = find_column(cols, ["Genre", "Género"])
    col_franchise = find_column(cols, ["Franchise Name", "Franchise", "Franquicia"])
    col_length = find_column(cols, ["Length", "Duración"])

    first_date_raw = clean_unicode(df.iloc[0].get(col_date, ""))
    match_init = re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", first_date_raw)
    if not match_init:
        return

    d0, m0, y0 = map(int, match_init.groups())
    cycle_start = datetime(y0, m0, d0, 6, 0, 0, tzinfo=tz)
    cycle_end = cycle_start + timedelta(days=1)

    raw_events = []
    for _, row in df.iterrows():
        date_raw = clean_unicode(row.get(col_date, ""))
        time_raw = clean_unicode(row.get(col_time, ""))
        date_match = re.search(r"(\d{1,2})[-/](\d{1,2})[-/](\d{4})", date_raw)
        time_match = re.search(r"(\d{1,2}):(\d{2})", time_raw)
        if not time_match and date_match:
            time_match = re.search(r"(\d{1,2}):(\d{2})", date_raw)
        if not date_match or not time_match:
            continue

        d, m, y = map(int, date_match.groups())
        hh, mm = map(int, time_match.groups())
        event_dt = _build_wb_datetime(y, m, d, hh, mm, tz)
        if not event_dt:
            continue
        if (d == d0 and m == m0 and y == y0) and hh < 6:
            event_dt += timedelta(days=1)
        if event_dt >= cycle_end:
            break

        prog_name_val = clean_unicode(row.get(col_title, "")) if pd.notna(row.get(col_title)) else ""
        if prog_name_val.strip().upper() == "LOS COLORADO":
            prog_name_val = "El Chapulín Y Los Colorado"

        press_title_val = clean_unicode(row.get(col_press_title, "")) if col_press_title and pd.notna(row.get(col_press_title)) else ""
        ep_name_val = clean_unicode(row.get(col_ep_name, "")) if col_ep_name and pd.notna(row.get(col_ep_name)) else ""
        ep_name_en_val = clean_unicode(row.get(col_ep_name_en, "")) if col_ep_name_en and pd.notna(row.get(col_ep_name_en)) else ""
        year_val = clean_unicode(row.get(col_year, "")) if col_year and pd.notna(row.get(col_year)) else ""
        genre_val = clean_unicode(row.get(col_genre, "")) if col_genre and pd.notna(row.get(col_genre)) else ""
        length_val = clean_unicode(row.get(col_length, "")) if col_length and pd.notna(row.get(col_length)) else ""
        franchise_val = clean_unicode(row.get(col_franchise, "")) if col_franchise and pd.notna(row.get(col_franchise)) else ""

        stop_dt = None
        if length_val:
            try:
                parts = length_val.split(":")
                if len(parts) == 3:
                    h, m, s = map(int, [float(p) for p in parts])
                    stop_dt = event_dt + timedelta(hours=h, minutes=m, seconds=s)
            except Exception:
                pass

        season_val = clean_unicode(row.get(col_season, "")) if col_season and pd.notna(row.get(col_season)) else ""
        ep_num_val = clean_unicode(row.get(col_ep_num, "")) if col_ep_num and pd.notna(row.get(col_ep_num)) else ""

        duration_mins = ((stop_dt - event_dt).total_seconds() / 60.0) if (stop_dt and stop_dt > event_dt) else 0
        has_ep_meta = bool(season_val or ep_num_val)
        prog_lower = prog_name_val.lower()
        franchise_lower = franchise_val.lower()
        is_cnla_feed = "CNLA" in feed_cfg.get("feed_id", "")
        has_franchise_cine_cartoon = (
            "cine cartoon" in franchise_lower
            or "cinecartoon" in franchise_lower
            or "cinema cartoon" in franchise_lower
        )

        desc_es, desc_en = "", ""
        is_cine_cartoon = (
            "cine cartoon" in prog_lower
            or "cinecartoon" in prog_lower
            or "cinema cartoon" in prog_lower
            or has_franchise_cine_cartoon
            or (
                is_cnla_feed
                and not has_ep_meta
                and not ep_name_val
                and not ep_name_en_val
                and duration_mins >= 75
                and is_tmdb_movie(press_title_val or prog_name_val, lang=lang)
            )
        )

        if "cine cartoon" in prog_lower or "cinecartoon" in prog_lower:
            movie_title = press_title_val or ep_name_val
            title_val = f"{movie_title} (Cine Cartoon)" if movie_title and movie_title.lower() != "nan" else "Cine Cartoon"
            ep_name_val, ep_name_en_val = "", ""
            desc_es = "Cartoon Network trae los clásicos del cine a la pantalla de TV. Ahora podrás disfrutar de estas historias inolvidables en la comodidad de tu hogar."
            desc_en = "Cartoon Network brings classic cinematic tales to the TV screen."
            if genre_val:
                if "cine cartoon" not in genre_val.lower():
                    genre_val = f"{genre_val}, Cine Cartoon"
            else:
                genre_val = "Animación, Cine Cartoon"
        elif has_franchise_cine_cartoon:
            title_val = prog_name_val
            if genre_val:
                if "cine cartoon" not in genre_val.lower():
                    genre_val = f"{genre_val}, Cine Cartoon"
            else:
                genre_val = "Animación, Cine Cartoon"
        else:
            title_val = prog_name_val
            if is_cine_cartoon:
                if genre_val:
                    if "cine cartoon" not in genre_val.lower():
                        genre_val = f"{genre_val}, Cine Cartoon"
                else:
                    genre_val = "Animación, Cine Cartoon"

        xmltv_season_ep = ""
        try:
            s_num = int(float(season_val)) - 1 if season_val.replace(".", "", 1).isdigit() else ""
            e_num = int(float(ep_num_val)) - 1 if ep_num_val.replace(".", "", 1).isdigit() else ""
            if s_num != "" and e_num != "":
                xmltv_season_ep = f"{s_num}.{e_num}."
            elif e_num != "":
                xmltv_season_ep = f".{e_num}."
        except Exception:
            pass

        if not desc_es:
            for d_col in (col_ep_desc, col_desc):
                if d_col and pd.notna(row.get(d_col)):
                    cand_desc = clean_unicode(row.get(d_col))
                    if cand_desc and not is_generic_synopsis(cand_desc):
                        desc_es = cand_desc
                        break

        sub_es = "" if is_generic_ep_label(ep_name_val) else ep_name_val
        sub_en = "" if is_generic_ep_label(ep_name_en_val) else ep_name_en_val

        if monthly_meta:
            norm_date = standardize_date_str(date_raw)
            matched_info = monthly_meta.get(f"{norm_date}|{time_raw[:5]}|{sub_en.upper()}") or monthly_meta.get(sub_en.upper())
            if matched_info:
                if matched_info["title_es"] and not is_generic_ep_label(matched_info["title_es"]):
                    sub_es = clean_unicode(matched_info["title_es"])
                if matched_info["title_en"] and not is_generic_ep_label(matched_info["title_en"]):
                    sub_en = clean_unicode(matched_info["title_en"])
                if (not desc_es or is_generic_synopsis(desc_es)) and matched_info["desc"] and not is_generic_synopsis(matched_info["desc"]):
                    desc_es = clean_unicode(matched_info["desc"])
                if matched_info["year"]:
                    year_val = clean_unicode(matched_info["year"])

        lookup_ep_en = sub_en or (sub_es if sub_es and normalize_title(sub_es) != normalize_title(title_val) else "")
        needs_title = is_generic_ep_label(sub_es) or (bool(lookup_ep_en) and normalize_title(sub_es) == normalize_title(lookup_ep_en))
        needs_desc = (not desc_es) or is_generic_synopsis(desc_es)

        base_en_for_tmdb, part_label_en = extract_part_info(lookup_ep_en)
        base_es_for_tmdb, part_label_es = extract_part_info(sub_es)
        part_suffix = part_label_es or part_label_en

        if (needs_title or needs_desc) and title_val and not is_cine_cartoon:
            tmdb_details = fetch_tmdb_episode_details(
                title_val,
                season_val,
                ep_num_val,
                ep_title_en=base_en_for_tmdb or lookup_ep_en,
                ep_title_es=base_es_for_tmdb or sub_es,
                lang=lang,
            )
            if needs_title and tmdb_details.get("title") and not is_generic_ep_label(tmdb_details["title"]):
                tmdb_title_clean = clean_unicode(tmdb_details["title"])
                tmdb_base, tmdb_part = extract_part_info(tmdb_title_clean)
                final_part = part_suffix or tmdb_part
                if final_part and not re.search(rf"\b{re.escape(final_part)}\b", tmdb_title_clean, flags=re.IGNORECASE):
                    sub_es = f"{tmdb_base or tmdb_title_clean}: {final_part}"
                else:
                    sub_es = tmdb_title_clean
            if needs_desc and tmdb_details.get("overview") and not is_generic_synopsis(tmdb_details["overview"]):
                desc_es = clean_unicode(tmdb_details["overview"])

        # Solo usar sinopsis general de la serie si no hay episodio identificado
        if (not desc_es or is_generic_synopsis(desc_es)) and not xmltv_season_ep and title_val and not is_cine_cartoon:
            fallback_syn = fetch_tmdb_synopsis(title_val, lang=lang)
            if fallback_syn:
                desc_es = fallback_syn

        if is_generic_synopsis(desc_es):
            desc_es = ""

        icon_url = ""
        if title_val:
            if not is_cine_cartoon:
                icon_url = fetch_tmdb_still(
                    title_val,
                    season_val,
                    ep_num_val,
                    ep_title_en=base_en_for_tmdb or lookup_ep_en,
                    ep_title_es=base_es_for_tmdb or sub_es,
                    lang=lang,
                )
            if not icon_url:
                icon_url = fetch_tmdb_movie_image(
                    title_val,
                    alt_title=lookup_ep_en or sub_es,
                    lang=lang,
                )

        is_new_ep_flag = False
        if col_is_new and pd.notna(row.get(col_is_new)):
            new_val = clean_unicode(row.get(col_is_new)).upper()
            if new_val in ("Y", "YES", "SI", "SÍ", "TRUE", "1", "PREMIERE", "ESTRENO", "NEW", "NUEVO"):
                is_new_ep_flag = True

        title_val = clean_unicode(title_val)
        sub_es = clean_unicode(sub_es)
        sub_en = clean_unicode(sub_en)
        desc_es = clean_unicode(desc_es)
        desc_en = clean_unicode(desc_en)
        genre_val = clean_unicode(genre_val)

        raw_events.append({
            "start": event_dt,
            "stop": stop_dt,
            "title": title_val if title_val.lower() != "nan" else "",
            "sub_title_es": (
                sub_es
                if sub_es
                and not is_generic_ep_label(sub_es)
                and sub_es.lower() != title_val.lower()
                else ""
            ),
            "sub_title_en": (
                sub_en
                if sub_en
                and not is_generic_ep_label(sub_en)
                and sub_en.lower() != sub_es.lower()
                else ""
            ),
            "episode_num": xmltv_season_ep,
            "desc_es": desc_es if desc_es.lower() != "nan" else "",
            "desc_en": desc_en if desc_en.lower() != "nan" else "",
            "year": year_val.split(".")[0] if year_val and year_val.replace(".", "", 1).isdigit() else "",
            "genre": genre_val if genre_val.lower() != "nan" else "",
            "franchise": franchise_val if franchise_val.lower() != "nan" else "",
            "icon": clean_unicode(icon_url),
            "is_cine_cartoon": is_cine_cartoon,
            "is_new_ep": is_new_ep_flag,
            "type": "show",
        })

    raw_events = sorted(raw_events, key=lambda x: x["start"])

    # Construir conjunto de episodios ya emitidos en el XML existente para este canal
    seen_episodes = set()
    for p in root.findall("programme"):
        if p.attrib.get("channel") != channel_id:
            continue
        p_title_el = p.find("title")
        p_title_norm = normalize_title(p_title_el.text) if (p_title_el is not None and p_title_el.text) else ""
        p_ep_num_el = p.find("episode-num")
        p_ep_num = clean_unicode(p_ep_num_el.text) if (p_ep_num_el is not None and p_ep_num_el.text) else ""
        p_sub_el = p.find("sub-title")
        p_sub_norm = normalize_title(p_sub_el.text) if (p_sub_el is not None and p_sub_el.text) else ""
        if p_title_norm and p_ep_num:
            seen_episodes.add((p_title_norm, p_ep_num))
        if p_title_norm and p_sub_norm:
            seen_episodes.add((p_title_norm, p_sub_norm))

    new_programmes = []
    total_events = len(raw_events)

    for i in range(total_events):
        ev = raw_events[i]
        start_dt = ev["start"]
        stop_dt = ev.get("stop") or (raw_events[i + 1]["start"] if i + 1 < total_events else cycle_end)

        if stop_dt <= start_dt:
            stop_dt = start_dt + timedelta(minutes=1)

        start_str = format_xmltv_date(start_dt, tz_str)
        stop_str = format_xmltv_date(stop_dt, tz_str)
        start_utc_str = format_xmltv_date(start_dt.astimezone(timezone.utc), "+0000")
        stop_utc_str = format_xmltv_date(stop_dt.astimezone(timezone.utc), "+0000")

        prog = ET.Element("programme", {
            "start": start_str,
            "stop": stop_str,
            "air_time_start": start_str,
            "air_time_end": stop_str,
            "start_utc": start_utc_str,
            "stop_utc": stop_utc_str,
            "air_time_start_utc": start_utc_str,
            "air_time_end_utc": stop_utc_str,
            "is_live": "false",
            "channel": channel_id,
        })

        if ev.get("type") == "break":
            ET.SubElement(prog, "title", {"lang": lang}).text = clean_unicode(ev["title"])
            ET.SubElement(prog, "desc", {"lang": lang}).text = clean_unicode(ev["desc"])
            ET.SubElement(prog, "category", {"lang": lang}).text = clean_unicode(ev["category"])
        else:
            if ev["title"]:
                ET.SubElement(prog, "title", {"lang": lang}).text = clean_unicode(ev["title"])
            if ev["sub_title_es"]:
                ET.SubElement(prog, "sub-title", {"lang": lang}).text = clean_unicode(ev["sub_title_es"])
            if ev["sub_title_en"]:
                ET.SubElement(prog, "sub-title", {"lang": "en"}).text = clean_unicode(ev["sub_title_en"])
            if ev["desc_es"]:
                ET.SubElement(prog, "desc", {"lang": lang}).text = clean_unicode(ev["desc_es"])
            elif ev["desc_en"]:
                ET.SubElement(prog, "desc", {"lang": "en"}).text = clean_unicode(ev["desc_en"])

            if ev["year"]:
                ET.SubElement(prog, "date").text = clean_unicode(ev["year"])

            added_cats = set()
            if ev["genre"]:
                for g in ev["genre"].split(","):
                    g_clean = clean_unicode(g)
                    if g_clean and g_clean.lower() not in added_cats:
                        ET.SubElement(prog, "category", {"lang": lang}).text = g_clean
                        added_cats.add(g_clean.lower())
            else:
                ET.SubElement(prog, "category", {"lang": lang}).text = "Animación"
                added_cats.add("animación")

            if ev.get("franchise"):
                fr_clean = clean_unicode(ev["franchise"])
                if fr_clean and fr_clean.lower() not in added_cats:
                    ET.SubElement(prog, "category", {"lang": lang}).text = fr_clean
                    added_cats.add(fr_clean.lower())
                ET.SubElement(prog, "franchise").text = fr_clean

            if ev.get("is_cine_cartoon") and "cine cartoon" not in added_cats:
                ET.SubElement(prog, "category", {"lang": lang}).text = "Cine Cartoon"
                added_cats.add("cine cartoon")

            # Categoría "Nuevo Episodio" solo en la primera emisión (estreno), no en repeticiones
            ev_title_norm = normalize_title(ev.get("title", ""))
            ev_sub_norm = normalize_title(ev.get("sub_title_es", "") or ev.get("sub_title_en", ""))
            ev_ep_num = clean_unicode(ev.get("episode_num", ""))
            ep_keys = []
            if ev_title_norm and ev_ep_num:
                ep_keys.append((ev_title_norm, ev_ep_num))
            if ev_title_norm and ev_sub_norm:
                ep_keys.append((ev_title_norm, ev_sub_norm))

            already_aired = any(k in seen_episodes for k in ep_keys)
            if ev.get("is_new_ep") and not already_aired and "nuevo episodio" not in added_cats:
                ET.SubElement(prog, "category", {"lang": "es"}).text = "Nuevo Episodio"
                added_cats.add("nuevo episodio")
            for k in ep_keys:
                seen_episodes.add(k)

            if ev["episode_num"]:
                ET.SubElement(prog, "episode-num", {"system": "xmltv_ns"}).text = clean_unicode(ev["episode_num"])
            if ev["icon"]:
                ET.SubElement(prog, "icon", {"src": clean_unicode(ev["icon"])})

        new_programmes.append(prog)

    existing_progs_map = {p.attrib.get("start"): p for p in root.findall("programme") if p.attrib.get("channel") == channel_id}
    for np in new_programmes:
        start_key = np.attrib.get("start")
        if start_key in existing_progs_map:
            root.remove(existing_progs_map[start_key])
        root.append(np)

    print(f"[{channel_id}] Eventos procesados hoy: {len(new_programmes)}")


def main():
    token = login_and_get_token()
    cn_monthly_meta = download_and_load_monthly_metadata(token, network="CNLA", lang="SPA", feed_type="PAN")

    for xml_filename, net_config in NETWORKS_CONFIG.items():
        print(f"\n==========================================")
        print(f"Procesando: {xml_filename}")
        print(f"==========================================")

        root = sanitize_and_parse_xml(xml_filename, net_config["generator_name"])
        active_channel_ids = {cfg["channel_id"] for cfg in net_config["feeds"]}
        for ch in list(root.findall("channel")):
            if ch.attrib.get("id") not in active_channel_ids:
                root.remove(ch)

        net_type = net_config.get("type", "daily")
        if net_type == "daily":
            for feed_cfg in net_config["feeds"]:
                try:
                    xls_path = download_feed_xls(token, feed_cfg, net_config["referer"])
                    use_meta = cn_monthly_meta if "CNLA" in xml_filename else None
                    process_daily_feed(root, feed_cfg, xls_path, monthly_meta=use_meta, token=token)
                except Exception as e:
                    print(f"[ERROR] Feed {feed_cfg['feed_id']}: {e}")

        now_utc = datetime.now(timezone.utc)
        cutoff_past = now_utc - timedelta(days=RETENTION_DAYS_PAST)
        cutoff_future = now_utc + timedelta(days=RETENTION_DAYS_FUTURE)

        for p in list(root.findall("programme")):
            ch_id = p.attrib.get("channel")
            if ch_id not in active_channel_ids:
                root.remove(p)
                continue
            title_el = p.find("title")
            if title_el is not None and title_el.text and title_el.text.strip().lower() == "pausa comercial":
                root.remove(p)
                continue
            cfg = next((c for c in net_config["feeds"] if c["channel_id"] == ch_id), net_config["feeds"][0])
            stop_dt = parse_xmltv_date(p.attrib.get("stop", ""), cfg["tz"])
            start_dt = parse_xmltv_date(p.attrib.get("start", ""), cfg["tz"])
            if stop_dt and stop_dt.astimezone(timezone.utc) < cutoff_past:
                root.remove(p)
            elif start_dt and start_dt.astimezone(timezone.utc) > cutoff_future:
                root.remove(p)

        sorted_progs = sorted(root.findall("programme"), key=lambda x: x.attrib.get("start", ""))
        for p in list(root.findall("programme")):
            root.remove(p)
        for p in sorted_progs:
            root.append(p)

        for elem in root.iter():
            if elem.text is not None:
                txt_clean = clean_unicode(elem.text)
                elem.text = txt_clean if txt_clean else None
            if elem.tail is not None:
                elem.tail = None
            for k, v in list(elem.attrib.items()):
                elem.attrib[k] = clean_unicode(v)

        ET.indent(root, space="  ", level=0)
        xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        clean_xml_text = clean_unicode(xml_bytes.decode("utf-8"), preserve_newlines=True)
        with open(xml_filename, "w", encoding="utf-8", newline="\n") as out_f:
            out_f.write(clean_xml_text + "\n")
        print(f"[OK] {xml_filename} guardado. Total programas: {len(sorted_progs)}")


if __name__ == "__main__":
    main()
