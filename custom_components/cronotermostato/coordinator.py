"""Manager e logica di schedulazione per Cronotermostato Multizona."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, time
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_change
import homeassistant.util.dt as dt_util

from .const import (
    CONF_CLIMATE_ENTITIES,
    CONF_KNX_SCENE_IN_CASA,
    CONF_KNX_SCENE_NOTTE,
    CONF_KNX_SCENE_SENSOR,
    CONF_KNX_SCENE_USCITA,
    CONF_KNX_SCENE_VACANZA,
    CONF_OFF_PRESET,
    CONF_RESTORE_ON_STARTUP,
    CONF_SCENE_SENSOR,
    CONF_SEASON_INVERT,
    CONF_SEASON_SWITCH,
    CONF_SECONDARY_CLIMATE_ENTITIES,
    CONF_SLOTS_COUNT,
    CONF_ZONE_NAME,
    DEFAULT_OFF_PRESET,
    DEFAULT_RESTORE_ON_STARTUP,
    DEFAULT_SEASON_INVERT,
    DEFAULT_SLOTS_COUNT,
    DEFAULT_ZONE_NAME,
    DOMAIN,
    MODE_CRONOTERMOSTATO,
    MODE_MANUALE,
    MODE_OFF,
    MODE_SCENE,
    PRESET_BUILDING_PROTECTION,
    PRESET_COMFORT,
    PRESET_ECONOMY,
    PRESET_NONE,
    PRESET_STANDBY,
)

_LOGGER = logging.getLogger(__name__)

DEFAULT_SLOT_TIMES = [
    time(6, 30),
    time(8, 30),
    time(12, 0),
    time(18, 0),
    time(22, 30),
]


class SlotData:
    """Rappresenta una fascia oraria programmata."""

    def __init__(self, index: int, slot_time: time, preset: str) -> None:
        """Inizializza la fascia."""
        self.index = index
        self.time = slot_time
        self.preset = preset


class CronotermostatoZoneManager:
    """Gestisce la logica di controllo, le fasce orarie e le scene per una zona."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        version: str | None = None,
    ) -> None:
        """Inizializza il manager della zona."""
        self.hass = hass
        self.entry = entry
        self.version = str(version) if version is not None else "1.1.0"

        # Configurazione base (unione dati iniziali e opzioni configurate)
        config = {**entry.data, **entry.options}
        self.zone_name: str = config.get(CONF_ZONE_NAME, DEFAULT_ZONE_NAME)
        self.climate_entities: list[str] = config.get(CONF_CLIMATE_ENTITIES, [])
        self.secondary_climate_entities: list[str] = config.get(CONF_SECONDARY_CLIMATE_ENTITIES, [])
        self.season_switch: str | None = config.get(CONF_SEASON_SWITCH)
        self.season_invert: bool = bool(config.get(CONF_SEASON_INVERT, DEFAULT_SEASON_INVERT))
        self.slots_count: int = int(float(config.get(CONF_SLOTS_COUNT, DEFAULT_SLOTS_COUNT)))
        self.restore_on_startup: bool = bool(config.get(CONF_RESTORE_ON_STARTUP, DEFAULT_RESTORE_ON_STARTUP))
        self.off_preset: str = config.get(CONF_OFF_PRESET, DEFAULT_OFF_PRESET)

        # Configurazione sensore Scena / Presenza unificato
        self.scene_sensor: str | None = config.get(
            CONF_SCENE_SENSOR, config.get(CONF_KNX_SCENE_SENSOR)
        )
        self.knx_scene_sensor: str | None = config.get(CONF_KNX_SCENE_SENSOR)

        # Sensori KNX specifici (mantenuti per compatibilità se configurati in precedenza)
        self.knx_scene_in_casa: str | None = config.get(CONF_KNX_SCENE_IN_CASA)
        self.knx_scene_uscita: str | None = config.get(CONF_KNX_SCENE_USCITA)
        self.knx_scene_notte: str | None = config.get(CONF_KNX_SCENE_NOTTE)
        self.knx_scene_vacanza: str | None = config.get(CONF_KNX_SCENE_VACANZA)

        # Modalità operativa di zona
        self.mode: str = MODE_CRONOTERMOSTATO
        self.crono_enabled: bool = True
        self.auto_enabled: bool = True
        self.secondary_participates_summer: bool = True

        # Fasce orarie
        self.slots: dict[int, SlotData] = {}
        for i in range(1, self.slots_count + 1):
            default_t = DEFAULT_SLOT_TIMES[i - 1] if i - 1 < len(DEFAULT_SLOT_TIMES) else time(0, 0)
            self.slots[i] = SlotData(i, default_t, PRESET_COMFORT)

        # Stato corrente
        self.active_slot: int | None = None
        self.last_applied_time: datetime | None = None
        self.last_applied_preset: str | None = None
        self.last_action_message: str = "In attesa del primo avvio"

        self._listeners: list[Callable[[], None]] = []
        self._pending_climates: dict[str, tuple[str, str]] = {}
        self._unsub_timer: CALLBACK_TYPE | None = None
        self._unsub_scenes: CALLBACK_TYPE | None = None
        self._unsub_season: CALLBACK_TYPE | None = None
        self._unsub_climates: CALLBACK_TYPE | None = None
        self._unsub_startup: CALLBACK_TYPE | None = None

    @property
    def device_info(self) -> DeviceInfo:
        """Restituisce i metadati unificati del dispositivo di zona."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.entry.entry_id)},
            name=f"Cronotermostato {self.zone_name}",
            manufacturer="evlas",
            model="Cronotermostato Multizona",
            sw_version=self.version,
        )

    async def async_setup(self) -> None:
        """Avvia il monitoraggio temporale e delle scene della zona."""
        # 1. Registra il trigger ogni minuto
        self._unsub_timer = async_track_time_change(
            self.hass, self._async_minute_tick, second=0
        )

        # 2. Registra listener per il sensore Scene / Presenza
        tracked_entities: list[str] = []
        for entity in [
            self.scene_sensor,
            self.knx_scene_in_casa,
            self.knx_scene_uscita,
            self.knx_scene_notte,
            self.knx_scene_vacanza,
        ]:
            if entity and entity not in tracked_entities:
                tracked_entities.append(entity)

        if tracked_entities:
            self._unsub_scenes = async_track_state_change_event(
                self.hass, tracked_entities, self._async_scene_changed
            )
            _LOGGER.debug(
                "Zona '%s': Monitoraggio Scene attivo su: %s",
                self.zone_name,
                tracked_entities,
            )

        # 3. Registra listener per lo switch cambio stagione Estate/Inverno
        if self.season_switch:
            self._unsub_season = async_track_state_change_event(
                self.hass, [self.season_switch], self._async_season_changed
            )
            _LOGGER.debug(
                "Zona '%s': Monitoraggio Switch Stagione attivo su: %s",
                self.zone_name,
                self.season_switch,
            )

        # 4. Registra listener per monitorare la disponibilità dei termostati climate
        all_climates = list(dict.fromkeys(self.climate_entities + self.secondary_climate_entities))
        if all_climates:
            self._unsub_climates = async_track_state_change_event(
                self.hass, all_climates, self._async_climates_changed
            )

        # 5. Allineamento all'avvio (dopo che le entità RestoreEntity hanno ripristinato lo stato)
        if self.restore_on_startup:
            if self.hass.is_running:
                self.hass.async_create_task(self._async_apply_startup_state())
            else:
                @callback
                def _on_hass_started(_event: Event) -> None:
                    self._unsub_startup = None
                    self.hass.async_create_task(self._async_apply_startup_state())

                self._unsub_startup = self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, _on_hass_started
                )

    async def _async_apply_startup_state(self) -> None:
        """Applica lo stato attivo all'avvio di Home Assistant o del componente."""
        if self.mode == MODE_CRONOTERMOSTATO and self.crono_enabled and self.auto_enabled:
            await self._async_apply_current_slot(is_startup=True)
        elif self.mode == MODE_SCENE and self.auto_enabled:
            await self._async_check_and_apply_current_scene()
        elif self.mode == MODE_OFF:
            await self.async_apply_preset(self.off_preset, "Avvio: Zona Disattivata (OFF)")

    async def async_unload(self) -> None:
        """Ferma i timer e pulisce le risorse."""
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if self._unsub_scenes:
            self._unsub_scenes()
            self._unsub_scenes = None
        if self._unsub_season:
            self._unsub_season()
            self._unsub_season = None
        if self._unsub_climates:
            self._unsub_climates()
            self._unsub_climates = None
        if self._unsub_startup:
            self._unsub_startup()
            self._unsub_startup = None
        self._listeners.clear()

    @callback
    def async_add_listener(self, update_callback: Callable[[], None]) -> CALLBACK_TYPE:
        """Aggiunge un listener per gli aggiornamenti dello stato."""
        self._listeners.append(update_callback)

        def _remove_listener() -> None:
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return _remove_listener

    def _notify_listeners(self) -> None:
        """Notifica tutti i listener registrati."""
        for callback_fn in list(self._listeners):
            callback_fn()

    def is_winter(self) -> bool:
        """Determina la stagione corrente: True se Inverno, False se Estate."""
        if not self.season_switch:
            return True

        state = self.hass.states.get(self.season_switch)
        if not state:
            return True

        is_on = state.state == STATE_ON
        return not is_on if self.season_invert else is_on

    def get_target_climates(self) -> list[str]:
        """Restituisce le entità climate attive per la stagione corrente."""
        targets = list(self.climate_entities)

        if self.is_winter():
            targets.extend(self.secondary_climate_entities)
        else:
            if self.secondary_participates_summer:
                targets.extend(self.secondary_climate_entities)

        return list(dict.fromkeys(targets))

    def get_supported_preset_modes(self) -> list[str]:
        """Restituisce solo i 4 preset standard supportati (comfort, standby, economy, building_protection)."""
        allowed = [PRESET_COMFORT, PRESET_STANDBY, PRESET_ECONOMY, PRESET_BUILDING_PROTECTION]
        all_climates = list(dict.fromkeys(self.climate_entities + self.secondary_climate_entities))
        detected_presets: list[str] = []

        for entity_id in all_climates:
            state = self.hass.states.get(entity_id)
            if state and "preset_modes" in state.attributes:
                modes = state.attributes.get("preset_modes")
                if isinstance(modes, list):
                    for m in modes:
                        m_str = str(m).strip()
                        if m_str in allowed and m_str not in detected_presets:
                            detected_presets.append(m_str)

        if detected_presets:
            return [p for p in allowed if p in detected_presets]

        return allowed

    async def async_set_secondary_participates_summer(self, participates: bool) -> None:
        """Imposta se la zona secondaria (es. zona notte) partecipa al raffrescamento estivo."""
        self.secondary_participates_summer = participates
        _LOGGER.info(
            "Zona '%s': Partecipazione zona secondaria in estate impostata a %s",
            self.zone_name,
            participates,
        )
        if not self.is_winter():
            await self._async_reapply_active_state("Aggiornamento partecipazione estiva")
        self._notify_listeners()

    def set_restored_mode(self, mode: str) -> None:
        """Sincronizza in memoria la modalità ripristinata da RestoreEntity senza inviare subito chiamate servizio."""
        if mode == "scene_knx":
            mode = MODE_SCENE
        self.mode = mode
        if mode == MODE_CRONOTERMOSTATO:
            self.crono_enabled = True
            self.auto_enabled = True
        elif mode == MODE_SCENE:
            self.crono_enabled = False
            self.auto_enabled = True
            self.active_slot = None
        elif mode == MODE_OFF:
            self.crono_enabled = False
            self.auto_enabled = False
            self.active_slot = None
        elif mode == MODE_MANUALE:
            self.crono_enabled = False
            self.auto_enabled = False
            self.active_slot = None

    async def async_set_mode(self, mode: str) -> None:
        """Cambia la modalità operativa globale della zona."""
        if mode == "scene_knx":
            mode = MODE_SCENE

        self.mode = mode

        if mode == MODE_CRONOTERMOSTATO:
            self.crono_enabled = True
            self.auto_enabled = True
            await self._async_apply_current_slot()

        elif mode == MODE_SCENE:
            self.crono_enabled = False
            self.auto_enabled = True
            self.active_slot = None
            await self._async_check_and_apply_current_scene()

        elif mode == MODE_OFF:
            self.crono_enabled = False
            self.auto_enabled = False
            self.active_slot = None
            await self.async_apply_preset(self.off_preset, "Zona Disattivata (OFF)")

        elif mode == MODE_MANUALE:
            self.crono_enabled = False
            self.auto_enabled = False
            self.active_slot = None
            self.last_action_message = "Modalità Manuale attiva (Schedulazione sospesa)"

        self._notify_listeners()

    async def _async_minute_tick(self, now: datetime) -> None:
        """Eseguito ogni minuto: controlla le fasce se siamo in modalità Cronotermostato."""
        if self.mode != MODE_CRONOTERMOSTATO or not self.crono_enabled or not self.auto_enabled:
            return

        cur_time = now.time()
        for slot_num in range(1, self.slots_count + 1):
            slot = self.slots.get(slot_num)
            if not slot:
                continue

            if slot.time.hour == cur_time.hour and slot.time.minute == cur_time.minute:
                _LOGGER.debug(
                    "Zona '%s': Scattata fascia oraria %d (%02d:%02d) - Preset: %s",
                    self.zone_name,
                    slot_num,
                    slot.time.hour,
                    slot.time.minute,
                    slot.preset,
                )
                await self.async_apply_slot(slot_num)
                break

    def _is_climate_available(self, entity_id: str) -> bool:
        """Restituisce True se l'entità climate esiste ed è disponibile."""
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    async def _async_climates_changed(self, event: Event[EventStateChangedData]) -> None:
        """Notifica i componenti e applica eventuali preset pendenti quando un climate diventa disponibile."""
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")

        if (
            entity_id
            and new_state is not None
            and new_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            and self._pending_climates
            and self.hass.services.has_service("climate", "set_preset_mode")
        ):
            ready_by_action: dict[tuple[str, str], list[str]] = {}
            for pending_id in list(self._pending_climates):
                if pending_id == entity_id or self._is_climate_available(pending_id):
                    preset_reason = self._pending_climates.pop(pending_id)
                    ready_by_action.setdefault(preset_reason, []).append(pending_id)

            for (preset, reason), ready_ids in ready_by_action.items():
                await self.async_apply_preset(preset, reason, target_entities=ready_ids)

        self._notify_listeners()

    async def _async_season_changed(self, event: Event[EventStateChangedData]) -> None:
        """Gestisce il cambio stato dello switch cambio stagione Estate/Inverno."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state or new_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return

        if old_state and old_state.state == new_state.state:
            return

        current_season = "Inverno" if self.is_winter() else "Estate"
        _LOGGER.info(
            "Zona '%s': Cambio stagione rilevato da '%s' (Nuova stagione: %s)",
            self.zone_name,
            self.season_switch,
            current_season,
        )

        # 1. Reset di sicurezza: tutti i termostati della zona vengono posti a building_protection
        all_climates = list(dict.fromkeys(self.climate_entities + self.secondary_climate_entities))
        if all_climates:
            await self.async_apply_preset(
                PRESET_BUILDING_PROTECTION,
                f"Cambio stagione ({current_season})",
                target_entities=all_climates,
            )

        # Breve pausa (1 secondo) per consentire al bus KNX e agli attuatori di recepire il reset
        await asyncio.sleep(1)

        # 2. Se il cronotermostato è attivato, applica la modalità relativa all'ora corrente
        if self.crono_enabled and self.mode == MODE_CRONOTERMOSTATO:
            await self._async_apply_current_slot()
        elif self.mode == MODE_SCENE:
            await self._async_check_and_apply_current_scene()
        elif self.mode == MODE_OFF:
            self.last_action_message = f"Cambio stagione: zona spenta ({PRESET_BUILDING_PROTECTION})"

        self._notify_listeners()

    async def _async_scene_changed(self, event: Event[EventStateChangedData]) -> None:
        """Gestisce il cambio stato del sensore Scena / Presenza."""
        if self.mode != MODE_SCENE and self.crono_enabled:
            return
        if not self.auto_enabled:
            return

        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        if not new_state or new_state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return

        state_val = str(new_state.state).strip()
        await self._process_scene_state(entity_id, state_val)

    async def _process_scene_state(self, entity_id: str, state_val: str) -> None:
        """Applica il preset corrispondente alla scena rilevata."""
        preset_to_apply: str | None = None
        source_scene = ""
        st_lower = state_val.lower().strip()

        # 1. Matching sensore scena unificato (es. sensor.ultima_scena)
        if entity_id in (self.scene_sensor, self.knx_scene_sensor):
            if st_lower in ("in casa", "in_casa", "home", "comfort"):
                preset_to_apply = PRESET_COMFORT
                source_scene = f"Scena '{state_val}' (Comfort)"
            elif st_lower in ("uscita", "away", "standby", "eco"):
                preset_to_apply = PRESET_STANDBY
                source_scene = f"Scena '{state_val}' (Standby)"
            elif st_lower in ("notte", "night", "sleep", "economy"):
                preset_to_apply = PRESET_ECONOMY
                source_scene = f"Scena '{state_val}' (Economy)"
            elif st_lower in ("vacanza", "holiday", "protezione"):
                preset_to_apply = PRESET_BUILDING_PROTECTION
                source_scene = f"Scena '{state_val}' (Building Protection)"

        # 2. Supporto retrocompatibile sensori KNX singoli se ancora configurati
        elif entity_id == self.knx_scene_in_casa and state_val == "3":
            preset_to_apply = PRESET_COMFORT
            source_scene = "Scena In Casa (3)"
        elif entity_id == self.knx_scene_uscita and state_val == "2":
            preset_to_apply = PRESET_STANDBY
            source_scene = "Scena Uscita (2)"
        elif entity_id == self.knx_scene_notte and state_val == "4":
            preset_to_apply = PRESET_ECONOMY
            source_scene = "Scena Notte (4)"
        elif entity_id == self.knx_scene_vacanza and state_val == "5":
            preset_to_apply = PRESET_BUILDING_PROTECTION
            source_scene = "Scena Vacanza (5)"

        if preset_to_apply:
            self.active_slot = None
            await self.async_apply_preset(preset_to_apply, source_scene)

    async def _async_check_and_apply_current_scene(self) -> None:
        """Controlla lo stato attuale all'ingresso in modalità Scena."""
        # 1. Controlla prima il sensore unificato
        if self.scene_sensor:
            st = self.hass.states.get(self.scene_sensor)
            if st and st.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                await self._process_scene_state(self.scene_sensor, st.state)
                return

        # 2. Fallback sui sensori individuali KNX se presenti
        pairs = [
            (self.knx_scene_vacanza, "5"),
            (self.knx_scene_notte, "4"),
            (self.knx_scene_uscita, "2"),
            (self.knx_scene_in_casa, "3"),
        ]
        for ent, expected in pairs:
            if ent:
                st = self.hass.states.get(ent)
                if st and st.state == expected:
                    await self._process_scene_state(ent, st.state)
                    return

        # Fallback default se nessuna scena attiva
        await self.async_apply_preset(PRESET_COMFORT, "Passaggio a Scena (Default Comfort)")

    async def _async_apply_current_slot(self, is_startup: bool = False) -> None:
        """Determina quale fascia è attiva in base all'orario attuale e la applica."""
        if not self.crono_enabled or not self.auto_enabled or self.mode != MODE_CRONOTERMOSTATO:
            return

        now = dt_util.now().time()
        best_slot: int | None = None
        best_time: time | None = None

        for slot_num, slot in self.slots.items():
            if not slot.preset or slot.preset.lower() in (PRESET_NONE, "none"):
                continue

            if slot.time <= now:
                if best_time is None or slot.time > best_time:
                    best_time = slot.time
                    best_slot = slot_num

        if best_slot is None:
            max_time: time | None = None
            for slot_num, slot in self.slots.items():
                if not slot.preset or slot.preset.lower() in (PRESET_NONE, "none"):
                    continue
                if max_time is None or slot.time > max_time:
                    max_time = slot.time
                    best_slot = slot_num

        if best_slot is not None:
            prefix = "Avvio Home Assistant: " if is_startup else ""
            _LOGGER.info(
                "%sZona '%s': Applicazione fascia oraria corrente %d (%s, preset '%s')",
                prefix,
                self.zone_name,
                best_slot,
                self.slots[best_slot].time.strftime("%H:%M"),
                self.slots[best_slot].preset,
            )
            await self.async_apply_slot(best_slot)

    async def async_apply_slot(self, slot_num: int) -> bool:
        """Applica la modalità di una fascia oraria specifica ai climate della zona."""
        slot = self.slots.get(slot_num)
        if not slot or not slot.preset or slot.preset.lower() in (PRESET_NONE, "none"):
            return False

        success = await self.async_apply_preset(
            slot.preset, f"Fascia {slot_num} ({slot.time.strftime('%H:%M')})"
        )
        if success:
            self.active_slot = slot_num
            self._notify_listeners()
        return success

    async def async_apply_preset(
        self,
        preset: str,
        reason: str,
        target_entities: list[str] | None = None,
    ) -> bool:
        """Invia un preset ai termostati disponibili della zona e accoda quelli non ancora pronti."""
        targets = (
            list(dict.fromkeys(target_entities))
            if target_entities is not None
            else self.get_target_climates()
        )
        if not targets:
            self.last_action_message = "Nessun termostato configurato"
            _LOGGER.warning("Zona '%s': %s", self.zone_name, self.last_action_message)
            self._notify_listeners()
            return False

        if not self.hass.services.has_service("climate", "set_preset_mode"):
            for entity_id in targets:
                self._pending_climates[entity_id] = (preset, reason)
            self.last_action_message = (
                f"{reason}: servizio climate non ancora pronto (in attesa di {len(targets)} termostati)"
            )
            _LOGGER.debug(
                "Zona '%s': Servizio climate.set_preset_mode non ancora disponibile; "
                "accodati %d termostati per '%s'",
                self.zone_name,
                len(targets),
                preset,
            )
            self._notify_listeners()
            return False

        available_targets: list[str] = []
        unavailable_targets: list[str] = []
        for entity_id in targets:
            if self._is_climate_available(entity_id):
                available_targets.append(entity_id)
                self._pending_climates.pop(entity_id, None)
            else:
                unavailable_targets.append(entity_id)
                self._pending_climates[entity_id] = (preset, reason)

        if not available_targets:
            self.last_action_message = (
                f"{reason}: {len(unavailable_targets)} termostati non disponibili, sincronizzazione in attesa"
            )
            _LOGGER.info(
                "Zona '%s': %d termostati non disponibili per '%s' (%s); "
                "verranno aggiornati automaticamente al ripristino",
                self.zone_name,
                len(unavailable_targets),
                preset,
                reason,
            )
            self._notify_listeners()
            return False

        try:
            _LOGGER.info(
                "Zona '%s': Impostazione preset '%s' su %s per '%s' (Stagione: %s)",
                self.zone_name,
                preset,
                available_targets,
                reason,
                "Inverno" if self.is_winter() else "Estate",
            )
            await self.hass.services.async_call(
                "climate",
                "set_preset_mode",
                {
                    "entity_id": available_targets,
                    "preset_mode": preset,
                },
                blocking=True,
            )
            self.last_applied_time = dt_util.now()
            self.last_applied_preset = preset
            pending_suffix = (
                f" (in attesa di {len(unavailable_targets)} non disponibili)"
                if unavailable_targets
                else ""
            )
            self.last_action_message = (
                f"{reason}: impostato '{preset}' alle {dt_util.now().strftime('%H:%M:%S')}{pending_suffix}"
            )
            self._notify_listeners()
            return True
        except Exception as err:
            self.last_action_message = f"Errore impostazione preset: {err}"
            _LOGGER.error("Zona '%s': Errore chiamata climate.set_preset_mode: %s", self.zone_name, err)
            self._notify_listeners()
            return False

    async def _async_reapply_active_state(self, reason: str) -> None:
        """Riapplica lo stato attivo (fascia corrente o scena)."""
        if self.mode == MODE_CRONOTERMOSTATO and self.crono_enabled:
            await self._async_apply_current_slot()
        elif self.mode == MODE_SCENE:
            await self._async_check_and_apply_current_scene()
        elif self.mode == MODE_OFF:
            await self.async_apply_preset(self.off_preset, reason)

    def get_next_slot_info(self) -> tuple[int | None, time | None, str | None]:
        """Restituisce informazioni sulla prossima fascia oraria programmata."""
        if self.mode != MODE_CRONOTERMOSTATO or not self.crono_enabled:
            return None, None, None

        now = dt_util.now().time()
        sorted_slots = sorted(
            [s for s in self.slots.values() if s.preset and s.preset.lower() not in (PRESET_NONE, "none")],
            key=lambda s: s.time,
        )

        if not sorted_slots:
            return None, None, None

        for s in sorted_slots:
            if s.time > now:
                return s.index, s.time, s.preset

        first = sorted_slots[0]
        return first.index, first.time, first.preset
