import re
import time
import sqlite3
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
CONTACT_PATHS = ["/contato", "/contact", "/fale-conosco", "/sobre", "/about", "/quem-somos"]
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}
IGNORED_EMAIL_DOMAINS = {"example.com", "sentry.io", "wix.com", "wordpress.com", "schema.org"}
TIMEOUT = 8


# ── Database ──────────────────────────────────────────────────────────────────

def get_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT,
            niche       TEXT,
            location    TEXT,
            address     TEXT,
            phone       TEXT,
            website     TEXT,
            emails      TEXT,
            rating      REAL,
            reviews     INTEGER,
            maps_url    TEXT,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn


def save_leads(db_path: str, leads: list[dict]) -> int:
    conn = get_db(db_path)
    saved = 0
    for lead in leads:
        existing = conn.execute(
            "SELECT id FROM leads WHERE name=? AND location=?",
            (lead.get("name"), lead.get("location")),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE leads SET emails=?, phone=?, website=?, address=?, rating=?, reviews=? WHERE id=?",
                (
                    lead.get("emails", ""),
                    lead.get("phone", ""),
                    lead.get("website", ""),
                    lead.get("address", ""),
                    lead.get("rating"),
                    lead.get("reviews"),
                    existing["id"],
                ),
            )
        else:
            conn.execute(
                "INSERT INTO leads (name, niche, location, address, phone, website, emails, rating, reviews, maps_url) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    lead.get("name", ""),
                    lead.get("niche", ""),
                    lead.get("location", ""),
                    lead.get("address", ""),
                    lead.get("phone", ""),
                    lead.get("website", ""),
                    lead.get("emails", ""),
                    lead.get("rating"),
                    lead.get("reviews"),
                    lead.get("maps_url", ""),
                ),
            )
            saved += 1
    conn.commit()
    conn.close()
    return saved


# ── Email extraction ──────────────────────────────────────────────────────────

def _clean_emails(raw: set[str]) -> list[str]:
    result = []
    for e in raw:
        domain = e.split("@")[-1].lower()
        if domain in IGNORED_EMAIL_DOMAINS:
            continue
        if any(ext in e for ext in [".png", ".jpg", ".svg", ".gif"]):
            continue
        result.append(e.lower())
    return sorted(set(result))


def _fetch_html(url: str) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        if "text/html" in r.headers.get("content-type", ""):
            return r.text
    except Exception:
        pass
    return None


def extract_emails_from_website(website: str) -> list[str]:
    if not website:
        return []

    base = website.rstrip("/")
    found: set[str] = set()

    html = _fetch_html(base)
    if html:
        found.update(EMAIL_RE.findall(html))
        # also check mailto: links
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            if a["href"].startswith("mailto:"):
                email = a["href"].replace("mailto:", "").split("?")[0].strip()
                if email:
                    found.add(email)

    if not found:
        for path in CONTACT_PATHS:
            url = base + path
            html = _fetch_html(url)
            if html:
                found.update(EMAIL_RE.findall(html))
                soup = BeautifulSoup(html, "lxml")
                for a in soup.find_all("a", href=True):
                    if a["href"].startswith("mailto:"):
                        email = a["href"].replace("mailto:", "").split("?")[0].strip()
                        if email:
                            found.add(email)
            if found:
                break

    return _clean_emails(found)


# ── Google Places API ─────────────────────────────────────────────────────────

PLACES_TEXT_SEARCH = "https://maps.googleapis.com/maps/api/place/textsearch/json"
PLACES_DETAILS = "https://maps.googleapis.com/maps/api/place/details/json"


def _places_text_search(query: str, api_key: str) -> list[dict]:
    results = []
    params = {"query": query, "key": api_key, "language": "pt-BR"}
    while True:
        r = requests.get(PLACES_TEXT_SEARCH, params=params, timeout=15)
        data = r.json()
        results.extend(data.get("results", []))
        next_token = data.get("next_page_token")
        if not next_token:
            break
        time.sleep(2)
        params = {"pagetoken": next_token, "key": api_key}
    return results


def _places_details(place_id: str, api_key: str) -> dict:
    fields = "name,formatted_address,formatted_phone_number,website,rating,user_ratings_total,url"
    r = requests.get(
        PLACES_DETAILS,
        params={"place_id": place_id, "fields": fields, "key": api_key, "language": "pt-BR"},
        timeout=15,
    )
    return r.json().get("result", {})


def search_with_api(niche: str, location: str, api_key: str, scrape_emails: bool = True) -> list[dict]:
    query = f"{niche} em {location}"
    raw_results = _places_text_search(query, api_key)
    leads = []
    for place in raw_results:
        place_id = place.get("place_id")
        details = _places_details(place_id, api_key) if place_id else {}
        website = details.get("website", "")
        emails: list[str] = []
        if scrape_emails and website:
            emails = extract_emails_from_website(website)
        lead = {
            "name": details.get("name") or place.get("name", ""),
            "niche": niche,
            "location": location,
            "address": details.get("formatted_address") or place.get("formatted_address", ""),
            "phone": details.get("formatted_phone_number", ""),
            "website": website,
            "emails": ", ".join(emails),
            "rating": details.get("rating") or place.get("rating"),
            "reviews": details.get("user_ratings_total") or place.get("user_ratings_total"),
            "maps_url": details.get("url", ""),
        }
        leads.append(lead)
        time.sleep(0.3)
    return leads


# ── Fallback: scrape Google Maps search (no API key) ─────────────────────────
# Uses the publicly accessible Google Maps search page.
# Note: this approach is less reliable than the API and may break with HTML changes.

GMAPS_SEARCH = "https://www.google.com/maps/search/"


def _parse_map_leads_from_serp(niche: str, location: str) -> list[dict]:
    """
    Uses Google Search (not Maps) to find businesses + sites via
    the 'site:' operator as a lightweight fallback.
    Returns a list of leads with website but no phone/address.
    """
    query = f"{niche} {location} contato email site"
    params = {"q": query, "num": 20, "hl": "pt-BR", "gl": "br"}
    try:
        r = requests.get(
            "https://www.google.com/search",
            params=params,
            headers=HEADERS,
            timeout=15,
        )
        soup = BeautifulSoup(r.text, "lxml")
        leads = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.startswith("/url?q="):
                url = href[7:].split("&")[0]
                parsed = urlparse(url)
                if (
                    parsed.scheme in ("http", "https")
                    and "google." not in parsed.netloc
                    and parsed.netloc not in seen
                ):
                    seen.add(parsed.netloc)
                    title = a.get_text(strip=True)[:80]
                    leads.append({
                        "name": title or parsed.netloc,
                        "niche": niche,
                        "location": location,
                        "address": "",
                        "phone": "",
                        "website": url,
                        "emails": "",
                        "rating": None,
                        "reviews": None,
                        "maps_url": "",
                    })
        return leads
    except Exception:
        return []


def search_without_api(niche: str, location: str, scrape_emails: bool = True) -> list[dict]:
    leads = _parse_map_leads_from_serp(niche, location)
    if scrape_emails:
        for lead in leads:
            if lead["website"]:
                emails = extract_emails_from_website(lead["website"])
                lead["emails"] = ", ".join(emails)
            time.sleep(0.5)
    return leads
