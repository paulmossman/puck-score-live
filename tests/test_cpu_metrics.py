import os
import subprocess
import sys
import time
import unittest
from unittest import mock

from src import cpu_metrics


def busy_for(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pass


class CpuSamplerTests(unittest.TestCase):
    def test_a_process_is_measured_from_its_second_sample(self):
        sampler = cpu_metrics.CpuSampler()
        self.assertIsNone(sampler.sample({'app': os.getpid()})['app'])
        busy_for(0.2)
        cpu = sampler.sample({'app': os.getpid()})['app']
        self.assertGreater(cpu, 20)

    def test_no_process_or_one_that_has_ended(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait()
        sampler = cpu_metrics.CpuSampler()
        for _ in range(2):
            result = sampler.sample({'none': None, 'ended': child.pid})
            self.assertIsNone(result['none'])
            self.assertIsNone(result['ended'])

    def test_the_busiest_other_processes_are_named(self):
        child = subprocess.Popen([sys.executable, '-c', 'while True: pass'])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        sampler = cpu_metrics.CpuSampler(others=50)
        sampler.sample({'app': os.getpid()})
        time.sleep(0.5)
        others = sampler.sample({'app': os.getpid()})['others']
        self.assertRegex(others, r'[Pp]ython[^,]* \d+%')

    def test_the_apps_own_processes_are_not_among_the_others(self):
        own = mock.Mock(pid=os.getpid(), info={'name': 'app'})
        other = mock.Mock(pid=1, info={'name': 'firefox'})
        other.cpu_percent.return_value = 35.0
        sampler = cpu_metrics.CpuSampler()
        with mock.patch.object(cpu_metrics.psutil, 'process_iter', return_value=[own, other]):
            result = sampler.sample({'app': os.getpid()})
        self.assertEqual(result['others'], 'firefox 35%')
        own.cpu_percent.assert_not_called()


class SystemLoadTests(unittest.TestCase):
    def test_load_and_cpu(self):
        load, cpu = cpu_metrics.system_load()
        if os.name != 'nt':
            self.assertGreaterEqual(load, 0)
        self.assertGreaterEqual(cpu, 0)



class BatteryTests(unittest.TestCase):
    def reading(self, percent, plugged):
        return mock.Mock(percent=percent, power_plugged=plugged, secsleft=0)

    def test_charge_and_plugged_in(self):
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', return_value=self.reading(54, True)):
            self.assertEqual(cpu_metrics.battery(), (54, True))
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', return_value=self.reading(83.5, False)):
            self.assertEqual(cpu_metrics.battery(), (83.5, False))

    def test_plugged_in_unknown(self):
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', return_value=self.reading(70, None)):
            self.assertEqual(cpu_metrics.battery(), (70, None))

    def test_no_battery(self):
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', return_value=None):
            self.assertEqual(cpu_metrics.battery(), (None, None))

    def test_not_supported_here(self):
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', side_effect=NotImplementedError):
            self.assertEqual(cpu_metrics.battery(), (None, None))
        with mock.patch.object(cpu_metrics.psutil, 'sensors_battery', side_effect=AttributeError, create=True):
            self.assertEqual(cpu_metrics.battery(), (None, None))



if __name__ == '__main__':
    unittest.main()
