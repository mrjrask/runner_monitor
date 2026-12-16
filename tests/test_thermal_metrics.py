import platform
import subprocess
import unittest
from unittest.mock import patch

import host_metrics as hm


class ThermalTests(unittest.TestCase):
    def test_macmon_average_temperature(self):
        with patch.object(hm.shutil, "which", return_value="/opt/homebrew/bin/macmon"), \
                patch.object(hm, "output", return_value='{"temp":{"cpu_temp_avg":48.765,"gpu_temp_avg":40}}') as out:
            self.assertEqual(hm.mac_temperature(), (48.8, "macmon (CPU sensor average)"))
            out.assert_called_once_with("/opt/homebrew/bin/macmon", "pipe", "-s", "1", "-i", "500", timeout=5)

    def test_missing_invalid_and_unavailable_temperature(self):
        for sample in ("", "not json", '{"temp":{"cpu_temp_avg":null}}',
                       '{"temp":{"cpu_temp_avg":true}}', '{"temp":{"cpu_temp_avg":-1}}',
                       '{"temp":{"cpu_temp_avg":150}}', '{"temp":{"cpu_temp_avg":"43"}}'):
            with self.subTest(sample=sample), \
                    patch.object(hm.shutil, "which", side_effect=["/opt/homebrew/bin/macmon", None]), \
                    patch.object(hm, "output", return_value=sample):
                self.assertEqual(hm.mac_temperature(), (None, None))

    def test_fallback_sensor(self):
        with patch.object(hm.shutil, "which", side_effect=["/opt/homebrew/bin/macmon", "/usr/local/bin/osx-cpu-temp"]), \
                patch.object(hm, "output", side_effect=["", "53.2°C"]):
            self.assertEqual(hm.mac_temperature(), (53.2, "osx-cpu-temp"))

    def test_no_sensor_installed(self):
        with patch.object(hm.shutil, "which", return_value=None):
            self.assertEqual(hm.mac_temperature(), (None, None))

    def test_temperature_timeout(self):
        with patch.object(hm.shutil, "which", side_effect=["/opt/homebrew/bin/macmon", None]), \
                patch.object(hm.subprocess, "run", side_effect=subprocess.TimeoutExpired("macmon", 5)):
            self.assertEqual(hm.mac_temperature(), (None, None))

    def test_native_thermal_states(self):
        for raw, expected in (("0", "Nominal"), ("1", "Fair"), ("2", "Serious"),
                              ("3", "Critical"), ("", None), ("4", None)):
            with self.subTest(raw=raw), patch.object(hm, "output", return_value=raw):
                self.assertEqual(hm.mac_thermal_state(), expected)

    def test_speed_limit_never_inferred_from_thermal_state(self):
        for pmset, expected in (("", None), ("CPU_Speed_Limit = 78", 78),
                                ("CPU_Speed_Limit = 101", None)):
            with self.subTest(pmset=pmset), \
                    patch.object(hm, "output", side_effect=lambda *args, **kw: pmset if args[0].endswith("/pmset") else ""), \
                    patch.object(hm, "mac_temperature", return_value=(48.8, "macmon")), \
                    patch.object(hm, "mac_thermal_state", return_value="Nominal"):
                result = hm.mac_metrics()
                self.assertEqual(result["thermal_speed_limit_percent"], expected)
                self.assertEqual(result["thermal_state"], "Nominal")
                self.assertEqual(result["temperature_c"], 48.8)
                self.assertEqual(result["temperature_source"], "macmon")

    @unittest.skipUnless(platform.system() == "Darwin", "requires macOS Foundation")
    def test_native_foundation_probe_on_mac(self):
        self.assertIn(hm.mac_thermal_state(), hm.THERMAL_STATES.values())


if __name__ == "__main__":
    unittest.main()
