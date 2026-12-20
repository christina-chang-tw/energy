"""Compare dual-fuel energy tariffs against a household's monthly usage profile.

All household settings live in ``main()``. Tariffs are read from a CSV (see
``tariffs_example.csv`` for the schema), which you can fill in by hand from
Uswitch results or generate with the untested ``uswitch_scraper.py``.

For every plan the script simulates the bill day by day from the switch date
until the end of that plan's contract (or a chosen horizon for variable plans
without a fixed term), including:

* electricity daily standing charge (p/day)
* electricity unit rate (p/kWh)
* gas daily standing charge (p/day)
* gas unit rate (p/kWh)

Outputs (written to ``output_dir``):

* ``01_usage_profile.png``      monthly electricity and gas usage
* ``02_cumulative_cost.png``    running cost of each plan up to its contract end
* ``03_cost_breakdown.png``     contract total and average monthly cost, split
                                into standing charge and unit cost per fuel
* ``04_rates.png``              the four rates side by side for every plan
* ``05_monthly_bill.png``       month-by-month bill of each plan
* ``06_standing_vs_unit.png``   annual cost against annual usage for each plan,
                                showing where a low standing charge beats a
                                low unit rate and vice versa
* ``summary.csv``               the numbers behind the figures
* ``crossovers.csv``            dates on which one plan overtakes another in
                                cumulative cost
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # render to files, no display needed

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

# ---------------------------------------------------------------------------
# Plot styling
# ---------------------------------------------------------------------------

# Categorical colours in a fixed order (colour-blind checked on white).
# A plan keeps its colour in every figure because colours are assigned by the
# plan's position in the input file, not by its cost rank.
SERIES_COLOURS: list[str] = [
    "#257de0", "#f47230", "#00b894", "#f2a600",
    "#ee7fac", "#008a17", "#6a4ce2", "#ec4647",
]
# Cost components: electricity in blues, gas in oranges, standing charge in
# the lighter shade so the four stacked segments read as two pairs.
COMPONENT_COLOURS: dict[str, str] = {
    "Electricity standing": "#9ec5f4",
    "Electricity unit": "#257de0",
    "Gas standing": "#f9b88f",
    "Gas unit": "#f47230",
}
TEXT_PRIMARY = "#191919"
TEXT_SECONDARY = "#666666"
GRID_COLOUR = "#e5e5e5"

plt.rcParams.update(
    {
        "figure.dpi": 100,
        "savefig.dpi": 200,
        "font.size": 10,
        "axes.edgecolor": GRID_COLOUR,
        "axes.labelcolor": TEXT_SECONDARY,
        "axes.titlecolor": TEXT_PRIMARY,
        "axes.titleweight": "bold",
        "axes.grid": True,
        "grid.color": GRID_COLOUR,
        "grid.linewidth": 0.8,
        "axes.axisbelow": True,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "xtick.color": TEXT_SECONDARY,
        "ytick.color": TEXT_SECONDARY,
        "legend.frameon": False,
    }
)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

MONTHS: list[str] = list(calendar.month_abbr)[1:]  # ["Jan", ..., "Dec"]


@dataclass
class Household:
    """Everything about the household that affects the comparison."""

    address: str
    email: str
    payment_method: str  # e.g. "Monthly direct debit"
    plan_type: str  # "fixed", "variable" or "any"
    current_plan_end: date | None  # None means it has already ended
    owns_ev: bool
    elec_kwh_per_month: dict[int, float]  # month number (1-12) -> kWh
    gas_kwh_per_month: dict[int, float]  # month number (1-12) -> kWh
    switch_date: date = field(init=False)

    def __post_init__(self) -> None:
        # Validate that all twelve months are present for both fuels.
        for name, profile in (
            ("electricity", self.elec_kwh_per_month),
            ("gas", self.gas_kwh_per_month),
        ):
            missing = set(range(1, 13)) - set(profile)
            if missing:
                raise ValueError(
                    f"{name} usage is missing months: "
                    f"{', '.join(MONTHS[m - 1] for m in sorted(missing))}"
                )
        # A new plan starts when the old one ends, or today if it has ended.
        today = date.today()
        if self.current_plan_end is None or self.current_plan_end < today:
            self.switch_date = today
        else:
            self.switch_date = self.current_plan_end

    @property
    def annual_elec_kwh(self) -> float:
        return sum(self.elec_kwh_per_month.values())

    @property
    def annual_gas_kwh(self) -> float:
        return sum(self.gas_kwh_per_month.values())


def expand_month_ranges(ranges: dict[str, float]) -> dict[int, float]:
    """Turn ``{"Oct-Dec": 100, "Jan-May": 50}`` into ``{10: 100, 11: 100, ...}``.

    Ranges wrap round the year end, so "Nov-Jan" means Nov, Dec, Jan. A single
    month ("Oct") is also accepted. Values are kWh *per month*.
    """
    lookup = {m.lower(): i for i, m in enumerate(MONTHS, start=1)}
    result: dict[int, float] = {}
    for key, kwh in ranges.items():
        parts = [p.strip().lower()[:3] for p in key.split("-")]
        start, end = lookup[parts[0]], lookup[parts[-1]]
        month = start
        while True:
            if month in result:
                raise ValueError(f"Month {MONTHS[month - 1]} is defined twice")
            result[month] = float(kwh)
            if month == end:
                break
            month = month % 12 + 1
    return result


# ---------------------------------------------------------------------------
# Tariffs
# ---------------------------------------------------------------------------

REQUIRED_COLUMNS: list[str] = [
    "supplier",
    "plan_name",
    "plan_type",
    "contract_months",
    "elec_standing_p_per_day",
    "elec_unit_p_per_kwh",
    "gas_standing_p_per_day",
    "gas_unit_p_per_kwh",
]
OPTIONAL_DEFAULTS: dict[str, object] = {
    "payment_method": "Monthly direct debit",
    "requires_ev": False,
    "is_benchmark": False,
    "notes": "",
}


def load_tariffs(csv_path: Path) -> pd.DataFrame:
    """Read the tariff CSV, check its columns and fill optional ones."""
    df = pd.read_csv(csv_path, comment="#", skipinitialspace=True)
    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{csv_path} is missing columns: {missing}")
    for col, default in OPTIONAL_DEFAULTS.items():
        if col not in df.columns:
            df[col] = default
    df["notes"] = df["notes"].fillna("")
    for col in ("requires_ev", "is_benchmark"):
        df[col] = df[col].astype(str).str.strip().str.lower().isin(
            ["true", "yes", "1", "y"]
        )
    df["plan_type"] = df["plan_type"].str.strip().str.lower()
    # Every rate must be a number; a blank (e.g. a scraper "CHECK" row) stops
    # the run rather than silently costing the plan as NaN.
    rate_cols = REQUIRED_COLUMNS[4:]
    df[rate_cols] = df[rate_cols].apply(pd.to_numeric, errors="coerce")
    bad = df[df[rate_cols].isna().any(axis=1)]
    if not bad.empty:
        raise ValueError(
            "Missing or non-numeric rates for: "
            + "; ".join(bad["plan_name"].astype(str))
            + f". Fill them in in {csv_path.name}.")
    # Empty contract length (typical of a variable tariff) -> NaN for now.
    df["contract_months"] = pd.to_numeric(df["contract_months"], errors="coerce")
    # Label each plan by its exact plan name. Only if two suppliers use the
    # same name is the supplier appended, so every label stays unique.
    df["supplier"] = df["supplier"].astype(str).str.strip()
    df["plan_name"] = df["plan_name"].astype(str).str.strip()
    duplicated = df["plan_name"].duplicated(keep=False)
    df["label"] = df["plan_name"].where(
        ~duplicated, df["plan_name"] + " (" + df["supplier"] + ")")
    if df["label"].duplicated().any():
        raise ValueError("Two rows share both supplier and plan name.")
    # Fix each plan's colour by its row order so it never changes between figures.
    df["colour"] = [SERIES_COLOURS[i % len(SERIES_COLOURS)] for i in range(len(df))]
    return df


def filter_tariffs(df: pd.DataFrame, household: Household) -> pd.DataFrame:
    """Keep plans that match the household's requirements.

    Benchmark rows (e.g. the price-cap tariff) are always kept as a reference.
    """
    keep = pd.Series(True, index=df.index)
    if household.plan_type != "any":
        keep &= df["plan_type"] == household.plan_type
    keep &= (
        df["payment_method"].str.strip().str.lower()
        == household.payment_method.strip().lower()
    )
    if not household.owns_ev:
        keep &= ~df["requires_ev"]
    keep |= df["is_benchmark"]
    filtered = df[keep].copy()
    if filtered.empty:
        raise ValueError("No tariffs match the household's requirements.")
    return filtered


# ---------------------------------------------------------------------------
# Cost model
# ---------------------------------------------------------------------------


def daily_usage(household: Household, start: date, end: date) -> pd.DataFrame:
    """Daily kWh for each fuel, spreading each month's usage evenly over its days.

    ``end`` is exclusive.
    """
    days = pd.date_range(start, end, inclusive="left", freq="D")
    days_in_month = days.days_in_month
    elec = days.month.map(household.elec_kwh_per_month) / days_in_month
    gas = days.month.map(household.gas_kwh_per_month) / days_in_month
    return pd.DataFrame({"elec_kwh": elec, "gas_kwh": gas}, index=days)


def simulate_plan(
    plan: pd.Series,
    household: Household,
    default_horizon_months: int,
    prices_include_vat: bool,
    vat_rate: float,
) -> pd.DataFrame:
    """Day-by-day cost of one plan in pounds, from switch date to contract end."""
    months = plan["contract_months"]
    if pd.isna(months) or months <= 0:
        months = default_horizon_months  # variable plan with no fixed term
    start = pd.Timestamp(household.switch_date)
    end = start + pd.DateOffset(months=int(months))
    usage = daily_usage(household, start.date(), end.date())

    vat = 1.0 if prices_include_vat else 1.0 + vat_rate
    p_to_gbp = vat / 100.0
    cost = pd.DataFrame(index=usage.index)
    cost["Electricity standing"] = plan["elec_standing_p_per_day"] * p_to_gbp
    cost["Electricity unit"] = usage["elec_kwh"] * plan["elec_unit_p_per_kwh"] * p_to_gbp
    cost["Gas standing"] = plan["gas_standing_p_per_day"] * p_to_gbp
    cost["Gas unit"] = usage["gas_kwh"] * plan["gas_unit_p_per_kwh"] * p_to_gbp
    cost["total"] = cost[list(COMPONENT_COLOURS)].sum(axis=1)
    cost["cumulative"] = cost["total"].cumsum()
    return cost


def summarise(
    tariffs: pd.DataFrame, daily_costs: dict[str, pd.DataFrame]
) -> pd.DataFrame:
    """One row per plan: totals per component, contract total and averages."""
    rows = []
    for _, plan in tariffs.iterrows():
        cost = daily_costs[plan["label"]]
        n_days = len(cost)
        n_months = n_days / (365.25 / 12)
        row = {
            "label": plan["label"],
            "plan_type": plan["plan_type"],
            "contract_months": plan["contract_months"],
            "simulated_days": n_days,
            "start": cost.index[0].date(),
            "end": (cost.index[-1] + pd.Timedelta(days=1)).date(),
        }
        for comp in COMPONENT_COLOURS:
            row[f"{comp} (GBP)"] = round(cost[comp].sum(), 2)
        row["contract_total_gbp"] = round(cost["total"].sum(), 2)
        row["avg_monthly_gbp"] = round(cost["total"].sum() / n_months, 2)
        row["annualised_gbp"] = round(cost["total"].sum() / n_days * 365, 2)
        row["is_benchmark"] = plan["is_benchmark"]
        rows.append(row)
    return (
        pd.DataFrame(rows)
        .sort_values("avg_monthly_gbp")
        .reset_index(drop=True)
    )


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------


def _gbp(x: float, _pos: object = None) -> str:
    return f"£{x:,.0f}"


def plot_usage(household: Household, out: Path) -> None:
    """Monthly kWh for each fuel on separate panels (different scales)."""
    fig, axes = plt.subplots(1, 2, figsize=(11, 3.8), sharex=True)
    for ax, profile, colour, title in (
        (axes[0], household.elec_kwh_per_month, COMPONENT_COLOURS["Electricity unit"],
         f"Electricity, {household.annual_elec_kwh:,.0f} kWh/yr"),
        (axes[1], household.gas_kwh_per_month, COMPONENT_COLOURS["Gas unit"],
         f"Gas, {household.annual_gas_kwh:,.0f} kWh/yr"),
    ):
        values = [profile[m] for m in range(1, 13)]
        bars = ax.bar(MONTHS, values, color=colour, width=0.7)
        ax.bar_label(bars, fmt="%.0f", fontsize=8, color=TEXT_SECONDARY, padding=2)
        ax.set_title(title, loc="left")
        ax.set_ylabel("kWh per month")
        ax.grid(axis="x", visible=False)
        ax.margins(y=0.12)  # headroom for the bar labels
    fig.suptitle("Household usage profile", x=0.01, ha="left",
                 fontweight="bold", color=TEXT_PRIMARY)
    fig.tight_layout()
    fig.savefig(out / "01_usage_profile.png")
    plt.close(fig)


def plot_cumulative(
    tariffs: pd.DataFrame, daily_costs: dict[str, pd.DataFrame],
    household: Household, out: Path,
) -> None:
    """Running cost of each plan, drawn only up to its own contract end.

    Top panel: absolute cumulative cost. Bottom panel: the same curves minus
    a reference (the benchmark row if there is one, otherwise the plan with
    the highest average monthly cost), which separates plans whose absolute
    curves overlap. Each panel has a single y-axis.
    """
    bench = tariffs[tariffs["is_benchmark"]]
    if not bench.empty:
        ref_label = bench["label"].iloc[0]
    else:  # dearest plan per day on your usage
        ref_label = max(daily_costs, key=lambda k: daily_costs[k]["total"].mean())
    ref = daily_costs[ref_label]

    fig, (ax, ax_d) = plt.subplots(
        2, 1, figsize=(11, 8.5), sharex=True, height_ratios=[3, 2])
    ends: list[tuple[float, pd.Timestamp]] = []
    for _, plan in tariffs.iterrows():
        cost = daily_costs[plan["label"]]
        style = "--" if plan["is_benchmark"] else "-"
        kw = {"color": plan["colour"], "lw": 2}
        ax.plot(cost.index, cost["cumulative"], style, label=plan["label"], **kw)
        ax.plot(cost.index[-1], cost["cumulative"].iloc[-1], "o", ms=7,
                color=plan["colour"], mec="white", mew=1.5)
        ends.append((cost["cumulative"].iloc[-1], cost.index[-1]))

        # Difference only where both this plan and the reference are simulated.
        common = cost.index.intersection(ref.index)
        if plan["label"] != ref_label and len(common):
            diff = cost.loc[common, "cumulative"] - ref.loc[common, "cumulative"]
            ax_d.plot(common, diff, style, **kw)
            ax_d.plot(common[-1], diff.iloc[-1], "o", ms=7,
                      color=plan["colour"], mec="white", mew=1.5)
            ax_d.annotate(f"{diff.iloc[-1]:+,.0f}", xy=(common[-1], diff.iloc[-1]),
                          xytext=(6, 0), textcoords="offset points",
                          va="center", fontsize=8, color=TEXT_PRIMARY)

    # Label each end point with the contract total, nudging labels apart
    # vertically so they do not overlap when totals are close.
    ends.sort()
    min_gap = 0.04 * max(e[0] for e in ends)
    last_y = -1e9
    for total, x in ends:
        y = max(total, last_y + min_gap)
        ax.annotate(
            _gbp(total), xy=(x, total),
            xytext=(x + pd.Timedelta(days=12), y), textcoords="data",
            va="center", fontsize=8, color=TEXT_PRIMARY,
            arrowprops={"arrowstyle": "-", "color": TEXT_SECONDARY, "lw": 0.6},
        )
        last_y = y

    ax.yaxis.set_major_formatter(_gbp)
    ax.set_ylabel("Cumulative cost (inc. VAT)")
    ax.set_title(
        f"Cumulative cost from {household.switch_date:%d %b %Y} to each plan's "
        "contract end (dashed = benchmark)", loc="left")
    ax.legend(loc="upper left", fontsize=8)
    ax.set_ylim(bottom=0)

    # Mark every date on which one plan overtakes another. In the lower panel
    # two plans cross exactly where their cumulative costs cross, and a plan
    # crossing zero is overtaking the reference.
    for _, row in find_crossovers(tariffs, daily_costs).iterrows():
        y = (daily_costs[row["plan_a"]].loc[row["date"], "cumulative"]
             - ref.loc[row["date"], "cumulative"])
        ax_d.plot(row["date"], y, "o", ms=8, mfc="none", mec=TEXT_PRIMARY, mew=1.2)
    ax_d.axhline(0, color=TEXT_SECONDARY, lw=1)
    ax_d.yaxis.set_major_formatter(lambda v, _p: f"{v:+,.0f}")
    ax_d.set_ylabel("£ vs reference")
    ax_d.set_title(f"Running difference against {ref_label} "
                   "(below zero = cheaper so far, circles = one plan "
                   "overtakes another)", loc="left", fontsize=10)
    ax_d.xaxis.set_major_locator(mdates.MonthLocator(interval=2))
    ax_d.xaxis.set_major_formatter(mdates.DateFormatter("%b %y"))
    ax_d.set_xlim(left=pd.Timestamp(household.switch_date))
    fig.tight_layout()
    fig.savefig(out / "02_cumulative_cost.png")
    plt.close(fig)


def find_crossovers(
    tariffs: pd.DataFrame, daily_costs: dict[str, pd.DataFrame]
) -> pd.DataFrame:
    """Dates on which one plan's cumulative cost overtakes another's.

    Only the period both plans cover is compared, because after the shorter
    contract ends its price is unknown. ``cheaper_after`` is the plan that is
    cheaper from that date onward.
    """
    labels = list(tariffs["label"])
    rows = []
    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            ca, cb = daily_costs[a]["cumulative"], daily_costs[b]["cumulative"]
            common = ca.index.intersection(cb.index)
            diff = (ca.loc[common] - cb.loc[common]).round(6)
            sign = diff.apply(lambda v: (v > 0) - (v < 0))
            sign = sign[sign != 0]  # ignore exact ties
            flips = sign.index[1:][sign.values[1:] != sign.values[:-1]]
            for day in flips:
                rows.append({
                    "date": day,
                    "plan_a": a,
                    "plan_b": b,
                    "cheaper_after": a if diff.loc[day] < 0 else b,
                })
    cols = ["date", "plan_a", "plan_b", "cheaper_after"]
    return pd.DataFrame(rows, columns=cols).sort_values("date", ignore_index=True)


def plot_standing_vs_unit(
    tariffs: pd.DataFrame, household: Household, out: Path,
    prices_include_vat: bool, vat_rate: float,
) -> None:
    """Annual cost against annual usage: low standing charge vs low unit rate.

    For one fuel, a year on a plan costs 365 x standing + kWh x unit rate. The
    curves are drawn relative to a reference plan (the benchmark, or the
    most expensive plan if there is none), so each line is

        365 x (standing - standing_ref) + kWh x (unit - unit_ref)

    Its value at zero usage is the standing-charge difference and its slope is
    the unit-rate difference. A plan with a lower standing charge but a higher
    unit rate starts below the others and climbs, so it wins at usage below
    the point where its line crosses another and loses above it. The dotted
    vertical line is your usage. The third panel scales both fuels together
    by the same factor relative to your profile: the overall dual-fuel answer.
    """
    vat = 1.0 if prices_include_vat else 1.0 + vat_rate
    elec_kwh, gas_kwh = household.annual_elec_kwh, household.annual_gas_kwh

    def annual(plan: pd.Series, scale: pd.Series, fuels: tuple[str, ...]) -> pd.Series:
        """Cost over 12 months in GBP at ``scale`` x your annual usage."""
        total = pd.Series(0.0, index=scale.index)
        for fuel, kwh in (("elec", elec_kwh), ("gas", gas_kwh)):
            if fuel in fuels:
                total += vat * (365 * plan[f"{fuel}_standing_p_per_day"]
                                + scale * kwh * plan[f"{fuel}_unit_p_per_kwh"]) / 100
        return total

    ref_plan = reference_plan(tariffs, household)
    scale = pd.Series([f / 100 for f in range(0, 251)])  # 0 to 2.5 x your usage
    panels = [
        ("Electricity", ("elec",), elec_kwh, "Annual electricity use (kWh)"),
        ("Gas", ("gas",), gas_kwh, "Annual gas use (kWh)"),
        ("Dual fuel", ("elec", "gas"), 1.0, "Usage relative to your profile (1 = yours)"),
    ]
    fig, axes = plt.subplots(1, 3, figsize=(15, 5.4))
    for ax, (title, fuels, x_unit, xlabel) in zip(axes, panels):
        x = scale * x_unit
        ref_cost = annual(ref_plan, scale, fuels)
        at_yours: list[tuple[float, str]] = []
        for _, plan in tariffs.iterrows():
            cost = annual(plan, scale, fuels)
            diff = cost - ref_cost
            i_yours = 100  # scale index 100 is exactly your usage
            style = "--" if plan["is_benchmark"] else "-"
            ax.plot(x, diff, style, lw=2, color=plan["colour"], label=plan["label"])
            ax.plot(x.iloc[i_yours], diff.iloc[i_yours], "o", ms=7,
                    color=plan["colour"], mec="white", mew=1.5)
            at_yours.append((cost.iloc[i_yours], plan["label"]))
        ax.axhline(0, color=TEXT_SECONDARY, lw=1)
        ax.axvline(x_unit, color=TEXT_SECONDARY, lw=1, ls=":")
        best = min(at_yours)
        ax.set_title(f"{title}: cheapest at your usage is\n{best[1]} "
                     f"({_gbp(best[0])}/yr)", loc="left", fontsize=10)
        ax.set_xlabel(xlabel)
        ax.yaxis.set_major_formatter(lambda v, _p: f"{v:+,.0f}")
        ax.set_xlim(0, x.iloc[-1])
    axes[0].set_ylabel(f"£ per year vs {ref_plan['label']}\n(below zero = cheaper)")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower left", ncol=4, fontsize=8,
               bbox_to_anchor=(0.01, 0))
    fig.suptitle("Low standing charge or low unit rate? 12-month cost against usage, "
                 "relative to the reference (value at 0 kWh = standing-charge "
                 "difference, slope = unit-rate difference)",
                 x=0.01, ha="left", fontweight="bold", color=TEXT_PRIMARY, fontsize=11)
    fig.tight_layout(rect=(0, 0.08, 1, 1))
    fig.savefig(out / "06_standing_vs_unit.png")
    plt.close(fig)


def reference_plan(tariffs: pd.DataFrame, household: Household) -> pd.Series:
    """The benchmark row if there is one, else the dearest plan over 12 months
    at your usage (the same choice ``plot_cumulative`` makes)."""
    bench = tariffs[tariffs["is_benchmark"]]
    if not bench.empty:
        return bench.iloc[0]
    yearly = (
        365 * (tariffs["elec_standing_p_per_day"] + tariffs["gas_standing_p_per_day"])
        + household.annual_elec_kwh * tariffs["elec_unit_p_per_kwh"]
        + household.annual_gas_kwh * tariffs["gas_unit_p_per_kwh"]
    )
    return tariffs.loc[yearly.idxmax()]


def plot_breakdown(summary: pd.DataFrame, out: Path) -> None:
    """Stacked components: contract total (left) and average per month (right).

    The left panel is what you actually pay over each plan's term, which is
    not comparable across different contract lengths; the right panel
    normalises by length so plans can be compared like for like.
    """
    order = summary.iloc[::-1]  # cheapest at the top of a horizontal bar chart
    n_months = order["simulated_days"] / (365.25 / 12)
    fig, axes = plt.subplots(
        1, 2, figsize=(13, 0.55 * len(order) + 2.2), sharey=True)
    for ax, divisor, title, show_term in (
        (axes[0], 1.0, "Total over contract term", True),
        (axes[1], n_months, "Average per month", False),
    ):
        left = pd.Series(0.0, index=order.index)
        for comp, colour in COMPONENT_COLOURS.items():
            vals = order[f"{comp} (GBP)"] / divisor
            ax.barh(order["label"], vals, left=left, color=colour,
                    edgecolor="white", linewidth=1, height=0.65, label=comp)
            left += vals
        for y, (total, months) in enumerate(zip(left, n_months)):
            text = f"{_gbp(total)}  ({months:.0f} mo)" if show_term else _gbp(total)
            ax.text(total, y, "  " + text, va="center", fontsize=8,
                    color=TEXT_PRIMARY)
        ax.xaxis.set_major_formatter(_gbp)
        ax.set_title(title, loc="left")
        ax.grid(axis="y", visible=False)
        ax.margins(x=0.22)
    axes[0].legend(ncol=4, loc="upper left", bbox_to_anchor=(0, -0.08),
                   fontsize=8)
    fig.suptitle("Cost breakdown by fuel and charge type (sorted by average "
                 "monthly cost)", x=0.01, ha="left", fontweight="bold",
                 color=TEXT_PRIMARY)
    fig.tight_layout()
    fig.savefig(out / "03_cost_breakdown.png")
    plt.close(fig)


def plot_rates(tariffs: pd.DataFrame, summary: pd.DataFrame, out: Path) -> None:
    """The four rates for every plan, one panel each."""
    order = tariffs.set_index("label").loc[summary["label"]].iloc[::-1]
    panels = [
        ("elec_standing_p_per_day", "Electricity standing charge", "p/day"),
        ("elec_unit_p_per_kwh", "Electricity unit rate", "p/kWh"),
        ("gas_standing_p_per_day", "Gas standing charge", "p/day"),
        ("gas_unit_p_per_kwh", "Gas unit rate", "p/kWh"),
    ]
    fig, axes = plt.subplots(
        2, 2, figsize=(13, 2 * (0.4 * len(order) + 1.2)), sharey=True)
    for ax, (col, title, unit) in zip(axes.flat, panels):
        bars = ax.barh(order.index, order[col], color=order["colour"], height=0.65)
        ax.bar_label(bars, fmt="%.2f", fontsize=8, color=TEXT_PRIMARY, padding=3)
        ax.set_title(f"{title} ({unit})", loc="left")
        ax.grid(axis="y", visible=False)
        ax.margins(x=0.15)
    fig.suptitle("Tariff rates (as entered in the CSV)", x=0.01, ha="left",
                 fontweight="bold", color=TEXT_PRIMARY)
    fig.tight_layout()
    fig.savefig(out / "04_rates.png")
    plt.close(fig)


def bill_periods(cost: pd.DataFrame) -> pd.Series:
    """Sum daily cost into monthly bill periods that start on the switch date.

    Period k runs from start + k months to start + (k + 1) months, so every
    period is a full month (unlike calendar months, which would leave partial
    months at each end when the switch date falls mid-month).
    """
    start = cost.index[0]
    n = 0
    edges = [start]
    while edges[-1] <= cost.index[-1]:
        n += 1
        edges.append(start + pd.DateOffset(months=n))
    period = pd.cut(cost.index, bins=pd.DatetimeIndex(edges), right=False,
                    labels=pd.DatetimeIndex(edges[:-1]))
    return cost["total"].groupby(period, observed=True).sum()


def plot_monthly_bill(
    tariffs: pd.DataFrame, daily_costs: dict[str, pd.DataFrame],
    household: Household, out: Path,
) -> None:
    """Bill for each monthly period of each plan's term."""
    fig, ax = plt.subplots(figsize=(11, 6))
    for _, plan in tariffs.iterrows():
        bills = bill_periods(daily_costs[plan["label"]])
        style = "--" if plan["is_benchmark"] else "-"
        ax.plot(pd.DatetimeIndex(bills.index), bills.values, style, marker="o",
                ms=4, lw=2, color=plan["colour"], label=plan["label"])
    ax.yaxis.set_major_formatter(_gbp)
    ax.xaxis.set_major_locator(mdates.MonthLocator(interval=2))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %y"))
    ax.set_ylabel("Cost of the month starting on this date (inc. VAT)")
    ax.set_title(f"Monthly bill over each plan's term (periods start on the "
                 f"{household.switch_date.day}{_ordinal(household.switch_date.day)})",
                 loc="left")
    ax.legend(fontsize=8, loc="upper left", bbox_to_anchor=(0, -0.1), ncol=3)
    ax.set_ylim(bottom=0)
    fig.tight_layout()
    fig.savefig(out / "05_monthly_bill.png")
    plt.close(fig)


def _ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_comparison(
    household: Household,
    tariff_csv: Path,
    output_dir: Path,
    default_horizon_months: int = 12,
    prices_include_vat: bool = True,
    vat_rate: float = 0.05,
    max_plans_plotted: int = 8,
) -> pd.DataFrame:
    """Load, filter, cost and plot all plans. Returns the summary table."""
    output_dir.mkdir(parents=True, exist_ok=True)
    tariffs = filter_tariffs(load_tariffs(tariff_csv), household)

    daily_costs = {
        plan["label"]: simulate_plan(plan, household, default_horizon_months,
                                     prices_include_vat, vat_rate)
        for _, plan in tariffs.iterrows()
    }
    summary = summarise(tariffs, daily_costs)
    summary.to_csv(output_dir / "summary.csv", index=False)

    # Only eight distinguishable colours exist, so plot the cheapest plans
    # (by average monthly cost) plus any benchmark rows.
    keep = summary.loc[~summary["is_benchmark"], "label"].head(max_plans_plotted)
    keep = set(keep) | set(summary.loc[summary["is_benchmark"], "label"])
    plotted = tariffs[tariffs["label"].isin(keep)]
    summary_plotted = summary[summary["label"].isin(keep)].reset_index(drop=True)

    plot_usage(household, output_dir)
    plot_cumulative(plotted, daily_costs, household, output_dir)
    plot_breakdown(summary_plotted, output_dir)
    plot_rates(plotted, summary_plotted, output_dir)
    plot_monthly_bill(plotted, daily_costs, household, output_dir)
    plot_standing_vs_unit(plotted, household, output_dir,
                          prices_include_vat, vat_rate)

    crossovers = find_crossovers(tariffs, daily_costs)
    crossovers.to_csv(output_dir / "crossovers.csv", index=False)
    return summary


def main() -> None:
    # ------------------------------------------------------------------
    # Household settings: edit these.
    # ------------------------------------------------------------------
    # PLACEHOLDER values throughout this block: replace with your own.
    address = "PLACEHOLDER: house number and street, town, postcode"
    email = "PLACEHOLDER@example.com"  # only used by the Uswitch scraper
    payment_method = "Monthly direct debit"
    plan_type = "fixed"  # "fixed", "variable" or "any"
    # None = the current plan has already ended (switch today).
    # Otherwise a date, e.g. date(2027, 3, 31).
    current_plan_end: date | None = None
    owns_ev = False

    # Usage in kWh PER MONTH for each month in the range. Ranges may wrap
    # round the year end (e.g. "Nov-Jan"). Every month must appear once.
    # PLACEHOLDER usage figures.
    elec_usage = {
        "Oct-Mar": 250,
        "Apr-Sep": 150,
    }
    gas_usage = {
        "Nov-Feb": 1000,
        "Mar-Apr": 500,
        "May-Sep": 150,
        "Oct": 400,
    }

    # Tariff data and output.
    here = Path(__file__).resolve().parent
    tariff_csv = here / "tariffs_example.csv"  # replace with your own CSV
    output_dir = here / "output"
    variable_plan_horizon_months = 12  # term assumed for plans with no fixed end
    prices_include_vat = True  # Uswitch shows prices including 5 % VAT
    # ------------------------------------------------------------------

    household = Household(
        address=address,
        email=email,
        payment_method=payment_method,
        plan_type=plan_type,
        current_plan_end=current_plan_end,
        owns_ev=owns_ev,
        elec_kwh_per_month=expand_month_ranges(elec_usage),
        gas_kwh_per_month=expand_month_ranges(gas_usage),
    )

    summary = run_comparison(
        household,
        tariff_csv,
        output_dir,
        default_horizon_months=variable_plan_horizon_months,
        prices_include_vat=prices_include_vat,
    )

    print(f"Address:     {household.address}")
    print(f"Switch date: {household.switch_date:%d %b %Y}")
    print(f"Annual use:  {household.annual_elec_kwh:,.0f} kWh electricity, "
          f"{household.annual_gas_kwh:,.0f} kWh gas\n")
    cols = ["label", "contract_months", "contract_total_gbp",
            "avg_monthly_gbp", "annualised_gbp"]
    with pd.option_context("display.width", 140, "display.max_columns", None):
        print(summary[cols].to_string(index=False))
    crossovers = pd.read_csv(output_dir / "crossovers.csv")
    if not crossovers.empty:
        print("\nCrossovers (cumulative cost, over the period both plans cover):")
        for _, r in crossovers.iterrows():
            print(f"  {r['date'][:10]}: {r['cheaper_after']} becomes cheaper "
                  f"({r['plan_a']} vs {r['plan_b']})")
    print(f"\nFigures, summary.csv and crossovers.csv written to {output_dir}")


if __name__ == "__main__":
    main()
