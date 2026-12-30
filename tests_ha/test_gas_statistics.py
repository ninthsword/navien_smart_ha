"""Verify gas cumulative continuity in Home Assistant's real recorder."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import get_instance
from homeassistant.util import dt as dt_util

from custom_components.navien_smarthome.gas_statistics import (
    async_import_gas_statistics,
    statistic_id,
)

from ._ha_compat import async_recorder_block_till_done
from .conftest import make_boiler


def day_row(day: int, total: int) -> dict[str, int]:
    """Return one daily gas row in the server's tenths-of-m³ unit."""
    return {
        "year": 2026,
        "month": 8,
        "day": day,
        "gasMeter": total,
        "heatGasMeter": 0,
        "hotWaterGasMeter": total,
    }


async def read_total_rows(
    hass: HomeAssistant, stat_id: str
) -> list[StatisticsRow]:
    """Read the imported rows on the recorder executor."""
    start = dt_util.start_of_local_day(date(2026, 8, 1))
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        start + timedelta(days=4),
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return result[stat_id]


async def test_gas_rewrite_keeps_the_preceding_cumulative_sum(
    hass: HomeAssistant,
) -> None:
    """A later shorter server window splices onto the prior cumulative series."""
    boiler = make_boiler()
    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterThisMonth": [day_row(1, 10), day_row(2, 20)]
            }
        },
        now=100.0,
    )
    stat_id = statistic_id(boiler, "total")

    assert await async_import_gas_statistics(hass, boiler) == 2
    await async_recorder_block_till_done(hass)
    rows = await read_total_rows(hass, stat_id)
    assert [(row.get("state"), row.get("sum")) for row in rows] == [
        (1.0, 1.0),
        (2.0, 3.0),
    ]

    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterThisMonth": [day_row(2, 25), day_row(3, 40)]
            }
        },
        now=200.0,
    )
    assert await async_import_gas_statistics(hass, boiler) == 2
    await async_recorder_block_till_done(hass)
    rows = await read_total_rows(hass, stat_id)

    assert [(row.get("state"), row.get("sum")) for row in rows] == [
        (1.0, 1.0),
        (2.5, 3.5),
        (4.0, 7.5),
    ]


def gas_row(year: int, month: int, day: int, total: int) -> dict[str, int]:
    """Return one gas row; ``day`` 0 is a whole-month row."""
    return {
        "year": year,
        "month": month,
        "day": day,
        "gasMeter": total,
        "heatGasMeter": 0,
        "hotWaterGasMeter": total,
    }


async def read_rows_between(
    hass: HomeAssistant, stat_id: str, first: date, last: date
) -> list[tuple[date, float | None, float | None]]:
    """Read (local day, state, sum) for every stored row from ``first`` to ``last``."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.start_of_local_day(first),
        dt_util.start_of_local_day(last + timedelta(days=1)),
        {stat_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (
            dt_util.as_local(dt_util.utc_from_timestamp(row.get("start", 0.0))).date(),
            row.get("state"),
            row.get("sum"),
        )
        for row in result.get(stat_id, [])
    ]


async def test_month_leaving_the_daily_window_keeps_its_stored_days(
    hass: HomeAssistant,
) -> None:
    """A month that later arrives only as a monthly total keeps the daily rows already stored.

    The server sends daily rows for last month and this month only. When a month drops out of
    that window it arrives as one whole-month row, which must not overwrite that month's first
    day: doing so put the whole month on the 1st and a matching negative usage on the 2nd.
    """
    boiler = make_boiler()
    stat_id = statistic_id(boiler, "total")

    # In November: October and November arrive as days.
    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterLastMonth": [gas_row(2026, 10, 1, 10), gas_row(2026, 10, 2, 20)],
                "gasMeterThisMonth": [gas_row(2026, 11, 1, 30)],
                "gasMeterThisYear": [
                    gas_row(2026, 9, 0, 100),
                    gas_row(2026, 10, 0, 30),
                    gas_row(2026, 11, 0, 30),
                ],
            }
        },
        now=100.0,
    )
    await async_import_gas_statistics(hass, boiler)
    await async_recorder_block_till_done(hass)
    before = await read_rows_between(hass, stat_id, date(2026, 9, 1), date(2026, 11, 30))
    assert before == [
        (date(2026, 9, 1), 10.0, 10.0),
        (date(2026, 10, 1), 1.0, 11.0),
        (date(2026, 10, 2), 2.0, 13.0),
        (date(2026, 11, 1), 3.0, 16.0),
    ]

    # In December: October now arrives only as its monthly total.
    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterLastMonth": [gas_row(2026, 11, 1, 30), gas_row(2026, 11, 2, 40)],
                "gasMeterThisMonth": [gas_row(2026, 12, 1, 50)],
                "gasMeterThisYear": [
                    gas_row(2026, 9, 0, 100),
                    gas_row(2026, 10, 0, 30),
                    gas_row(2026, 11, 0, 70),
                    gas_row(2026, 12, 0, 50),
                ],
            }
        },
        now=200.0,
    )
    await async_import_gas_statistics(hass, boiler)
    await async_recorder_block_till_done(hass)
    after = await read_rows_between(hass, stat_id, date(2026, 9, 1), date(2026, 12, 31))

    assert after == [
        (date(2026, 9, 1), 10.0, 10.0),
        (date(2026, 10, 1), 1.0, 11.0),
        (date(2026, 10, 2), 2.0, 13.0),
        (date(2026, 11, 1), 3.0, 16.0),
        (date(2026, 11, 2), 4.0, 20.0),
        (date(2026, 12, 1), 5.0, 25.0),
    ]


async def test_a_month_with_no_stored_days_is_still_written_as_a_month(
    hass: HomeAssistant,
) -> None:
    """A month HA never stored days for (first install, a long outage) still gets its total."""
    boiler = make_boiler()
    stat_id = statistic_id(boiler, "total")
    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterLastMonth": [gas_row(2026, 11, 1, 30)],
                "gasMeterThisMonth": [gas_row(2026, 12, 1, 50)],
                "gasMeterThisYear": [gas_row(2026, 9, 0, 100), gas_row(2026, 10, 0, 30)],
            }
        },
        now=100.0,
    )
    await async_import_gas_statistics(hass, boiler)
    await async_recorder_block_till_done(hass)
    rows = await read_rows_between(hass, stat_id, date(2026, 9, 1), date(2026, 12, 31))
    assert rows == [
        (date(2026, 9, 1), 10.0, 10.0),
        (date(2026, 10, 1), 3.0, 13.0),
        (date(2026, 11, 1), 3.0, 16.0),
        (date(2026, 12, 1), 5.0, 21.0),
    ]


async def test_a_month_stored_only_as_its_total_follows_a_corrected_total(
    hass: HomeAssistant,
) -> None:
    """A stored row on the 1st alone is a monthly total, not stored days, so it is rewritten."""
    boiler = make_boiler()
    stat_id = statistic_id(boiler, "total")
    for now, september in ((100.0, 100), (200.0, 120)):
        boiler.apply_status(
            {
                "__gas_meter__": {
                    "gasMeterThisMonth": [gas_row(2026, 11, 1, 30)],
                    "gasMeterThisYear": [gas_row(2026, 9, 0, september)],
                }
            },
            now=now,
        )
        await async_import_gas_statistics(hass, boiler)
        await async_recorder_block_till_done(hass)
    rows = await read_rows_between(hass, stat_id, date(2026, 9, 1), date(2026, 11, 30))
    assert rows == [
        (date(2026, 9, 1), 12.0, 12.0),
        (date(2026, 11, 1), 3.0, 15.0),
    ]


@pytest.mark.parametrize("first_total", [0, 30, None])
async def test_january_first_rollover_preserves_year_and_daily_sums(
    hass: HomeAssistant, first_total: int | None
) -> None:
    """January drops 2025 and replaces November's daily data with a monthly total."""
    boiler = make_boiler()
    stat_id = statistic_id(boiler, "total")
    months = [gas_row(2026, 10, 0, 40), gas_row(2026, 11, 0, 30), gas_row(2026, 12, 0, 90)]
    december = [gas_row(2026, 12, 1, 50), gas_row(2026, 12, 31, 40)]
    history = [
        (date(2025, 12, 1), 10.0, 10.0),
        (date(2026, 10, 1), 4.0, 14.0),
        (date(2026, 11, 1), 1.0, 15.0),
        (date(2026, 11, 2), 2.0, 17.0),
        (date(2026, 12, 1), 5.0, 22.0),
        (date(2026, 12, 31), 4.0, 26.0),
    ]
    boiler.apply_status(
        {
            "__gas_meter__": {
                "gasMeterLastYear": [gas_row(2025, 12, 0, 100)],
                "gasMeterThisYear": months,
                "gasMeterLastMonth": [gas_row(2026, 11, 1, 10), gas_row(2026, 11, 2, 20)],
                "gasMeterThisMonth": december,
            }
        },
        now=100.0,
    )
    await async_import_gas_statistics(hass, boiler)
    await async_recorder_block_till_done(hass)
    first, last = date(2025, 12, 1), date(2027, 1, 1)
    assert await read_rows_between(hass, stat_id, first, last) == history

    for index, total in enumerate([None, 30] if first_total is None else [first_total]):
        daily = gas_row(2027, 1, 1, total or 0)
        boiler.apply_status(
            {
                "__gas_meter__": {
                    "gasMeterLastYear": months,
                    "gasMeterThisYear": [gas_row(2027, 1, 0, total or 0)],
                    "gasMeterLastMonth": december,
                    "gasMeterThisMonth": [{**daily, "gasMeter": total}],
                }
            },
            now=200.0 + index,
        )
        await async_import_gas_statistics(hass, boiler)
        await async_recorder_block_till_done(hass)
        usage = (total or 0) / 10
        assert await read_rows_between(hass, stat_id, first, last) == [
            *history, (last, usage, 26.0 + usage)
        ]
