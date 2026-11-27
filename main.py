import json
import os
import re
import socket
import sys
import requests
import urllib3.util.connection as urllib3_cn
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def allowed_gai_family():
    return socket.AF_INET


urllib3_cn.allowed_gai_family = allowed_gai_family

load_dotenv()

STATUS_FILE = "status.json"
OLD_STATUS_FILE = "status.txt"

GOV_BASE_URL = "https://www.gov.pl"
GOV_NEWS_URL = f"{GOV_BASE_URL}/web/energia/wiadomosci"
AUCHAN_URL = "https://www.auchan.pl/pl/sklepy/auchan-poznan-swadzim"

# Opcjonalnie: zostaw puste [], aby śledzić wszystko, lub wpisz wybrane nazwy,
# np. ["Pb95 (E10)", "Pb98 (E5)", "ON (B7)", "LPG"]
AUCHAN_TRACKED_FUELS = []


def create_session() -> requests.Session:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7",
        "Connection": "keep-alive",
    }
    session = requests.Session()
    retry = Retry(
        total=5,
        backoff_factor=2,
        status_forcelist=[403, 429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(headers)
    return session


def load_status() -> dict:
    if os.path.exists(STATUS_FILE):
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    status = {"gov_last_title": "", "auchan_prices": {}}
    if os.path.exists(OLD_STATUS_FILE):
        with open(OLD_STATUS_FILE, "r", encoding="utf-8") as f:
            status["gov_last_title"] = f.read().strip()
    return status


def save_status(status: dict) -> None:
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


def send_discord(webhook_url: str, content: str) -> bool:
    resp = requests.post(webhook_url, json={"content": content}, timeout=15)
    if resp.status_code in (200, 204):
        return True
    print(f"❌ Błąd wysyłania na Discorda. Status code: {resp.status_code}")
    return False


def format_gov_intro(intro_text: str) -> str:
    first_sentence = intro_text.split(".")[0]
    if "zł/l" in first_sentence.lower():
        # Dzielimy po przecinku ZE SPACJĄ, żeby nie rozbijać liczb typu 5,77
        parts = [
            p.strip()
            for p in re.split(r",\s+", first_sentence)
            if "zł/l" in p.lower()
        ]
        if parts:
            formatted = [f"• **{p[0].upper() + p[1:]}**" for p in parts if p]
            return "\n".join(formatted)
    return f"*{intro_text}*"


def check_gov_prices(session: requests.Session, status: dict, webhook_url: str) -> bool:
    print("🔎 Sprawdzam ceny maksymalne na gov.pl...")
    try:
        response = session.get(GOV_NEWS_URL, timeout=15)
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        print(f"❌ Nie udało się połączyć ze stroną gov.pl. Błąd: {e}")
        return False

    soup = BeautifulSoup(response.content, "html.parser")

    found_title = None
    link_for_article = None
    intro_text = ""

    for li in soup.find_all("li"):
        title_div = li.find("div", class_="title")
        if not title_div:
            continue
        a_tag = title_div.find("a", href=True)
        if not a_tag:
            continue

        title = a_tag.get_text(strip=True)
        if "maksymalna cena detaliczna paliw" in title.lower():
            found_title = title
            link_for_article = a_tag.get("href")
            intro_div = li.find("div", class_="intro")
            if intro_div:
                intro_text = intro_div.get_text(" ", strip=True)
            break

    if not found_title:
        print("ℹ️ Nie znaleziono artykułu z cenami paliw na gov.pl.")
        return False

    print(f"✅ Znaleziono artykuł gov.pl: '{found_title}'")

    if found_title == status.get("gov_last_title"):
        print("ℹ️ Ceny gov.pl bez zmian.")
        return False

    if not link_for_article.startswith("http"):
        link_for_article = GOV_BASE_URL + link_for_article

    prices_text = (
        format_gov_intro(intro_text)
        if intro_text
        else "*Brak opisu cen na liście wiadomości.*"
    )

    content = (
        f"⛽ **Nowe maksymalne ceny paliw (gov.pl)!**\n"
        f"*{found_title}*\n\n"
        f"{prices_text}\n\n"
        f"[🔗 Kliknij tutaj, aby otworzyć artykuł]({link_for_article})"
    )

    if send_discord(webhook_url, content):
        print("📨 Wysłano powiadomienie gov.pl na Discorda.")
        status["gov_last_title"] = found_title
        return True
    return False


def check_auchan_prices(status: dict, webhook_url: str) -> bool:
    print("🔎 Sprawdzam ceny paliw na Auchan Poznań Swadzim...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                )
            )
            page.goto(AUCHAN_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector("div.fuel-picto", timeout=15000)
            html = page.content()
            browser.close()
    except Exception as e:
        print(f"❌ Nie udało się pobrać cen ze strony Auchan. Błąd: {e}")
        return False

    soup = BeautifulSoup(html, "html.parser")

    current_prices = {}
    price_date = ""

    for picto in soup.find_all("div", class_="fuel-picto"):
        card = picto.parent
        name_el = card.find("div", class_="h6-headline")
        price_el = card.find("p", class_="p1-paragraph")
        date_el = card.find("p", class_="c1-caption")

        if not name_el or not price_el:
            continue

        fuel_name = name_el.get_text(" ", strip=True)
        if AUCHAN_TRACKED_FUELS and fuel_name not in AUCHAN_TRACKED_FUELS:
            continue

        raw_price = price_el.get_text(" ", strip=True).replace("\xa0", " ")
        clean_price = re.sub(r"\s*\*/\s*", "/", raw_price)
        clean_price = re.sub(r"\s+", " ", clean_price).strip()

        current_prices[fuel_name] = clean_price

        if date_el and not price_date:
            price_date = date_el.get_text(" ", strip=True).lstrip("*").strip()

    if not current_prices:
        print("⚠️ Nie znaleziono cen paliw na stronie Auchan.")
        return False

    old_prices = status.get("auchan_prices", {})
    if current_prices == old_prices:
        print("ℹ️ Ceny na Auchan Swadzim bez zmian.")
        return False

    lines = []
    for fuel, new_price in current_prices.items():
        old_price = old_prices.get(fuel)
        if old_price and old_price != new_price:
            lines.append(f"• **{fuel}**: ~~{old_price}~~ ➔ **{new_price}**")
        else:
            lines.append(f"• **{fuel}**: **{new_price}**")

    date_info = f"\n🕒 *{price_date}*" if price_date else ""
    content = (
        f"🛒 **Aktualne ceny paliw – Auchan Poznań Swadzim**\n\n"
        f"{chr(10).join(lines)}"
        f"{date_info}\n\n"
        f"[🔗 Strona stacji Auchan]({AUCHAN_URL})"
    )

    if send_discord(webhook_url, content):
        print("📨 Wysłano powiadomienie Auchan na Discorda.")
        status["auchan_prices"] = current_prices
        return True
    return False


# --- Główna część skryptu ---

webhook_url = os.getenv("DISCORD_WEBHOOK")
if not webhook_url:
    print("❌ DISCORD_WEBHOOK not set in .env file / secrets")
    sys.exit(1)

session = create_session()
status = load_status()

gov_updated = check_gov_prices(session, status, webhook_url)
auchan_updated = check_auchan_prices(status, webhook_url)

if gov_updated or auchan_updated:
    save_status(status)
    print("💾 Zapisano zaktualizowany stan w status.json.")
