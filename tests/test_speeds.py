"""车型速度配置。"""

import unittest
import xml.etree.ElementTree as ET
from io import BytesIO

from simulation import write_routes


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
