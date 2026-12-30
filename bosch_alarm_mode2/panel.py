import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
import ssl
import struct
import time
from datetime import datetime, timedelta
from typing import Any, Generator

from .const import (
    ALARM_MEMORY_PRIORITIES,
    ALARM_PANEL_FAULTS,
    AREA_ARMING_STATUS,
    AREA_READY_STATUS,
    AREA_STATUS,
    CMD,
    CMD_CAPABILITIES,
    CMD_REQUEST_MAX,
    DOOR_ACTION,
    DOOR_STATUS,
    OUTPUT_STATUS,
    PANEL_FAMILY,
    PanelFeature,
    PanelModel,
    PANEL_MODELS,
    POINT_ACTION,
    POINT_STATUS,
    PRODUCT_SERIAL_TARGET_NETWORK_MODULE,
    USER_TYPE,
)
from .connection import Connection, NackError
from .history import History, HistoryEvent
from .utils import BE_INT, Observable

LOG = logging.getLogger(__name__)

ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ssl_context.check_hostname = False
ssl_context.verify_mode = ssl.CERT_NONE
ssl_context.set_ciphers("DEFAULT")


class PanelEntity:
    def __init__(self, name: str | None, status: int) -> None:
        self.name = str(name)
        self.status_observer = Observable()
        self.status = status

    @property
    def status(self) -> int:
        return self._status

    @status.setter
    def status(self, value: int) -> None:
        self._status = value
        self.status_observer._notify()


class Area(PanelEntity):
    def __init__(self, name: str | None = None, status: int = AREA_STATUS.UNKNOWN) -> None:
        PanelEntity.__init__(self, name, status)
        self.ready_observer = Observable()
        self.alarm_observer = Observable()
        self._set_ready(AREA_READY_STATUS.NOT, 0)
        self._alarms: set[int] = set()

    @property
    def all_ready(self) -> bool:
        return self._ready == AREA_READY_STATUS.ALL

    @property
    def part_ready(self) -> bool:
        return self._ready == AREA_READY_STATUS.PART

    @property
    def faults(self) -> int:
        return self._faults

    @property
    def alarms(self) -> list[str]:
        return [ALARM_MEMORY_PRIORITIES.TEXT[x] for x in self._alarms]

    @property
    def alarms_ids(self) -> list[int]:
        return list(self._alarms)

    def _set_ready(self, ready: int, faults: int) -> None:
        self._ready = ready
        self._faults = faults
        self.ready_observer._notify()

    def _set_alarm(self, priority: int, state: bool) -> None:
        if state:
            self._alarms.add(priority)
        else:
            self._alarms.discard(priority)
        self.alarm_observer._notify()

    def is_disarmed(self) -> bool:
        return self.status == AREA_STATUS.DISARMED

    def is_arming(self) -> bool:
        return self.status in AREA_STATUS.ARMING

    def is_pending(self) -> bool:
        return self.status in AREA_STATUS.PENDING

    def is_part_armed_delay(self) -> bool:
        return self.status in AREA_STATUS.PART_ARMED_DELAY
    
    def is_part_armed_instant(self) -> bool:
        return self.status in AREA_STATUS.PART_ARMED_INSTANT
    
    def is_part_armed(self) -> bool:
        return self.status in AREA_STATUS.PART_ARMED

    def is_all_armed(self) -> bool:
        return self.status in AREA_STATUS.ALL_ARMED

    def is_armed(self) -> bool:
        return self.status in AREA_STATUS.ARMED

    def is_triggered(self) -> bool:
        return bool(self._alarms & ALARM_MEMORY_PRIORITIES.UNCONDITIONAL_ALARMS) or (
            (self.is_armed() or self.is_pending())
            and bool(self._alarms & ALARM_MEMORY_PRIORITIES.ARMED_ALARMS)
        )

    def reset(self) -> None:
        self.status = AREA_STATUS.UNKNOWN
        self._set_ready(AREA_READY_STATUS.NOT, 0)
        self._alarms = set()

    def __repr__(self) -> str:
        return "%s: %s [%s] (%d)" % (
            self.name,
            AREA_STATUS.TEXT[self.status],
            AREA_READY_STATUS.TEXT[self._ready],
            self._faults,
        )


class Point(PanelEntity):
    def __init__(self, name: str | None = None, status: int = POINT_STATUS.UNKNOWN):
        self._bypassed = False
        self._bypassable = False
        PanelEntity.__init__(self, name, status)

    def is_bypassed(self) -> bool:
        return self._bypassed

    def is_bypassable(self) -> bool:
        """Whether the logged-in user has authority to bypass this point."""
        return self._bypassable

    def _set_bypassed(self, bypassed: bool) -> None:
        if self._bypassed != bypassed:
            self._bypassed = bypassed
            self.status_observer._notify()

    def is_open(self) -> bool:
        return self.status in POINT_STATUS.OPEN

    def is_normal(self) -> bool:
        return self.status == POINT_STATUS.NORMAL

    def reset(self) -> None:
        self._bypassed = False
        self.status = POINT_STATUS.UNKNOWN

    def __repr__(self) -> str:
        bypassed = " [Bypassed]" if self._bypassed else ""
        return f"{self.name}: {POINT_STATUS.TEXT[self.status]}{bypassed}"


class Door(PanelEntity):
    def __init__(self, name: str | None = None, status: int = DOOR_STATUS.UNKNOWN):
        PanelEntity.__init__(self, name, status)

    def is_open(self) -> bool:
        return self.status in DOOR_STATUS.OPEN

    def is_cycling(self) -> bool:
        return self.status == DOOR_STATUS.CYCLING

    def is_secured(self) -> bool:
        return self.status == DOOR_STATUS.SECURED

    def is_locked(self) -> bool:
        return self.status == DOOR_STATUS.LOCKED

    def reset(self) -> None:
        self.status = DOOR_STATUS.UNKNOWN

    def __repr__(self) -> str:
        return f"{self.name}: {DOOR_STATUS.TEXT[self.status]}"


class Output(PanelEntity):
    def __init__(self, name: str | None = None, status: int = OUTPUT_STATUS.UNKNOWN):
        PanelEntity.__init__(self, name, status)

    def is_active(self) -> bool:
        return self.status == OUTPUT_STATUS.ACTIVE

    def reset(self) -> None:
        self.status = OUTPUT_STATUS.UNKNOWN

    def __repr__(self) -> str:
        return f"{self.name}: {OUTPUT_STATUS.TEXT[self.status]}"


@dataclass(frozen=True)
class NetworkModule:
    index: int
    serial_number: int
    hardware_version: str
    firmware_version: str

    def __repr__(self) -> str:
        return (
            f"Network module {self.index}: serial {self.serial_number}, "
            f"hardware version {self.hardware_version}, "
            f"firmware version {self.firmware_version}"
        )


@dataclass(frozen=True)
class _EntitySpec:
    entities: dict[int, Any]
    factory: type[Area] | type[Point] | type[Output] | type[Door]
    config_cmd: int
    name_cmd: int
    id_size: int = 2

    @property
    def label(self) -> str:
        return self.factory.__name__.upper()


class Panel:
    """Connection to a Bosch Alarm Panel using the "Mode 2" API."""

    def __init__(
        self, host: str, port: int, automation_code: str | None, installer_or_user_code: str | None
    ) -> None:
        LOG.debug("Panel created")
        self._host = host
        self._port = port
        self._installer_or_user_code = installer_or_user_code
        self._automation_code = automation_code

        self.connection_status_observer = Observable()
        self.history_observer = Observable()
        self.faults_observer = Observable()
        # Notified when areas, points, outputs or doors are added, removed or edited on the panel.
        self.config_observer = Observable()
        self._connection: Connection | None = None
        self._monitor_connection_task: asyncio.Task[Any] | None = None
        self._last_msg: datetime | None = None
        self._poll_task: asyncio.Task[None] | None = None

        # Model is always set by basicinfo
        self.model: PanelModel = None # type: ignore[assignment]
        self.protocol_version: str | None = None
        self._system_firmware_version: str | None = None
        self._application_version: str | None = None
        self.serial_number: int | None = None
        self.network_modules: list[NetworkModule] = []
        self._faults_bitmap = 0
        self._history = History()
        self._load_selector = self.LOAD_ALL
        self.areas: dict[int, Area] = {}
        self.points: dict[int, Point] = {}
        self.outputs: dict[int, Output] = {}
        self.doors: dict[int, Door] = {}
        self._entity_sync_lock = asyncio.Lock()
        self._config_checksum: int | None = None

        self._partial_arming_id = (AREA_ARMING_STATUS.PERIMETER_DELAY, AREA_ARMING_STATUS.PERIMETER_INSTANT)
        self._all_arming_id = (AREA_ARMING_STATUS.MASTER_DELAY, AREA_ARMING_STATUS.MASTER_INSTANT)
        self._bypass_actions: tuple[int, ...] = (POINT_ACTION.BYPASS,)
        self._cmd_formats: dict[int, int] = {}

    def _supports(self, *cmds: int) -> bool:
        return all(cmd in self._cmd_formats for cmd in cmds)

    def _cmd_format(self, cmd: int) -> int:
        return self._cmd_formats.get(cmd, 0)

    LOAD_EXTENDED_INFO = 1 << 0
    LOAD_ENTITIES = 1 << 1
    LOAD_STATUS = 1 << 2
    LOAD_HISTORY = 1 << 3
    LOAD_ALL = LOAD_EXTENDED_INFO | LOAD_ENTITIES | LOAD_STATUS | LOAD_HISTORY

    async def connect(self, load_selector: int = LOAD_ALL) -> None:
        self._load_selector = load_selector
        loop = asyncio.get_running_loop()
        self._monitor_connection_task = loop.create_task(self._monitor_connection())
        await self._connect(load_selector)

    async def load(self, load_selector: int) -> None:
        entities_changed = False
        if load_selector & self.LOAD_EXTENDED_INFO:
            await self._load_product_info()
        if load_selector & self.LOAD_ENTITIES:
            entities_changed = await self._sync_entities()
        try:
            if load_selector & self.LOAD_STATUS:
                await self._load_status()
                if self._supports(CMD.SET_SUBSCRIPTION):
                    await self._subscribe()
                else:
                    loop = asyncio.get_running_loop()
                    self._poll_task = loop.create_task(self._poll())
                    LOG.info("Panel does not support subscriptions, falling back to polling")
            else:
                if load_selector & self.LOAD_EXTENDED_INFO:
                    await self._load_system_status()
                if load_selector & self.LOAD_HISTORY:
                    await self._load_history()
        finally:
            if entities_changed:
                self.config_observer._notify()

    @property
    def firmware_version(self) -> str | None:
        if self.model and self.model.family in (PANEL_FAMILY.B_SERIES, PANEL_FAMILY.G_SERIES):
            return self._application_version or self._system_firmware_version
        return self._system_firmware_version

    @property
    def events(self) -> list[HistoryEvent]:
        return self._history.events

    async def disconnect(self) -> None:
        if self._monitor_connection_task:
            self._monitor_connection_task.cancel()
            try:
                await self._monitor_connection_task
            except asyncio.CancelledError:
                pass
            finally:
                self._monitor_connection_task = None
        if self._connection:
            self._connection.close()

    async def area_disarm(self, area_id: int) -> None:
        await self._area_arm(area_id, AREA_ARMING_STATUS.DISARM)

    async def area_arm_part(self, area_id: int, delay: bool = True) -> None:
        await self._area_arm(area_id, self._get_arming_id(delay, *self._partial_arming_id))

    async def area_arm_all(self, area_id: int, delay: bool = True) -> None:
        await self._area_arm(area_id, self._get_arming_id(delay, *self._all_arming_id))

    @property
    def supported_features(self) -> PanelFeature:
        features = PanelFeature.NONE
        if self.model and self.model.family in (
            PANEL_FAMILY.B_SERIES,
            PANEL_FAMILY.G_SERIES,
            PANEL_FAMILY.GV4,
        ):
            features |= PanelFeature.PART_ARM_INSTANT
        # Set Panic Alarm requires a user logged in via Login Remote User,
        # which we only do when a user/installer code is in use (Solution and AMAX).
        if self._supports(CMD.SET_PANIC_ALARM) and self._installer_or_user_code:
            features |= PanelFeature.PANIC_ALARM
        if self._supports(CMD.BYPASS_POINTS, CMD.UNBYPASS_POINTS) and any(
            p.is_bypassable() for p in self.points.values()
        ):
            features |= PanelFeature.POINT_BYPASS
        return features

    def is_part_arm_instant_supported(self) -> bool:
        """Deprecated: check PanelFeature.PART_ARM_INSTANT in self.supported_features."""
        return PanelFeature.PART_ARM_INSTANT in self.supported_features

    async def panic_alarm(self) -> None:
        await self._send_command(CMD.SET_PANIC_ALARM, b"\x01")

    async def point_bypass(self, point_id: int) -> None:
        await self._set_point_bypass(CMD.BYPASS_POINTS, point_id)

    async def point_unbypass(self, point_id: int) -> None:
        await self._set_point_bypass(CMD.UNBYPASS_POINTS, point_id)

    async def set_output_active(self, output_id: int) -> None:
        await self._set_output_state(output_id, OUTPUT_STATUS.ACTIVE)

    async def set_output_inactive(self, output_id: int) -> None:
        await self._set_output_state(output_id, OUTPUT_STATUS.INACTIVE)

    async def door_unlock(self, door_id: int) -> None:
        await self._door_set_state(door_id, DOOR_ACTION.UNLOCK)

    async def door_cycle(self, door_id: int) -> None:
        await self._door_set_state(door_id, DOOR_ACTION.CYCLE)

    async def door_relock(self, door_id: int) -> None:
        await self._door_set_state(door_id, DOOR_ACTION.TERMINATE_UNLOCK)

    async def door_unsecure(self, door_id: int) -> None:
        await self._door_set_state(door_id, DOOR_ACTION.TERMINATE_SECURE)

    async def door_secure(self, door_id: int) -> None:
        await self._door_set_state(door_id, DOOR_ACTION.SECURE)

    def connection_status(self) -> bool:
        return self._connection is not None and bool(self.points) and bool(self.areas)

    def print(self) -> None:
        if self.model:
            print("Model:", self.model.name)
        if self.firmware_version:
            print("Firmware version:", self.firmware_version)
        for module in self.network_modules:
            print(module)
        if self.protocol_version:
            print("Protocol version:", self.protocol_version)
        if self.serial_number:
            print("Serial number:", self.serial_number)
        if self._faults_bitmap:
            print("Faults:")
            print(*self.panel_faults, sep="\n")
        if self.areas:
            print("Areas:")
            print(self.areas)
        if self.points:
            print("Points:")
            print(self.points)
        if self.doors:
            print("Doors:")
            print(self.doors)
        if self.outputs:
            print("Outputs:")
            print(self.outputs)
        if self.events:
            print("Events:")
            print(*self.events, sep="\n")

    async def _connect(self, load_selector: int) -> None:
        LOG.debug("Connecting to %s:%d...", self._host, self._port)

        def connection_factory() -> Connection:
            return Connection(
                self._on_status_update,
                self._on_disconnect,
            )

        _, connection = await asyncio.wait_for(
            asyncio.get_running_loop().create_connection(
                connection_factory, host=self._host, port=self._port, ssl=ssl_context
            ),
            timeout=30,
        )
        self._last_msg = datetime.now()
        self._connection = connection
        await self._basicinfo()
        if load_selector:
            await self._authenticate()
            LOG.debug("Authentication success!")
            await self.load(load_selector)
        self.connection_status_observer._notify()

    async def _send_command(self, code: int, data: bytes = bytearray()) -> bytearray:
        if not self._connection:
            raise asyncio.InvalidStateError("Not connected")
        return await self._connection.send_command(code, data)

    def _on_disconnect(self) -> None:
        self._connection = None
        self._last_msg = None
        for a in self.areas.values():
            a.reset()
        for p in self.points.values():
            p.reset()
        self.connection_status_observer._notify()
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None

    async def _load_status(self) -> None:
        await self._load_entity_status(CMD.AREA_STATUS, self.areas)
        await self._load_entity_status(CMD.POINT_STATUS, self.points)
        await self._load_bypassed_points()
        await self._load_output_status()
        await self._load_alarm_status()
        if self._load_selector & self.LOAD_HISTORY:
            await self._load_history()
        await self._load_system_status()
        if self._supports(CMD.DOOR_STATUS):
            await self._load_entity_status(CMD.DOOR_STATUS, self.doors, 1)

    async def _load_history(self) -> None:
        # Don't retrieve history when in any state that isn't disarmed, as panels do not support this.
        if not all(area.is_disarmed() for area in self.areas.values()):
            return
        history_cmd = (
            CMD.REQUEST_RAW_HISTORY_EVENTS_EXT
            if self._supports(CMD.REQUEST_RAW_HISTORY_EVENTS_EXT)
            else CMD.REQUEST_RAW_HISTORY_EVENTS
        )
        try:
            start_size = len(self.events)
            start_t = time.perf_counter()
            event_id: int | None = self._history.last_event_id
            while event_id is not None:
                request = bytearray(b"\xff")
                request.extend(event_id.to_bytes(4, "big"))
                data = await self._send_command(history_cmd, request)
                self._last_msg = datetime.now()
                if event_id := self._history.parse_polled_events(data):
                    self.history_observer._notify()
            if len(self.events) != start_size:
                LOG.debug(
                    "Loaded %d history events in %.2fs"
                    % (len(self.events) - start_size, time.perf_counter() - start_t)
                )
        except NackError:
            if not self._history.has_errored:
                LOG.warning(
                    "Failed to load history events; ensure your user has the 'master code functions' authority."
                )
                self._history.has_errored = True

    async def _monitor_connection(self) -> None:
        while True:
            try:
                await asyncio.sleep(30)
                await self._monitor_connection_once()
            except asyncio.exceptions.CancelledError:
                raise
            except:
                logging.exception("Connection monitor exception")

    async def _poll(self) -> None:
        polls = 0
        while True:
            try:
                await asyncio.sleep(1)
                polls += 1
                entities_changed = polls % 100 == 0 and await self._sync_entities()
                try:
                    await self._load_status()
                finally:
                    if entities_changed:
                        self.config_observer._notify()
                self._last_msg = datetime.now()
            except asyncio.exceptions.CancelledError:
                raise
            except:
                logging.exception("Polling exception")

    async def _monitor_connection_once(self) -> None:
        if not self._connection:
            try:
                # A panel that accepts the connection but never answers must not stop the monitor for good
                await asyncio.wait_for(self._connect(self._load_selector), timeout=300)
            except PermissionError:
                raise
            except (asyncio.InvalidStateError, OSError) as err:
                LOG.debug("Reconnecting failed: %r", err)
                if self._connection:
                    self._connection.close()
            return

        idle_time = datetime.now() - (self._last_msg or datetime.fromtimestamp(0))
        if idle_time > timedelta(minutes=3):
            LOG.warning("Heartbeat expired (%s): resetting connection.", idle_time)
            self._connection.close()
        # Buggy panels sometimes drop responses. This results in requests being
        # matched to the wrong responses, and getting stuck in the queue.
        # Detect if this has occurred by checking the response of a known command.
        stuck_time = datetime.now() - self._connection.pending_last_empty
        if stuck_time > timedelta(minutes=1):
            LOG.debug("Checking for command skew (%s)...", stuck_time)
            try:
                data = await asyncio.wait_for(self._send_command(CMD.WHAT_ARE_YOU), timeout=30)
            except asyncio.TimeoutError:
                data = None
            if not data or data[0] not in PANEL_MODELS or self.model != PANEL_MODELS[data[0]]:
                LOG.warning("Detected possible command skew: resetting connection.")
                self._connection.close()

    async def _authenticate_remote_user(self) -> None:
        try:
            creds = int(str(self._installer_or_user_code).ljust(8, "F"), 16)
            await self._send_command(CMD.LOGIN_REMOTE_USER, creds.to_bytes(4, "big"))
        except NackError as err:
            raise PermissionError("Authentication failed, please check your passcode.") from err

    async def _authenticate_automation_user(self, user_type: int) -> None:
        creds = bytearray([user_type])  # automation user
        creds.extend(map(ord, self._automation_code)) # type: ignore[arg-type]
        creds.append(0x00)  # null terminate
        result = await self._send_command(CMD.AUTHENTICATE, creds)
        if result and result[0] == 0x01:
            return
        if self._connection:
            self._connection.close()
        error = ["Not Authorized", "Authorized", "Max Connections"][result[0] if result else 0]
        raise PermissionError("Authentication failed: " + error)

    async def _authenticate(self) -> None:
        user_type = USER_TYPE.AUTOMATION
        if self.model.family == PANEL_FAMILY.SOLUTION:
            if not self._installer_or_user_code:
                raise ValueError("The user code is required for Solution panels")
            if not self._installer_or_user_code.isnumeric():
                raise ValueError("The user code should only contain numerical digits.")
            if len(self._installer_or_user_code) > 8:
                raise ValueError("The user code has a maximum length of 8 digits.")
            # Solution panels don't require an automation code
            self._automation_code = None
        elif self.model.family == PANEL_FAMILY.AMAX:
            if not self._installer_or_user_code:
                raise ValueError("The installer code is required for AMAX panels")
            if not self._automation_code:
                raise ValueError("The Automation code is required for AMAX panels")
            if not self._installer_or_user_code.isnumeric():
                raise ValueError("The installer code should only contain numerical digits.")
            if len(self._installer_or_user_code) > 8:
                raise ValueError("The installer code has a maximum length of 8 digits.")
            # AMAX panels require a user type of installer app, not automation
            user_type = USER_TYPE.INSTALLER_APP
        else:
            if not self._automation_code:
                raise ValueError("The Automation code is required for B/G panels")
            # B/G series panels only require the automation code
            self._installer_or_user_code = None

        if self._automation_code:
            await self._authenticate_automation_user(user_type)
        if self._installer_or_user_code:
            await self._authenticate_remote_user()

    async def _basicinfo(self) -> None:
        try:
            data = await self._send_command(CMD.WHAT_ARE_YOU, bytearray([3]))
        except NackError:
            # If the panel doesn't support CF03, then use CF01
            data = await self._send_command(CMD.WHAT_ARE_YOU)
        if not data[0] in PANEL_MODELS:
            raise ValueError(f"Unsupported panel model: {data[0]}")
        self.model = PANEL_MODELS[data[0]]
        self.protocol_version = "v%d.%d" % (data[5], data[6])
        # B and G series panels support multiple commands in flight, AMAX and Solution panels do not.
        if self.model.family in (PANEL_FAMILY.B_SERIES, PANEL_FAMILY.G_SERIES) and self._connection:
            self._connection.set_max_commands_in_flight(100)
        if data[13]:
            LOG.warning("busy flag: %d", data[13])

        # Solution and AMAX panels use different arming types and bypass actions from B/G panels.
        if self.model.family in (PANEL_FAMILY.SOLUTION, PANEL_FAMILY.AMAX):
            self._partial_arming_id = (AREA_ARMING_STATUS.STAY1, None)
            self._all_arming_id = (AREA_ARMING_STATUS.AWAY, None)
            self._bypass_actions = (POINT_ACTION.BYPASS, POINT_ACTION.ISOLATE)
        
        # Section 13.2 of the protocol spec.
        bitmask = data[23:].ljust(33, b"\0")
        # As detailed in https://github.com/mag1024/bosch-alarm-mode2/pull/20
        # there is a bug with the extended protocol that leads to long events
        # being truncated in some cases, so we have disabled it for the moment.
        # This should eventually be solved in a future firmware update, and we
        # at that point can revisit this.
        # if bitmask[0] & 0x10:
        #     self._connection.protocol = PROTOCOL.EXTENDED
        self._cmd_formats = {
            cmd: fmt
            for cmd, specs in CMD_CAPABILITIES.items()
            if (fmt := next((f for byte, mask, f in specs if bitmask[byte] & mask), 0))
        }
        self._history.init_for_panel(self.model.family)

    async def set_panel_date(self, date: datetime) -> None:
        year = date.year
        if year < 2010 or year > 2037:
            raise ValueError("Bosch alarm panels only support years between 2010 and 2037")
        year = year - 2000
        await self._send_command(
            CMD.SET_DATE_TIME,
            bytearray([date.month, date.day, year, date.hour, date.minute]),
        )

    async def get_panel_date(self) -> datetime:
        data = await self._send_command(CMD.REQUEST_DATE_TIME)
        return datetime(data[2] + 2000, data[0], data[1], data[3], data[4])

    async def _load_product_info(self) -> None:
        if not self._supports(CMD.PRODUCT_SERIAL):
            return
        data = await self._send_command(CMD.PRODUCT_SERIAL, b"\x00\x00")
        self.serial_number, _, self._application_version = _parse_product_info(data)
        self.network_modules = await self._network_modules()

    async def _load_system_status(self) -> None:
        if not self._supports(CMD.REQUEST_PANEL_SYSTEM_STATUS):
            return
        data = await self._send_command(CMD.REQUEST_PANEL_SYSTEM_STATUS)
        match self.model.family:
            case PANEL_FAMILY.SOLUTION:
                # Solution panels send major, minor and micro bytes instead of a revision.
                version = f"v{data[0]}.{data[1]}.{data[2]}"
            case PANEL_FAMILY.B_SERIES | PANEL_FAMILY.G_SERIES:
                version = f"v{data[0]}.{BE_INT.int16(data, 1)}"
            case _:
                version = f"v{data[0]}.{data[1]}"
        self._system_firmware_version = version
        self._set_panel_faults(BE_INT.int16(data, 5))

    async def _network_modules(self) -> list[NetworkModule]:
        modules = []
        for index in (1, 2):
            try:
                data = await self._send_command(
                    CMD.PRODUCT_SERIAL, bytes([PRODUCT_SERIAL_TARGET_NETWORK_MODULE, index])
                )
            except NackError:
                continue
            serial, hw_version, fw_version = _parse_product_info(data)
            # Panels answer with all zeros for an empty module slot.
            if hw_version is None or fw_version is None:
                continue
            modules.append(
                NetworkModule(
                    index=index,
                    serial_number=serial,
                    hardware_version=hw_version,
                    firmware_version=fw_version,
                )
            )
        return modules

    def _set_panel_faults(self, faults: int) -> None:
        self._faults_bitmap = faults
        self.faults_observer._notify()

    @property
    def panel_faults(self) -> list[str]:
        return [fault for mask, fault in ALARM_PANEL_FAULTS.TEXT.items() if self._faults_bitmap & mask]

    @property
    def panel_faults_ids(self) -> list[int]:
        return [mask for mask in ALARM_PANEL_FAULTS.TEXT if self._faults_bitmap & mask]

    async def _load_bypassable_ids(self, point_ids: set[int]) -> set[int]:
        if not self._supports(CMD.BYPASS_POINTS, CMD.UNBYPASS_POINTS):
            return set()
        if not self._supports(CMD.REQUEST_ALLOWED_POINTS_FOR_POINT_ACTION):
            # Can't ask the panel, so assume every point can be bypassed.
            return point_ids
        bypassable: set[int] = set()
        for action in self._bypass_actions:
            try:
                bypassable |= await self._load_entity_set(
                    CMD.REQUEST_ALLOWED_POINTS_FOR_POINT_ACTION, bytes([action])
                )
            except NackError:
                pass
        if not bypassable:
            LOG.info("User does not have authority to bypass any points.")
        return bypassable

    async def _load_config_checksum(self) -> int:
        return BE_INT.int32(await self._send_command(CMD.REQUEST_CONFIG_CHECKSUM))

    async def _sync_entities(self) -> bool:
        """Sync areas, points, outputs and doors; return True if loaded config changed."""
        specs = [
            _EntitySpec(self.areas, Area, CMD.REQUEST_CONFIGURED_AREAS, CMD.AREA_TEXT),
            _EntitySpec(self.points, Point, CMD.REQUEST_CONFIGURED_POINTS, CMD.POINT_TEXT),
            _EntitySpec(self.outputs, Output, CMD.REQUEST_CONFIGURED_OUTPUTS, CMD.OUTPUT_TEXT, 1),
        ]
        if self._supports(CMD.DOOR_STATUS):
            specs.append(
                _EntitySpec(self.doors, Door, CMD.REQUEST_CONFIGURED_DOORS, CMD.DOOR_TEXT, 1)
            )
        async with self._entity_sync_lock:
            checksum = (
                await self._load_config_checksum()
                if self._supports(CMD.REQUEST_CONFIG_CHECKSUM)
                else None
            )
            # Re-read the checksum after fetching (seqlock, spec 3.11.6) so we never apply
            # a torn snapshot if the panel is edited mid-sync.
            while True:
                if checksum is not None and checksum == self._config_checksum:
                    return False
                configured = {
                    spec.label: await self._load_entity_set(spec.config_cmd) for spec in specs
                }
                # Without a checksum, only added and removed entities are noticed.
                if checksum is None and all(
                    configured[spec.label] == spec.entities.keys() for spec in specs
                ):
                    return False
                names = {
                    spec.label: await self._load_names(
                        spec.name_cmd, configured[spec.label], spec.label, spec.id_size
                    )
                    for spec in specs
                }
                bypassable = await self._load_bypassable_ids(configured["POINT"])
                if checksum is None:
                    break
                after = await self._load_config_checksum()
                if after == checksum:
                    break
                LOG.debug(
                    "Panel configuration changed during sync (%#x -> %#x), retrying",
                    checksum,
                    after,
                )
                checksum = after

            # Apply only once we have a consistent snapshot, so a failed sync is retried in full.
            first_load = self._config_checksum is None and not any(
                spec.entities for spec in specs
            )
            changed = False
            for spec in specs:
                for id in spec.entities.keys() - configured[spec.label]:
                    del spec.entities[id]
                    changed = True
                for id, name in names[spec.label].items():
                    if id not in spec.entities:
                        spec.entities[id] = spec.factory(name)
                        changed = True
                    elif spec.entities[id].name != name:
                        spec.entities[id].name = name
                        changed = True
            for id, point in self.points.items():
                if point._bypassable != (id in bypassable):
                    point._bypassable = id in bypassable
                    changed = True
            self._config_checksum = checksum
        if changed and not first_load:
            LOG.info("Panel configuration changed")
            return True
        return False

    async def _sync_entities_and_status(self) -> None:
        try:
            if await self._sync_entities():
                # Subscriptions only report changes, so new entities need their initial status.
                try:
                    await self._load_status()
                finally:
                    self.config_observer._notify()
        except (asyncio.InvalidStateError, OSError, NackError) as err:
            LOG.debug("Syncing the panel configuration failed: %r", err)

    async def _load_names_cf03(self, name_cmd: int, enabled_ids: set[int]) -> dict[int, str]:
        id = 0
        names = {}
        while len(names) < len(enabled_ids):
            request = bytearray(id.to_bytes(2, "big"))
            request.append(0x00)  # primary language
            request.append(0x01)  # return many
            data = await self._send_command(name_cmd, request)
            if not data:
                break
            start_id = id
            while data:
                id = BE_INT.int16(data)
                name, data = data[2:].split(b"\x00", 1)
                if id in enabled_ids:
                    names[id] = name.decode("utf8")
            # Guard against a panel that keeps returning the same page.
            if id <= start_id:
                break
        return names

    async def _load_names_cf01(
        self, name_cmd: int, enabled_ids: set[int], id_size: int = 2
    ) -> dict[int, str]:
        names: dict[int, str] = {}
        for id in sorted(enabled_ids):
            request = bytearray(id.to_bytes(id_size, "big"))
            request.append(0x00)  # primary language
            data = await self._send_command(name_cmd, request)
            name = data.split(b"\x00", 1)[0]
            names[id] = name.decode("utf8")
        return names

    async def _load_entity_set(self, cmd: int, request: bytes = b"") -> set[int]:
        data = await self._send_command(cmd, request)
        ids: set[int] = set()
        index = 0
        while data:
            b = data.pop(0)
            for i in range(8):
                id = index + (8 - i)
                if b & 1 != 0:
                    ids.add(id)
                b >>= 1
            index += 8
        return ids

    async def _load_names(
        self, name_cmd: int, enabled_ids: set[int], type: str, id_size: int = 2
    ) -> dict[int, str]:
        if not enabled_ids:
            return {}
        supported_format = self._cmd_format(name_cmd)

        if supported_format == 3:
            return await self._load_names_cf03(name_cmd, enabled_ids)

        if supported_format == 1:
            return await self._load_names_cf01(name_cmd, enabled_ids, id_size)

        # And then if CF01 isn't available, we can just generate a list of names and return that
        return {id: f"{type}{id}" for id in sorted(enabled_ids)}

    async def _get_alarms_for_priority(
        self, priority: int, last_area: int | None = None, last_point: int | None = None
    ) -> None:
        request = bytearray([priority])
        if last_area is not None and last_point is not None:
            request.extend(last_area.to_bytes(2, "big"))
            request.extend(last_point.to_bytes(2, "big"))
        response_detail = await self._send_command(CMD.ALARM_MEMORY_DETAIL, request)
        while response_detail:
            area = BE_INT.int16(response_detail)
            point = BE_INT.int16(response_detail, 3)
            if point == 0xFFFF:
                # # 0xFFFF is sentinel that indicates that more points are available.
                # Issues a follow-up starting at the last valid point. 
                await self._get_alarms_for_priority(priority, last_area, last_point)
                return
            last_area = area
            last_point = point
            if area == 0:
                # Area 0 is panel wide, e.g. a panic alarm raised by a user.
                for a in self.areas.values():
                    a._set_alarm(priority, True)
            elif area in self.areas:
                self.areas[area]._set_alarm(priority, True)
            else:
                LOG.warning(
                    f"Found unknown area {area}, supported areas: [{list(self.areas.keys())}]"
                )
            response_detail = response_detail[5:]

    async def _load_alarm_status(self) -> None:
        fmt = self._cmd_format(CMD.ALARM_MEMORY_SUMMARY)
        if not fmt:
            return

        request = bytearray([0x02] if fmt == 2 else [])
        data = await self._send_command(CMD.ALARM_MEMORY_SUMMARY, request)
        for priority in ALARM_MEMORY_PRIORITIES.TEXT.keys():
            i = (priority - 1) * 2
            count = BE_INT.int16(data, i)
            if count:
                await self._get_alarms_for_priority(priority)
            else:
                # Nothing triggered, clear alarms
                for area in self.areas.values():
                    area._set_alarm(priority, False)

    async def _load_entity_status(
        self, status_cmd: int, entities: dict[int, Any], id_size: int = 2
    ) -> None:
        if not entities:
            return

        def chunk(entities: dict[int, Any], size: int) -> Generator[list[int], None, None]:
            keys = list(entities.keys())
            for i in range(0, len(keys), size):
                yield keys[i : i + size]

        for id_chunk in chunk(entities, CMD_REQUEST_MAX[status_cmd]):
            request = bytearray()
            for id in id_chunk:
                request.extend(id.to_bytes(id_size, "big"))
            response = await self._send_command(status_cmd, request)
            while response:
                if id_size == 2:
                    id, status = BE_INT.int16(response), response[2]
                else:
                    id, status = response[0], response[1]
                # The entity may have been removed by a configuration sync meanwhile.
                if (entity := entities.get(id)) is not None:
                    entity.status = status
                response = response[id_size + 1 :]

    async def _load_bypassed_points(self) -> None:
        fmt = self._cmd_format(CMD.REQUEST_BYPASSED_POINTS)
        if not fmt or not self.points:
            return
        bypassed: set[int] = set()
        start = 0
        try:
            while True:
                # CF1 returns at most 99 points with no way to page; CF3 pages
                # with a trailing "more points" status word.
                request = b"\x03" + start.to_bytes(2, "big") if fmt == 3 else b""
                data = await self._send_command(CMD.REQUEST_BYPASSED_POINTS, request)
                more = fmt == 3 and data[-2:] == b"\x00\x01"
                if fmt == 3:
                    data = data[:-2]
                ids = [BE_INT.int16(data, i) for i in range(0, len(data) - 1, 2)]
                bypassed.update(ids)
                if not more or not ids:
                    break
                start = ids[-1] + 1
        except NackError:
            LOG.warning(
                "Failed to load bypassed points; ensure your user has authority to bypass points."
            )
            self._cmd_formats.pop(CMD.REQUEST_BYPASSED_POINTS, None)
            return
        for id, point in self.points.items():
            point._set_bypassed(id in bypassed)

    async def _set_point_bypass(self, cmd: int, point_id: int) -> None:
        if point_id <= 0:
            # On AMAX panels, 0x0000 overrides system faults and tampers.
            raise ValueError(f"Invalid point id: {point_id}")
        await self._send_command(cmd, point_id.to_bytes(2, "big"))
        # The panel does not push bypass changes via subscriptions.
        await self._load_bypassed_points()

    async def _load_output_status(self) -> None:
        if not self.outputs:
            return
        enabled = await self._load_entity_set(CMD.OUTPUT_STATUS)
        for id, output in self.outputs.items():
            output.status = OUTPUT_STATUS.ACTIVE if id in enabled else OUTPUT_STATUS.INACTIVE

    async def _set_output_state(self, output_id: int, state: int) -> None:
        request = bytearray([output_id, state])
        await self._send_command(CMD.SET_OUTPUT_STATE, request)

    async def _door_set_state(self, door_id: int, state: int) -> None:
        request = bytearray([door_id, state])
        await self._send_command(CMD.SET_DOOR_STATE, request)

    async def _area_arm(self, area_id: int, arm_type: int) -> None:
        request = bytearray([arm_type])
        # bitmask with only i-th bit from the left being 1 (section 3.1.4)
        request.extend(bytearray((area_id - 1) // 8))  # leading 0 bytes
        request.append(1 << (7 - ((area_id - 1) % 8)))  # i%8-th bit from the left (top) set
        await self._send_command(CMD.AREA_ARM, request)

    async def _subscribe(self) -> None:
        IGNORE = b"\x00"
        SUBSCRIBE = b"\x01"
        fmt = self._cmd_format(CMD.SET_SUBSCRIPTION)
        data = bytearray([fmt])  # format
        data += SUBSCRIBE  # confidence / heartbeat
        data += SUBSCRIBE  # event mem
        data += SUBSCRIBE  # event log
        data += SUBSCRIBE  # config change
        data += SUBSCRIBE  # area on/off
        data += SUBSCRIBE  # area ready
        data += SUBSCRIBE  # output status
        data += SUBSCRIBE  # point status
        data += SUBSCRIBE  # door status
        data += IGNORE  # walk test state (unused)
        if fmt == 2:
            data += SUBSCRIBE  # panel system status
            data += IGNORE  # wireless learn mode state (unused)
        await self._send_command(CMD.SET_SUBSCRIPTION, data)

    def _config_change_consumer(self, data: bytearray) -> int:
        # The overall configuration checksum, which changes with any programming change.
        if BE_INT.int32(data) != self._config_checksum:
            asyncio.create_task(self._sync_entities_and_status())
        return 4

    def _area_on_off_consumer(self, data: bytearray) -> int:
        area_id = BE_INT.int16(data)
        # Skip message if it is for an unconfigured area
        if area_id in self.areas:
            area_status = self.areas[area_id].status = data[2]
            LOG.debug("Area %d: %s" % (area_id, AREA_STATUS.TEXT[area_status]))
        return 3

    async def _delayed_load_history(self) -> None:
        # Some panels seem prone to dropping commands while disarming.
        await asyncio.sleep(30)
        await self._load_history()

    def _area_on_off_finalizer(self) -> None:
        # If the panel was armed, it is possible that the history was not loaded
        # during startup
        if self._load_selector & self.LOAD_HISTORY and len(self.events) == 0:
            asyncio.create_task(self._delayed_load_history())

    def _area_ready_consumer(self, data: bytearray) -> int:
        area_id = BE_INT.int16(data)
        # Skip message if it is for an unconfigured area
        if area_id in self.areas:
            ready_status = data[2]
            faults = BE_INT.int16(data, 3)
            self.areas[area_id]._set_ready(ready_status, faults)
            LOG.debug(
                "Area %d: %s (%d faults)" % (area_id, AREA_READY_STATUS.TEXT[ready_status], faults)
            )
        return 5

    # Solution panels send events with output ids that don't match those
    # used by the rest of the commands. This means we can't actually rely
    # on the data from the subscription event and instead need to poll for output status
    def _output_status_consumer(self, data: bytearray) -> int:
        return 3

    def _output_status_finalizer(self) -> None:
        asyncio.create_task(self._load_output_status())

    def _point_status_consumer(self, data: bytearray) -> int:
        point_id = BE_INT.int16(data)
        # Skip message if it is for an unconfigured point
        if point_id in self.points:
            self.points[point_id].status = data[2]
            LOG.debug("Point updated: %s", self.points[point_id])
        return 3

    def _door_status_consumer(self, data: bytearray) -> int:
        door_id = BE_INT.int16(data)
        # Skip message if it is for an unconfigured door
        if door_id in self.doors:
            self.doors[door_id].status = data[2]
            LOG.debug("Door updated: %s", self.doors[door_id])
        return 3

    def _event_summary_consumer(self, data: bytearray) -> int:
        priority = data[0]
        count = BE_INT.int16(data, 1)
        if count:
            asyncio.create_task(self._get_alarms_for_priority(priority))
        else:
            # Alarms are no longer triggered, clear
            for area in self.areas.values():
                area._set_alarm(priority, False)
        return 3

    def _event_history_consumer(self, data: bytearray) -> int:
        r = self._history.parse_subscription_event(data)
        self.history_observer._notify()
        return r

    def _event_history_finalizer(self) -> None:
        # Some panels don't support the subscription for panel status
        # Since the panel creates history events for most faults
        # we can just update faults when we get a history event.
        asyncio.create_task(self._load_system_status())
        # Bypass changes are not pushed via subscriptions either, but they do
        # generate history events.
        asyncio.create_task(self._load_bypassed_points())

    def _panel_status_consumer(self, data: bytearray) -> int:
        self._set_panel_faults(BE_INT.int16(data, 1))
        return 6

    def _on_status_update(self, data: bytearray) -> None:
        # The second callback is invoked after all updates are consumed.
        CONSUMERS: dict[int, tuple[Callable[[bytearray], int], Callable[[], None] | None]] = {
            0x00: (lambda data: 0, None),  # heartbeat
            0x01: (self._event_summary_consumer, None),
            0x02: (self._event_history_consumer, self._event_history_finalizer),
            0x03: (self._config_change_consumer, None),
            0x04: (self._area_on_off_consumer, self._area_on_off_finalizer),
            0x05: (self._area_ready_consumer, None),
            0x06: (self._output_status_consumer, self._output_status_finalizer),
            0x07: (self._point_status_consumer, None),
            0x08: (self._door_status_consumer, None),
            0x0A: (self._panel_status_consumer, None),
        }
        pos = 0
        while pos < len(data):
            (update_type, n_updates) = data[pos : pos + 2]
            pos += 2
            self._last_msg = datetime.now()
            consumer, finalizer = CONSUMERS[update_type]
            for _ in range(0, n_updates):
                pos += consumer(data[pos:])
            if finalizer:
                finalizer()

    @staticmethod
    def _get_arming_id(delay: bool, delay_id: int, instant_id: int | None) -> int:        
        return delay_id if delay or instant_id is None else instant_id


def _format_version(data: bytes | bytearray, offset: int = 0) -> str:
    """Format a Mode 2 version: major (u8), minor (u8), micro (u16 BE)."""
    return "v%d.%d.%d" % struct.unpack_from(">BBH", data, offset)


def _parse_product_info(data: bytes | bytearray) -> tuple[int, str | None, str | None]:
    """Parse a 0x4A response into (serial_number, hardware_version, application_version)."""
    serial = int.from_bytes(data[0:6], "big")
    # Serial (6), then hardware, bootloader, updater and application versions (4 each).
    if len(data) < 22 or not any(data[18:22]):
        return serial, None, None
    return serial, _format_version(data, 6), _format_version(data, 18)
