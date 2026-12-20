# energy

Household energy calculator: compares dual-fuel tariffs against a monthly
electricity and gas usage profile, costing each plan only up to the end of its
own contract term.

## Usage

```bash
pip install -r requirements.txt
python energy_compare.py
```

All household settings are PLACEHOLDER values at the top of `main()` in
`energy_compare.py` (address, payment method, plan type, current plan end
date, EV ownership and monthly kWh for each fuel). Replace them with your own
locally. Point `tariff_csv` at a CSV of plans in the same format as
`tariffs_example.csv`, which also holds **placeholder suppliers and rates, not
real offers**. Plans are labelled by their exact `plan_name` in every figure.

Outputs in `output/`:

| File | What it shows |
|---|---|
| `01_usage_profile.png` | monthly kWh for each fuel |
| `02_cumulative_cost.png` | running cost of each plan up to its contract end, plus the running difference against the benchmark, with a circle wherever one plan overtakes another |
| `03_cost_breakdown.png` | contract total and average per month, split into standing charge and unit cost for each fuel |
| `04_rates.png` | the four rates for every plan |
| `05_monthly_bill.png` | the bill for each monthly period of each plan's term |
| `06_standing_vs_unit.png` | 12-month cost against usage relative to the benchmark: shows whether a low standing charge or a low unit rate wins at your usage, and the break-even usage |
| `summary.csv` | the numbers behind the figures |
| `crossovers.csv` | dates on which one plan's cumulative cost overtakes another's |

## Cost model

For every plan, cost is simulated day by day from the switch date (today if
the current plan has ended, otherwise its end date) for `contract_months`.
Each month's kWh is spread evenly over its days. Daily cost is

    elec standing + elec kWh x elec unit rate + gas standing + gas kWh x gas unit rate

with rates taken as VAT-inclusive (as Uswitch shows them). Variable tariffs
without a term are costed over `variable_plan_horizon_months` at today's
rates, which ignores future price-cap changes. Exit fees are not considered.

## Getting tariffs from Uswitch

```bash
playwright install chromium
python uswitch_scraper.py
```

A browser window opens on Uswitch. Fill in the form yourself. Once the results
page is showing (at least three plans visible), the script takes over by
itself: it loads every result, opens each plan's tariff details, saves
`tariffs_uswitch.csv` and closes the browser. **If it does not take over,
press Enter in the terminal** while the results page is open. If it then
still finds no plans, it saves `uswitch_diagnostics/` (page HTML, page text
and a screenshot). Those files show what the page looks like, so the detection
settings at the top of the script can be fixed. They may contain your address,
so they are git-ignored.

The script is **untested against the live site** (checked only against mock
pages). Rows it could not read fully, or whose plan name had to be guessed,
are flagged in the `notes` column. `energy_compare.py` refuses to run while a
rate is missing. Check Uswitch's terms of use first.
