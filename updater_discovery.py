import os
import re
import io
import calendar
import zipfile
from datetime import datetime, timedelta, timezone, date
import lxml.etree as ET
import pandas as pd
import requests
import unicodedata

RETENTION_DAYS_PAST = 0
RETENTION_DAYS_FUTURE = 1

AUTH_URL = "https://epg.tapkit.warnermedia.com/api/security/oauth/token"
DOWNLOAD_FILE_URL = "https://epg.tapkit.warnermedia.com/api/epg/tapkitFrontEnd/networksepg/downloadfiles"
REGISTER_DOWNLOAD_URL = "https://epg.tapkit.warnermedia.com/api/domain/users/register/downloaded/file"

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_TOKEN = os.environ.get("TMDB_TOKEN", "").strip()

http_session = requests.Session()
http_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
    "Accept": "application/json, text/plain, */*"
})

tmdb_cache = {}


def normalize_title(text):
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(text))
    no_accent = "".join([c for c in nfkd if not unicodedata.combining(c)])
    clean = no_accent.lower().strip()
    clean = re.sub(r"\bpt\.?\s*(\d+)", r"(\1)", clean)
    clean = re.sub(r"\bpart\.?\s*(\d+)", r"(\1)", clean)
    clean = re.sub(r"[^a-z0-9]", "", clean)
    return clean


def _tmdb_headers():
    token = TMDB_TOKEN or TMDB_API_KEY
    if not token:
        return None
    return {
        "accept": "application/json",
        "Authorization": f"Bearer {token}"
    }


def _build_tmdb_image_url(path_val, size="w500"):
    if not path_val:
        return ""
    p = str(path_val).strip()
    if not p:
        return ""
    if not p.startswith("/"):
        p = "/" + p
    return f"https://media.themoviedb.org/t/p/{size}{p}"


def fetch_tmdb_still(series_title, season_str, ep_str, ep_title_en="", lang="es"):
    if not series_title:
        return ""

    cache_key = f"{series_title}|{season_str}|{ep_str}|{ep_title_en}|still|{lang}"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    headers = _tmdb_headers()
    if not headers:
        return ""

    tmdb_lang = "pt-BR" if lang == "pt" else "es-ES"

    try:
        url_tv = "https://api.themoviedb.org/3/search/tv"
        search_queries = [series_title]
        clean_title = re.sub(r"[:\-].*", "", series_title).strip()
        if clean_title and clean_title.lower() != series_title.lower():
            search_queries.append(clean_title)

        tv_id = None
        for query in search_queries:
            res = http_session.get(
                url_tv,
                headers=headers,
                params={"query": query, "language": tmdb_lang},
                timeout=4
            )
            if res.status_code == 200 and res.json().get("results"):
                tv_id = res.json()["results"][0]["id"]
                break

        if tv_id:
            s_num = int(float(season_str)) if season_str and str(season_str).replace(".", "", 1).isdigit() else None
            e_num = int(float(ep_str)) if ep_str and str(ep_str).replace(".", "", 1).isdigit() else None

            if s_num is not None and e_num is not None:
                ep_url = f"https://api.themoviedb.org/3/tv/{tv_id}/season/{s_num}/episode/{e_num}"
                ep_res = http_session.get(
                    ep_url,
                    headers=headers,
                    params={"language": tmdb_lang},
                    timeout=4
                )
                if ep_res.status_code == 200:
                    img_url = _build_tmdb_image_url(ep_res.json().get("still_path"), "w500")
                    if img_url:
                        tmdb_cache[cache_key] = img_url
                        return img_url

            norm_target = normalize_title(ep_title_en) if ep_title_en else ""
            if norm_target and s_num is not None:
                season_url = f"https://api.themoviedb.org/3/tv/{tv_id}/season/{s_num}"
                season_res = http_session.get(
                    season_url,
                    headers=headers,
                    params={"language": "en-US"},
                    timeout=4
                )
                if season_res.status_code == 200:
                    for ep in season_res.json().get("episodes", []):
                        if normalize_title(ep.get("name", "")) == norm_target:
                            found_still = _build_tmdb_image_url(ep.get("still_path"), "w500")
                            if found_still:
                                tmdb_cache[cache_key] = found_still
                                return found_still
    except Exception:
        pass

    tmdb_cache[cache_key] = ""
    return ""


def fetch_tmdb_movie_image(movie_title, year_str="", lang="es"):
    if not movie_title:
        return ""

    cache_key = f"{movie_title}|{year_str}|movie|{lang}"
    if cache_key in tmdb_cache:
        return tmdb_cache[cache_key]

    headers = _tmdb_headers()
    if not headers:
        return ""

    tmdb_lang = "pt-BR" if lang == "pt" else "es-ES"

    try:
        url_movie = "https://api.themoviedb.org/3/search/movie"
        search_queries = [movie_title]
        clean_title = re.sub(r"[:\-].*", "", movie_title).strip()
        if clean_title and clean_title.lower() != movie_title.lower():
            search_queries.append(clean_title)

        year_clean = year_str.strip() if year_str and re.match(r"^\d{4}$", str(year_str).strip()) else ""

        for query in search_queries:
            params = {"query": query, "language": tmdb_lang}
            if year_clean:
                params["year"] = year_clean
            res = http_session.get(url_movie, headers=headers, params=params, timeout=4)
            if res.status_code == 200 and res.json().get("results"):
                top = res.json()["results"][0]
                img_url = (
                    _build_tmdb_image_url(top.get("backdrop_path"), "w780")
                    or _build_tmdb_image_url(top.get("poster_path"), "w500")
                )
                if img_url:
                    tmdb_cache[cache_key] = img_url
                    return img_url
    except Exception:
        pass

    tmdb_cache[cache_key] = ""
    return ""


NETWORKS_CONFIG = {
    "DKLA_EPG.xml": {
        "network_id": 47,
        "default_folder": "DISCKIDS",
        "default_file_id": "10605612",
        "default_category": "Infantil",
        "movie_category": "Cineclub",
        "cineclub_enabled": True,
        "generator_name": "Guia de Programacion Discovery Kids MultiFeed",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/47",
        "feeds": [
            {
                "feed_id": "DKLA_PAN",
                "channel_id": "DK_PAN.co",
                "channel_name": "Discovery Kids Panregional",
                "region": "Latin",
                "lang": "es",
                "tz": timezone(timedelta(hours=-5)),
                "tz_str": "-0500"
            },
            {
                "feed_id": "DKLA_CAR",
                "channel_id": "DK_CAR.co",
                "channel_name": "Discovery Kids Caribe",
                "region": "Caribe",
                "lang": "es",
                "tz": timezone(timedelta(hours=-4)),
                "tz_str": "-0400"
            },
            {
                "feed_id": "DKLA_MEX",
                "channel_id": "DK_MX.mx",
                "channel_name": "Discovery Kids México",
                "region": "Mexico",
                "lang": "es",
                "tz": timezone(timedelta(hours=-6)),
                "tz_str": "-0600"
            },
            {
                "feed_id": "DKLA_BR",
                "channel_id": "DK_BR.br",
                "channel_name": "Discovery Kids Brasil",
                "region": "Brazil",
                "lang": "pt",
                "tz": timezone(timedelta(hours=-3)),
                "tz_str": "-0300"
            }
        ]
    },
    "DHH_LA.xml": {
        "network_id": 38,
        "default_folder": "HAHD",
        "default_file_id": "10605638",
        "default_category": "Estilo de vida",
        "movie_category": None,
        "cineclub_enabled": False,
        "generator_name": "Guia de Programacion Discovery Home & Health",
        "referer": "https://epg.tapkit.warnermedia.com/epg/networks/38",
        "feeds": [
            {
                "feed_id": "DHH_LAT",
                "channel_id": "DHH_PAN.co",
                "channel_name": "Discovery Home & Health Panregional",
                "region": "Latin",
                "lang": "es",
                "tz": timezone(timedelta(hours=-5)),
                "tz_str": "-0500",
                "fallback_file_id": "10605638"
            },
            {
                "feed_id": "DHH_ARG",
                "channel_id": "DHH_AR.ar",
                "channel_name": "Discovery Home & Health Argentina",
                "region": "Argentina",
                "lang": "es",
                "tz": timezone(timedelta(hours=-3)),
                "tz_str": "-0300",
                "fallback_file_id": "10605632"
            },
            {
                "feed_id": "DHH_CAR",
                "channel_id": "DHH_CAR.co",
                "channel_name": "Discovery Home & Health Caribe",
                "region": "Caribe",
                "lang": "es",
                "tz": timezone(timedelta(hours=-5)),
                "tz_str": "-0500",
                "fallback_file_id": "10605652"
            },
            {
                "feed_id": "DHH_MEX",
                "channel_id": "DHH_MX.mx",
                "channel_name": "Discovery Home & Health México",
                "region": "Mexico",
                "lang": "es",
                "tz": timezone(timedelta(hours=-6)),
                "tz_str": "-0600",
                "fallback_file_id": "10605672"
            },
            {
                "feed_id": "DHH_BR",
                "channel_id": "DHH_BR.br",
                "channel_name": "Discovery Home & Health Brasil",
                "region": "Brazil",
                "lang": "pt",
                "tz": timezone(timedelta(hours=-3)),
                "tz_str": "-0300",
                "fallback_file_id": "10605628"
            },
            {
                "feed_id": "DHH_VZ_CL",
                "channel_id": "DHH_VZ_CL.co",
                "channel_name": "Discovery Home & Health Venezuela / Chile",
                "region": "Venezuela_Chile",
                "lang": "es",
                "tz": timezone(timedelta(hours=-3)),
                "tz_str": "-0300",
                "fallback_file_id": "10605711",
                "fallback_file_id_xlsx": "10605711",
                "fallback_file_id_csv": "10605710"
            }
        ]
    }
}


def login_and_get_token():
    email = os.environ.get("TAPKIT_EMAIL", "").strip()
    password = os.environ.get("TAPKIT_PASSWORD", "").strip()
    payload = {"grant_type": "password", "scope": "any", "username": email, "password": password}
    res = http_session.post(AUTH_URL, data=payload, timeout=30)
    res.raise_for_status()
    print("[OK] Sesión iniciada en Tapkit y token obtenido.")
    return res.json().get("access_token")


def fetch_epak_files(token, network_id, referer_url):
    headers = {
        "Authorization": f"Bearer {token}",
        "Referer": referer_url,
        "Accept": "application/json, text/plain, */*"
    }
    all_files = []
    for fmt in ("csv", "xlsx"):
        url = f"https://epg.tapkit.warnermedia.com/api/domain/networkgrids/getepakfiles?networkId={network_id}&format={fmt}"
        try:
            res = http_session.get(url, headers=headers, timeout=20)
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list):
                    summary = [
                        {
                            "name": x.get("name") or x.get("fileName") or x.get("path"),
                            "path": x.get("path"),
                            "id": x.get("id")
                        }
                        for x in data
                    ]
                    print(f"[INFO] Network {network_id} EPAK ({fmt}): {len(data)} archivos -> {summary}")
                    all_files.extend(data)
        except Exception as e:
            print(f"[WARN] No se pudo consultar EPAK ({fmt}) para networkId={network_id}: {e}")
    return all_files


def _parse_yymmdd(code_str):
    try:
        return datetime.strptime(code_str, "%y%m%d").date()
    except Exception:
        return None


def _rank_epak_candidates(candidates, ref_date):
    scored = []
    for item in candidates:
        name = str(item.get("name", ""))
        matches = re.findall(r"(\d{6})", name)
        start_d = _parse_yymmdd(matches[0]) if len(matches) >= 1 else None
        end_d = _parse_yymmdd(matches[1]) if len(matches) >= 2 else None

        in_range = 0
        if start_d and end_d:
            if start_d <= ref_date <= end_d:
                in_range = 3
            elif end_d >= ref_date:
                in_range = 2
            elif start_d <= ref_date + timedelta(days=45):
                in_range = 1
        elif start_d:
            in_range = 1
        else:
            in_range = 1

        sort_key = end_d or start_d or date(1970, 1, 1)
        scored.append((in_range, sort_key, item))

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored]


def build_ranked_epak_candidates(epak_files, region, ref_date=None):
    if ref_date is None:
        ref_date = datetime.now(timezone.utc).date()

    region_tokens = [region.lower()]
    if region.lower() == "venezuela_chile":
        region_tokens.extend(["venezuela", "chile"])
    elif region.lower() == "brazil":
        region_tokens.append("brasil")
    elif region.lower() == "mexico":
        region_tokens.append("méxico")

    normalized_all = []
    seen_keys = set()
    for f_item in epak_files:
        if not isinstance(f_item, dict):
            continue
        raw_name = str(
            f_item.get("name")
            or f_item.get("fileName")
            or f_item.get("path")
            or ""
        ).strip()
        if not raw_name:
            continue
        item_copy = dict(f_item)
        item_copy["name"] = raw_name.split("/")[-1]
        if not item_copy.get("path") and "/" in raw_name:
            item_copy["path"] = raw_name
        dedup_key = (item_copy["name"], str(item_copy.get("path") or ""))
        if dedup_key not in seen_keys:
            seen_keys.add(dedup_key)
            normalized_all.append(item_copy)

    region_matches = [
        it for it in normalized_all
        if any(tok in it["name"].lower() for tok in region_tokens)
    ]
    latin_or_all = [
        it for it in normalized_all
        if it not in region_matches and ("latin" in it["name"].lower() or "all" in it["name"].lower())
    ]
    others = [
        it for it in normalized_all
        if it not in region_matches and it not in latin_or_all
    ]

    ranked = []
    ranked.extend(_rank_epak_candidates(region_matches, ref_date))
    ranked.extend(_rank_epak_candidates(latin_or_all, ref_date))
    ranked.extend(_rank_epak_candidates(others, ref_date))
    return ranked


def select_best_epak_file(epak_files, region, ref_date=None):
    ranked = build_ranked_epak_candidates(epak_files, region, ref_date=ref_date)
    return ranked[0] if ranked else None


def _request_tapkit_download(token, referer_url, target_name, target_path):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "Origin": "https://epg.tapkit.warnermedia.com",
        "Referer": referer_url,
        "Accept": "application/json, text/plain, */*"
    }
    payload = [{"name": target_name, "path": target_path}]
    res = http_session.post(DOWNLOAD_FILE_URL, json=payload, headers=headers, timeout=30)
    res.raise_for_status()
    return res


def _build_date_range_candidates(folder, region, start_dt, end_dt, file_id_val, feed_cfg):
    yy_s = start_dt.strftime("%y")
    mm_s = start_dt.strftime("%m")
    dd_s = start_dt.strftime("%d")
    yy_e = end_dt.strftime("%y")
    mm_e = end_dt.strftime("%m")
    dd_e = end_dt.strftime("%d")

    out = []
    if folder == "HAHD":
        if region.lower() == "venezuela_chile":
            xlsx_name = f"FULL_DLA_Homehealth_Venezuela_Chile_{yy_s}{mm_s}{dd_s}_{yy_e}{mm_e}{dd_e}.xlsx"
            csv_name = f"FULL_DLA_Homehealth_Venezuela_Chile_{yy_s}{mm_s}{dd_s}_{yy_e}{mm_e}{dd_e}.csv"
            out.append((xlsx_name, f"network-files/{folder}/EPAK/FULL/{xlsx_name}", str(feed_cfg.get("fallback_file_id_xlsx") or "10605711")))
            out.append((csv_name, f"network-files/{folder}/EPAK/FULL/{csv_name}", str(feed_cfg.get("fallback_file_id_csv") or "10605710")))
        else:
            base_name = f"FULL_DLA_Disc_Home_Health_{region}_{yy_s}{mm_s}{dd_s}_{yy_e}{mm_e}{dd_e}"
            out.append((f"{base_name}.csv", f"network-files/{folder}/EPAK/FULL/{base_name}.csv", file_id_val))
            out.append((f"{base_name}.xlsx", f"network-files/{folder}/EPAK/FULL/{base_name}.xlsx", file_id_val))
    else:
        base_name = f"FULL_DLA_Discovery_Kids_{region}_{yy_s}{mm_s}{dd_s}_{yy_e}{mm_e}{dd_e}"
        out.append((f"{base_name}.csv", f"network-files/{folder}/EPAK/FULL/{base_name}.csv", file_id_val))
        out.append((f"{base_name}.xlsx", f"network-files/{folder}/EPAK/FULL/{base_name}.xlsx", file_id_val))
    return out


def download_feed_xls(token, feed_cfg, net_config, epak_files):
    feed_id = feed_cfg["feed_id"]
    referer_url = net_config["referer"]
    folder = net_config["default_folder"]
    region = feed_cfg["region"]
    file_id_val = str(feed_cfg.get("fallback_file_id") or net_config["default_file_id"])

    download_queue = []

    ranked_epak = build_ranked_epak_candidates(epak_files, region)
    for item in ranked_epak:
        target_name = str(item.get("name", "")).strip()
        if not target_name:
            continue
        raw_path = str(item.get("path") or f"network-files/{folder}/EPAK/FULL/{target_name}").strip()
        target_path = raw_path if target_name in raw_path else f"{raw_path.rstrip('/')}/{target_name}"
        fid = str(item.get("id") or file_id_val)
        download_queue.append((target_name, target_path, fid))

    now_dt = datetime.now(timezone.utc)
    # 1) Ciclo actual a siguiente mes (ej. 261201_270131)
    next_month_dt = (now_dt.replace(day=28) + timedelta(days=10)).replace(day=1)
    last_day_next = calendar.monthrange(next_month_dt.year, next_month_dt.month)[1]
    curr_start = now_dt.replace(day=1)
    curr_next_end = next_month_dt.replace(day=last_day_next)
    download_queue.extend(_build_date_range_candidates(folder, region, curr_start, curr_next_end, file_id_val, feed_cfg))

    # 2) Ciclo mes anterior a fin del mes actual (ej. 261101_261231)
    prev_month_end_day = now_dt.replace(day=1) - timedelta(days=1)
    prev_month_start = prev_month_end_day.replace(day=1)
    last_day_curr = calendar.monthrange(now_dt.year, now_dt.month)[1]
    curr_month_end = now_dt.replace(day=last_day_curr)
    download_queue.extend(_build_date_range_candidates(folder, region, prev_month_start, curr_month_end, file_id_val, feed_cfg))

    # 3) Ciclo mes anterior completo (ej. 261101_261130)
    download_queue.extend(_build_date_range_candidates(folder, region, prev_month_start, prev_month_end_day, file_id_val, feed_cfg))

    # Deduplicar manteniendo orden
    deduped_queue = []
    seen_dl = set()
    for cand_name, cand_path, cand_fid in download_queue:
        key = (cand_name, cand_path)
        if key not in seen_dl:
            seen_dl.add(key)
            deduped_queue.append((cand_name, cand_path, cand_fid))

    res = None
    last_exc = None
    for cand_name, cand_path, cand_fid in deduped_queue:
        try:
            print(f"[{feed_id}] Descargando archivo: {cand_name}")
            res = _request_tapkit_download(token, referer_url, cand_name, cand_path)
            file_id_val = cand_fid
            break
        except Exception as exc:
            last_exc = exc
            print(f"[INFO] [{feed_id}] Ciclo '{cand_name}' no disponible aún ({exc}).")

    if res is None:
        raise last_exc if last_exc is not None else RuntimeError(f"[{feed_id}] No se pudo descargar ningún archivo.")

    if res.content.startswith(b"PK") or zipfile.is_zipfile(io.BytesIO(res.content)):
        with zipfile.ZipFile(io.BytesIO(res.content)) as z:
            file_list = z.namelist()
            print(f"[{feed_id}] ZIP detectado. Archivos internos: {file_list}")

            target_file = next(
                (f for f in file_list if f.lower().endswith(".csv")),
                next(
                    (f for f in file_list if f.lower().endswith((".xlsx", ".xls"))),
                    file_list[0]
                )
            )

            if target_file.lower().endswith(".csv"):
                extracted_file_path = f"{feed_id}_extracted_grid.csv"
            elif target_file.lower().endswith(".xls"):
                extracted_file_path = f"{feed_id}_extracted_grid.xls"
            else:
                extracted_file_path = f"{feed_id}_extracted_grid.xlsx"

            with z.open(target_file) as src, open(extracted_file_path, "wb") as dst:
                dst.write(src.read())

            print(f"[{feed_id}] Extraído '{target_file}' -> '{extracted_file_path}'")
    else:
        content_type = res.headers.get("Content-Type", "").lower()
        looks_csv = (
            content_type in ("text/csv", "application/csv")
            or res.content.startswith(b"\xef\xbb\xbf")
            or b"," in res.content[:1024]
        )

        if looks_csv:
            extracted_file_path = f"{feed_id}_extracted_grid.csv"
        else:
            extracted_file_path = f"{feed_id}_extracted_grid.xlsx"

        with open(extracted_file_path, "wb") as f:
            f.write(res.content)
        print(f"[{feed_id}] Guardado directo -> '{extracted_file_path}'")

    current_date_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S.835")
    form_data = {
        "user-token": token,
        "file-id": file_id_val,
        "downloaded-date": current_date_str
    }
    try:
        http_session.post(REGISTER_DOWNLOAD_URL, headers={
            "Authorization": f"Bearer {token}",
            "Referer": referer_url,
            "Origin": "https://epg.tapkit.warnermedia.com"
        }, data=form_data, timeout=10)
    except Exception:
        pass

    return extracted_file_path


def sanitize_and_parse_xml(file_path, generator_name):
    if not os.path.exists(file_path):
        return ET.Element("tv", {"generator-info-name": generator_name})
    try:
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return ET.fromstring(content.encode("utf-8"))
    except Exception as e:
        print(f"[WARN] No se pudo parsear XML existente '{file_path}': {e}. Creando nuevo raíz.")
        return ET.Element("tv", {"generator-info-name": generator_name})


def format_xmltv_date(dt, tz_str):
    return dt.strftime(f"%Y%m%d%H%M%S {tz_str}")


def parse_xmltv_start_date(start_str):
    if not start_str:
        return None
    m = re.match(r"^(\d{8})", str(start_str).strip())
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y%m%d").date()
    except Exception:
        return None


def load_schedule_dataframe(file_path):
    if file_path.lower().endswith(".csv"):
        df = None
        for sep in ("\t", ";", ","):
            try:
                candidate = pd.read_csv(
                    file_path,
                    sep=sep,
                    encoding="utf-8-sig",
                    on_bad_lines="skip"
                )
                if len(candidate.columns) > 1:
                    df = candidate
                    print(f"[INFO] CSV '{file_path}' cargado con separador {repr(sep)} ({len(df)} filas).")
                    break
            except Exception:
                pass
        if df is None:
            raise ValueError(f"No fue posible detectar el separador del CSV en '{file_path}'")
    elif file_path.lower().endswith(".xls"):
        df = pd.read_excel(file_path, sheet_name=0)
    else:
        df = pd.read_excel(file_path, sheet_name=0, engine="openpyxl")

    df.columns = (
        df.columns.astype(str)
        .str.replace("\ufeff", "", regex=False)
        .str.strip()
        .str.upper()
        .str.replace(r"\s+", "_", regex=True)
    )

    if "CHANNEL_NAME" not in df.columns:
        raise ValueError(
            f"No existe CHANNEL_NAME. Columnas recibidas: {list(df.columns)}"
        )

    return df


def build_datetime_from_time(base_date, hour, minute, tz_info, raw_label="", allow_end_30=False):
    if 0 <= minute <= 59:
        if 0 <= hour <= 23:
            target_day = base_date
            adj_hour = hour
            adj_minute = minute
        elif 24 <= hour <= 29:
            target_day = base_date + timedelta(days=1)
            adj_hour = hour - 24
            adj_minute = minute
        elif hour == 30 and minute == 0 and allow_end_30:
            target_day = base_date + timedelta(days=1)
            adj_hour = 6
            adj_minute = 0
        else:
            print(f"[WARN] Hora no válida: {raw_label}")
            return None
    else:
        print(f"[WARN] Hora no válida: {raw_label}")
        return None

    return datetime(
        target_day.year, target_day.month, target_day.day,
        adj_hour, adj_minute, 0, tzinfo=tz_info
    )


def filter_dataframe_by_region(df, region):
    col = df["CHANNEL_NAME"].astype(str)
    r = region.lower()
    if r == "brazil":
        return df[col.str.contains("Brazil|Brasil", case=False, na=False)]
    if r == "mexico":
        return df[col.str.contains("Mexico|México", case=False, na=False)]
    if r == "caribe":
        return df[col.str.contains("Caribe", case=False, na=False)]
    if r == "argentina":
        return df[col.str.contains("Argentina", case=False, na=False)]
    if r == "venezuela_chile":
        return df[col.str.contains("Venezuela|Chile", case=False, na=False)]
    return df[col.str.contains("Latin", case=False, na=False)]


def process_daily_feed(root, feed_cfg, net_config, file_path):
    channel_id = feed_cfg["channel_id"]
    channel_name = feed_cfg["channel_name"]
    region = feed_cfg["region"]
    lang = feed_cfg["lang"]
    tz = feed_cfg["tz"]
    tz_str = feed_cfg["tz_str"]
    default_category = net_config.get("default_category", "Infantil")
    movie_category = net_config.get("movie_category")
    cineclub_enabled = bool(net_config.get("cineclub_enabled", False))

    target_local_day = datetime.now(tz).date()
    min_date = target_local_day - timedelta(days=RETENTION_DAYS_PAST)
    max_date = target_local_day + timedelta(days=RETENTION_DAYS_FUTURE)

    ch_node = next((ch for ch in root.findall("channel") if ch.attrib.get("id") == channel_id), None)
    if ch_node is None:
        ch_node = ET.SubElement(root, "channel", {"id": channel_id, "feed_id": feed_cfg["feed_id"]})
    if not any(dn.text == channel_name for dn in ch_node.findall("display-name")):
        ET.SubElement(ch_node, "display-name").text = channel_name

    df = load_schedule_dataframe(file_path)
    df = filter_dataframe_by_region(df, region)

    raw_events = []
    for _, row in df.iterrows():
        date_raw = str(row.get("SCHEDULE_DATE", "")).strip()
        time_raw = str(row.get("START_TIME", "")).strip()
        end_time_raw = str(row.get("END_TIME", "")).strip()

        date_match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", date_raw)
        time_match = re.search(r"(\d{1,2}):(\d{2})", time_raw)

        if not date_match or not time_match:
            continue

        y, m, d = map(int, date_match.groups())
        base_day = date(y, m, d)
        hh, mm = map(int, time_match.groups())

        event_dt = build_datetime_from_time(
            base_day, hh, mm, tz, raw_label=f"{date_raw} {time_raw}", allow_end_30=False
        )
        if not event_dt:
            continue

        if not (min_date <= event_dt.date() <= max_date):
            continue

        stop_dt = None
        if end_time_raw:
            end_match = re.search(r"(\d{1,2}):(\d{2})", end_time_raw)
            if end_match:
                ehh, emm = map(int, end_match.groups())
                stop_dt = build_datetime_from_time(
                    base_day, ehh, emm, tz, raw_label=f"{date_raw} {end_time_raw}", allow_end_30=True
                )
                if stop_dt and stop_dt <= event_dt:
                    stop_dt += timedelta(days=1)

        prog_type = str(row.get("PROGRAMME_TYPE", "")).strip().upper()
        series_name = str(row.get("SERIES_NAME", "")).strip()
        prog_name = str(row.get("PROGRAM_NAME", "")).strip()
        title_en = str(row.get("TITLE_NAME", "")).strip()
        desc_en = str(row.get("PROGRAMME_DESCRIPTION", "")).strip()

        local_series = str(row.get("LOCAL_SERIES_NAME", "")).strip()
        local_prog = str(row.get("LOCAL_PROGRAM_NAME", "")).strip()
        desc_es = str(row.get("LOCAL_PROGRAM_DESCRIPTION", "")).strip()

        season_val = str(row.get("SEASON_NUMBER", "")).strip()
        ep_num_val = str(row.get("EPISODE_NUMBER", "")).strip()
        year_val = str(row.get("YEAR_OF_PRODUCTION", "")).strip()

        def _clean_val(v):
            s = str(v or "").strip()
            return "" if s.lower() in ("", "nan", "none", "null") else s

        c_local_series = _clean_val(local_series)
        c_series = _clean_val(series_name)
        c_local_prog = _clean_val(local_prog)
        c_prog = _clean_val(prog_name)
        c_title_en = _clean_val(title_en)
        c_desc_es = _clean_val(desc_es)
        c_desc_en = _clean_val(desc_en)

        is_movie = prog_type == "MOVIE"
        prog_combined = f"{prog_type} {c_series} {c_prog} {c_local_series} {c_local_prog}".lower()
        is_cineclub = cineclub_enabled and (is_movie or "cineclub" in prog_combined or "cine club" in prog_combined)

        if is_movie or is_cineclub:
            title_val = c_local_prog or c_local_series or c_prog or c_series or c_title_en
        else:
            title_val = c_local_series or c_series or c_local_prog or c_prog or c_title_en

        sub_es = "" if is_movie else c_local_prog
        sub_en = "" if is_movie else c_title_en

        if c_desc_es:
            desc_es = c_desc_es
        elif c_desc_en:
            desc_es = c_desc_en
        else:
            desc_es = ""

        xmltv_season_ep = ""
        if not is_movie:
            try:
                s_num = int(float(season_val)) - 1 if season_val.replace(".", "", 1).isdigit() else ""
                e_num = int(float(ep_num_val)) - 1 if ep_num_val.replace(".", "", 1).isdigit() else ""
                if s_num != "" and e_num != "":
                    xmltv_season_ep = f"{s_num}.{e_num}."
                elif e_num != "":
                    xmltv_season_ep = f".{e_num}."
            except Exception:
                pass

        year_clean = year_val.split(".")[0] if year_val and year_val.replace(".", "", 1).isdigit() else ""

        icon_url = ""
        if title_val:
            if is_movie or is_cineclub:
                movie_query = title_val if title_val.lower() != "nan" else (local_prog or title_en)
                icon_url = fetch_tmdb_movie_image(movie_query, year_str=year_clean, lang=lang)
                if not icon_url:
                    icon_url = fetch_tmdb_still(title_val, season_val, ep_num_val, ep_title_en=title_en, lang=lang)
            else:
                icon_url = fetch_tmdb_still(title_val, season_val, ep_num_val, ep_title_en=sub_en, lang=lang)
                if not icon_url and (not season_val or not ep_num_val):
                    movie_query = sub_es or sub_en or title_val
                    icon_url = fetch_tmdb_movie_image(movie_query, year_str=year_clean, lang=lang)

        raw_events.append({
            "start": event_dt,
            "stop": stop_dt,
            "title": title_val if title_val.lower() != "nan" else "",
            "sub_title_es": sub_es if sub_es.lower() != "nan" and sub_es.lower() != title_val.lower() else "",
            "sub_title_en": sub_en if sub_en.lower() != "nan" and sub_en.lower() != sub_es.lower() else "",
            "episode_num": xmltv_season_ep,
            "desc_es": desc_es if desc_es.lower() != "nan" else "",
            "year": year_clean,
            "icon": icon_url,
            "is_cineclub": is_cineclub
        })

    raw_events = sorted(raw_events, key=lambda x: x["start"])
    new_programmes = []
    total_events = len(raw_events)

    for i in range(total_events):
        ev = raw_events[i]
        start_dt = ev["start"]
        stop_dt = ev.get("stop") or (
            raw_events[i + 1]["start"] if i + 1 < total_events else start_dt + timedelta(minutes=30)
        )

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
            "channel": channel_id
        })

        if ev["title"]:
            ET.SubElement(prog, "title", {"lang": lang}).text = ev["title"]
        if ev["sub_title_es"]:
            ET.SubElement(prog, "sub-title", {"lang": lang}).text = ev["sub_title_es"]
        if ev["sub_title_en"]:
            ET.SubElement(prog, "sub-title", {"lang": "en"}).text = ev["sub_title_en"]
        if ev["desc_es"]:
            ET.SubElement(prog, "desc", {"lang": lang}).text = ev["desc_es"]

        if ev["year"]:
            ET.SubElement(prog, "date").text = ev["year"]

        ET.SubElement(prog, "category", {"lang": lang}).text = default_category
        if ev["is_cineclub"] and movie_category:
            ET.SubElement(prog, "category", {"lang": lang}).text = movie_category

        if ev["episode_num"]:
            ET.SubElement(prog, "episode-num", {"system": "xmltv_ns"}).text = ev["episode_num"]
        if ev["icon"]:
            ET.SubElement(prog, "icon", {"src": ev["icon"]})

        new_programmes.append(prog)

    existing_progs_map = {}
    for p in list(root.findall("programme")):
        if p.attrib.get("channel") == channel_id:
            p_date = parse_xmltv_start_date(p.attrib.get("start"))
            if p_date and not (min_date <= p_date <= max_date):
                if p in root:
                    root.remove(p)
            else:
                existing_progs_map[p.attrib.get("start")] = p

    for np in new_programmes:
        start_key = np.attrib.get("start")
        if start_key in existing_progs_map:
            old_p = existing_progs_map[start_key]
            if old_p in root:
                root.remove(old_p)
        root.append(np)

    print(f"[{channel_id}] Eventos procesados ({min_date} a {max_date}): {len(new_programmes)}")


def main():
    token = login_and_get_token()

    for xml_filename, net_config in NETWORKS_CONFIG.items():
        print(f"\n==========================================")
        print(f"Procesando Discovery: {xml_filename}")
        print(f"==========================================")

        root = sanitize_and_parse_xml(xml_filename, net_config["generator_name"])
        active_channel_ids = {cfg["channel_id"] for cfg in net_config["feeds"]}
        for ch in list(root.findall("channel")):
            if ch.attrib.get("id") not in active_channel_ids:
                if ch in root:
                    root.remove(ch)

        epak_files = fetch_epak_files(token, net_config["network_id"], net_config["referer"])

        for feed_cfg in net_config["feeds"]:
            try:
                file_path = download_feed_xls(token, feed_cfg, net_config, epak_files)
                process_daily_feed(root, feed_cfg, net_config, file_path)
            except Exception as e:
                print(f"[ERROR] Feed Discovery {feed_cfg['feed_id']}: {e}")

        sorted_progs = sorted(root.findall("programme"), key=lambda x: x.attrib.get("start", ""))
        for p in list(root.findall("programme")):
            if p in root:
                root.remove(p)
        for p in sorted_progs:
            root.append(p)

        ET.indent(root, space="  ", level=0)
        ET.ElementTree(root).write(
            xml_filename,
            encoding="utf-8",
            xml_declaration=True
        )
        print(
            f"[OK] {xml_filename} guardado correctamente. "
            f"Total programas: {len(sorted_progs)}"
        )


if __name__ == "__main__":
    main()
