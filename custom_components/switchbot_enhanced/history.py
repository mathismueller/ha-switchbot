"""Incremental, read-only Meter Pro CO₂ history over the settings connection."""

import logging
from collections import defaultdict
from datetime import UTC, datetime
from time import time

from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.helpers.storage import Store

from ._ble.meter_pro import parse_history_chunk
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
UNITS = {"co2": "ppm", "temperature": "°C", "humidity": "%"}
MAX_RECORDS = 5040
MAX_AGE = 7 * 86400
BATCH_RECORDS = 32


def history_store(hass, entry):
    return Store(hass, 1, f"{DOMAIN}.history.{entry.entry_id}")


class MeterHistory:
    """Keep recent samples and publish separate, completed UTC hours."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.store = history_store(hass, entry)
        self.data = {}
        self.pending = False

    async def load(self):
        self.data = await self.store.async_load() or {}

    def records(self):
        cutoff = time() - MAX_AGE
        return [r for r in self.data.get("records", []) if r["timestamp"] >= cutoff]

    async def _align_window(self, device, start, step, count, last):
        """Resolve a one-sample clock error against the last cached reading."""
        expected = (last["timestamp"] - start) // step
        paired = count - count % 2
        if paired < 4 or not -1 <= expected <= paired:
            return start
        # A four-record page around the expected overlap covers both neighbours.
        index = min(paired - 4, max(0, (expected - 1) // 2 * 2))
        page = await device.get_history_page(index, 4)
        if len(page) != 18:
            raise ValueError("Incomplete history overlap")
        matches = [
            row["index"]
            for row in parse_history_chunk(page, start, step, index)
            if abs(row["index"] - expected) <= 1
            and all(row[key] == last[key] for key in UNITS)
        ]
        # Flat readings are ambiguous. Keep the time-based estimate in that case.
        if len(matches) == 1:
            return last["timestamp"] - matches[0] * step
        return start

    async def sync(self, device):
        batch = BATCH_RECORDS * (4 if self.pending else 1)
        self.pending = False
        info = await device.get_history_range()
        start, end = info["start_time"], info["end_time"]
        step, count = info["step_seconds"], info["total_records"]
        now = int(time())
        if not (
            2 <= count <= 65536
            and 0 < step <= 3600
            and 0 < start <= end <= now + step
            and end - start == (count - 1) * step
        ):
            return

        # The meter estimates its start epoch anew on each download. Preserve
        # the grid for a growing buffer, align a rolling window by whole steps.
        rows = self.records()
        anchor = self.data.get("start", start)
        if step == self.data.get("step") and start <= self.data["end"] + step:
            shift = start - anchor
            if abs(shift) < step and (shift <= 0 or count > self.data["count"]):
                start = anchor
            else:
                start = anchor + round(shift / step) * step

            if rows and shift > 0 and count == self.data["count"]:
                start = await self._align_window(device, start, step, count, rows[-1])

        last = rows[-1]["timestamp"] if rows else 0
        cutoff = max(now - MAX_AGE, last + 1)
        # Each nine-byte block holds two samples. Wait for an unpaired tail.
        index = max(0, count - MAX_RECORDS, (cutoff - start + step - 1) // step)
        index -= index % 2
        stop = min(count, index + batch, (now - start) // step + 1)
        stop -= stop % 2
        self.pending = stop < count - count % 2
        try:
            while index < stop:
                size = min(4, stop - index)
                chunk = await device.get_history_page(index, size)
                if len(chunk) != size // 2 * 9:
                    raise ValueError("Incomplete history page")
                for row in parse_history_chunk(chunk, start, step, index):
                    if row["timestamp"] < cutoff:
                        continue
                    del row["index"]
                    if not 0 < row["co2"] <= 9999:
                        row["co2"] = None
                    if row["humidity"] > 100:
                        row["humidity"] = None
                    if not -50 <= row["temperature"] <= 100:
                        row["temperature"] = None
                    rows.append(row)
                index += size
        finally:
            # Commit complete pages even if the BLE connection was lost.
            updated = self.data
            if rows and rows[-1]["timestamp"] > last:
                updated = dict(
                    start=start,
                    step=step,
                    end=end,
                    count=count,
                    records=rows[-MAX_RECORDS:],
                    published_until=self.data.get("published_until", 0),
                )
            if rows and "recorder" in self.hass.config.components:
                until = rows[-1]["timestamp"] // 3600
                since = updated.get("published_until", 0)
                if until > since:
                    try:
                        self._publish(rows, since, until)
                    except Exception:
                        # Keep downloaded samples and retry at the next normal poll.
                        _LOGGER.debug("Recorder import deferred", exc_info=True)
                    else:
                        updated = {**updated, "published_until": until}
            if updated is not self.data:
                await self.store.async_save(updated)
                self.data = updated

    def _publish(self, rows, since, until):
        # Wait until we have a sample in the next hour, including on catch-up.
        for key, unit in UNITS.items():
            hours = defaultdict(list)
            for row in rows:
                hour = row["timestamp"] // 3600
                if since <= hour < until and row[key] is not None:
                    hours[hour].append(row[key])
            if not hours:
                continue
            metadata = {
                "statistic_id": f"{DOMAIN}:meter_{self.entry.entry_id.lower()}_{key}",
                "source": DOMAIN,
                "name": f"{self.entry.title} stored {key}",
                "mean_type": StatisticMeanType.ARITHMETIC,
                "has_sum": False,
                "unit_of_measurement": unit,
                "unit_class": "temperature" if key == "temperature" else None,
            }
            stats = [
                {
                    "start": datetime.fromtimestamp(hour * 3600, UTC),
                    "mean": sum(values) / len(values),
                    "mean_weight": len(values),
                    "min": min(values),
                    "max": max(values),
                }
                for hour, values in hours.items()
            ]
            async_add_external_statistics(self.hass, metadata, stats)
