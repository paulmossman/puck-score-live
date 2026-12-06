"""CPU use of the app's own processes and the busiest others, the battery
and (macOS only) the thermal pressure, sampled every few seconds while the
app runs, so a stream that falls behind can be traced to what was busy (or
charging, or hot) at the time.

CPU percentages are of one core, as top and Activity Monitor show them: a
process using two cores is 200%.
"""

import bisect
import ctypes
import ctypes.util
import os
import sys

import psutil


class CpuSampler(object):
    """Each sample() is the CPU use since the previous sample(). psutil needs
    a process's previous reading to work out its CPU use, so the first sample
    of each process is None, and the Process objects are kept between samples.
    """

    def __init__(self, others=3):
        self.others = others
        self._processes = {}

    def _process(self, pid):
        process = self._processes.get(pid)
        if process is None:
            process = self._processes[pid] = psutil.Process(pid)
            process.cpu_percent(None)
            return process, True
        return process, False

    def _cpu_percent(self, pid):
        if not pid:
            return None
        try:
            process, new = self._process(pid)
            return None if new else process.cpu_percent(None)
        except psutil.Error:
            self._processes.pop(pid, None)
            return None

    def sample(self, roles):
        """roles: {name: pid or None}, the app's own processes. Returns
        {name: CPU %} for them, and 'others': the busiest other processes,
        as "name 35%, name 20%"."""
        result = {name: self._cpu_percent(pid) for name, pid in roles.items()}
        own = {pid for pid in roles.values() if pid}
        busy = []
        seen = set()
        for process in psutil.process_iter(['name']):
            seen.add(process.pid)
            if process.pid in own:
                continue
            try:
                # process_iter() keeps its Process objects between calls, so
                # this is the CPU use since the previous sample.
                cpu = process.cpu_percent(None)
            except psutil.Error:
                continue
            if cpu >= 1.0:
                busy.append((cpu, process.info.get('name') or str(process.pid)))
        busy.sort(reverse=True)
        result['others'] = ', '.join('%s %d%%' % (name, round(cpu)) for cpu, name in busy[:self.others])
        for pid in [pid for pid in self._processes if pid not in seen]:
            del self._processes[pid]
        return result


def system_load():
    """(1-minute load average, whole-machine CPU % of all cores since the
    previous call). Load is the number of processes running or waiting to run:
    above the number of cores (os.cpu_count()), work is queueing."""
    try:
        load = os.getloadavg()[0]
    except (AttributeError, OSError):
        load = None    # Windows
    return load, psutil.cpu_percent(None)


def battery():
    """(charge %, plugged in) from psutil, on macOS, Windows and Linux; (None,
    None) without a battery or where psutil can't read it. Charging heats a
    laptop, so it's worth knowing whether it was plugged in. Plugged in
    doesn't always mean charging: a low-power supply may not cover the load,
    and then the charge still falls."""
    try:
        info = psutil.sensors_battery()
    except Exception:
        info = None
    if info is None:
        return None, None
    plugged = None if info.power_plugged is None else bool(info.power_plugged)
    return info.percent, plugged


def relay_rates(relay_rows, window):
    """The relay's rate for each relay sample: seconds of video it sent per
    second over the window seconds before it. 1.00 keeps up; below 1.00 the
    stream is falling behind; above, it's catching up a backlog. (FFmpeg's
    own speed= is the average since the relay started, so after a while it
    hardly moves.)

    relay_rows: (timestamp, out_time in seconds), sorted by time and from one
    relay session. Returns [value or None], one per row: None until the rows
    cover half the window, or without an out_time.
    """
    times = [row[0] for row in relay_rows]
    result = []
    for timestamp, out_time in relay_rows:
        value = None
        start = relay_rows[bisect.bisect_left(times, timestamp - window)]
        if out_time is not None and start[1] is not None and timestamp - start[0] >= window / 2.0:
            value = (out_time - start[1]) / (timestamp - start[0])
        result.append(value)
    return result


# macOS's thermal pressure levels (OSThermalPressureLevel), in order.
THERMAL_PRESSURE_LEVELS = ('nominal', 'moderate', 'heavy', 'trapping', 'sleeping')
_thermal_notify = {}


def thermal_pressure():
    """macOS's thermal pressure level: 0 nominal, 1 moderate, 2 heavy, 3
    trapping, 4 sleeping. It's what powermetrics reports as "Current pressure
    level", read without sudo from the notification macOS posts when it
    changes. None on other systems, or if it can't be read. Costs nothing: it
    reads a value macOS keeps.

    It's a coarse, slow warning, not the CPU's speed: on an M2 Air on Dec 5 it
    said heavy both with the performance cores held at 1.4 GHz (fast-charging)
    and at 2.9 GHz (unplugged a few minutes later), and stayed heavy long
    after."""
    if sys.platform != 'darwin':
        return None
    try:
        if 'token' not in _thermal_notify:
            library = ctypes.CDLL(ctypes.util.find_library('System'))
            token = ctypes.c_int()
            if library.notify_register_check(b'com.apple.system.thermalpressurelevel', ctypes.byref(token)) != 0:
                return None
            _thermal_notify.update(library=library, token=token)
        level = ctypes.c_uint64()
        if _thermal_notify['library'].notify_get_state(_thermal_notify['token'], ctypes.byref(level)) != 0:
            return None
        return int(level.value)
    except Exception:
        return None


def cpu_per_video_second(cpu_rows, relay_rows, interval, max_gap=5.0):
    """The main (overlay) FFmpeg's CPU % per second of video it produced, for
    each CPU sample: its CPU % over the interval before the sample, divided by
    the progress (seconds of video per second) over the same interval, of the
    relay or of the overlay FFmpeg itself.
    The same video costing more CPU time means slower cores: heat, or other
    load pushing FFmpeg onto the efficiency cores.

    cpu_rows: (timestamp, overlay CPU %), relay_rows: (timestamp, relay
    out_time in seconds), both sorted by time and from one session. Returns
    [(timestamp, value or None)]. None where there's no CPU reading, the
    progress doesn't cover the whole interval (no progress row within max_gap
    seconds of either end), or it has nearly stopped (then the network, not
    the CPU, is likely the cause).
    """
    times = [row[0] for row in relay_rows]

    def out_time_at(t):
        index = bisect.bisect_right(times, t) - 1
        if index < 0 or relay_rows[index][1] is None:
            return None, None
        return relay_rows[index]

    result = []
    for timestamp, cpu in cpu_rows:
        value = None
        start_time, start_out = out_time_at(timestamp - interval)
        end_time, end_out = out_time_at(timestamp)
        if (cpu is not None and start_time is not None and end_time is not None and end_time > start_time
                and timestamp - end_time <= max_gap and timestamp - interval - start_time <= max_gap):
            rate = (end_out - start_out) / (end_time - start_time)
            if rate >= 0.1:
                value = cpu / rate
        result.append((timestamp, value))
    return result


def cpu_per_video_second_by_source(cpu_rows, sources, interval):
    """cpu_per_video_second from the first source that covers each CPU sample.
    sources: [(name, [rows of one session, ...])], in order of preference;
    e.g. the relay (what YouTube receives) before the overlay FFmpeg's own
    progress (known before going live). Returns [(timestamp, value or None,
    source name or None)], one per CPU sample."""
    found = {}
    for name, sessions in sources:
        for rows in sessions:
            for timestamp, value in cpu_per_video_second(cpu_rows, rows, interval):
                if value is not None and timestamp not in found:
                    found[timestamp] = (value, name)
    return [(timestamp,) + found.get(timestamp, (None, None)) for timestamp, _ in cpu_rows]
