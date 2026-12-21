"""路段时间、速度、乘客加权和对比表的统计口径。"""

import unittest
from collections import Counter
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from main import BORROWING_COLUMNS, COLUMNS, across_seeds, compare, save_report
from simulation import (LANES, ROOT, SEEDS, SECTIONS, Trip, borrowing_counts, complete_trips,
                        measures, read_samples, summarize)

NETWORK = ROOT / "3lanes_open" / "sumo_files" / "net.net.xml"


def sample_trip(kind, t0, t1, speed):
    times = Counter(E0=t0, E1=t1, E2=10)
    sums = Counter(E0=t0 * speed, E1=t1 * 2, E2=100)
    return Trip(kind, 600, 610 + t0 + t1, seconds=times, speeds=sums)


def example():
    trips = [sample_trip("CAR", 60, 25, 12), sample_trip("CAR", 80, 5, 9),
             sample_trip("BUS", 90, 20, 8)]
    return summarize(trips, {"CAR": 1.5, "BUS": 30})


class SectionTest(unittest.TestCase):
    def test_passenger_weights_and_combined_section(self):
        rows = example()
        self.assertEqual(len(rows), 32)
        n, avg, var, speed, total, mean_p, var_p, delay = rows["E0", "ALL"]
        self.assertEqual(delay, 0)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(avg, 230 / 3)
        self.assertAlmostEqual(var, 1400 / 9)
        self.assertAlmostEqual(speed, 3.6 * 2160 / 230)
        self.assertEqual(total, 2910)
        self.assertAlmostEqual(mean_p, 2910 / 33)
        self.assertAlmostEqual(var_p, 5100 / 121)

        # 两辆社会车的分段用时不同，但合计都为 85 秒。
        combined = rows["E0+E1", "CAR"]
        self.assertEqual(combined[:3], (2, 85, 0))
        self.assertAlmostEqual(combined[3], 3.6 * 1500 / 170)
        self.assertEqual(combined[4:], (255, 85, 0, 0))
        self.assertEqual(rows["E0+E1", "ALL"][4], 3555)
        self.assertEqual(rows["E0+E1", "ALL"][0], 3)

    def test_zero_and_missing(self):
        empty = measures([])
        self.assertEqual(empty, (0, None, None, None, 0, None, None, None))
        zero_load = measures([(60, 600, 0, 5)])
        self.assertEqual(zero_load, (1, 60, 0, 36, 0, None, None, 5))
        result = across_seeds([empty, zero_load])
        self.assertEqual(result, (0.5, None, None, None, None, 0, 0, None, None, None, None))

    def test_seed_variances(self):
        # 单次仿真内部方差为零，五次仿真的均值存在差异。
        runs = [measures([(t, 50, 2, t - 10)]) for t in range(10, 15)]
        self.assertEqual(across_seeds(runs)[1:4], (12, 0, 2.5))
        self.assertEqual(across_seeds(runs)[5:], (24, 10, 12, 0, 2.5, 2))

    def test_sample_and_exit_times(self):
        trips = {"v": Trip("CAR", 600, 605), "missing": Trip("CAR", 600, 605)}
        with TemporaryDirectory() as tmp:
            samples = Path(tmp) / "samples.csv"
            samples.write_text("time;id;type;speed;lane\n"
                               "600;v;CAR;10;E0_1\n601;v;CAR;0;E0_0\n"
                               "602;v;CAR;8;:J1_0_0\n603;v;CAR;7;E1_0\n"
                               "604;v;CAR;9;E2_0\n601;missing;CAR;1;E0_0\n", encoding="utf-8")
            read_samples(samples, trips, NETWORK)
            self.assertNotIn("missing", trips)
            exits = Path(tmp) / "exits.xml"
            exits.write_text('<routes><vehicle id="v"><route edges="E0 :J1_0 E1 :J2_0 E2" '
                             'exitTimes="602 603 604 604 605"/></vehicle></routes>', encoding="utf-8")
            valid = list(complete_trips(exits, trips))
            self.assertEqual(borrowing_counts(valid), (1, 1, 1, 1, 0))
            data = summarize(valid, {"CAR": 1.5})
            self.assertEqual(data["E0", "CAR"][3], 18)
            self.assertEqual(data["E0+E1", "CAR"][:3], (1, 3, 0))
            self.assertAlmostEqual(data["E0+E1", "CAR"][3], 3.6 * 17 / 3)
            self.assertEqual(data["E0_0", "CAR"], (1, 1, 0, 0, 1.5, 1, 0, 1))
            self.assertEqual(data["E0_0+E1_0", "CAR"][:4], (1, 2, 0, 12.6))
            self.assertEqual(data["E0_1+E1_1", "CAR"][:4], (1, 1, 0, 36))
            self.assertEqual(data["E0_2+E1_2", "CAR"], measures([]))

    def test_lane_groups_and_combined_samples(self):
        # a 两次借道并沿 0 号车道驶出，b 只短暂借道，公交车全程在 0 号车道。
        tracks = {
            "a": [("E0_1", 5), ("E0_0", 5), ("E0_1", 10), ("E0_0", 0), ("E1_0", 10), ("E2_0", 12)],
            "b": [("E0_1", 8), ("E0_0", 8), ("E0_1", 8), ("E0_1", 8), ("E1_1", 8), ("E2_1", 8)],
            "bus": [("E0_0", 8), ("E0_0", 4), ("E0_0", 0), ("E0_0", 8), ("E1_0", 8), ("E2_0", 8)],
        }
        trips = {"a": Trip("CAR", 600, 606), "b": Trip("CAR", 600, 606),
                 "bus": Trip("BUS", 600, 606, speed_factor=0.8)}
        network = StringIO("<net>" + "".join(
            f'<edge id="{edge}"><lane id="{edge}_0" speed="10"/><lane id="{edge}_1" speed="10"/></edge>'
            for edge in ("E0", "E1", "E2")) + "</net>")
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.csv"
            path.write_text("time;id;type;speed;lane\n" + "".join(
                f"{t};{v};{trips[v].kind};{speed};{lane}\n"
                for v, track in tracks.items() for t, (lane, speed) in enumerate(track, 600)),
                encoding="utf-8")
            read_samples(path, trips, network)
        data = summarize(trips.values(), {"CAR": 1.5, "BUS": 30})
        self.assertEqual(data["E0_0", "CAR"][:2], (2, 1.5))
        self.assertEqual(data["E1_0", "CAR"][0], 1)
        self.assertEqual(data["E2_0", "CAR"][-1], 0)
        self.assertEqual(data["E0_0+E1_0", "BUS"][-1], 1.5)
        self.assertEqual(data["E0_0+E1_0", "CAR"][:3], (2, 2, 1))
        self.assertEqual(data["E0_1+E1_1", "CAR"][:3], (2, 3, 1))
        combined = data["E0_0+E1_0", "ALL"]
        self.assertEqual(combined[:2], (3, 3))
        self.assertAlmostEqual(combined[3], 3.6 * 51 / 9)
        self.assertEqual(combined[4], 156)
        self.assertAlmostEqual(combined[5], 156 / 33)
        self.assertAlmostEqual(combined[-1], (1.5 + 0.2 + 1.5) / 3)
        for name in LANES:
            kinds = {kind for location, kind in data if location == name}
            self.assertEqual(kinds, {"ALL", "BUS", "CAR"} if name.endswith("_0") else {"CAR"})

    def test_lane_change_inside_junction(self):
        # 社会车在路口内换入 0 号车道，公交车换出，均不改变 E0 的借道统计。
        trips = {"c": Trip("CAR", 600, 604), "b": Trip("BUS", 600, 604)}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.csv"
            path.write_text("time;id;type;speed;lane\n"
                            "600;c;CAR;8;E0_1\n600;b;BUS;9;E0_0\n"
                            "601;c;CAR;4;:J1_0_0\n601;b;BUS;4;:J1_0_1\n"
                            "602;c;CAR;8;E1_0\n602;b;BUS;9;E1_1\n"
                            "603;c;CAR;8;E2_0\n603;b;BUS;9;E2_1\n", encoding="utf-8")
            read_samples(path, trips, NETWORK)
        data = summarize(trips.values(), {"CAR": 1.5, "BUS": 30})
        self.assertEqual(borrowing_counts(trips.values()), (1, 0, 0, 0, 0))
        self.assertEqual(data["E0_0+E1_0", "ALL"][:2], (2, 1))
        self.assertEqual(data["E1_0", "CAR"][0], 1)
        self.assertEqual(data["E1", "BUS"][0], 1)
        self.assertEqual(data["E1_0", "BUS"][0], 0)
        self.assertEqual(data["E1_1", "CAR"], measures([]))
        self.assertNotIn(("E1_1", "BUS"), data)
        self.assertNotIn(("E1_1", "ALL"), data)

    def test_repeated_borrowing_and_return(self):
        lanes = {
            "a": ["E0_1", "E0_0", "E0_0", "E0_1", "E0_0", ":J1_0_0", "E1_0"],
            "b": ["E0_2", "E0_1", "E0_0", "E0_1", "E0_2", "E1_2", "E2_2"],
            "c": ["E0_1", "E0_2", "E0_1", "E0_1", "E1_1", "E1_0", "E2_0"],
            "bus": ["E0_0"] * 7,
        }
        trips = {v: Trip("BUS" if v == "bus" else "CAR", 600, 607) for v in lanes}
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.csv"
            path.write_text("time;id;type;speed;lane\n" + "".join(
                f"{600 + i};{v};{trips[v].kind};10;{track[i]}\n"
                for i in range(7) for v, track in lanes.items()), encoding="utf-8")
            read_samples(path, trips, NETWORK)
        self.assertEqual(borrowing_counts([trips["a"]]), (1, 1, 1, 2, 1))
        self.assertEqual(borrowing_counts([trips["b"]]), (1, 1, 0, 1, 1))
        self.assertEqual(borrowing_counts(trips.values()), (3, 2, 1, 3, 2))
        self.assertEqual(borrowing_counts([trips["bus"]]), (0, 0, 0, 0, 0))

    def test_workbook_and_comparison(self):
        closed = example()
        opened = summarize([sample_trip("CAR", 40, 5, 12)], {"CAR": 1.5})
        runs = {seed: {"close": closed, "open": opened} for seed in SEEDS}
        rows = list(compare(runs))
        borrowing = {seed: (1, 0, 0, 0, 0) for seed in SEEDS}
        borrowing[101] = (1, 1, 1, 2, 1)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.xlsx"
            save_report(path, [((2, 100, 30, 1.5, 30), rows, borrowing)])
            book = load_workbook(path, data_only=True)
            try:
                self.assertEqual(book.sheetnames, [*SECTIONS, "开放借道", *LANES])
                lane = book["开放借道"]
                self.assertEqual(tuple(c.value for c in lane[1]), BORROWING_COLUMNS)
                self.assertEqual(tuple(c.value for c in lane[2]),
                                 (2, 100, 30, "均值", 1, 0.2, 0.2, 0.4, 0.2))
                self.assertEqual(list(lane.values)[2:],
                                 [(2, 100, 30, s, *borrowing[s]) for s in SEEDS])
                for name in SECTIONS:
                    sheet = book[name]
                    self.assertEqual(sheet.max_row, 10)
                    self.assertEqual(tuple(c.value for c in sheet[1]), COLUMNS)
                    self.assertEqual(sheet["F4"].value, -2)
                    self.assertEqual(sheet["F6"].value, 0)
                    self.assertIsNone(sheet["G7"].value)
                self.assertEqual(book["E0+E1"]["G10"].value, -40)
                self.assertEqual(book["E0+E1"]["K10"].value, 67.5 - 255)
                self.assertEqual(len(LANES), 12)
                for name in LANES:
                    sheet = book[name]
                    labels = ["全部", "公交车", "社会车"] if name.endswith("_0") else ["社会车"]
                    self.assertEqual([c.value for c in sheet["D"][1:]],
                                     [label for label in labels for _ in range(3)])
                    self.assertEqual(tuple(c.value for c in sheet[1]), COLUMNS)
                    self.assertEqual(sheet["F2"].value, 0)
                    self.assertIsNone(sheet["R2"].value)
            finally:
                book.close()
