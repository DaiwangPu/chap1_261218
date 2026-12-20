"""借道分类及同车配对的边界样本。"""

import unittest

from borrowing import FIELDS, classify, summary
from simulation import Trip


def trip(seconds, *lanes, kind="CAR"):
    return Trip(kind, 600, 600 + seconds, 1, lanes[-1], 1000, seconds - 80,
                lanes={lane: (10, 0, 0) for lane in lanes})


class BorrowingTest(unittest.TestCase):
    def test_groups_and_matching(self):
        opened = {
            "a": trip(100, "E0_1", "E2_2"),
            "b": trip(90, "E0_0", "E0_1", "E2_1"),
            "c": trip(105, "E0_0", "E0_1", "E2_0"),
            "d": trip(120, "E1_0", "E2_0"),
            "bus": trip(120, "E0_0", "E2_0", kind="BUS"),
        }
        closed = {"b": trip(100, "E2_1"), "c": trip(100, "E2_2"), "other": trip(80, "E2_1")}
        cars = classify(opened, closed, {"b": 2, "c": 4, "warmup": 9})
        self.assertEqual([c.group for c in cars], ["CAR_A", "CAR_B", "CAR_C", "CAR_C"])
        self.assertEqual([c.blocked for c in cars], [0, 2, 4, 0])
        a, b, c, d = [dict(zip(FIELDS, row, strict=True)) for row in summary({101: cars, 102: []})]
        self.assertEqual([r["组内车辆数(辆)"] for r in (a, b, c, d)], [1, 1, 2, 2])
        self.assertEqual(c["每次仿真平均组内车辆数(辆)"], 1)
        self.assertEqual(c["有车种子数"], 1)
        self.assertEqual(c["开放未配对数(辆)"], 1)
        self.assertEqual(c["开放全样本车均全程行驶时间(s)"], 112.5)
        self.assertEqual(c["配对变化量（开放减不开放）全程行驶时间(s)"], 5)
        self.assertIsNone(a["配对开放车均全程行驶时间(s)"])
        self.assertEqual(b["配对变化量（开放减不开放）全程延误(s)"], -10)
        self.assertEqual(b["配对变化量（开放减不开放）全程平均速度(km/h)"], 4)
        self.assertEqual(d["组内车均受阻时间(s)"], 3)
        self.assertEqual(d["配对车辆数(辆)"], 2)

    def test_no_cars(self):
        rows = list(summary({101: []}))
        self.assertEqual(len(rows), 4)
        for row in rows:
            values = dict(zip(FIELDS, row, strict=True))
            self.assertEqual(values["组内车辆数(辆)"], 0)
            self.assertIsNone(values["占开放社会车比例(%)"])
            self.assertIsNone(values["开放全样本车均全程延误(s)"])


if __name__ == "__main__":
    unittest.main()
