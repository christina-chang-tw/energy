"""Collect Uswitch dual-fuel quotes into the tariff CSV used by energy_compare.py.

How it works:

1. A visible Chromium window opens on the Uswitch energy comparison page.
2. You fill in the whole form yourself (address, current plan, usage,
   preferences, email). Nothing is typed for you.
3. The script watches the page. As soon as it sees the results list, it
   loads every result ("show more"), opens each plan's tariff details, reads
   the exact plan name, supplier, contract length and the four rates, writes
   the CSV and closes the browser.

UNTESTED against the live site: it was written without access to uswitch.com,
so the way it recognises the results page and reads the cards is a best
guess. Every guess is a constant or a small function near the top of this
file so it is quick to fix. To help with that, the script also saves the
results page HTML and the raw text of every card next to the CSV (both are
git-ignored because they may contain your address).

Check the CSV against Uswitch before trusting it. Rows where a rate could not
be read are kept with an empty value and a "CHECK" note, and
energy_compare.py will refuse to load them until you fill the gap in.

Automated reading of the site may be against Uswitch's terms of use; read
them first.

Requirements: ``pip install playwright`` then ``playwright install chromium``.
"""

from __future__ import annotations

import csv
import re
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from playwright.sync_api import Error as PWError
from playwright.sync_api import Locator, Page
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------------
# Guesses about the Uswitch page. Adjust these if the scraper misbehaves.
# ---------------------------------------------------------------------------

START_URL = "https://www.uswitch.com/gas-electricity/"

# The results page is recognised when the URL matches this pattern AND at
# least one result card is found.
RESULTS_URL_PATTERN = re.compile(r"result|compare|plans|tariffs", re.I)

# CSS selectors tried in order to find the result cards. Only elements whose
# text looks like a quote (an annual or monthly price) count.
CARD_SELECTORS: list[str] = [
    "[data-testid*='result-card' i]",
    "[data-testid*='tariff-card' i]",
    "[data-testid*='result' i]",
    "[class*='ResultCard' i]",
    "[class*='TariffCard' i]",
    "article",
]
CARD_TEXT_FILTER = re.compile(r"(per year|a year|/yr|per month|a month|/mo)", re.I)

# Buttons that reveal more results, and buttons that open a card's rates.
SHOW_MORE_BUTTONS = re.compile(r"show more|load more|see more (results|deals|tariffs)", re.I)
DETAIL_BUTTONS = re.compile(
    r"tariff (details|information)|more (details|info)|see details|view details|"
    r"unit rates", re.I)

# Where in a card the exact plan name and supplier are expected.
PLAN_NAME_SELECTORS: list[str] = [
    "[data-testid*='tariff-name' i]",
    "[data-testid*='plan-name' i]",
    "[class*='TariffName' i]",
    "[class*='PlanName' i]",
    "h2", "h3", "h4",
]
SUPPLIER_SELECTORS: list[str] = [
    "[data-testid*='supplier' i]",
    "[class*='Supplier' i]",
]
SUPPLIER_LOGO_SELECTOR = "img[alt]"  # logo alt text is usually the supplier

WAIT_FOR_RESULTS_S = 30 * 60  # how long to wait for you to finish the form
POLL_INTERVAL_S = 2.0

# Rates as written in tariff details, e.g. "Standing charge 53.80p per day",
# "Unit rate 25.70p per kWh". Electricity and gas appear in separate blocks.
RE_STANDING = re.compile(r"standing\s*charge[^0-9]{0,40}([0-9]+(?:\.[0-9]+)?)\s*p", re.I)
RE_UNIT = re.compile(r"unit\s*rate[^0-9]{0,40}([0-9]+(?:\.[0-9]+)?)\s*p", re.I)
RE_MONTHS = re.compile(r"(\d{1,2})[\s-]*month", re.I)


# ---------------------------------------------------------------------------
# Output row
# ---------------------------------------------------------------------------


@dataclass
class ScrapedTariff:
    """One CSV row, in the column order energy_compare.py expects."""

    supplier: str
    plan_name: str
    plan_type: str
    contract_months: str
    elec_standing_p_per_day: str
    elec_unit_p_per_kwh: str
    gas_standing_p_per_day: str
    gas_unit_p_per_kwh: str
    payment_method: str
    requires_ev: str
    is_benchmark: str
    notes: str


RATE_FIELDS = (
    "elec_standing_p_per_day", "elec_unit_p_per_kwh",
    "gas_standing_p_per_day", "gas_unit_p_per_kwh",
)


# ---------------------------------------------------------------------------
# Text parsing (no browser needed, so it can be tested offline)
# ---------------------------------------------------------------------------


def split_fuels(text: str, skip_lines: int = 2) -> tuple[str, str]:
    """Split tariff-detail text into its electricity and gas sections.

    A section starts at the first line beginning with "Electricity" or "Gas"
    after the first ``skip_lines`` lines, so a supplier called "British Gas"
    at the top of a card is not mistaken for the gas section.
    """
    header_end = sum(len(ln) + 1 for ln in text.splitlines()[:skip_lines])
    body = text[header_end:]
    m_elec = re.search(r"^\s*electricity\b", body, re.I | re.M)
    m_gas = re.search(r"^\s*gas\b", body, re.I | re.M)
    if not m_elec or not m_gas:
        return text, ""
    i_elec, i_gas = m_elec.start() + header_end, m_gas.start() + header_end
    if i_elec < i_gas:
        return text[i_elec:i_gas], text[i_gas:]
    return text[i_elec:], text[i_gas:i_elec]


def first_match(pattern: re.Pattern[str], text: str) -> str:
    m = pattern.search(text)
    return m.group(1) if m else ""


def parse_card_text(
    text: str, plan_name: str, supplier: str, payment_method: str
) -> ScrapedTariff:
    """Build a CSV row from one card's text plus its plan name and supplier."""
    elec_text, gas_text = split_fuels(text)
    months = first_match(RE_MONTHS, text)
    is_fixed = bool(re.search(r"\bfix(ed)?\b", f"{plan_name} {text}", re.I))
    row = ScrapedTariff(
        supplier=supplier,
        plan_name=plan_name,
        plan_type="fixed" if is_fixed else "variable",
        contract_months=months if is_fixed else "",
        elec_standing_p_per_day=first_match(RE_STANDING, elec_text),
        elec_unit_p_per_kwh=first_match(RE_UNIT, elec_text),
        gas_standing_p_per_day=first_match(RE_STANDING, gas_text),
        gas_unit_p_per_kwh=first_match(RE_UNIT, gas_text),
        payment_method=payment_method,
        requires_ev="yes" if re.search(r"\bEV\b|electric vehicle", text) else "no",
        is_benchmark="no",
        notes="",
    )
    problems = [f for f in RATE_FIELDS if not getattr(row, f)]
    if not plan_name:
        problems.append("plan_name")
    if is_fixed and not months:
        problems.append("contract_months")
    if problems:
        row.notes = "CHECK: could not read " + ", ".join(problems)
    return row


# ---------------------------------------------------------------------------
# Browser helpers
# ---------------------------------------------------------------------------


def find_cards(page: Page) -> Locator | None:
    """Return the result cards if the page currently shows any, else None."""
    for selector in CARD_SELECTORS:
        try:
            cards = page.locator(selector).filter(has_text=CARD_TEXT_FILTER)
            if cards.count():
                return cards
        except PWError:
            continue
    return None


def wait_for_results(page: Page) -> Locator:
    """Poll until you have reached the results page, then return its cards."""
    print("Fill in the Uswitch form in the browser window. I will take over "
          "automatically once the results are showing.")
    deadline = time.monotonic() + WAIT_FOR_RESULTS_S
    while time.monotonic() < deadline:
        try:
            if RESULTS_URL_PATTERN.search(page.url):
                cards = find_cards(page)
                if cards is not None:
                    # Give late-loading cards a moment, then re-query.
                    page.wait_for_load_state("networkidle", timeout=15_000)
                    cards = find_cards(page) or cards
                    print(f"Results page detected ({cards.count()} cards so far).")
                    return cards
        except (PWError, PWTimeout):
            pass  # page mid-navigation; try again
        time.sleep(POLL_INTERVAL_S)
    raise TimeoutError("Results page not detected; adjust RESULTS_URL_PATTERN "
                       "or CARD_SELECTORS at the top of uswitch_scraper.py.")


def load_all_results(page: Page) -> None:
    """Click 'show more' until it disappears, so every plan is on the page."""
    for _ in range(30):
        button = page.get_by_role("button", name=SHOW_MORE_BUTTONS)
        if not button.count():
            return
        try:
            button.first.click(timeout=3000)
            page.wait_for_load_state("networkidle", timeout=10_000)
        except (PWError, PWTimeout):
            return


def open_details(card: Locator) -> None:
    """Expand a card's tariff details so the rates are in its text."""
    buttons = card.get_by_role("button", name=DETAIL_BUTTONS)
    for i in range(buttons.count()):
        try:
            buttons.nth(i).click(timeout=2000)
            card.page.wait_for_timeout(300)
        except (PWError, PWTimeout):
            continue


def first_text(card: Locator, selectors: list[str], attribute: str | None = None) -> str:
    """Text (or an attribute) of the first element matching any selector."""
    for selector in selectors:
        loc = card.locator(selector)
        if loc.count():
            try:
                value = (loc.first.get_attribute(attribute) if attribute
                         else loc.first.inner_text())
            except PWError:
                continue
            if value and value.strip():
                return " ".join(value.split())
    return ""


def read_card(card: Locator, payment_method: str) -> tuple[ScrapedTariff, str]:
    """Open a card's details and parse it. Returns the row and the raw text."""
    open_details(card)
    text = card.inner_text()
    plan_name = first_text(card, PLAN_NAME_SELECTORS)
    supplier = (first_text(card, SUPPLIER_SELECTORS)
                or first_text(card, [SUPPLIER_LOGO_SELECTOR], attribute="alt"))
    supplier = re.sub(r"\s*logo$", "", supplier, flags=re.I)
    return parse_card_text(text, plan_name, supplier, payment_method), text


# ---------------------------------------------------------------------------
# Main routine
# ---------------------------------------------------------------------------


def scrape_uswitch(payment_method: str, output_csv: Path) -> list[ScrapedTariff]:
    """Open Uswitch, wait for you to reach the results, scrape, save, close."""
    debug_html = output_csv.with_name(output_csv.stem + "_page.html")
    debug_text = output_csv.with_name(output_csv.stem + "_cards.txt")
    rows: list[ScrapedTariff] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(START_URL)
            cards = wait_for_results(page)
            load_all_results(page)
            cards = find_cards(page) or cards

            raw: list[str] = []
            for i in range(cards.count()):
                row, text = read_card(cards.nth(i), payment_method)
                rows.append(row)
                raw.append(f"===== card {i + 1}: {row.plan_name} =====\n{text}\n")
            debug_html.write_text(page.content(), encoding="utf-8")
            debug_text.write_text("\n".join(raw), encoding="utf-8")
        finally:
            browser.close()  # always close the website, even on an error

    # Drop duplicates (the same plan can appear in more than one list).
    unique = list({(r.supplier, r.plan_name): r for r in rows}.values())
    with output_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=[f.name for f in fields(ScrapedTariff)])
        writer.writeheader()
        writer.writerows(asdict(r) for r in unique)

    flagged = sum(bool(r.notes) for r in unique)
    print(f"Saved {len(unique)} plans to {output_csv}"
          + (f" ({flagged} need checking, see the notes column)." if flagged else "."))
    print(f"Debug copies: {debug_html.name}, {debug_text.name}")
    return unique


def main() -> None:
    # PLACEHOLDER value: set to match energy_compare.py. Your address, email
    # and everything else are entered by you in the browser.
    payment_method = "Monthly direct debit"
    output_csv = Path(__file__).resolve().parent / "tariffs_uswitch.csv"
    scrape_uswitch(payment_method, output_csv)


if __name__ == "__main__":
    main()
