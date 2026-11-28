"""Sensors: what was imported last, and when the login session ends.

None of them has a state class: the Energy dashboard reads the imported
statistics, not these sensors.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import CkwConfigEntry
from .const import DOMAIN
from .coordinator import CkwCoordinator
from .model import DeliveryPoint
from .statistics import MeterSummary

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class CkwMeterSensorDescription(SensorEntityDescription):
    """Describe a sensor of one delivery point."""

    value_fn: Callable[[MeterSummary], Any]
    attributes_fn: Callable[[MeterSummary], dict[str, Any]] | None = None


METER_SENSORS: tuple[CkwMeterSensorDescription, ...] = (
    CkwMeterSensorDescription(
        key="last_measurement",
        translation_key="last_measurement",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda summary: summary.last_measurement,
    ),
    CkwMeterSensorDescription(
        key="last_day_energy",
        translation_key="last_day_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda summary: summary.last_day_energy,
        attributes_fn=lambda summary: {
            "day": summary.last_day.isoformat() if summary.last_day else None
        },
    ),
)

SESSION_SENSOR = SensorEntityDescription(
    key="session_expires",
    translation_key="session_expires",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)

PAUSE_SENSOR = SensorEntityDescription(
    key="requests_paused_until",
    translation_key="requests_paused_until",
    device_class=SensorDeviceClass.TIMESTAMP,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CkwConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create the sensors of a config entry."""
    coordinator = entry.runtime_data.coordinator
    # The account device exists before the meters that hang below it.
    account = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_account_device(entry)
    )
    entities: list[SensorEntity] = [
        CkwSessionSensor(coordinator, entry),
        CkwPauseSensor(coordinator, entry),
    ]
    entities.extend(
        CkwMeterSensor(coordinator, entry, point, description, account.id)
        for point in coordinator.delivery_points
        for description in METER_SENSORS
    )
    async_add_entities(entities)


def _account_device(entry: CkwConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="CKW",
        entry_type=DeviceEntryType.SERVICE,
    )


class _CkwEntity(CoordinatorEntity[CkwCoordinator], SensorEntity):
    """Common base: values come from stored statistics, so always available."""

    _attr_has_entity_name = True

    @property
    @override
    def available(self) -> bool:
        """Stay available when a fetch fails; the last import is still true."""
        return True

    @override
    async def async_update(self) -> None:
        """Do nothing when asked to update (`homeassistant.update_entity`).

        The default would make the coordinator fetch from CKW. Requests are
        sent by the integration's own timers only.
        """


class CkwMeterSensor(_CkwEntity):
    """A value of one delivery point."""

    entity_description: CkwMeterSensorDescription

    def __init__(
        self,
        coordinator: CkwCoordinator,
        entry: CkwConfigEntry,
        point: DeliveryPoint,
        description: CkwMeterSensorDescription,
        account_device_id: str,
    ) -> None:
        """Identify the sensor by the delivery point's slug, not its full number."""
        super().__init__(coordinator)
        self.entity_description = description
        self._point_id = point.id
        self._attr_unique_id = f"{point.slug}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{point.slug}")},
            name=f"CKW {point.slug}",
            manufacturer="CKW",
            model=point.kind.value,
            via_device_id=account_device_id,
        )

    def _summary(self) -> MeterSummary:
        return (self.coordinator.data or {}).get(self._point_id) or MeterSummary()

    @property
    @override
    def native_value(self) -> Any:
        """Return the value from the latest import."""
        return self.entity_description.value_fn(self._summary())

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the day the energy value belongs to."""
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self._summary())


class CkwSessionSensor(_CkwEntity):
    """When the login session ends and the user has to sign in again."""

    def __init__(self, coordinator: CkwCoordinator, entry: CkwConfigEntry) -> None:
        """Attach to the account device."""
        super().__init__(coordinator)
        self.entity_description = SESSION_SENSOR
        self._attr_unique_id = f"{entry.entry_id}_{SESSION_SENSOR.key}"
        self._attr_device_info = _account_device(entry)

    @property
    @override
    def native_value(self) -> datetime | None:
        """Return the end of the session; unknown if CKW does not report it."""
        expires_at = self.coordinator.backend.session_expires_at
        if expires_at is None:
            return None
        return dt_util.utc_from_timestamp(expires_at)


class CkwPauseSensor(_CkwEntity):
    """Until when the limiter sends nothing, and why.

    Unknown while requests are allowed. A lasting refusal by CKW (403), an
    exhausted quota or repeated failures would otherwise only show in the log
    while the other sensors keep their last values.

    Nothing notifies the coordinator when a pause runs out, so the sensor
    sets a timer for that moment itself.
    """

    _cancel_pause_end: CALLBACK_TYPE | None = None

    def __init__(self, coordinator: CkwCoordinator, entry: CkwConfigEntry) -> None:
        """Attach to the account device."""
        super().__init__(coordinator)
        self.entity_description = PAUSE_SENSOR
        self._attr_unique_id = f"{entry.entry_id}_{PAUSE_SENSOR.key}"
        self._attr_device_info = _account_device(entry)

    @override
    async def async_added_to_hass(self) -> None:
        """Watch for the end of a pause that is already running."""
        await super().async_added_to_hass()
        self.async_on_remove(self._disarm)
        self._arm()

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        """Write the state and watch for the end of the pause it shows."""
        self._arm()
        super()._handle_coordinator_update()

    @callback
    def _disarm(self) -> None:
        if self._cancel_pause_end is not None:
            self._cancel_pause_end()
            self._cancel_pause_end = None

    @callback
    def _arm(self) -> None:
        self._disarm()
        until = self.coordinator.limiter.blocked_until
        if until is not None:
            self._cancel_pause_end = async_track_point_in_utc_time(
                self.hass,
                self._pause_over,
                dt_util.utc_from_timestamp(until) + timedelta(seconds=1),
            )

    @callback
    def _pause_over(self, _now: datetime) -> None:
        self._cancel_pause_end = None
        # The pause may have been extended in the meantime.
        self._arm()
        self.async_write_ha_state()

    @property
    @override
    def native_value(self) -> datetime | None:
        """Return when requests are allowed again; unknown if they are now."""
        until = self.coordinator.limiter.blocked_until
        return None if until is None else dt_util.utc_from_timestamp(until)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return why requests are paused and how the last daily update went."""
        return {
            "reason": self.coordinator.limiter.blocked_reason,
            "last_update": self.coordinator.state.get("daily", {}).get("last_outcome"),
        }
