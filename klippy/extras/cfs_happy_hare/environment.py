# SPDX-License-Identifier: GPL-3.0-only
"""The original CFS enclosure's internal air sensor, for display only."""


AIR_OBJECT = "temperature_sensor cfs_air"
FRESH_SECONDS = 120.


class CfsAir:
    """One sample per box. Only already validated BOX_STATE replies reach here."""

    def __init__(self, host):
        self.host = host
        self.clear()

    def clear(self):
        self.sample = None

    def observe(self, payload, now):
        self.clear()
        if len(payload) != 4 or payload[3] not in (0, 2):
            return
        temperature, humidity = payload[:2]
        # Conservative display policy, not a hardware rating or fault code.
        # No signed encoding is known. A pair of zeroes is ambiguous.
        if temperature > 100 or humidity > 100 or not (temperature or humidity):
            return
        self.sample = dict(temperature=temperature, humidity=humidity,
                           captured_at=now, expires_at=now + FRESH_SECONDS)

    def current(self, eventtime):
        if (self.sample and self.sample["captured_at"] <= eventtime < self.sample["expires_at"]
                and self.host.cfs.state not in ("failed", "stopped")
                and not (self.host.native and self.host.native.failed)):
            return self.sample.copy()
        return {}

    def get_status(self, eventtime):
        # Keep both subscription keys available before the first gate check.
        sample = self.current(eventtime)
        return dict(temperature=sample.get("temperature"), humidity=sample.get("humidity"))

    def describe(self, eventtime):
        sample = self.current(eventtime)
        if not sample:
            return "CFS internal air unavailable. Use Check Gate when idle to refresh."
        age = int(eventtime - sample["captured_at"])
        return (f"CFS internal air {sample['temperature']} °C, {sample['humidity']}% RH "
                f"(sample age {age} s).")
