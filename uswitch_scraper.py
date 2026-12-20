"""Collect Uswitch dual-fuel quotes into the tariff CSV used by energy_compare.py.

How it works:

1. A visible Chromium window opens on the Uswitch energy comparison page.
2. You fill in the whole form yourself (address, current plan, usage,
   preferences, email). Nothing is typed for you.
3. The script watches the page. As soon as it sees the results list (or
   when you press Enter in the terminal), it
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
import threading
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

# The results page is recognised automatically when at least
# MIN_CARDS_FOR_RESULTS result cards are found (the URL is no longer used, as
# Uswitch's results URL is unknown). You can also press Enter in the terminal
# at any time to make the script take over immediately.
MIN_CARDS_FOR_RESULTS = 3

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


def split_fuels(text: str) -> tuple[str, str]:
    """Split tariff-detail text into its electricity and gas sections.

    A section starts at the word "Electricity" or "Gas" only when a standing
    charge or unit rate follows shortly after it, so a supplier called
    "British Gas" or a sentence mentioning gas is not mistaken for the gas
    section. Works whether or not the sections are on separate lines.
    """
    # The look-ahead may not pass over the other fuel's name, so "British Gas
    # / Electricity / Standing charge" does not count as a gas header.
    header = (r"\b{}\b(?=(?:(?!electricity|gas)[^0-9£]){{0,60}}"
              r"(standing\s*charge|unit\s*rate))")
    m_elec = re.search(header.format("electricity"), text, re.I)
    m_gas = re.search(header.format("gas"), text, re.I)
    if not m_elec or not m_gas:
        return (text, "") if m_elec or not m_gas else ("", text)
    i_elec, i_gas = m_elec.start(), m_gas.start()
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


# JavaScript fallback: find repeated "card" elements by page structure, not
# by class names. A card is an element whose text contains a price and a
# button, whose parent holds at least two siblings that look the same. The
# matching elements are tagged with data-scrape-card so Playwright can find
# them. The deepest such level wins, so a whole results list is not mistaken
# for one card.
_TAG_CARDS_JS = r"""
(pattern) => {
  const re = new RegExp(pattern, "i");
  document.querySelectorAll("[data-scrape-card]")
    .forEach(e => e.removeAttribute("data-scrape-card"));
  const looksLikeCard = el =>
    re.test(el.innerText || "") && el.querySelector("button, a[role=button]");
  let best = [];
  for (const parent of document.querySelectorAll("body *")) {
    const kids = Array.from(parent.children).filter(looksLikeCard);
    if (kids.length < 2) continue;
    // Prefer more cards; on a tie prefer the deeper (smaller) cards.
    const size = kids.reduce((n, k) => n + k.innerText.length, 0);
    const bestSize = best.reduce((n, k) => n + k.innerText.length, 0);
    if (kids.length > best.length ||
        (kids.length === best.length && size < bestSize)) best = kids;
  }
  best.forEach(e => e.setAttribute("data-scrape-card", "1"));
  return best.length;
}
"""


def find_cards(page: Page, minimum: int = 1) -> Locator | None:
    """Return the result cards if the page shows at least ``minimum``."""
    for selector in CARD_SELECTORS:
        try:
            cards = page.locator(selector).filter(has_text=CARD_TEXT_FILTER)
            if cards.count() >= minimum:
                return cards
        except PWError:
            continue
    try:  # structural fallback
        if page.evaluate(_TAG_CARDS_JS, CARD_TEXT_FILTER.pattern) >= minimum:
            return page.locator("[data-scrape-card]")
    except PWError:
        pass
    return None


def save_diagnostics(page: Page, folder: Path) -> None:
    """Save what the script can see, so the detection settings can be fixed."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "page.html").write_text(page.content(), encoding="utf-8")
    (folder / "page_text.txt").write_text(
        f"URL: {page.url}\n\n{page.inner_text('body')}", encoding="utf-8")
    page.screenshot(path=str(folder / "page.png"), full_page=True)
    print(f"Diagnostics saved to {folder} (page.html, page_text.txt, page.png).")


def wait_for_results(page: Page, diag_dir: Path) -> Locator:
    """Wait until the results are showing, or until you press Enter."""
    pressed = threading.Event()

    def wait_for_enter() -> None:
        try:
            input()
        except EOFError:
            return
        pressed.set()

    threading.Thread(target=wait_for_enter, daemon=True).start()
    print("Fill in the Uswitch form in the browser window. I will take over "
          "automatically once the results are showing.\n"
          "If I don't, press Enter here while the results page is open.")

    deadline = time.monotonic() + WAIT_FOR_RESULTS_S
    while time.monotonic() < deadline:
        try:
            if pressed.is_set():
                print(f"Taking over on request at {page.url}")
                page.wait_for_load_state("networkidle", timeout=15_000)
                cards = find_cards(page)
                if cards is None:
                    save_diagnostics(page, diag_dir)
                    raise RuntimeError(
                        "No result cards found on this page. Please send the "
                        "diagnostics folder so the selectors can be fixed.")
                print(f"Found {cards.count()} cards.")
                return cards
            cards = find_cards(page, MIN_CARDS_FOR_RESULTS)
            if cards is not None:
                page.wait_for_load_state("networkidle", timeout=15_000)
                cards = find_cards(page) or cards
                print(f"Results page detected at {page.url} "
                      f"({cards.count()} cards so far).")
                return cards
        except PWTimeout:
            pass
        except PWError:
            pass  # page mid-navigation; try again
        time.sleep(POLL_INTERVAL_S)
    raise TimeoutError("Results page not detected. Run again and press Enter "
                       "on the results page to take over manually.")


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


PLAN_WORDS = re.compile(
    r"fix|flex|variable|tracker|tariff|saver|deal|\b\d{1,2}\s*m(onths?)?\b|v\d", re.I)
NOT_A_NAME = re.compile(r"£|per (year|month|day|kwh)|details|select|switch|view|"
                        r"cheapest|recommended|exit fee", re.I)


def guess_name_lines(text: str) -> tuple[str, str]:
    """Fallback (supplier, plan name) from a card's text when no selector hit.

    Supplier: the first short line that is not a price or button label.
    Plan name: the first such line that looks like a tariff name.
    """
    lines = [ln.strip() for ln in text.splitlines()
             if ln.strip() and len(ln.strip()) <= 80 and not NOT_A_NAME.search(ln)]
    supplier = lines[0] if lines else ""
    plan = next((ln for ln in lines[1:] if PLAN_WORDS.search(ln)),
                lines[1] if len(lines) > 1 else "")
    return supplier, plan


def read_card(card: Locator, payment_method: str) -> tuple[ScrapedTariff, str]:
    """Open a card's details and parse it. Returns the row and the raw text."""
    open_details(card)
    text = card.inner_text()
    plan_name = first_text(card, PLAN_NAME_SELECTORS)
    supplier = (first_text(card, SUPPLIER_SELECTORS)
                or first_text(card, [SUPPLIER_LOGO_SELECTOR], attribute="alt"))
    supplier = re.sub(r"\s*logo$", "", supplier, flags=re.I)
    guessed_supplier, guessed_plan = guess_name_lines(text)
    row = parse_card_text(text, plan_name or guessed_plan,
                          supplier or guessed_supplier, payment_method)
    if not plan_name and guessed_plan:
        row.notes = "; ".join(filter(None, [row.notes, "CHECK: plan name guessed"]))
    return row, text


# ---------------------------------------------------------------------------
# Main routine
# ---------------------------------------------------------------------------


def scrape_uswitch(payment_method: str, output_csv: Path) -> list[ScrapedTariff]:
    """Open Uswitch, wait for you to reach the results, scrape, save, close."""
    debug_html = output_csv.with_name(output_csv.stem + "_page.html")
    debug_text = output_csv.with_name(output_csv.stem + "_cards.txt")
    diag_dir = output_csv.with_name("uswitch_diagnostics")
    rows: list[ScrapedTariff] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=False)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(START_URL)
            cards = wait_for_results(page, diag_dir)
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

    # Drop duplicates (the same plan can appear in more than one list), but
    # never merge rows whose name could not be read.
    unique: list[ScrapedTariff] = []
    seen: set[tuple[str, str]] = set()
    for r in rows:
        key = (r.supplier, r.plan_name)
        if r.plan_name and key in seen:
            continue
        seen.add(key)
        unique.append(r)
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
