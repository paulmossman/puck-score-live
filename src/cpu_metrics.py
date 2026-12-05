"""CPU use of the app's own processes and the busiest others, and the
battery, sampled every few seconds while the app runs, so a stream that falls
behind can be traced to what was busy (or charging) at the time.

CPU percentages are of one core, as top and Activity Monitor show them: a
process using two cores is 200%.
"""

import os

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

