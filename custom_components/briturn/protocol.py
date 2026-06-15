"""Zengge 2014 protocol frames for Briturn bulbs (TCP :5577).

Reference: vikstrous/zengge-lightcontrol and Danielhiversen/flux_led.
Every frame ends in an 8-bit sum-of-prior-bytes checksum.
"""
from __future__ import annotations

import asyncio
import asyncudp
from dataclasses import dataclass, field

MASK_RGB_ONLY = 0xF0
MASK_WHITE_ONLY = 0x0F
MODE_FLAG_RGB = 0xF0
MODE_FLAG_WHITE = 0x0F
PERSIST = 0x0F


def _csum(data: bytes) -> int:
    return sum(data) & 0xFF


def _frame(*parts: int) -> bytes:
    body = bytes(parts)
    return body + bytes([_csum(body)])


def power_frame(on: bool) -> bytes:
    return _frame(0x71, 0x23 if on else 0x24, 0xF0)


def query_frame() -> bytes:
    return _frame(0x81, 0x8A, 0x8B)


def rgb_frame(r: int, g: int, b: int) -> bytes:
    r, g, b = (max(0, min(255, int(v))) for v in (r, g, b))
    return _frame(0x31, r, g, b, 0x00, 0x00, MASK_RGB_ONLY, PERSIST)


def cct_frame(ww: int, cw: int) -> bytes:
    ww = max(0, min(255, int(ww)))
    cw = max(0, min(255, int(cw)))
    return _frame(0x31, 0x00, 0x00, 0x00, ww, cw, MASK_WHITE_ONLY, PERSIST)


def brightness_frame(level_0_255: int) -> bytes:
    """Back-compat: warm-white-only brightness."""
    return cct_frame(level_0_255, 0)


@dataclass(frozen=True)
class BulbState:
    is_on: bool
    brightness: int  # 0..255, visual brightness proxy
    is_rgb_mode: bool
    rgb: tuple[int, int, int]
    ww: int
    cw: int


def parse_state(resp: bytes) -> BulbState | None:
    """Parse a 14-byte response to the 0x81/0x8A/0x8B query.

    Layout: [0]=0x81 [1]=model [2]=power(0x23/0x24) [3..5]=mode/speed
            [6]=R [7]=G [8]=B [9]=WW [10]=ver [11]=CW [12]=mode_flag [13]=csum
    """
    if len(resp) < 14 or resp[0] != 0x81:
        return None
    is_on = resp[2] == 0x23
    r, g, b = resp[6], resp[7], resp[8]
    ww, cw = resp[9], resp[11]
    is_rgb_mode = resp[12] == MODE_FLAG_RGB
    if is_rgb_mode:
        brightness = max(r, g, b)
    else:
        brightness = max(ww, cw)
    if is_on and brightness == 0:
        brightness = 255
    return BulbState(
        is_on=is_on,
        brightness=brightness,
        is_rgb_mode=is_rgb_mode,
        rgb=(r, g, b),
        ww=ww,
        cw=cw,
    )


@dataclass
class BulbDeviceID:
    """Data class for the devide identifiers, captured from HF-A11ASSISTHREAD and AT+SOCKB.
    
    The bulb's Wi-Fi MAC Address is off by one by its actual MAC address (for Bluetooth).
    For example, AB:CD:EF:12:34:56 (as reported by the API and the Briturn app)
    is actually AB:CD:EF:12:34:57 (as recognised by Wi-Fi modem and Nmap tracker).
    
    The controller model may be shared across different light hardware models.
    Think of this as the same microcontroller device (e.g., ESP32) powering multiple
    LED bulbs and LED strips. Features within the same microcontroller model might also
    be applicable to multiple light devices.
    """
    _frozen: bool = field(default=False, init=False, repr=False)

    def __setattr__(self, name, value):
        if getattr(self, "_frozen", False):
            raise AttributeError(f"Cannot assign to '{name}'. Instance is immutable.")
        super().__setattr__(name, value)

    def freeze(self):
        self._frozen = True
    
    ip_local: str
    mac_address_ble: str
    mac_address_ble_pretty: str
    mac_address_wifi: str
    mac_address_wifi_pretty: str

    # Optionally present from HF-A11ASSISTHREAD
    controller_model: str|None = None
    cloud_api_token: str|None = None
    
    # from AT+LVER
    firmware_version: str|None = None 

    # from AT+SOCKVER
    cloud_api_protocol: str|None = None
    cloud_api_port: int|None = None
    cloud_api_endpoint: str|None = None


def parse_device_id(resp: bytes, freeze: bool = False) -> BulbDeviceID|None:
    """Parse a comma-separated response from the HF-A11ASSISTHREAD UDP command.
    """
    data = resp.decode("utf-8").split(",")
    if len(data) < 2:
        return None
    else:
        mac_address_ble = data[1].upper()
        mac_address_ble_pretty = ':'.join(mac_address_ble[i:i+2] for i in range(0, 12, 2))

        mac_address_wifi = f"{int(mac_address_ble, 16) + 1:012X}"
        mac_address_wifi_pretty = ':'.join(mac_address_wifi[i:i+2] for i in range(0, 12, 2))
        
        draft = BulbDeviceID(
            ip_local=data[0],
            mac_address_ble=mac_address_ble,
            mac_address_ble_pretty=mac_address_ble_pretty,
            mac_address_wifi=mac_address_wifi,
            mac_address_wifi_pretty=mac_address_wifi_pretty,
        )

        if len(data) >= 3:
            draft.controller_model = data[2]

        if len(data) >= 4:
            draft.cloud_api_token = data[3]

        if freeze:
            draft.freeze()
        return draft


def parse_device_cloud_api_endpoint(resp: bytes, skip_validate_ok_prefix: bool = False) -> tuple[str, int, str]|None:
    resp_str = resp.decode("utf-8").rstrip("\r\n")

    if not skip_validate_ok_prefix:
        if resp_str.startswith("+ok="):
            resp_str = resp_str[4:]
        else:
            return None
    
    data = resp_str.split(",")

    # Ensure that the returned data format is (protocol, port, host)
    if len(data) < 3:
        return None
    elif not data[1].isdigit():
        return None
    else:
        return (data[0], int(data[1]), data[2])


def parse_device_firmware_version(resp: bytes, skip_validate_ok_prefix: bool = False) -> str|None:
    resp_str = resp.decode("utf-8").rstrip("\r\n")

    if not skip_validate_ok_prefix:
        if resp_str.startswith("+ok="):
            return resp_str[4:]
        else:
            return None
    else:
        return resp_str if len(resp_str) > 0 else None


async def _rwtcp(host: str, port: int, payload: bytes, read_bytes: int, timeout: float) -> bytes:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port), timeout=timeout
    )
    try:
        writer.write(payload)
        await writer.drain()
        if read_bytes <= 0:
            return b""
        try:
            return await asyncio.wait_for(reader.readexactly(read_bytes), timeout=timeout)
        except asyncio.IncompleteReadError as err:
            return err.partial
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass


async def _rwudp(host: str, port: int, payload: bytes, timeout: float = 3.0) -> bytes:
    socket = await asyncudp.create_socket(remote_addr=(host, port))
    try:
        socket.sendto(payload)
        try:
            data, addr = await asyncio.wait_for(socket.recvfrom(), timeout=timeout)
        except asyncio.IncompleteReadError as err:
            return err.partial
        socket.close()

        # Ensure that the received data source come from the same IP address
        if len(addr) >= 2 and addr[0] == host and addr[1] == port:
            return data
        else:
            return b''
    finally:
        socket.close()
    

async def async_send_power(host: str, on: bool, led_control_port: int = 5577, timeout: float = 3.0) -> None:
    await _rwtcp(host, led_control_port, power_frame(on), 0, timeout)


async def async_send_rgb(host: str, r: int, g: int, b: int, led_control_port: int = 5577, timeout: float = 3.0) -> None:
    await _rwtcp(host, led_control_port, rgb_frame(r, g, b), 0, timeout)


async def async_send_cct(host: str, ww: int, cw: int, led_control_port: int = 5577, timeout: float = 3.0) -> None:
    await _rwtcp(host, led_control_port, cct_frame(ww, cw), 0, timeout)


async def async_send_brightness(host: str, level: int, led_control_port: int = 5577, timeout: float = 3.0) -> None:
    await _rwtcp(host, led_control_port, brightness_frame(level), 0, timeout)


async def async_device_id(host: str, smart_control_port: int = 48899, timeout: float = 3.0) -> BulbDeviceID | None:
    device_id = parse_device_id(await _rwudp(host, smart_control_port, b'HF-A11ASSISTHREAD\r\n'))
    if device_id is None:
        return None

    device_id.firmware_version = parse_device_firmware_version(await _rwudp(host, smart_control_port, b'AT+LVER\r\n'))

    resp_cloud_data = parse_device_cloud_api_endpoint(await _rwudp(host, smart_control_port, b'AT+SOCKB\r\n'))
    if resp_cloud_data is not None:
        device_id.cloud_api_protocol, device_id.cloud_api_port, device_id.cloud_api_endpoint = resp_cloud_data

    device_id.freeze()
    return device_id


async def async_query_state(host: str, led_control_port: int = 5577, timeout: float = 3.0) -> BulbState | None:
    resp = await _rwtcp(host, led_control_port, query_frame(), 14, timeout)
    return parse_state(resp)
