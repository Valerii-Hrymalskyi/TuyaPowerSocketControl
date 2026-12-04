"""
tuya.py - control Tuya Wi-Fi smart sockets over the LAN, without the cloud at run time.

Run it through tuya.cmd at the repository root: that uses the project's own Python
(Utils/Bin/Windows/Python3, installed by Utils/Bin/Windows/install.cmd).

    tuya.cmd scan                          Tuya devices answering on the LAN
    tuya.cmd getkeys                       local keys through the Smart Life app's QR login -> devices.json
    tuya.cmd list                          the devices of devices.json
    tuya.cmd status  <dev>                 switch, measurements and every data point, decoded
    tuya.cmd on|off|toggle <dev>           switch the relay
    tuya.cmd power   <dev>                 switch, voltage, current, power, energy counter
    tuya.cmd get     <dev> <field>         one value, bare, for scripts (power_w, voltage_v, switch, add_ele, 19...)
    tuya.cmd set     <dev> <dp|code> <value>
    tuya.cmd raw     <dev>                 the data points as the device sends them
    tuya.cmd monitor <dev>                 poll every --interval s, integrate energy, optionally into --csv

<dev> is a device's name or alias in devices.json, its id, or its IP address.
Output is JSON on stdout: indented, Unicode in a console, ASCII-escaped when redirected (so any code page reads it).
A failure prints {"ok": false, "error": ...} and exits 1 (device, network) or 2 (usage, configuration).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import ipaddress
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "devices.json"

EXIT_OK, EXIT_DEVICE, EXIT_USAGE = 0, 1, 2

# tinytuya's error codes after which the device may simply have another IP address now.
NETWORK_ERRORS = {"901", "902", "905"}
ERR_KEY_OR_VERSION = "914"
VERSIONS = ("3.1", "3.2", "3.3", "3.4", "3.5")

# Tuya's Smart Life QR login, as Home Assistant's own Tuya integration does it (tuya-device-sharing-sdk): the public
# client id and schema of that integration. In the app the login shows up as Home Assistant's; getkeys ends it again.
TUYA_CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
TUYA_SCHEMA = "haauthorize"
TUYA_QR_FORMAT = "tuyaSmart--qrLogin?token={}"


class CliError(Exception):
    def __init__(self, message: str, code: int = EXIT_DEVICE, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


# --- Data points ------------------------------------------------------------------------------------------------

def _dp(code: str, type_: str, unit: str | None = None, scale: int | None = None) -> dict:
    d = {"code": code, "type": type_}
    if unit:
        d["unit"] = unit
    if scale is not None:
        d["scale"] = scale
    return d


# Tuya's standard "cz" (socket) data points with metering. Used when devices.json has no "mapping" of the device's
# own (getkeys stores the one the cloud gives). value = raw / 10**scale.
DEFAULT_MAPPING = {
    "1": _dp("switch_1", "Boolean"),
    "9": _dp("countdown_1", "Integer", "s", 0),
    "17": _dp("add_ele", "Integer", "kWh", 3),
    "18": _dp("cur_current", "Integer", "mA", 0),
    "19": _dp("cur_power", "Integer", "W", 1),
    "20": _dp("cur_voltage", "Integer", "V", 1),
    "21": _dp("test_bit", "Integer"),
    "22": _dp("voltage_coe", "Integer"),
    "23": _dp("electric_coe", "Integer"),
    "24": _dp("power_coe", "Integer"),
    "25": _dp("electricity_coe", "Integer"),
    "26": _dp("fault", "Bitmap"),
    "38": _dp("relay_status", "Enum"),
    "39": _dp("overcharge_switch", "Boolean"),
    "40": _dp("light_mode", "Enum"),
    "41": _dp("child_lock", "Boolean"),
    "42": _dp("cycle_time", "String"),
    "43": _dp("random_time", "String"),
    "44": _dp("switch_inching", "String"),
}

# Older firmware (protocol 3.1 era) reports the measurements on data points 4, 5 and 6.
LEGACY_MAPPING = {
    "1": _dp("switch_1", "Boolean"),
    "2": _dp("countdown_1", "Integer", "s", 0),
    "4": _dp("cur_current", "Integer", "mA", 0),
    "5": _dp("cur_power", "Integer", "W", 1),
    "6": _dp("cur_voltage", "Integer", "V", 1),
}

# The measurements in the output: key, data point code, the unit the key is in, the code's usual unit.
METRICS = [
    ("power_w", "cur_power", "W", "W"),
    ("voltage_v", "cur_voltage", "V", "V"),
    ("current_a", "cur_current", "A", "mA"),
    ("energy_added_kwh", "add_ele", "kWh", "kWh"),
]
# By the unit's normalised spelling (unit_key): the cloud writes kWh as "kwh", "kW·h" or "KWH" depending on the model.
UNIT_FACTORS = {
    "W": {"w": 1, "kw": 1000, "mw": 0.001},
    "V": {"v": 1, "mv": 0.001},
    "A": {"a": 1, "ma": 0.001},
    "kWh": {"kwh": 1, "wh": 0.001},
}


def unit_key(unit: str) -> str:
    return "".join(ch for ch in unit.lower() if ch.isalnum())


def mapping_for(entry: dict, dps: dict | None = None) -> dict:
    mapping = entry.get("mapping")
    if mapping:
        # tinytuya wizard's devices.json keeps unit and scale under "values"; getkeys keeps them flat.
        out = {}
        for dp, info in mapping.items():
            info = dict(info or {})
            values = info.get("values")
            if isinstance(values, dict):
                for k in ("unit", "scale"):
                    if k in values and k not in info:
                        info[k] = values[k]
            out[str(dp)] = info
        return out
    if dps is not None and not any(k in dps for k in ("18", "19", "20")) and any(k in dps for k in ("4", "5", "6")):
        return LEGACY_MAPPING
    return DEFAULT_MAPPING


def scaled(value, info: dict):
    scale = info.get("scale") or 0
    if scale and isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(value / 10 ** scale, scale)
    return value


def decode(dps: dict, mapping: dict) -> dict:
    out = {}
    for dp in sorted(dps, key=lambda k: (len(k), k)):
        info = mapping.get(dp)
        name = info.get("code") if info else None
        out[name or f"dp_{dp}"] = scaled(dps[dp], info) if info else dps[dp]
    return out


def dp_by_code(mapping: dict, code: str) -> str | None:
    for dp, info in mapping.items():
        if info.get("code") == code:
            return dp
    return None


def switch_dp(mapping: dict, n: int = 1) -> str:
    return dp_by_code(mapping, f"switch_{n}") or (dp_by_code(mapping, "switch") if n == 1 else None) or str(n)


def metrics(dps: dict, mapping: dict, n: int = 1) -> dict:
    out = {}
    sw = switch_dp(mapping, n)
    if sw in dps:
        out["switch"] = bool(dps[sw])
    for key, code, unit, usual in METRICS:
        dp = dp_by_code(mapping, code)
        if dp is None or dp not in dps:
            continue
        info = mapping[dp]
        value = scaled(dps[dp], info)
        factor = UNIT_FACTORS[unit].get(unit_key(info.get("unit") or usual))
        if factor is None or not isinstance(value, (int, float)) or isinstance(value, bool):
            out[key] = value
            out[f"{key}_unit"] = info.get("unit")
        else:
            out[key] = round(value * factor, 6)
    return out


# --- devices.json -----------------------------------------------------------------------------------------------

def load_config(path: Path) -> dict:
    if not path.exists():
        return {"devices": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise CliError(f"cannot read {path}: {e}", EXIT_USAGE)
    if isinstance(data, list):  # tinytuya wizard's own devices.json is a bare list of the same kind of entries
        data = {"devices": data}
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        raise CliError(f"{path}: expected {{\"devices\": [...]}}", EXIT_USAGE)
    return data


def save_config(path: Path, cfg: dict) -> None:
    text = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def aliases(entry: dict) -> list[str]:
    a = entry.get("alias") or []
    return [a] if isinstance(a, str) else list(a)


def is_ip(text: str | None) -> bool:
    try:
        ipaddress.IPv4Address(text or "")
        return True
    except ValueError:
        return False


def public(entry: dict) -> dict:
    """What the output says about a device: never its key."""
    out = {"name": entry.get("name"), "id": entry.get("id"), "ip": entry.get("ip")}
    if aliases(entry):
        out["alias"] = entry.get("alias")
    return out


# --- Talking to a device ----------------------------------------------------------------------------------------

def use_scanner(ctx: "Context"):
    """tinytuya's scanner, made to read our devices.json and to write no snapshot.json into the current folder."""
    from tinytuya import scanner
    scanner.DEVICEFILE = str(ctx.config_path)
    scanner.SNAPSHOTFILE = os.devnull
    return scanner


def tuya_error(result) -> tuple[str, str] | None:
    if isinstance(result, dict) and "Err" in result:
        return str(result["Err"]), str(result.get("Error") or "error")
    return None


class Context:
    def __init__(self, args):
        self.args = args
        self.config_path = Path(args.config).resolve()
        self.cfg = load_config(self.config_path)
        self.notes: list[str] = []

    @property
    def devices(self) -> list[dict]:
        return self.cfg["devices"]

    def save(self) -> None:
        save_config(self.config_path, self.cfg)

    def resolve(self, query: str | None) -> "Link":
        a = self.args
        stored = None
        if query:
            q = query.casefold()
            found = [e for e in self.devices
                     if q in {(e.get("name") or "").casefold(), (e.get("id") or "").casefold(), (e.get("ip") or "")}
                     | {x.casefold() for x in aliases(e)}]
            if len(found) > 1:
                raise CliError(f"'{query}' matches {len(found)} devices: "
                               + ", ".join(f"{e.get('name')} ({e.get('id')})" for e in found), EXIT_USAGE)
            stored = found[0] if found else None
        if stored is not None and a.id and a.id.casefold() != (stored.get("id") or "").casefold():
            stored = None  # another device than the entry: what is learnt about it must not land in that entry
        if stored is None and not a.key:
            hint = " - run: tuya.cmd getkeys" if not self.devices else " (tuya.cmd list shows them)"
            raise CliError(f"no device '{query}' in {self.config_path}{hint}", EXIT_USAGE)
        entry = dict(stored) if stored else {
            "name": query,
            "id": a.id or (None if is_ip(query) else query),
            "ip": a.ip or (query if is_ip(query) else None),
        }
        for field, value in (("ip", a.ip), ("key", a.key), ("version", a.version), ("id", a.id)):
            if value:
                entry[field] = value
        if not entry.get("key"):
            raise CliError(f"no local key for '{entry.get('name')}' in {self.config_path} - run: tuya.cmd getkeys",
                           EXIT_USAGE)
        version = entry.get("version")
        if version not in (None, "") and str(version) not in VERSIONS:
            raise CliError(f"'{entry.get('name')}': protocol version {version!r} is not one of "
                           + ", ".join(VERSIONS), EXIT_USAGE)
        return Link(self, entry, stored)


class Link:
    """One device: its entry (devices.json and the command line) and the tinytuya connection to it."""

    def __init__(self, ctx: Context, entry: dict, stored: dict | None, persist: bool = False):
        self.ctx = ctx
        self.entry = entry
        self.stored = stored
        self.persist = persist
        self.dev = None
        self.mapping = mapping_for(entry)
        self.cache: dict = {}  # a persistent link's data points: every message merged in, newest last

    def close(self) -> None:
        if self.dev is not None:
            try:
                self.dev.close()
            except Exception:
                pass
            self.dev = None

    def _device(self):
        if self.dev is None:
            import tinytuya
            e = self.entry
            # persist: one TCP session (and one 3.4/3.5 key negotiation) for all the requests of a call; call()
            # closes it afterwards unless the link itself is persistent (monitor).
            d = tinytuya.OutletDevice(e["id"], e["ip"], e["key"], version=float(e.get("version") or 3.3),
                                      connection_timeout=self.ctx.args.timeout, persist=True,
                                      connection_retry_limit=self.ctx.args.retries, connection_retry_delay=1)
            self.dev = d
        return self.dev

    def _rediscover(self, reason: str) -> bool:
        """Looks for the device's id on the LAN; True when it answers from another address than the one known."""
        if self.ctx.args.no_discover or not self.entry.get("id"):
            return False
        found = use_scanner(self.ctx).devices(verbose=False, poll=False, byID=True, wantids=(self.entry["id"],),
                                              scantime=self.ctx.args.scantime).get(self.entry["id"])
        if not found or not found.get("ip") or found["ip"] == self.entry.get("ip"):
            return False
        old = self.entry.get("ip")
        self.entry["ip"] = found["ip"]
        if found.get("version"):
            self.entry["version"] = str(found["version"])
        self.ctx.notes.append(f"{self.entry.get('name')}: {reason} at {old}; found at {found['ip']}"
                              + (" - devices.json updated" if self.stored is not None else ""))
        if self.stored is not None:
            self.stored["ip"] = self.entry["ip"]
            self.stored["version"] = self.entry["version"]
            self.ctx.save()
        self.close()
        return True

    def call(self, op, allow_none: bool = False):
        if not self.entry.get("id"):
            raise CliError("the device id is unknown: give --id, or add the device with getkeys", EXIT_USAGE)
        if not self.entry.get("ip") and not self._rediscover("no IP address known"):
            raise CliError(f"{self.entry.get('name')} not found on the LAN (no UDP broadcast from its id)")
        result = op(self._device())
        err = tuya_error(result) or (None if result is not None or allow_none else ("902", "no answer"))
        if err and err[0] in NETWORK_ERRORS and self._rediscover(err[1]):
            result = op(self._device())
            err = tuya_error(result) or (None if result is not None or allow_none else ("902", "no answer"))
        if err:
            if not self.persist:
                self.close()
            message = f"{err[1]} (tinytuya {err[0]}) - {self.entry.get('name')} at {self.entry.get('ip')}"
            if err[0] == ERR_KEY_OR_VERSION:
                message += ("; the local key changes each time the socket is paired again in the app: "
                            "run tuya.cmd getkeys")
            raise CliError(message, EXIT_DEVICE, tuya_error=int(err[0]) if err[0].isdigit() else err[0])
        if not self.persist:
            self.close()
        return result

    @staticmethod
    def _collect(d, seconds: float, until_ack: int | None = None) -> dict:
        """The data points of every message the open socket brings within `seconds`, merged in order.
        tinytuya's status() takes the first message that arrives as its answer, so anything the socket may still
        bring (the answer to UPDATEDPS, a push of the device's own) is read here instead.

        until_ack: a command whose empty acknowledgement ends the wait. To UPDATEDPS a socket answers with a push
        of the data points whose values changed - only those, none when nothing did - and then that ACK
        (seen on a 3.5 cz plug, 2026-12-04); a short grace period after it catches a push that comes late."""
        merged: dict = {}
        if seconds <= 0 or not getattr(d, "socket", None):
            return merged
        saved = d.connection_timeout
        end = time.monotonic() + seconds
        try:
            while (left := end - time.monotonic()) > 0.01:
                # Short slices: after an empty ACK tinytuya's receive() reads on until the socket times out.
                d.set_socketTimeout(min(left, 0.2))
                msg = d.receive()  # None on a timeout or an empty ACK
                if tuya_error(msg):
                    break
                dps = msg.get("dps") if isinstance(msg, dict) else None
                if isinstance(dps, dict):
                    merged.update({str(k): v for k, v in dps.items()})
                if until_ack is not None and any(getattr(m, "cmd", None) == until_ack
                                                 for m in (getattr(d, "raw_recv", None) or [])):
                    end = min(end, time.monotonic() + 0.1)
                    until_ack = None
        finally:
            d.set_socketTimeout(saved)
        return merged

    def read(self, refresh: bool | None = None) -> dict:
        state: dict = {}

        def op(d):
            state.clear()
            if self.persist:  # monitor: what the device pushed since the last read comes first, it is older
                state.update(self._collect(d, 0.05))
            r = d.status()
            dps = r.get("dps") if isinstance(r, dict) else None
            if not isinstance(dps, dict):
                return r
            state.update({str(k): v for k, v in dps.items()})
            if (self.ctx.args.refresh if refresh is None else refresh):
                # Asks the socket to measure again now instead of returning the values it last reported; its
                # answer (when it gives one) comes as a message of its own, after the status.
                import tinytuya
                self.mapping = mapping_for(self.entry, state)
                d.updatedps([int(x) for x in self.refresh_dps()], nowait=True)
                state.update(self._collect(d, self.ctx.args.refresh_wait, until_ack=tinytuya.UPDATEDPS))
            return r

        result = self.call(op)
        if not state:
            raise CliError(f"unexpected answer from {self.entry.get('name')}: {result!r}")
        if self.persist:
            self.cache.update(state)
            state = dict(self.cache)
        self.mapping = mapping_for(self.entry, state)
        return state

    def refresh_dps(self) -> list[str]:
        dps = [dp for code in ("cur_current", "cur_power", "cur_voltage")
               if (dp := dp_by_code(self.mapping, code)) and dp.isdigit()]
        return dps or ["18", "19", "20"]

    def refresh_dps(self) -> list[int]:
        dps = [int(dp) for code in ("cur_current", "cur_power", "cur_voltage")
               if (dp := dp_by_code(self.mapping, code)) and dp.isdigit()]
        return dps or [18, 19, 20]

    def set(self, dps: dict) -> dict:
        result = self.call(lambda d: d.set_multiple_values(dps), allow_none=True)
        answered = result.get("dps") if isinstance(result, dict) else None
        return {str(k): v for k, v in answered.items()} if isinstance(answered, dict) else {}


# --- Output -----------------------------------------------------------------------------------------------------

def emit(obj, compact: bool = False) -> None:
    tty = sys.stdout.isatty()
    text = json.dumps(obj, ensure_ascii=not tty, indent=None if compact else 2)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def result(ctx: Context, link: Link | None = None, **fields) -> dict:
    out = {"ok": True}
    if link is not None:
        out["device"] = public(link.entry)
    out.update(fields)
    if ctx.notes:
        out["notes"] = ctx.notes
    return out


def parse_value(text: str, info: dict | None):
    low = text.strip().lower()
    if low in ("on", "true"):
        value = True
    elif low in ("off", "false"):
        value = False
    else:
        try:
            value = json.loads(text)
        except ValueError:
            value = text
    if info and info.get("type") == "Boolean" and isinstance(value, int):
        value = bool(value)
    return value


# --- Commands ---------------------------------------------------------------------------------------------------

def cmd_list(ctx: Context):
    out = []
    for e in ctx.devices:
        d = public(e)
        d.update({k: e.get(k) for k in ("version", "category", "product_name") if e.get(k)})
        d["has_key"] = bool(e.get("key"))
        out.append(d)
    return result(ctx, config=str(ctx.config_path), devices=out)


def cmd_scan(ctx: Context):
    found = use_scanner(ctx).devices(verbose=False, poll=False, byID=True, scantime=ctx.args.scantime)
    known = {e.get("id"): e for e in ctx.devices}
    out = []
    for dev_id, info in found.items():
        e = known.get(dev_id, {})
        out.append({
            "ip": info.get("ip"), "id": dev_id, "version": str(info.get("version") or ""),
            "product_key": info.get("productKey"), "name": e.get("name"), "has_key": bool(e.get("key")),
        })
        if e and info.get("ip") and e.get("ip") != info["ip"]:
            ctx.notes.append(f"{e.get('name')}: devices.json has {e.get('ip')}, it answers from {info['ip']} - updated")
            e["ip"] = info["ip"]
            e["version"] = str(info.get("version") or e.get("version") or "")
    if ctx.notes:
        ctx.save()
    out.sort(key=lambda d: tuple(int(x) for x in d["ip"].split(".")) if is_ip(d["ip"]) else (999,))
    return result(ctx, devices=out)


def cmd_status(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    dps = link.read()
    return result(ctx, link, **metrics(dps, link.mapping, ctx.args.switch), dps=decode(dps, link.mapping))


def cmd_power(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    dps = link.read()
    return result(ctx, link, **metrics(dps, link.mapping, ctx.args.switch))


def cmd_raw(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    return result(ctx, link, dps=link.read())


def cmd_switch(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    n = ctx.args.switch
    if ctx.args.command == "toggle":
        dps = link.read(refresh=False)  # the relay only: no need for fresh measurements
        dp = switch_dp(link.mapping, n)
        if dp not in dps:
            raise CliError(f"no switch data point {dp} in the device's status", EXIT_USAGE)
        target = not bool(dps[dp])
    else:
        target = ctx.args.command == "on"
    dp = switch_dp(link.mapping, n)
    answered = link.set({dp: target})
    state = answered.get(dp)
    if state is None:  # the device stays silent when nothing changed: ask it
        state = link.read(refresh=False).get(dp)
    if state is None or bool(state) != target:
        raise CliError(f"the switch did not change: it reports {state!r}", EXIT_DEVICE, switch=state)
    return result(ctx, link, switch=bool(state))


def cmd_set(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    what = ctx.args.dp
    dp = what if what.isdigit() else dp_by_code(link.mapping, what)
    if dp is None:
        raise CliError(f"unknown data point '{what}': give its number, or one of "
                       + ", ".join(i.get("code") for i in link.mapping.values() if i.get("code")), EXIT_USAGE)
    value = parse_value(ctx.args.value, link.mapping.get(dp))
    answered = link.set({dp: value})
    return result(ctx, link, dp=dp, code=(link.mapping.get(dp) or {}).get("code"), sent=value,
                  answered=decode(answered, link.mapping) if answered else None)


def cmd_get(ctx: Context):
    link = ctx.resolve(ctx.args.device)
    dps = link.read()
    field = ctx.args.field
    values = metrics(dps, link.mapping, ctx.args.switch)
    values.update(decode(dps, link.mapping))
    if field in dps:
        value = scaled(dps[field], link.mapping.get(field) or {})
    elif field in values:
        value = values[field]
    else:
        raise CliError(f"no field '{field}'; there are: " + ", ".join(values), EXIT_USAGE)
    for note in ctx.notes:
        print(note, file=sys.stderr)
    # A JSON literal (true, 12.5, null, [...]) - but text as it is, without quotes, for "for /f" and the like.
    print(value if isinstance(value, str) else json.dumps(value, ensure_ascii=not sys.stdout.isatty()))
    return None


def cmd_monitor(ctx: Context):
    a = ctx.args
    base = ctx.resolve(a.device)
    link = Link(ctx, base.entry, base.stored, persist=True)
    writer = None
    csv_file = None
    if a.csv:
        path = Path(a.csv)
        try:
            new = not path.exists() or path.stat().st_size == 0
            csv_file = open(path, "a", encoding="utf-8", newline="")
        except OSError as e:
            raise CliError(f"cannot write {path}: {e}", EXIT_USAGE)
        writer = csv.writer(csv_file)
        if new:
            writer.writerow(["time", "switch", "power_w", "voltage_v", "current_a", "energy_wh"])
    ascii_only = not sys.stdout.isatty()
    energy_wh = 0.0
    first_t = prev_t = prev_p = None
    attempts = samples = errors = failed_in_row = 0
    started = time.monotonic()
    try:
        # --count bounds the attempts, failed ones included: a socket that stays away still ends the run.
        while not a.count or attempts < a.count:
            attempts += 1
            t0 = time.monotonic()
            now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                m = metrics(link.read(), link.mapping, a.switch)
            except CliError as e:
                errors += 1
                failed_in_row += 1
                link.close()
                print(json.dumps({"time": now, "ok": False, "error": str(e)}, ensure_ascii=ascii_only), flush=True)
                if a.max_errors and failed_in_row >= a.max_errors:
                    raise CliError(f"{failed_in_row} failed reads in a row - stopped", EXIT_DEVICE,
                                   samples=samples, energy_wh=round(energy_wh, 4))
            else:
                failed_in_row = 0
                p = m.get("power_w")
                if isinstance(p, (int, float)) and not isinstance(p, bool):
                    if prev_t is None:
                        first_t = t0
                    else:  # a gap of failed reads is bridged by the straight line between its two ends
                        energy_wh += (prev_p + p) / 2 * (t0 - prev_t) / 3600
                    prev_t, prev_p = t0, p
                samples += 1
                line = {"time": now, **{k: m.get(k) for k in ("switch", "power_w", "voltage_v", "current_a")},
                        "energy_wh": round(energy_wh, 4)}
                print(json.dumps(line, ensure_ascii=ascii_only), flush=True)
                if writer:
                    writer.writerow([line[k] for k in ("time", "switch", "power_w", "voltage_v", "current_a",
                                                       "energy_wh")])
                    csv_file.flush()
            if a.count and attempts >= a.count:
                break
            time.sleep(max(0.0, a.interval - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        pass
    finally:
        link.close()
        if csv_file:
            csv_file.close()
    if not samples:
        raise CliError(f"no successful read in {attempts} attempts", EXIT_DEVICE, errors=errors)
    hours = (prev_t - first_t) / 3600 if prev_t is not None else 0
    return result(ctx, link, samples=samples, errors=errors, duration_s=round(time.monotonic() - started, 1),
                  energy_wh=round(energy_wh, 4), avg_power_w=round(energy_wh / hours, 2) if hours > 0 else None)


def cmd_getkeys(ctx: Context):
    import qrcode
    import qrcode.image.svg
    from tuya_sharing import LoginControl, Manager
    a = ctx.args
    user_code = a.user_code
    if not user_code:
        sys.stderr.write("Smart Life -> Me -> Settings (gear) -> Account and Security -> User Code: ")
        sys.stderr.flush()
        user_code = input().strip()
    if not user_code:
        raise CliError("no User Code given", EXIT_USAGE)
    login = LoginControl()
    answer = login.qr_code(TUYA_CLIENT_ID, TUYA_SCHEMA, user_code)
    if not answer.get("success"):
        raise CliError(f"Tuya refused the QR login: {answer.get('msg') or answer}", EXIT_USAGE)
    token = answer["result"]["qrcode"]
    content = TUYA_QR_FORMAT.format(token)

    svg = Path(tempfile.gettempdir()) / "tuya-login-qr.svg"
    qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage).save(str(svg))
    qr = qrcode.QRCode(border=2)
    qr.add_data(content)
    qr.make(fit=True)
    err = sys.stderr
    print("\nScan this QR code with the Smart Life app (the scanner at the top right of the Home tab) and confirm "
          "the login:\n", file=err)
    qr.print_ascii(out=err, invert=True)
    print(f"\nThe same code as a picture: {svg}\nWaiting up to {a.wait} s...", file=err, flush=True)
    if a.open_qr:
        os.startfile(svg)  # noqa: S606 - the user asked for it

    deadline = time.monotonic() + a.wait
    while True:
        ok, info = login.login_result(token, TUYA_CLIENT_ID, user_code)
        if ok:
            break
        if time.monotonic() > deadline:
            raise CliError("the QR code was not confirmed in time - run getkeys again", EXIT_USAGE)
        time.sleep(2)
    try:
        svg.unlink()
    except OSError:
        pass

    token_info = {k: info.get(k) for k in ("t", "uid", "expire_time", "access_token", "refresh_token")}
    manager = Manager(TUYA_CLIENT_ID, user_code, info["terminal_id"], info["endpoint"], token_info)
    try:
        manager.update_device_cache()
        cloud = list(manager.device_map.values())
    finally:
        try:
            manager.unload()  # ends this login session again
        except Exception:
            pass
    print(f"The account has {len(cloud)} devices; looking for them on the LAN...", file=err, flush=True)

    lan = {}
    if not a.no_scan:
        lan = use_scanner(ctx).devices(verbose=False, poll=False, byID=True, scantime=a.scantime)

    known = {e.get("id"): e for e in ctx.devices}
    summary, skipped = [], []
    for dev in cloud:
        if getattr(dev, "sub", False) or not getattr(dev, "local_key", ""):
            skipped.append({"name": dev.name, "id": dev.id, "category": dev.category,
                            "why": "a sub-device of a gateway" if getattr(dev, "sub", False) else "no local key"})
            continue
        e = known.get(dev.id)
        if e is None:
            e = {"name": dev.name, "id": dev.id}
            ctx.devices.append(e)
            known[dev.id] = e
        e["name"] = dev.name
        e["key"] = dev.local_key
        e["category"] = dev.category
        e["product_id"] = dev.product_id
        e["product_name"] = dev.product_name
        found = lan.get(dev.id) or {}
        if found.get("ip"):
            e["ip"] = found["ip"]
        if found.get("version"):
            e["version"] = str(found["version"])
        e.setdefault("ip", None)
        mapping = cloud_mapping(dev)
        if mapping:
            e["mapping"] = mapping
        summary.append({**public(e), "version": e.get("version"), "category": dev.category,
                        "product_name": dev.product_name, "online": getattr(dev, "online", None),
                        "on_lan": bool(found)})
    ctx.save()
    return result(ctx, config=str(ctx.config_path), saved=summary, skipped=skipped)


def cloud_mapping(dev) -> dict:
    """data point -> code, type, unit, scale, from what the cloud says the device reports locally."""
    out = {}
    for dp, item in sorted((getattr(dev, "local_strategy", None) or {}).items(), key=lambda kv: int(kv[0])):
        item = item or {}
        conf = item.get("config_item") or {}
        desc = conf.get("valueDesc") or {}
        if isinstance(desc, str):
            try:
                desc = json.loads(desc)
            except ValueError:
                desc = {}
        info = {"code": item.get("status_code"), "type": conf.get("valueType")}
        for k in ("unit", "scale", "min", "max", "range"):
            if desc.get(k) not in (None, ""):
                info[k] = desc[k]
        out[str(dp)] = info
    return out


# --- Command line -----------------------------------------------------------------------------------------------

class JsonArgumentParser(argparse.ArgumentParser):
    """A wrong command line: the usage on stderr, the error as the usual JSON (main() prints it), exit code 2."""

    def error(self, message):
        self.print_usage(sys.stderr)
        raise CliError(f"{self.prog}: {message}", EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    common = JsonArgumentParser(add_help=False)
    g = common.add_argument_group("common options")
    g.add_argument("--config", default=str(DEFAULT_CONFIG), help="devices file (default: devices.json at the root)")
    g.add_argument("--ip", help="the device's IP address, instead of the one in devices.json")
    g.add_argument("--id", help="the device id, for a device not in devices.json")
    g.add_argument("--key", help="the local key, for a device not in devices.json")
    g.add_argument("--version", choices=VERSIONS, help="protocol version")
    g.add_argument("--timeout", type=float, default=5.0, help="seconds to wait for the device (default 5)")
    g.add_argument("--retries", type=int, default=2, help="connection attempts (default 2)")
    g.add_argument("--scantime", type=int, default=18, help="seconds of UDP discovery (default 18)")
    g.add_argument("--no-discover", action="store_true",
                   help="do not look for the device on the LAN when its IP address does not answer")
    g.add_argument("--switch", type=int, default=1, help="which outlet of a multi-outlet device (default 1)")
    g.add_argument("--no-refresh", dest="refresh", action="store_false",
                   help="read the values the socket last reported, without asking it to measure again")
    g.add_argument("--refresh-wait", type=float, default=1.5,
                   help="at most this many seconds for the fresh measurements (default 1.5; usually far less)")
    g.add_argument("--compact", action="store_true", help="JSON on one line")
    g.add_argument("--debug", action="store_true", help="tinytuya's debug log on stderr")

    # The options belong to each command (tuya.cmd status kitchen --compact): on the top parser too, a subcommand's
    # defaults would overwrite what was given before it.
    p = JsonArgumentParser(prog="tuya.cmd", description="Control Tuya smart sockets on the LAN. "
                                "Options go after the command: tuya.cmd <command> --help lists them.")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, help_, func, device=True):
        s = sub.add_parser(name, help=help_, description=help_, parents=[common])
        if device:
            s.add_argument("device", help="name or alias from devices.json, device id, or IP address")
        s.set_defaults(func=func)
        return s

    add("scan", "Tuya devices answering on the LAN (UDP discovery)", cmd_scan, device=False)
    add("list", "devices in devices.json", cmd_list, device=False)
    add("status", "switch, measurements and every data point", cmd_status)
    add("power", "switch, voltage, current, power, energy counter", cmd_power)
    add("raw", "data points as the device sends them", cmd_raw)
    add("on", "switch on", cmd_switch)
    add("off", "switch off", cmd_switch)
    add("toggle", "switch over", cmd_switch)
    s = add("get", "one value, bare", cmd_get)
    s.add_argument("field", help="switch, power_w, voltage_v, current_a, energy_added_kwh, a code or a dp number")
    s = add("set", "set a data point", cmd_set)
    s.add_argument("dp", help="data point number or code (countdown_1, relay_status, child_lock...)")
    s.add_argument("value", help="true/false/on/off, a number, or text; raw (unscaled) value")
    s = add("monitor", "poll, print a JSON line per sample and integrate energy", cmd_monitor)
    s.add_argument("--interval", type=float, default=5.0, help="seconds between samples (default 5)")
    s.add_argument("--count", type=int, default=0,
                   help="stop after this many reads, failed ones included (default: until Ctrl+C)")
    s.add_argument("--max-errors", type=int, default=0,
                   help="stop with an error after this many failed reads in a row (default: never)")
    s.add_argument("--csv", help="also append the samples to this CSV file")
    s = add("getkeys", "local keys via the Smart Life app's QR login, into devices.json", cmd_getkeys, device=False)
    s.add_argument("--user-code", help="Smart Life: Me -> Settings -> Account and Security -> User Code")
    s.add_argument("--wait", type=int, default=180, help="seconds to wait for the QR code to be confirmed")
    s.add_argument("--open-qr", action="store_true", help="also open the QR code picture")
    s.add_argument("--no-scan", action="store_true", help="do not look for the devices' IP addresses on the LAN")
    return p


def main(argv=None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except CliError as e:  # JsonArgumentParser: a wrong command line
        emit({"ok": False, "error": str(e)})
        return e.code
    if args.debug:
        import tinytuya
        tinytuya.set_debug(True, color=False)
    else:
        logging.getLogger("tinytuya").setLevel(logging.CRITICAL)
        logging.getLogger("tuya_sharing").setLevel(logging.CRITICAL)
    try:
        ctx = Context(args)
        out = args.func(ctx)
    except CliError as e:
        emit({"ok": False, "error": str(e), **e.extra}, args.compact)
        return e.code
    except KeyboardInterrupt:
        emit({"ok": False, "error": "interrupted"}, args.compact)
        return EXIT_DEVICE
    except Exception as e:  # the cloud's HTTP (requests, the SDK), the file system: still JSON, never a traceback
        if args.debug:
            raise
        emit({"ok": False, "error": f"{type(e).__name__}: {e}"}, args.compact)
        return EXIT_DEVICE
    if out is not None:
        emit(out, args.compact)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
