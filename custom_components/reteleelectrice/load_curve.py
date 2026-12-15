"""
Curba de sarcină orară pentru integrarea Rețele Electrice România.

Portalul publică, pentru contoarele inteligente, energia activă consumată și
produsă pe fiecare oră, cu o întârziere de una-două zile. Modulul:
  - importă valorile ca statistici externe pe termen lung, la ora lor reală,
    pentru panoul Energie;
  - calculează indexul contorului pornind de la ultima citire și adunând orele
    publicate după ea.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from itertools import pairwise
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util, slugify

from .api import ReteleElectriceAPI
from .const import (
    CURVE_CHUNK_DAYS,
    CURVE_CONSUMPTION,
    CURVE_HISTORY_DAYS,
    CURVE_PRODUCTION,
    CURVE_RETRY_SECONDS,
    DOMAIN,
    PORTAL_TIME_ZONE,
)
from .helpers import is_prosumer_pod, is_smart_pod

try:
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # versiuni Home Assistant mai vechi
    StatisticMeanType = None

_LOGGER = logging.getLogger(__name__)

_ORA = 3600
_ZI = timedelta(days=1)

# Cât poate diferi o citire de suma orelor: indexul este afișat fără zecimale
# (până la 1 kWh), la care se adaugă rotunjirea valorilor orare
_TOLERANTA_CITIRE = 1.5  # kWh

# energyType → (sufixul statisticii, denumirea afișată)
_SERII = {
    CURVE_CONSUMPTION: ("consum", "energie consumată"),
    CURVE_PRODUCTION: ("productie", "energie produsă"),
}


# ── Citirea răspunsului ──────────────────────────


def _midnight(day: date, tz: tzinfo) -> int:
    """Miezul nopții locale cu care începe ziua, ca timestamp."""
    return int(datetime(day.year, day.month, day.day, tzinfo=tz).timestamp())


def _parse_value(text: str) -> float | None:
    """Transformă „0,138000” în număr; None pentru o valoare lipsă sau nevalidă."""
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        return None
    return value if 0 <= value < float("inf") else None


def parse_load_curve(
    rows: Iterable[Any], energy_type: str, start: date, end: date, tz: tzinfo
) -> dict[int, float]:
    """Transformă zilele primite de la portal în {ora UTC (timestamp): kWh}.

    O zi trimisă de două ori se ia o singură dată (rămâne ultima variantă).

    Portalul trimite mereu 24 de valori pe zi. La trecerea la ora de vară, poziția
    orei care nu există este 0 și se ignoră; la trecerea la ora de iarnă, poziția
    orei repetate conține suma celor două ore și se împarte egal între ele.
    """
    days: dict[date, list[float | None]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("energyType") != energy_type:
            continue
        try:
            day = datetime.strptime(str(row.get("sampleDate"))[:10], "%d/%m/%Y").date()
        except ValueError:
            continue
        values = [_parse_value(v) for v in str(row.get("sampleValues") or "").split(";")]
        if not start <= day <= end or len(values) != 24:
            _LOGGER.debug(
                "[ReteleElectrice] Curba de sarcină: ziua %s ignorată (%d valori)",
                day, len(values),
            )
            continue
        days[day] = values

    hours: dict[int, float] = {}
    for day, values in days.items():
        moments = range(_midnight(day, tz), _midnight(day + _ZI, tz), _ORA)
        local = [datetime.fromtimestamp(moment, tz).hour for moment in moments]
        for moment, hour in zip(moments, local):
            if (value := values[hour]) is not None:
                hours[moment] = round(value / local.count(hour), 6)
    return hours


# ── Indexul calculat ─────────────────────────────


@dataclass(frozen=True)
class MeterReading:
    """O citire a contorului din istoricul portalului."""

    day: date
    value: float
    serial: str


@dataclass(frozen=True)
class CalculatedIndex:
    """Indexul contorului, calculat din ultima citire și curba de sarcină."""

    value: float
    valid_at: datetime
    reading: MeterReading
    added: float
    deviation: float | None


def _energy_between(hours: dict[int, float], start: int, end: int) -> float | None:
    """Energia dintre două momente; None dacă lipsește vreo oră."""
    try:
        return sum(hours[moment] for moment in range(start, end, _ORA))
    except KeyError:
        return None


def calculate_index(
    readings: list[MeterReading], hours: dict[int, float], tz: tzinfo
) -> CalculatedIndex | None:
    """Calculează indexul la ultima oră publicată fără întreruperi după citire.

    Portalul dă doar ziua citirii, nu și ora. Obișnuit, o citire din ultima zi a lunii
    este făcută la sfârșitul zilei, iar oricare alta, la început. Presupunerea se verifică
    pe citirile anterioare: diferența dintre două citiri consecutive trebuie să fie egală
    cu suma orelor dintre ele.
    """
    if not readings or not hours:
        return None
    readings = sorted(readings, key=lambda r: r.day, reverse=True)
    last = readings[0]

    # 0 = începutul zilei, 1 = sfârșitul zilei
    usual = int((last.day + _ZI).day == 1)
    variants = (usual, 1 - usual)

    differences: dict[int, list[float]] = {variant: [] for variant in variants}
    for newer, older in pairwise(readings):
        if newer.serial != older.serial or newer.value < older.value:
            continue  # contor înlocuit între citiri
        energy = {
            variant: _energy_between(
                hours,
                _midnight(older.day + variant * _ZI, tz),
                _midnight(newer.day + variant * _ZI, tz),
            )
            for variant in variants
        }
        if None in energy.values():
            continue
        for variant in variants:
            differences[variant].append(energy[variant] - (newer.value - older.value))

    # Cealaltă variantă se alege doar dacă se potrivește cu mai multe citiri; la
    # egalitate rămâne cea obișnuită
    chosen = max(
        variants,
        key=lambda v: sum(abs(d) <= _TOLERANTA_CITIRE for d in differences[v]),
    )
    deviation = differences[chosen][0] if differences[chosen] else None

    added = 0.0
    moment = _midnight(last.day + chosen * _ZI, tz)
    while moment in hours:
        added += hours[moment]
        moment += _ORA

    return CalculatedIndex(
        value=round(last.value + added, 3),
        valid_at=datetime.fromtimestamp(moment, tz),
        reading=last,
        added=round(added, 3),
        deviation=None if deviation is None else round(deviation, 3),
    )


# ── Importul în statistici ───────────────────────


def statistic_id(pod_name: str, energy_type: str) -> str:
    """Identificatorul statisticii externe."""
    return f"{DOMAIN}:{slugify(pod_name)}_{_SERII[energy_type][0]}"


def _metadata(pod_name: str, energy_type: str) -> StatisticMetaData:
    """Metadatele statisticii, în forma cerută de versiunea de Home Assistant."""
    metadata: dict[str, Any] = {
        "has_sum": True,
        "name": f"Rețele Electrice {pod_name} – {_SERII[energy_type][1]}",
        "source": DOMAIN,
        "statistic_id": statistic_id(pod_name, energy_type),
        "unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    }
    if StatisticMeanType is None:
        metadata["has_mean"] = False
    else:
        metadata["mean_type"] = StatisticMeanType.NONE
    if "unit_class" in StatisticMetaData.__annotations__:
        metadata["unit_class"] = "energy"
    return metadata


class LoadCurveImporter:
    """Aduce curba de sarcină în fundal și o ține în statisticile Home Assistant.

    Portalul este întrebat doar cât timp ziua de ieri încă lipsește.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: ReteleElectriceAPI,
        on_update: Callable[[], None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._api = api
        self._on_update = on_update
        self._task: asyncio.Task[None] | None = None
        self._hours: dict[tuple[str, str], dict[int, float]] = {}
        self._attempts: dict[tuple[str, str], float] = {}
        self.time_zone: tzinfo | None = None

    def hours(self, pod_name: str, energy_type: str) -> dict[int, float]:
        """Orele importate: {ora UTC (timestamp): kWh}."""
        return self._hours.get((pod_name, energy_type), {})

    def summary(self) -> list[dict[str, Any]]:
        """Starea importului pentru diagnostic, fără POD."""
        return [
            {
                "serie": _SERII[energy_type][0],
                "ore_importate": len(hours),
                "ultima_ora": (
                    datetime.fromtimestamp(max(hours), self.time_zone).isoformat()
                    if hours
                    else None
                ),
            }
            for (_, energy_type), hours in self._hours.items()
        ]

    @callback
    def async_schedule(self, pods: list[dict]) -> None:
        """Pornește verificarea în fundal, dacă nu rulează deja una."""
        if self._task and not self._task.done():
            return
        self._task = self._entry.async_create_background_task(
            self._hass, self._async_run(pods), f"{DOMAIN} curba de sarcină"
        )

    async def async_stop(self) -> None:
        """Oprește verificarea înainte de închiderea sesiunii HTTP."""
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _async_run(self, pods: list[dict]) -> None:
        """Actualizează pe rând fiecare punct de consum cu contor inteligent."""
        if self.time_zone is None:
            self.time_zone = await self._hass.async_add_executor_job(
                dt_util.get_time_zone, PORTAL_TIME_ZONE
            )

        for pod in pods:
            pod_name = pod.get("Name") or pod.get("POD__c", "")
            if not pod_name or not is_smart_pod(pod):
                continue
            series = [CURVE_CONSUMPTION]
            if is_prosumer_pod(pod):
                series.append(CURVE_PRODUCTION)
            for energy_type in series:
                try:
                    if await self._async_update_series(pod_name, energy_type):
                        self._on_update()
                except Exception:  # noqa: BLE001 — o serie nu le oprește pe celelalte
                    _LOGGER.exception(
                        "[ReteleElectrice] Curba de sarcină (%s) nu a putut fi importată",
                        _SERII[energy_type][0],
                    )

    async def _async_update_series(self, pod_name: str, energy_type: str) -> bool:
        """Importă zilele noi ale unei serii. True dacă datele s-au schimbat."""
        key = (pod_name, energy_type)
        label = _SERII[energy_type][0]
        loaded = key not in self._hours
        if loaded:
            self._hours[key], _ = await self._async_read_statistics(pod_name, energy_type)
        known = self._hours[key]

        yesterday = datetime.now(self.time_zone).date() - _ZI
        last = datetime.fromtimestamp(max(known), self.time_zone).date() if known else None
        if last and last >= yesterday:
            return loaded
        if time.monotonic() - self._attempts.get(key, -CURVE_RETRY_SECONDS) < CURVE_RETRY_SECONDS:
            return loaded
        self._attempts[key] = time.monotonic()

        # La fiecare import se recitește ultima lună, fiindcă portalul completează
        # sau corectează uneori zilele deja publicate.
        if last:
            start = min(last, yesterday - (CURVE_CHUNK_DAYS - 1) * _ZI)
        else:
            start = yesterday - (CURVE_HISTORY_DAYS - 1) * _ZI
        received = await self._async_fetch(pod_name, energy_type, start, yesterday)
        if not received:
            return loaded

        existing, before = await self._async_read_statistics(pod_name, energy_type)
        changed = [
            moment
            for moment, value in received.items()
            if moment not in existing or abs(existing[moment] - value) > 1e-6
        ]
        merged = existing | received
        self._hours[key] = merged
        if not changed:
            _LOGGER.debug("[ReteleElectrice] Curba de sarcină (%s): nicio oră nouă", label)
            return loaded

        # Totalul se recalculează de la prima oră schimbată până la capăt
        first = min(changed)
        total = before
        statistics: list[StatisticData] = []
        for moment in sorted(merged):
            total += merged[moment]
            if moment >= first:
                statistics.append(
                    StatisticData(
                        start=datetime.fromtimestamp(moment, timezone.utc),
                        state=merged[moment],
                        sum=round(total, 6),
                    )
                )
        async_add_external_statistics(
            self._hass, _metadata(pod_name, energy_type), statistics
        )
        _LOGGER.debug(
            "[ReteleElectrice] Curba de sarcină (%s): %d ore noi sau corectate",
            label, len(changed),
        )
        return True

    async def _async_fetch(
        self, pod_name: str, energy_type: str, start: date, end: date
    ) -> dict[int, float] | None:
        """Cere perioada în bucăți de o lună, de la cea mai nouă la cea mai veche.

        Se oprește la prima lună fără date (de exemplu, dinaintea montării contorului).
        None dacă o cerere a eșuat: nu se importă nimic și se reîncearcă mai târziu,
        ca să nu rămână goluri în istoric.
        """
        hours: dict[int, float] = {}
        while end >= start:
            begin = max(start, end - (CURVE_CHUNK_DAYS - 1) * _ZI)
            rows = await self._api.async_get_load_curve(pod_name, energy_type, begin, end)
            if rows is None:
                _LOGGER.debug(
                    "[ReteleElectrice] Curba de sarcină (%s): cererea a eșuat, se reîncearcă",
                    _SERII[energy_type][0],
                )
                return None
            chunk = parse_load_curve(rows, energy_type, begin, end, self.time_zone)
            if not chunk:
                break
            hours |= chunk
            end = begin - _ZI
        return hours

    async def _async_read_statistics(
        self, pod_name: str, energy_type: str
    ) -> tuple[dict[int, float], float]:
        """Orele deja importate și totalul dinaintea primei dintre ele."""
        identifier = statistic_id(pod_name, energy_type)
        start = dt_util.utcnow() - (CURVE_HISTORY_DAYS + CURVE_CHUNK_DAYS) * _ZI
        result = await get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            start,
            None,
            {identifier},
            "hour",
            {"energy": UnitOfEnergy.KILO_WATT_HOUR},
            {"state", "sum"},
        )
        rows = result.get(identifier, [])
        if not rows:
            return {}, 0.0
        hours = {int(row["start"]): row["state"] or 0.0 for row in rows}
        return hours, (rows[0]["sum"] or 0.0) - (rows[0]["state"] or 0.0)
