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



class CpuPerVideoSecondTests(unittest.TestCase):
    # Relay progress once a second: out_time advances `rate` seconds per second.
    def relay(self, start, end, rate, out_start=0.0):
        return [(float(t), out_start + (t - start) * rate) for t in range(start, end + 1)]

    def test_keeping_up_is_the_cpu_itself(self):
        result = cpu_metrics.cpu_per_video_second([(100.0, 200.0)], self.relay(80, 100, 1.0), 10)
        self.assertEqual(len(result), 1)
        self.assertAlmostEqual(result[0][1], 200.0)

    def test_falling_behind_costs_more_per_video_second(self):
        # Dec 4: about 200% of a core at 80% of real time.
        result = cpu_metrics.cpu_per_video_second([(100.0, 200.0)], self.relay(80, 100, 0.8), 10)
        self.assertAlmostEqual(result[0][1], 250.0)

    def test_none_until_the_relay_covers_the_whole_interval(self):
        relay = self.relay(95, 120, 1.0)
        result = cpu_metrics.cpu_per_video_second([(100.0, 200.0), (110.0, 200.0)], relay, 10)
        self.assertIsNone(result[0][1])
        self.assertAlmostEqual(result[1][1], 200.0)

    def test_none_without_a_cpu_reading_or_when_the_relay_has_stalled(self):
        relay = self.relay(80, 100, 1.0) + [(float(t), 20.0) for t in range(101, 121)]
        result = cpu_metrics.cpu_per_video_second([(100.0, None), (120.0, 200.0)], relay, 10)
        self.assertEqual([value for _, value in result], [None, None])

    def test_no_relay_samples(self):
        self.assertEqual(cpu_metrics.cpu_per_video_second([(100.0, 200.0)], [], 10), [(100.0, None)])

    def test_none_after_the_progress_ends(self):
        # The relay stopped at 100: later samples aren't measured from its last rows.
        result = cpu_metrics.cpu_per_video_second([(100.0, 200.0), (130.0, 200.0)], self.relay(80, 100, 1.0), 10)
        self.assertAlmostEqual(result[0][1], 200.0)
        self.assertIsNone(result[1][1])


class CpuPerVideoSecondBySourceTests(unittest.TestCase):
    def progress(self, start, end, rate):
        return [(float(t), (t - start) * rate) for t in range(start, end + 1)]

    def test_the_relay_first_then_the_encoder(self):
        relay = [self.progress(100, 200, 0.8)]                  # live on YouTube from 100 to 200
        encoder = [self.progress(0, 300, 1.0)]                  # the stream came in at 0
        cpu = [(50.0, 200.0), (150.0, 200.0), (250.0, 200.0)]
        result = cpu_metrics.cpu_per_video_second_by_source(cpu, [('relay', relay), ('encoder', encoder)], 10)
        self.assertEqual([(t, round(v), source) for t, v, source in result],
                         [(50.0, 200, 'encoder'), (150.0, 250, 'relay'), (250.0, 200, 'encoder')])

    def test_each_session_on_its_own(self):
        # FFmpeg restarted at 100: its out_time starts again from 0.
        encoder = [self.progress(0, 95, 1.0), self.progress(100, 200, 1.0)]
        result = cpu_metrics.cpu_per_video_second_by_source([(50.0, 200.0), (150.0, 200.0)], [('encoder', encoder)], 10)
        self.assertEqual([round(v) for _, v, _ in result], [200, 200])

    def test_nothing_covers_it(self):
        result = cpu_metrics.cpu_per_video_second_by_source([(50.0, 200.0)], [('relay', []), ('encoder', [])], 10)
        self.assertEqual(result, [(50.0, None, None)])


class RelayRatesTests(unittest.TestCase):
    def test_keeping_up_is_one(self):
        rows = [(t, 100.0 + t) for t in range(0, 61, 5)]
        rates = cpu_metrics.relay_rates(rows, 30)
        self.assertAlmostEqual(rates[-1], 1.0)

    def test_falling_behind_shows_within_the_window(self):
        # Kept up for a minute, then managed 0.8 s of video a second.
        rows = [(t, float(t)) for t in range(0, 61, 5)]
        rows += [(60 + t, 60 + 0.8 * t) for t in range(5, 31, 5)]
        self.assertAlmostEqual(cpu_metrics.relay_rates(rows, 30)[-1], 0.8)

    def test_none_until_half_the_window_is_covered(self):
        rows = [(t, float(t)) for t in range(0, 31, 5)]
        rates = cpu_metrics.relay_rates(rows, 30)
        self.assertEqual(rates[:3], [None, None, None])
        self.assertAlmostEqual(rates[3], 1.0)

    def test_none_without_an_out_time(self):
        rows = [(0, 0.0), (20, None), (40, 40.0)]
        self.assertEqual(cpu_metrics.relay_rates(rows, 30)[1], None)


class ThermalPressureTests(unittest.TestCase):
    def test_none_on_other_systems(self):
        with mock.patch.object(cpu_metrics.sys, 'platform', 'linux'):
            self.assertIsNone(cpu_metrics.thermal_pressure())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS only')
    def test_a_level_on_macos(self):
        self.assertIn(cpu_metrics.thermal_pressure(), range(len(cpu_metrics.THERMAL_PRESSURE_LEVELS)))


if __name__ == '__main__':
    unittest.main()
