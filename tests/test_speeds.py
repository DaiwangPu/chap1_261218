"""车型速度与逐车延误。"""

import unittest
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from simulation import ROOT, Trip, read_samples, write_routes


class SpeedTest(unittest.TestCase):
    def test_route_speeds(self):
        routes = BytesIO()
        write_routes(routes, 850, 48)
        types = {v.get("id"): v for v in ET.fromstring(routes.getvalue()).findall("vType")}
        for kind, limit, factor, dev in (("CAR", 60, 1.0, 0.1), ("BUS", 50, 0.8, 0)):
            v = types[kind]
            self.assertAlmostEqual(float(v.get("maxSpeed")) * 3.6, limit)
            self.assertEqual(float(v.get("speedFactor")), factor)
            self.assertEqual(float(v.get("speedDev")), dev)

    def test_delay_uses_individual_factor_and_type_limit(self):
        trips = {
            "car": Trip("CAR", 600, 601, 1.1, "E2_1", 1100, 0),
            "fast": Trip("CAR", 600, 601, 1.3, "E2_1", 1100, 0),
            "bus": Trip("BUS", 600, 602, 0.8, "E2_0", 1100, 0),
        }
        with TemporaryDirectory() as tmp:
            samples = Path(tmp) / "samples.csv"
            samples.write_text("time;id;type;speed;lane\n"
                               "600;car;CAR;13.89;E0_1\n"
                               "600;fast;CAR;15;E0_1\n"
                               "600;bus;BUS;11.112;E0_0\n"
                               "601;bus;BUS;5.556;E0_0\n", encoding="utf-8")
            read_samples(samples, trips, ROOT / "3lanes_open/sumo_files/net.net.xml")
        self.assertAlmostEqual(trips["car"].lanes["E0_1"][2], 1 - 1 / 1.1)
        self.assertAlmostEqual(trips["fast"].lanes["E0_1"][2], 0.1)
        self.assertAlmostEqual(trips["bus"].lanes["E0_0"][2], 0.5)
