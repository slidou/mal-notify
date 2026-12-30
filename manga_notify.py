#!/usr/bin/env python3
"""mal-notify (manga) v3.1 — même architecture que la version anime.

Type / chapters / volumes viennent de la table de résultats (côté serveur) ;
titre/synopsis/image/statut de la fiche. Filet de sécurité + rotation
équitable + sauvegarde après chaque notif (voir en-tête de mal_notify.py).
État indépendant : state_manga.json.
Webhook : WEBHOOK_MANGA_URL si défini, sinon WEBHOOK_URL (salon animes).
"""

import html as html_lib
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from notify_common import atomic_save, deliver_embed, publish_state

# ------------------------------------------------------------------ réglages
MANGA_PAGE = "https://myanimelist.net/manga.php?o=9&c%5B0%5D=a&c%5B1%5D=b&c%5B2%5D=c&cv=3&w=1"
MANGA_BASE = "https://myanimelist.net/manga/"
WEBHOOK = os.environ.get("WEBHOOK_MANGA_URL") or os.environ["WEBHOOK_URL"]

STATE_FILE = Path("state_manga.json")
SHOW_OFFSETS = [0, 40, 80, 120, 160]     # 5 pages -> ~200 dernières entrées

MAX_NOTIFS = 10
MAX_FETCHES = 20
WATCH_ROTATION = 12
WATCH_ALERT_SIZE = 150
ALERT_AFTER = 20

STATUTS = ("Not yet published", "Publishing", "Discontinued", "On Hiatus", "Finished")
TYPES   = ("Light Novel", "One-shot", "Manhwa", "Manhua", "Novel", "Manga", "Doujinshi")

PENDING_HINTS = [
    "pending approval",
    "not yet been approved",
    "has not been approved",
    "awaiting approval",
    "pending addition",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ------------------------------------------------------------------ état
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"notified": [], "watch": {}, "failures": 0, "alerted": False}

def save_state(state):
    state["last_run"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    atomic_save(STATE_FILE, state)

# ------------------------------------------------------------------ réseau
def _fetch_cffi(url):
    from curl_cffi import requests as cffi
    r = cffi.get(url, impersonate="chrome", timeout=30)
    return r.text, r.status_code

def _fetch_scraper(url):
    import cloudscraper
    r = cloudscraper.create_scraper().get(url, timeout=30)
    return r.text, r.status_code

def _fetch_plain(url):
    r = requests.get(url, timeout=30, headers={"User-Agent": UA})
    return r.text, r.status_code

def get_page(url):
    """(html, code HTTP) via curl_cffi / cloudscraper / requests, en cascade."""
    last = "aucune méthode n'a abouti"
    for fetch in (_fetch_cffi, _fetch_scraper, _fetch_plain):
        try:
            text, code = fetch(url)
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            continue
        if "just a moment" in text.lower() or code in (403, 503, 429):
            last = f"HTTP {code} / challenge Cloudflare"
            continue
        return text, code
    raise RuntimeError(last)

def scrape_window():
    """IDs + infos de ligne (type, chapters, volumes) de la table des résultats.
    Renvoie (ids, infos) — ids du plus récent au plus ancien, sans doublon."""
    rows, sample = [], ""
    for show in SHOW_OFFSETS:
        url = MANGA_PAGE if show == 0 else f"{MANGA_PAGE}&show={show}"
        text, code = get_page(url)
        if code != 200:
            raise RuntimeError(f"page de recherche illisible (HTTP {code})")
        content = text.split('id="content"', 1)[-1]
        soup = BeautifulSoup(content, "html.parser")
        for tr in soup.find_all("tr"):
            a = tr.find("a", href=re.compile(r"/manga/\d+/"))
            if not a:
                continue
            m = re.search(r"/manga/(\d+)/", a["href"])
            if not m:
                continue
            row = {"id": m.group(1)}
            tds = [td.get_text(strip=True) for td in tr.find_all("td")]
            for i, td in enumerate(tds):
                if td in TYPES:                      # cellule Type de MAL
                    row["type"] = td
                    ch  = tds[i + 1] if i + 1 < len(tds) else ""   # chapters
                    vol = tds[i + 2] if i + 2 < len(tds) else ""   # volumes
                    row["ch"]  = ch  if re.fullmatch(r"\d+", ch)  else "?"
                    row["vol"] = vol if re.fullmatch(r"\d+", vol) else "?"
                    break
            if "type" not in row:                   # secours regex sur la ligne
                toks = re.findall(r">\s*(Light Novel|One-shot|Manhwa|Manhua|"
                                  r"Novel|Manga|Doujinshi)\s*<", str(tr))
                if toks:
                    row["type"] = toks[-1]          # la cellule Type vient après le titre
            if "type" not in row and not sample:
                sample = str(tr)[:500]
            rows.append(row)
        time.sleep(1.2)
    if rows and not any("type" in r for r in rows) and sample:
        print("  [diag table] aucun type trouvé dans les résultats — extrait d'une ligne :")
        print(f"  [diag table] {sample}")
    ids = list(dict.fromkeys(r["id"] for r in rows))
    infos = {}
    for r in rows:
        infos.setdefault(r["id"], r)
    return ids, infos

# ------------------------------------------------------------------ parsing
def _clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def parse_details(text, mal_id):
    """Titre / synopsis / image / statut depuis la fiche (multi-stratégies).
    Type / chapters / volumes viennent de la table de recherche."""

    soup = BeautifulSoup(text, "html.parser")
    det = {"mal_id": mal_id, "title": "", "type": "?", "status": "?",
           "volumes": "?", "chapters": "?", "synopsis": "", "image": ""}

    # ------------------------------------------------------------------ titre
    m = (re.search(r'property=["\']og:title["\']\s+content=["\']([^"\']+)', text)
         or re.search(r'content=["\']([^"\']+)["\']\s+property=["\']og:title["\']', text))
    if m:
        t = html_lib.unescape(m.group(1))
        t = re.sub(r"\s*[-–—|]\s*MyAnimeList(\.net)?\s*$", "", t)
        det["title"] = _clean(t)
    if not det["title"]:
        h1 = soup.select_one("h1.title-name") or soup.select_one("h1")
        if h1:
            parts = []
            for s in h1.stripped_strings:
                if s.lower().rstrip(":") == "edit" or s.lower().startswith("what would you like"):
                    break
                parts.append(s)
            det["title"] = _clean(" ".join(parts))
    if not det["title"]:
        m = re.search(r"<title>(.*?)</title>", text, re.S)
        if m:
            t = html_lib.unescape(m.group(1))
            t = re.sub(r"\s*[-–—|]\s*MyAnimeList(\.net)?\s*$", "", t)
            det["title"] = _clean(t)

    # --------------------------------------------------------------- statut
    m = re.search(r"Status:\s*(?:</[a-z]+>|<[^>]*>)?\s*([^<]+)", text)
    if m:
        v = _clean(html_lib.unescape(m.group(1)))
        if "${" not in v:
            det["status"] = v or "?"
    if det["status"] == "?":
        det["status"] = next((s for s in STATUTS if s in text), "?")

    # -------------------------------------------------------------- synopsis
    p = (soup.select_one('p[itemprop="description"]')
         or soup.select_one('span[itemprop="description"]'))
    if p:
        det["synopsis"] = (_clean(p.get_text())
                           .replace("[Written by MAL Rewrite]", "").strip())
    if not det["synopsis"]:
        m = (re.search(r'property=["\']og:description["\']\s+content=["\']([^"\']+)', text)
             or re.search(r'content=["\']([^"\']+)["\']\s+property=["\']og:description["\']', text))
        if m:
            s = html_lib.unescape(m.group(1)).replace("\r", " ").replace("\n", " ")
            det["synopsis"] = _clean(s.replace("**", ""))

    # ----------------------------------------------------------------- image
    m = (re.search(r'property=["\']og:image["\']\s+content=["\']([^"\']+)', text)
         or re.search(r'content=["\']([^"\']+)["\']\s+property=["\']og:image["\']', text))
    if m:
        det["image"] = m.group(1)

    if not det["title"]:
        print(f"  [diag #{mal_id}] titre introuvable")
        i = text.find("og:title")
        if i >= 0:
            print(f"  [diag] {text[max(0, i-40):i+260].replace(chr(10), ' ')[:300]}")
    return det

def fetch_entry(mal_id):
    """Classe une entrée : 'approved' (+ détails), 'pending', 'missing', 'error'."""
    try:
        text, code = get_page(f"{MANGA_BASE}{mal_id}")
    except Exception as exc:
        return "error", {"error": f"{type(exc).__name__}: {exc}"}
    if code == 404:
        return "missing", {}
    if code != 200:
        return "error", {"error": f"HTTP {code}"}
    low = text.lower()
    if "no such entry" in low or 'class="badresult"' in low:
        return "missing", {}
    hint = next((h for h in PENDING_HINTS if h in low), None)
    if hint:
        return "pending", {"hint": hint}
    details = parse_details(text, mal_id)
    if not details["title"]:
        return "error", {"error": "Entry title missing"}
    return "approved", details

# ------------------------------------------------------------------ discord
def send_embed(embed):
    return deliver_embed(requests, WEBHOOK, embed, time.sleep)

def announce(det, row=None):
    row = row or {}
    typ = det.get("type") or "?"
    if typ == "?":
        typ = row.get("type") or "?"
    statut = det.get("status") or "?"
    ch = det.get("chapters") or "?"
    if ch == "?":
        ch = row.get("ch") or "?"
    vol = det.get("volumes") or "?"
    if vol == "?":
        vol = row.get("vol") or "?"
    embed = {
        "title": det.get("title") or f"Nouvelle entrée #{det['mal_id']}",
        "url": f"{MANGA_BASE}{det['mal_id']}",
        "color": 0x8E44AD,                       # violet manga
        "footer": {"text": f"MANGA #{det['mal_id']}"},
    }
    if det.get("synopsis"):
        s = det["synopsis"]
        if len(s) > 500:
            s = s[:500].rsplit(" ", 1)[0] + "…"
        embed["description"] = s
    embed["fields"] = [
        {"name": "Type",     "value": typ,    "inline": True},
        {"name": "Statut",   "value": statut, "inline": True},
        {"name": "Chapter" if ch == "1" else "Chapters", "value": ch, "inline": True},
        {"name": "Volume" if vol == "1" else "Volumes",  "value": vol, "inline": True},
    ]
    if det.get("image"):
        embed["image"] = {"url": det["image"]}
    ok = send_embed(embed)
    if ok:
        print(f"  -> notifié : #{det['mal_id']} — {embed['title']} (type : {typ})")
    return ok

# ------------------------------------------------------------------ main
def main():
    state = load_state()

    # 1) fenêtre des nouvelles entrées (~200 de profondeur) ------------------
    try:
        window, infos = scrape_window()
        if len(window) < 10:
            raise RuntimeError(f"seulement {len(window)} entrées lues (parsing cassé ?)")
    except Exception as exc:
        state["failures"] = state.get("failures", 0) + 1
        print(f"échec de lecture de MAL ({state['failures']} d'affilée) : {exc}")
        if state["failures"] >= ALERT_AFTER and not state.get("alerted"):
            delivered = send_embed({"title": "⚠️ mal-notify (manga) n'arrive plus à lire MAL",
                        "description": f"{state['failures']} tentatives ratées d'affilée. "
                                       "Vérifie les logs dans l'onglet Actions du repo.",
                        "color": 0xE67E22})
            state["alerted"] = delivered is not False
        save_state(state)
        return

    state["failures"] = 0
    state["alerted"] = False
    print(f"page MAL (manga) lue : {len(window)} entrées dans la fenêtre")

    notified = set(state["notified"])
    watch = state["watch"]
    now = datetime.now(timezone.utc)

    # 2) tout premier lancement : mémoriser l'existant sans rien envoyer ----
    if not notified and not watch:
        state["notified"] = sorted(set(window), key=int)
        save_state(state)
        print(f"initialisé silencieusement sur {len(window)} entrées")
        return

    # 3) Conserver les fiches en attente, même anciennes.

    # 4) nouveaux IDs de la fenêtre -------------------------------------------
    fresh = [i for i in window if i not in notified and i not in watch]

    # 4bis) FILET DE SÉCURITÉ : tout ID nouveau entre dans la file MAINTENANT
    for mal_id in fresh:
        watch.setdefault(mal_id, {"since": now.isoformat(), "tries": 0,
                                  "row": infos.get(mal_id) or {}})

    state["notified"] = sorted(notified, key=int)
    save_state(state)
    if fresh:
        publish_state(STATE_FILE)  # La file survit à la perte du runner.

    # 5) file anormalement grande ? -------------------------------------------
    if len(watch) > WATCH_ALERT_SIZE and not state.get("watch_alerted"):
        delivered = send_embed({"title": "⚠️ mal-notify (manga) : file d'attente suspicieusement grande",
                    "description": f"{len(watch)} entrées en file. C'est peut-être "
                                   "normal (beaucoup de soumissions en attente côté "
                                   "MAL), mais vérifie les logs au cas où.",
                    "color": 0xE67E22})
        state["watch_alerted"] = delivered is not False
    elif len(watch) < 100:
        state["watch_alerted"] = False

    print(f"{len(fresh)} nouvel(s) ID, {len(watch)} en file d'attente")

    # 6) examen : nouveaux IDs d'abord, puis ROTATION ÉQUITABLE de la file ----
    fresh_set = set(fresh)
    rotation = sorted((i for i in watch if i not in fresh_set and not watch[i].get("delivery_uncertain")),
                      key=lambda i: (watch[i].get("last_checked_at") or watch[i].get("since", ""),
                                     watch[i].get("since", "")))[:WATCH_ROTATION]
    # Alterner anciennes et nouvelles fiches pour éviter la famine.
    queue = []
    new_ids = list(reversed(fresh))
    for i in range(max(len(rotation), len(new_ids))):
        if i < len(rotation):
            queue.append(rotation[i])
        if i < len(new_ids):
            queue.append(new_ids[i])
    uncertain = [i for i, item in watch.items() if item.get("delivery_uncertain")]
    if uncertain:
        print(f"Envois Discord incertains : {', '.join(uncertain)}. Vérifier le salon avant toute relance.")

    fetches = sent = 0
    for mal_id in queue:
        if fetches >= MAX_FETCHES or sent >= MAX_NOTIFS:
            break
        if mal_id in notified or watch.get(mal_id, {}).get("delivery_uncertain"):            # déjà traité plus haut dans ce run
            continue
        fetches += 1
        time.sleep(1.4)
        row = infos.get(mal_id) or watch.get(mal_id, {}).get("row") or {}
        classe, det = fetch_entry(mal_id)
        watch[mal_id]["last_checked_at"] = now.isoformat()
        if classe == "approved":
            # La réservation doit survivre à la disparition du runner.
            watch[mal_id]["delivery_uncertain"] = True
            save_state(state)
            publish_state(STATE_FILE)
            delivered = announce(det, row)
            if delivered is True:
                notified.add(mal_id)
                watch.pop(mal_id, None)
                sent += 1
                state["notified"] = sorted(notified, key=int)
                save_state(state)         # progression préservée si crash
                publish_state(STATE_FILE)  # Confirmer sans attendre la fin du run.
            elif delivered is False:
                watch[mal_id].pop("delivery_uncertain", None)
                watch[mal_id]["tries"] += 1
                save_state(state)
                publish_state(STATE_FILE)
        else:
            info = watch.setdefault(mal_id, {"since": now.isoformat(),
                                             "tries": 0, "row": row})
            info["tries"] += 1
            if classe == "error":
                print(f"  #{mal_id} : lecture impossible ({det.get('error', '?')}) "
                      f"— essai {info['tries']}")
            else:
                raison = ("page absente" if classe == "missing"
                          else f"en attente de validation ({det.get('hint')})")
                print(f"  #{mal_id} : {raison} — essai {info['tries']}")
            if info["tries"] % 50 == 0:
                print(f"  [diag] #{mal_id} : toujours non validée après "
                      f"{info['tries']} vérifications — vérifie la page à la main")

    # 7) sauvegarde finale ------------------------------------------------------
    state["notified"] = sorted(notified, key=int)
    state["watch"] = watch
    save_state(state)
    print(f"terminé : {sent} notification(s) envoyée(s), {len(watch)} en file")

if __name__ == "__main__":
    main()
