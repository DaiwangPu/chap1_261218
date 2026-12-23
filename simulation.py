"""每组流量生成一份车流定义，按固定随机种子在两个路网配对仿真。"""

import csv
import os
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from math import ceil, fsum, isfinite
from pathlib import Path
from statistics import fmean, pvariance

ROOT = Path(__file__).resolve().parent
BEGIN, END, SIM_END = 600, 4200, 6000
MAX_SPEED = {"CAR": 60 / 3.6, "BUS": 50 / 3.6}  # m/s
SEEDS = (101, 102, 103, 104, 105)
EDGES = ("E0", "E1", "E2")
SCENARIOS = {"close": "不开放", "open": "开放"}
TYPES = ("ALL", "BUS", "CAR")
SECTIONS = (*EDGES, "E0+E1")
LANES = (*(f"{edge}_{i}" for edge in EDGES for i in range(3)),
         *(f"E0_{i}+E1_{i}" for i in range(3)))
SECTION_TYPES = {name: TYPES if name in SECTIONS or name.endswith("_0") else ("CAR",)
                 for name in (*SECTIONS, *LANES)}
QUEUE_LANES = tuple(name for name in LANES if not name.startswith("E2_"))
TRIPS, FCD = "trips.xml", "samples.csv"
QUEUES = "queues.xml"
SIGNALS = "tls_states.xml"
EXITS = "edge_exits.xml"
SNAPSHOT = "cutoff.xml"


def write_xml(path, root):
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def write_routes(path, car, bus):
    root = ET.Element("routes")
    ET.SubElement(
        root, "vType", id="CAR", vClass="passenger", color="245,155,35",
        carFollowModel="Krauss", tau="1.2", sigma="0.5", accel="2.6", decel="4.5",
        guiShape="passenger", length="5", minGap="2.5",
        maxSpeed=str(MAX_SPEED["CAR"]), speedFactor="1.0", speedDev="0.1",
        laneChangeModel="LC2013", lcKeepRight="0", lcContRight="0", lcSpeedGain="1",
        lcSpeedGainRight="1", lcCooperative="-1",
    )
    ET.SubElement(
        root, "vType", id="BUS", vClass="bus", color="0,160,85",
        carFollowModel="IDM", guiShape="bus", length="12", minGap="2.5", tau="1.5",
        accel="1.2", decel="3.0",
        maxSpeed=str(MAX_SPEED["BUS"]), speedFactor="0.8", speedDev="0",
        lcCooperative="-1",
    )
    ET.SubElement(root, "route", id="main", edges=" ".join(EDGES))
    common = dict(route="main", begin="0", end=str(END), departSpeed="max")
    if car:
        # exp 的参数是每秒到达率。两条社会车道各分一半期望流量。
        for lane in ("1", "2"):
            ET.SubElement(root, "flow", id=f"car{lane}", type="CAR", departLane=lane,
                          period=f"exp({car / 7200:.15g})", **common)
    if bus:
        ET.SubElement(root, "flow", id="bus", type="BUS", departLane="0",
                      period=f"{3600 / bus:.3f}", **common)
    write_xml(path, root)


def write_additional(folder):
    # flow 的 end 只控制发车计划。截住入口排队车辆，已在 E0 的车继续行驶。
    root = ET.Element("additional")
    ET.SubElement(root, "vaporizer", id=EDGES[0], begin=str(END), end=str(SIM_END))
    ET.SubElement(root, "timedEvent", type="SaveTLSStates", source="J2", dest=SIGNALS)
    write_xml(folder / "cutoff.add.xml", root)


def write_sumocfg(folder, network, routes, seed):
    """保存批跑和 SUMO-GUI 共用的配置，输入路径相对于配置文件。"""
    write_additional(folder)
    root = ET.Element("sumoConfiguration")

    def section(name, options):
        group = ET.SubElement(root, name)
        for option, value in options.items():
            ET.SubElement(group, option, value=str(value))

    section("input", {
        "net-file": Path(os.path.relpath(network, folder)).as_posix(),
        "route-files": Path(os.path.relpath(routes, folder)).as_posix(),
        "additional-files": "cutoff.add.xml",
    })
    section("output", {
        "precision": 6,
        "fcd-output": FCD,
        "fcd-output.attributes": "id,type,speed,lane",
        "queue-output": QUEUES,
        "queue-output.period": 1,
        "save-state.times": END,
        "save-state.files": SNAPSHOT,
        "save-state.precision": 6,
        "tripinfo-output": TRIPS,
        "tripinfo-output.write-unfinished": "true",
        "tripinfo-output.write-undeparted": "true",
        "vehroute-output": EXITS,
        "vehroute-output.exit-times": "true",
        "vehroute-output.internal": "true",
        "vehroute-output.write-unfinished": "true",
    })
    section("time", {"begin": 0, "end": SIM_END, "step-length": 1})
    section("report", {"no-step-log": "true"})
    section("fcd_device", {"device.fcd.begin": BEGIN})
    section("random_number", {"seed": seed})
    config = folder / "sumo.sumocfg"
    write_xml(config, root)
    return config


@dataclass
class Trip:
    kind: str
    depart: float
    arrival: float
    steps: int = 0
    seconds: Counter = field(default_factory=Counter)
    speeds: Counter = field(default_factory=Counter)
    delays: Counter = field(default_factory=Counter)
    speed_factor: float = 1.0
    last_e0_lane: str | None = None
    borrowed: bool = False
    changes_in: int = 0
    changes_out: int = 0


def read_trips(path, snapshot):
    """配对核验用计划清单，统计只用窗口内实际入网且正常完程的车。"""
    plan, trips = {}, {}
    for trip in ET.parse(path).iter("tripinfo"):
        vehicle, kind = trip.attrib["id"], trip.attrib["vType"]
        depart, arrival = float(trip.attrib["depart"]), float(trip.attrib["arrival"])
        if depart >= END:
            raise ValueError(f"{vehicle} 在清空阶段入网，请检查 E0 截流配置")
        if depart < 0:
            continue
        intended = round(depart - float(trip.attrib["departDelay"]), 3)
        factor = float(trip.attrib["speedFactor"])
        plan[vehicle] = (kind, intended, factor)
        if (BEGIN <= depart < arrival <= SIM_END and arrival - depart == float(trip.attrib["duration"])
                and trip.get("vaporized", "") in ("", "false", "0")
                and trip.get("departLane", "").startswith(EDGES[0] + "_")
                and trip.get("arrivalLane", "").startswith(EDGES[-1] + "_")):
            trips[vehicle] = Trip(kind, depart, arrival, speed_factor=factor)

    # 截流时仍在入口等待的车辆仅用于配对，不参与统计。
    for item in ET.parse(snapshot).iter("vehicle"):
        vehicle = item.attrib["id"]
        if vehicle not in plan:
            plan[vehicle] = (item.attrib["type"], float(item.attrib["depart"]), float(item.attrib["speedFactor"]))
    return plan, trips


def read_samples(path, trips, network):
    """每秒按车头所在路段和车道分别累加，停车也计入在道时间。"""
    limits = {lane.attrib["id"]: float(lane.attrib["speed"])
              for edge in ET.parse(network).iter("edge") if edge.get("id") in EDGES
              for lane in edge.findall("lane")}
    with path.open(encoding="utf-8", newline="") as f:
        records = csv.reader(f, delimiter=";")
        next(records, None)
        for time, vehicle, kind, speed, lane in records:
            trip = trips.get(vehicle)
            if trip is None:
                continue
            if kind != trip.kind or float(time) != trip.depart + trip.steps:
                del trips[vehicle]
                continue
            trip.steps += 1
            if lane.startswith(":"):
                continue
            edge = lane.rsplit("_", 1)[0]
            speed = float(speed)
            desired = min(MAX_SPEED[kind], limits[lane] * trip.speed_factor)
            delay = max(0.0, 1 - speed / desired)
            for location in (edge, lane):
                trip.seconds[location] += 1
                trip.speeds[location] += speed
                trip.delays[location] += delay
            # 只比较 E0 内的车道变化，过路口时保留驶出 E0 的车道。
            if kind == "CAR" and edge == "E0" and lane != trip.last_e0_lane:
                if lane == "E0_0":
                    trip.borrowed = True
                    if trip.last_e0_lane is not None:
                        trip.changes_in += 1
                elif trip.last_e0_lane == "E0_0":
                    trip.changes_out += 1
                trip.last_e0_lane = lane


def complete_trips(path, trips):
    """按离开各段的实际时刻计时，并与逐秒轨迹核对。"""
    for vehicle in ET.parse(path).iter("vehicle"):
        trip = trips.get(vehicle.attrib["id"])
        if trip is None or trip.steps != trip.arrival - trip.depart:
            continue
        route = vehicle.find("route")
        edges, exits = route.attrib["edges"].split(), route.attrib["exitTimes"].split()
        if len(edges) != len(exits) or tuple(e for e in edges if not e.startswith(":")) != EDGES:
            raise ValueError(f"{vehicle.attrib['id']} 的路线或离开时刻不完整")
        entry = trip.depart
        observed = {}
        for edge, value in zip(edges, exits):
            leave = float(value)
            if leave < entry:
                break
            if not edge.startswith(":"):
                observed[edge] = leave - entry
            entry = leave
        else:
            if (entry == trip.arrival and min(observed.values()) > 0
                    and all(observed[e] == trip.seconds[e] for e in EDGES)):
                yield trip


def complete_cycles(path, begin=BEGIN, end=END):
    """以 J2 连续两次进入相位 0 为界，只保留完全落在观测窗口内的周期。"""
    cycles = []
    start = previous_phase = previous_program = None
    # 前一秒用于判断窗口起点是否恰好切相，终点只用于确认最后一个周期已结束。
    first = expected = max(0, begin - 1)
    for state in ET.parse(path).iter("tlsState"):
        if state.attrib["id"] != "J2":
            continue
        time = float(state.attrib["time"])
        if time < first or time > end:
            continue
        if time != expected:
            raise ValueError(f"J2 信号记录不连续，期望第 {expected} 秒，实际为 {time} 秒")
        phase, program = int(state.attrib["phase"]), state.attrib["programID"]
        if program != previous_program:
            start = None
        elif phase == 0 and previous_phase != 0:
            if start is not None:
                cycles.append((start, expected))
            start = expected
        previous_phase, previous_program = phase, program
        expected += 1
    if expected != end + 1:
        raise ValueError(f"J2 信号记录不完整，缺少第 {expected} 秒的数据")
    return cycles


@dataclass
class QueueStats:
    average: dict
    cycle_count: int
    mean_peak: dict = field(default_factory=dict)
    maximum: dict = field(default_factory=dict)
    p95: dict = field(default_factory=dict)


def read_queues(path, begin=BEGIN, end=END, *, cycles=()):
    """平均队长使用整个窗口，峰值指标只使用完整周期。SUMO 省略未排队的车道。"""
    series = {name: [0.0] * (end - begin) for name in QUEUE_LANES if "+" not in name}
    expected = begin
    for _, data in ET.iterparse(path):
        if data.tag != "data":
            continue
        time = float(data.attrib["timestep"])
        if begin <= time < end:
            if time != expected:
                raise ValueError(f"排队记录不连续，期望第 {expected} 秒，实际为 {time} 秒")
            for lane in data.iterfind("lanes/lane"):
                name = lane.attrib["id"]
                if name in series:
                    length = float(lane.attrib["queueing_length"])
                    if not isfinite(length) or length < 0:
                        raise ValueError(f"{name} 在第 {time} 秒的排队长度无效")
                    series[name][expected - begin] = length
            expected += 1
        data.clear()
    if expected != end:
        raise ValueError(f"排队记录不完整，缺少第 {expected} 秒的数据")
    # 两段的峰值可能出现在不同秒，必须先逐秒合并。
    for name in QUEUE_LANES:
        if "+" in name:
            left, right = name.split("+")
            series[name] = [a + b for a, b in zip(series[left], series[right], strict=True)]
    stats = QueueStats({name: fmean(values) for name, values in series.items()}, len(cycles))
    for name, values in series.items():
        peaks = sorted(max(values[start - begin:stop - begin]) for start, stop in cycles)
        stats.mean_peak[name] = fmean(peaks) if peaks else None
        stats.maximum[name] = peaks[-1] if peaks else None
        stats.p95[name] = peaks[ceil(0.95 * len(peaks)) - 1] if peaks else None
    return stats


def borrowing_counts(trips):
    """每辆有效社会车只计一次借道和驶出，换入、换出按实际次数累加。"""
    cars = [trip for trip in trips if trip.kind == "CAR"]
    return (len(cars), sum(t.borrowed for t in cars),
            sum(t.last_e0_lane == "E0_0" for t in cars),
            sum(t.changes_in for t in cars), sum(t.changes_out for t in cars))


def measures(samples):
    """每辆车一条 (实际用时、逐秒速度之和、平均载客人数、累计延误) 记录。"""
    if not samples:
        return 0, None, None, None, 0, None, None, None
    times, speeds, weights, delays = zip(*samples, strict=True)
    speed = 3.6 * fsum(speeds) / sum(times)
    people = fsum(weights)
    total = fsum(t * w for t, w in zip(times, weights))
    avg = total / people if people else None
    var = fsum(w * (t - avg) ** 2 for t, w in zip(times, weights)) / people if people else None
    return len(times), fmean(times), pvariance(times), speed, total, avg, var, fmean(delays)


def summarize(trips, loads):
    groups = {(name, kind): [] for name, kinds in SECTION_TYPES.items() for kind in kinds}
    parts = {name: name.split("+") for name in SECTION_TYPES}
    for trip in trips:
        for name, locations in parts.items():
            # 同一车反复进入或使用两段同号车道，均先合并为一条记录。
            seconds = sum(trip.seconds[p] for p in locations)
            if not seconds or trip.kind not in SECTION_TYPES[name]:
                continue
            speeds = sum(trip.speeds[p] for p in locations)
            delay = sum(trip.delays[p] for p in locations)
            sample = (seconds, speeds, loads[trip.kind], delay)
            groups[name, trip.kind].append(sample)
            if "ALL" in SECTION_TYPES[name]:
                groups[name, "ALL"].append(sample)
    return {key: measures(samples) for key, samples in groups.items()}


def simulate(sumo, scenario, routes, seed, loads):
    folder = routes.parent / f"seed_{seed}" / scenario
    folder.mkdir(parents=True)
    network = ROOT / f"3lanes_{scenario}" / "sumo_files" / "net.net.xml"
    config = write_sumocfg(folder, network, routes, seed)
    result = subprocess.run([sumo, "-c", config.name], cwd=folder, capture_output=True)
    if result.returncode:
        (folder / "sumo.log").write_bytes(result.stdout + result.stderr)
        raise RuntimeError(f"SUMO 仿真失败，请查看 {folder / 'sumo.log'}")
    try:
        plan, trips = read_trips(folder / TRIPS, folder / SNAPSHOT)
        expected = len(trips)
        read_samples(folder / FCD, trips, network)
        valid = list(complete_trips(folder / EXITS, trips))
        stats = summarize(valid, loads)
        if stats["E0", "ALL"][0] != expected:
            raise ValueError(f"{SCENARIOS[scenario]}场景的完程车数与有效轨迹数不一致")
        counts = borrowing_counts(valid) if scenario == "open" else None
        cycles = complete_cycles(folder / SIGNALS)
        return plan, stats, counts, read_queues(folder / QUEUES, cycles=cycles)
    finally:
        for name in (TRIPS, FCD, EXITS, SNAPSHOT, QUEUES, SIGNALS):
            (folder / name).unlink(missing_ok=True)


def run_group(sumo, output, batch):
    row, car, bus, car_load, bus_load = batch
    folder = output / f"row_{row:05d}"
    folder.mkdir(parents=True)
    routes = folder / "demand.rou.xml"
    write_routes(routes, car, bus)
    loads = {"CAR": car_load, "BUS": bus_load}
    runs, borrowing, queues = {}, {}, {}
    for seed in SEEDS:
        try:
            reference = None
            runs[seed], queues[seed] = {}, {}
            for scenario in SCENARIOS:
                plan, stats, counts, lengths = simulate(sumo, scenario, routes, seed, loads)
                runs[seed][scenario] = stats
                queues[seed][scenario] = lengths
                if scenario == "open":
                    borrowing[seed] = counts
                if reference is not None and reference != plan:
                    raise ValueError("两网的车辆编号、车型、计划发车时刻或速度因子不一致")
                reference = plan
        except Exception as exc:
            raise RuntimeError(f"种子 {seed} 运行失败，{exc}") from exc
    return runs, borrowing, queues
