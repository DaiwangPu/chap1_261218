"""每组流量生成一份车流定义，按固定随机种子在两个路网配对仿真。"""

import csv
import os
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import borrowing

ROOT = Path(__file__).resolve().parent
BEGIN, END, SIM_END = 600, 4200, 6000
MAX_SPEED = {"CAR": 60 / 3.6, "BUS": 50 / 3.6}  # m/s
SEEDS = (101, 102, 103, 104, 105)
EDGES = ("E0", "E1", "E2")
SCENARIOS = {"close": "不开放", "open": "开放"}
TYPES = ("CAR", "BUS")
TRIPS, FCD, MEASURES = "trips.xml", "samples.csv", "run.measures.xml"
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
        lcSpeedGainRight="1",
    )
    ET.SubElement(
        root, "vType", id="BUS", vClass="bus", color="0,160,85",
        carFollowModel="IDM", guiShape="bus", length="12", minGap="2.5", tau="1.5",
        accel="1.2", decel="3.0",
        maxSpeed=str(MAX_SPEED["BUS"]), speedFactor="0.8", speedDev="0",
        lcSpeedGainRight="1",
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


def write_detectors(folder):
    root = ET.Element("additional")
    # flow 的 end 只限制发车计划。截住仍在入口排队的车，已在 E0 的车继续行驶。
    ET.SubElement(root, "vaporizer", id=EDGES[0], begin=str(END), end=str(SIM_END))
    common = dict(file=MEASURES, begin=str(BEGIN), end=str(SIM_END),
                  period=str(SIM_END - BEGIN), edges=" ".join(EDGES), excludeEmpty="false")
    ET.SubElement(root, "edgeData", id="ALL", **common)
    for kind in TYPES:
        ET.SubElement(root, "laneData", id=kind, vTypes=kind, **common)
    write_xml(folder / "measures.add.xml", root)


def write_sumocfg(folder, network, routes, seed):
    """保存批跑和 SUMO-GUI 共用的配置，输入路径相对于配置文件。"""
    root = ET.Element("sumoConfiguration")

    def section(name, options):
        group = ET.SubElement(root, name)
        for option, value in options.items():
            ET.SubElement(group, option, value=str(value))

    section("input", {
        "net-file": Path(os.path.relpath(network, folder)).as_posix(),
        "route-files": Path(os.path.relpath(routes, folder)).as_posix(),
        "additional-files": "measures.add.xml",
    })
    section("output", {
        "precision": 6,
        "fcd-output": FCD,
        "fcd-output.attributes": "id,type,speed,lane",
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


def read_trips(path, snapshot):
    """按实际入网时刻选车，排队到截流时尚未入网的车只用于需求核对。"""
    plan, trips = {}, {}
    counts = Counter()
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
        if BEGIN <= depart < END:
            counts[kind, "actual"] += 1
            if (depart < arrival <= SIM_END and arrival - depart == float(trip.attrib["duration"])
                    and trip.get("vaporized", "") in ("", "false", "0")
                    and trip.get("departLane", "").startswith(EDGES[0] + "_")
                    and trip.get("arrivalLane", "").startswith(EDGES[-1] + "_")):
                trips[vehicle] = Trip(kind, depart, arrival, factor, trip.attrib["arrivalLane"],
                                     float(trip.attrib["routeLength"]), float(trip.attrib["timeLoss"]))

    # 入口截流会从 SUMO 队列中移除待发车，最终的 tripinfo 不再包含它们。
    for item in ET.parse(snapshot).iter("vehicle"):
        vehicle = item.attrib["id"]
        if vehicle not in plan:
            kind = item.attrib["type"]
            plan[vehicle] = (kind, float(item.attrib["depart"]), float(item.attrib["speedFactor"]))
            counts[kind, "waiting"] += 1
    for kind, intended, _ in plan.values():
        if BEGIN <= intended < END:
            counts[kind, "planned"] += 1
    return plan, counts, trips


@dataclass
class Trip:
    kind: str
    depart: float
    arrival: float
    factor: float
    arrival_lane: str
    length: float
    loss: float
    steps: int = 0
    sections: Counter = field(default_factory=Counter)
    lanes: dict = field(default_factory=dict)

    def metrics(self):
        duration = self.arrival - self.depart
        return duration, self.loss, 3.6 * self.length / duration


def read_samples(path, trips, network):
    """逐车保留车头在各车道的在道秒数、速度之和与时间损失，待全程核验后汇总。"""
    limits = {lane.attrib["id"]: (float(lane.attrib["length"]), float(lane.attrib["speed"]))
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
                del trips[vehicle]  # 轨迹断开或重复，整车剔除
                continue
            trip.steps += 1
            if lane.startswith(":"):
                trip.sections["internal"] += 1
                continue
            edge = lane.rsplit("_", 1)[0]
            trip.sections[edge] += 1
            speed = float(speed)
            desired = min(MAX_SPEED[kind], limits[lane][1] * trip.factor)
            sample = trip.lanes.setdefault(lane, [0, 0.0, 0.0])
            sample[0] += 1
            sample[1] += speed
            sample[2] += max(0, 1 - speed / desired)
    return limits


def complete_trips(path, trips):
    """逐段对照实际离开时刻和轨迹，确保所有指标使用同一批完整车辆。"""
    for vehicle in ET.parse(path).iter("vehicle"):
        trip = trips.get(vehicle.attrib["id"])
        if trip is None or trip.steps != trip.arrival - trip.depart:
            continue
        route = vehicle.find("route")
        edges = route.attrib["edges"].split()
        exits = route.attrib["exitTimes"].split()
        if len(edges) != len(exits):
            raise ValueError(f"{vehicle.attrib['id']} 的路段与离开时刻数量不一致")
        entry = trip.depart
        observed = Counter()
        for edge, value in zip(edges, exits):
            leave = float(value)
            if leave < entry:
                break
            observed["internal" if edge.startswith(":") else edge] += leave - entry
            entry = leave
        else:
            if (entry == trip.arrival and all(observed[edge] > 0 for edge in EDGES)
                    and observed == trip.sections):
                yield vehicle.attrib["id"], trip


def summarize(trips, counts, limits):
    """全程、分段、车道和乘客统计都从核验通过的完整行程产生。"""
    totals = defaultdict(Counter)
    samples = defaultdict(lambda: [0, 0, 0.0, 0.0])
    for trip in trips:
        kind = trip.kind
        counts[kind, "complete"] += 1
        if trip.arrival >= END:
            counts[kind, "clearance"] += 1
        totals[kind].update(trip.sections)
        totals["ALL"].update(trip.sections)
        for edge in EDGES:
            samples[edge, "ALL"][0] += 1
        for lane, (seconds, speeds, loss) in trip.lanes.items():
            edge = lane.rsplit("_", 1)[0]
            samples[lane, kind][0] += 1
            for key in ((edge, "ALL"), (lane, kind)):
                data = samples[key]
                data[1] += seconds
                data[2] += speeds
                data[3] += loss

    def measures(location, kind, length):
        n, seconds, speeds, loss = samples[location, kind]
        if not n:
            return (location, kind, 0, *(None,) * 6)
        speed = speeds / seconds
        return (location, kind, n, speed, speed * 3.6, seconds / n,
                length / speed if speed else None, loss / n, loss)

    edges = [measures(edge, "ALL", limits[edge + "_0"][0]) for edge in EDGES]
    lanes = [measures(lane, kind, length) for kind in TYPES for lane, (length, _) in limits.items()]
    demand, times, edge_times = [], [], []
    for kind in TYPES:
        n = counts[kind, "complete"]
        actual = counts[kind, "actual"]
        demand.append((kind, counts[kind, "planned"], actual, counts[kind, "waiting"],
                       n, counts[kind, "clearance"], actual - n))
        seconds = totals[kind]
        values = (sum(seconds.values()), *(seconds[edge] for edge in EDGES), seconds["internal"])
        times.append(("→".join(EDGES), kind, n, *(v / n if n else None for v in values)))
    for edge in EDGES:
        for kind in ("ALL", *TYPES):
            n = samples[edge, "ALL"][0] if kind == "ALL" else counts[kind, "complete"]
            edge_times.append((edge, kind, n, totals[kind][edge] / n if n else None))
    return edges, lanes, demand, times, edge_times


def simulate(sumo, scenario, routes, seed):
    folder = routes.parent / f"seed_{seed}" / scenario
    folder.mkdir(parents=True)
    write_detectors(folder)
    network = ROOT / f"3lanes_{scenario}" / "sumo_files" / "net.net.xml"
    config = write_sumocfg(folder, network, routes, seed)
    trips, fcd, exits = folder / TRIPS, folder / FCD, folder / EXITS
    try:
        with (folder / "sumo.log").open("wb") as log:
            cmd = [sumo, "-c", config.name]
            blocked = {}
            if scenario == "open":
                blocked = borrowing.monitor_open(cmd, folder, log, BEGIN, END, SIM_END)
            else:
                result = subprocess.run(cmd, cwd=folder, stdout=log, stderr=subprocess.STDOUT)
                if result.returncode:
                    raise RuntimeError(f"SUMO 运行失败，请查看 {folder / 'sumo.log'}")
        # 原生汇总无法按实际发车时间筛选，只留作诊断。
        (folder / MEASURES).rename(folder / "measures.xml")
        plan, counts, candidates = read_trips(trips, folder / SNAPSHOT)
        limits = read_samples(fcd, candidates, network)
        valid = dict(complete_trips(exits, candidates))
        tables = summarize(valid.values(), counts, limits)
    finally:
        trips.unlink(missing_ok=True)
        fcd.unlink(missing_ok=True)
        exits.unlink(missing_ok=True)
        (folder / SNAPSHOT).unlink(missing_ok=True)
    return plan, tables, valid, blocked


def run_pair(sumo, routes, seed):
    """仅在同一种子内比对两个路网的计划车辆。"""
    reference = None
    results, trips = {}, {}
    for scenario, label in SCENARIOS.items():
        plan, results[label], trips[scenario], blocked = simulate(sumo, scenario, routes, seed)
        if scenario == "open":
            open_blocked = blocked
        if reference is not None and reference != plan:
            raise ValueError("两网的车辆编号、车型、计划发车时刻或速度因子不一致")
        reference = plan
    return results, borrowing.classify(trips["open"], trips["close"], open_blocked)


def run_group(sumo, output, batch):
    row, car, bus = batch
    folder = output / f"row_{row:05d}"
    folder.mkdir()
    routes = folder / "demand.rou.xml"
    write_routes(routes, car, bus)
    runs, cars = {}, {}
    for seed in SEEDS:
        try:
            runs[seed], cars[seed] = run_pair(sumo, routes, seed)
        except Exception as exc:
            raise RuntimeError(f"种子 {seed} 运行失败，{exc}") from exc
    return runs, cars
