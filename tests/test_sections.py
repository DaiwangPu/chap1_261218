"""路段时间、速度、乘客加权和对比表的统计口径。"""

import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from main import BORROWING_COLUMNS, COLUMNS, QUEUE_COLUMNS, across_seeds, compare, save_report
from simulation import (LANES, QUEUES, QUEUE_LANES, ROOT, SEEDS, SECTIONS, SIGNALS, Trip,
                        borrowing_counts, complete_cycles, complete_trips, measures, read_queues,
                        read_samples, summarize, write_sumocfg)

NETWORK = ROOT / "3lanes_open" / "sumo_files" / "net.net.xml"


def sample_trip(kind, t0, t1, speed):
    times = Counter(E0=t0, E1=t1, E2=10)
    sums = Counter(E0=t0 * speed, E1=t1 * 2, E2=100)
    return Trip(kind, 600, 610 + t0 + t1, seconds=times, speeds=sums)


def example():
    trips = [sample_trip("CAR", 60, 25, 12), sample_trip("CAR", 80, 5, 9),
             sample_trip("BUS", 90, 20, 8)]
    return summarize(trips, {"CAR": 1.5, "BUS": 30})


def signal_records(first, last, period, offset=0):
    states = "".join(f'<tlsState time="{t}.00" id="J2" programID="0" '
                     f'phase="{int((t - offset) % period >= 2)}"/>'
                     for t in range(first, last + 1))
    return StringIO(f"<tlsStates>{states}</tlsStates>")


def queue_records(samples):
    data = "".join(f'<data timestep="{t}"><lanes>'
                   f'<lane id="E0_0" queueing_length="{a}"/>'
                   f'<lane id="E1_0" queueing_length="{b}"/></lanes></data>'
                   for t, (a, b) in enumerate(samples, 600))
    return StringIO(f"<queue-export>{data}</queue-export>")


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

    def test_queue_config(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            config = write_sumocfg(folder, folder / "net.xml", folder / "demand.rou.xml", 101)
            output = ET.parse(config).find("output")
            self.assertEqual(output.find("queue-output").get("value"), QUEUES)
            self.assertEqual(output.find("queue-output.period").get("value"), "1")
            additional = ET.parse(config).find("input/additional-files").get("value")
            root = ET.parse(folder / additional)
            self.assertEqual(root.find("timedEvent").attrib,
                             {"type": "SaveTLSStates", "source": "J2", "dest": SIGNALS})
            self.assertEqual(root.find("vaporizer").get("begin"), "4200")

    def test_complete_cycle_boundaries(self):
        cycles = complete_cycles(signal_records(599, 4200, 60))
        self.assertEqual(cycles, [(t, t + 60) for t in range(600, 4200, 60)])
        self.assertEqual(complete_cycles(signal_records(599, 4200, 4000)), [])
        with self.assertRaisesRegex(ValueError, "4200"):
            complete_cycles(signal_records(599, 4199, 60))

    def test_peaks_exclude_partial_cycles_and_combine_same_second(self):
        cycles = complete_cycles(signal_records(599, 615, 5, -1), 600, 615)
        self.assertEqual(cycles, [(604, 609), (609, 614)])
        samples = [(0, 0)] * 15
        samples[0], samples[-1] = (90, 0), (0, 99)
        samples[4], samples[5], samples[9] = (10, 1), (0, 8), (4, 2)
        stats = read_queues(queue_records(samples), 600, 615, cycles=cycles)
        self.assertEqual(stats.cycle_count, 2)
        self.assertEqual(stats.average["E0_0+E1_0"], 214 / 15)
        self.assertEqual(stats.maximum["E0_0"], 10)
        self.assertEqual(stats.maximum["E1_0"], 8)
        self.assertEqual(stats.maximum["E0_0+E1_0"], 11)
        self.assertEqual(stats.mean_peak["E0_0+E1_0"], 8.5)
        self.assertEqual(stats.p95["E0_0+E1_0"], 11)
        for metric in (stats.mean_peak, stats.maximum, stats.p95):
            self.assertEqual(metric["E0_2+E1_2"], 0)

    def test_cycle_peak_nearest_rank(self):
        cycles = complete_cycles(signal_records(599, 680, 4), 600, 680)
        samples = [(t // 4 + 1, 0) if t % 4 == 3 else (0, 0) for t in range(80)]
        stats = read_queues(queue_records(samples), 600, 680, cycles=cycles)
        self.assertEqual(stats.mean_peak["E0_0"], 10.5)
        self.assertEqual(stats.maximum["E0_0"], 20)
        self.assertEqual(stats.p95["E0_0"], 19)

    def test_queue_window_and_combined_lengths(self):
        xml = StringIO("""<queue-export>
            <data timestep="599"><lanes><lane id="E0_0" queueing_length="90"/></lanes></data>
            <data timestep="600.00"><lanes>
                <lane id="E0_0" queueing_length="12" queueing_length_experimental="55"/>
                <lane id="E1_0" queueing_length="6"/>
                <lane id="E0_1" queueing_length="3"/>
                <lane id="E2_0" queueing_length="45"/>
                <lane id=":J1_0_0" queueing_length="20"/>
            </lanes></data>
            <data timestep="601"><lanes/></data>
            <data timestep="602"><lanes>
                <lane id="E1_0" queueing_length="9"/>
                <lane id="E1_2" queueing_length="1.5"/>
            </lanes></data>
            <data timestep="603"><lanes><lane id="E1_2" queueing_length="99"/></lanes></data>
        </queue-export>""")
        self.assertEqual(read_queues(xml, 600, 603).average, {
            "E0_0": 4, "E0_1": 1, "E0_2": 0,
            "E1_0": 5, "E1_1": 0, "E1_2": 0.5,
            "E0_0+E1_0": 9, "E0_1+E1_1": 1, "E0_2+E1_2": 0.5,
        })

    def test_queue_empty_seconds_and_missing_records(self):
        xml = StringIO('<queue-export><data timestep="600"><lanes/></data></queue-export>')
        stats = read_queues(xml, 600, 601)
        self.assertEqual(stats.average, dict.fromkeys(QUEUE_LANES, 0))
        self.assertEqual(stats.cycle_count, 0)
        for metric in (stats.mean_peak, stats.maximum, stats.p95):
            self.assertEqual(metric, dict.fromkeys(QUEUE_LANES))
        xml.seek(0)
        with self.assertRaisesRegex(ValueError, "601"):
            read_queues(xml, 600, 602)

    def test_workbook_and_comparison(self):
        closed = example()
        opened = summarize([sample_trip("CAR", 40, 5, 12)], {"CAR": 1.5})
        runs = {seed: {"close": closed, "open": opened} for seed in SEEDS}
        rows = list(compare(runs))
        borrowing = {seed: (1, 0, 0, 0, 0) for seed in SEEDS}
        borrowing[101] = (1, 1, 1, 2, 1)
        cycles = [(t, t + 2) for t in range(600, 640, 2)]
        empty = [(0, 0)] * 40
        zeros = read_queues(queue_records(empty), 600, 640, cycles=cycles)
        queues = {s: {"close": zeros, "open": zeros} for s in SEEDS}
        queues[101]["close"] = read_queues(queue_records([(400, 0)] + empty[1:]), 600, 640, cycles=cycles)
        queues[102]["open"] = read_queues(queue_records([(0, 200)] + empty[1:]), 600, 640, cycles=cycles)
        queues[105]["open"] = read_queues(queue_records(empty), 600, 640, cycles=[])
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.xlsx"
            save_report(path, [((2, 100, 30, 1.5, 30), rows, borrowing, queues)])
            book = load_workbook(path, data_only=True)
            try:
                peaks = {"周期平均最大排队长度": 20, "最大排队长度": 400, "周期最大排队长度P95": 0}
                self.assertEqual(book.sheetnames, [*SECTIONS, "开放借道", *LANES, "平均排队长度", *peaks])
                for title, value in peaks.items():
                    sheet = book[title]
                    self.assertEqual(tuple(c.value for c in sheet[1]), (*QUEUE_COLUMNS, "完整周期数"))
                    self.assertEqual([sheet[f"L{i}"].value for i in range(2, 8)],
                                     [value / 5, None, None, value, 0, -value])
                    self.assertEqual([sheet[f"O{i}"].value for i in range(2, 8)],
                                     [20, 16, None, 20, 20, None])
                    self.assertEqual(sheet["I10"].value, value / 2)
                    self.assertEqual(sheet["O18"].value, 0)
                    self.assertIsNone(sheet["F18"].value)
                    self.assertIsNone(sheet["F19"].value)
                queue = book["平均排队长度"]
                self.assertEqual(tuple(c.value for c in queue[1]), QUEUE_COLUMNS)
                self.assertEqual(queue.max_row, 19)
                self.assertEqual(tuple(c.value for c in queue[4]),
                                 (2, 100, 30, "均值", "开放减不开放", -2, 0, 0, 1, 0, 0, -1, 0, 0))
                self.assertEqual([queue[f"L{i}"].value for i in range(2, 11)],
                                 [2, 1, -1, 10, 0, -10, 0, 5, 5])
                self.assertEqual(queue["D5"].value, 101)
                self.assertEqual(queue["D19"].value, 105)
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
