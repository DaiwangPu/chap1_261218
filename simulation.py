"""每组流量生成一份车流定义，按固定随机种子在两个路网配对仿真。"""

import csv
import os
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path
from statistics import fmean

ROOT = Path(__file__).resolve().parent
BEGIN, END = 600, 4200
SEEDS = (101, 102, 103, 104, 105)
EDGES = ("E0", "E1", "E2")
SCENARIOS = {"close": "不开放", "open": "开放"}
TYPES = ("CAR", "BUS")
TRIPS, FCD, MEASURES = "trips.xml", "samples.csv", "run.measures.xml"
EXITS = "edge_exits.xml"


def write_xml(path, root):
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def write_routes(path, car, bus):
    root = ET.Element("routes")
    ET.SubElement(
        root, "vType", id="CAR", vClass="passenger", color="245,155,35",
        carFollowModel="Krauss", tau="1.2", sigma="0.5", accel="2.6", decel="4.5",
        speedDev="0.1", guiShape="passenger", length="5", minGap="2.5", maxSpeed="13.89",
        laneChangeModel="LC2013", lcKeepRight="0", lcContRight="0", lcSpeedGain="1",
    )
    ET.SubElement(
        root, "vType", id="BUS", vClass="bus", color="0,160,85",
        carFollowModel="IDM", guiShape="bus", length="12", minGap="2.5", tau="1.5",
        accel="1.2", decel="3.0", maxSpeed="13.89", speedDev="0",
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
    common = dict(file=MEASURES, begin=str(BEGIN), end=str(END),
                  period=str(END - BEGIN), edges=" ".join(EDGES), excludeEmpty="false")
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
        "fcd-output.attributes": "id,type,lane",
        "tripinfo-output": TRIPS,
        "tripinfo-output.write-unfinished": "true",
        "tripinfo-output.write-undeparted": "true",
        "vehroute-output": EXITS,
        "vehroute-output.exit-times": "true",
        "vehroute-output.internal": "true",
        "vehroute-output.write-unfinished": "true",
    })
    section("time", {"begin": 0, "end": END, "step-length": 1})
    section("report", {"no-step-log": "true"})
    section("fcd_device", {"device.fcd.begin": BEGIN})
    section("random_number", {"seed": seed})
    config = folder / "sumo.sumocfg"
    write_xml(config, root)
    return config


def read_trips(path):
    """用全程记录核对发车计划，仅选取在采集窗口内正常完成的行程。"""
    plan = {}
    counts = Counter()
    completed = {kind: {} for kind in TYPES}
    for trip in ET.parse(path).iter("tripinfo"):
        kind, depart = trip.attrib["vType"], float(trip.attrib["depart"])
        # 未入网车辆的 depart=-1，SUMO 将发车延迟累计至仿真结束。
        intended = round((END if depart < 0 else depart) - float(trip.attrib["departDelay"]), 3)
        plan[trip.attrib["id"]] = (kind, intended, trip.attrib["speedFactor"])
        if BEGIN <= intended < END:
            counts[kind, "planned"] += 1
        if BEGIN <= depart < END:
            counts[kind, "actual"] += 1
            arrival = float(trip.attrib["arrival"])
            if (depart < arrival < END and trip.get("vaporized", "") in ("", "false", "0")
                    and trip.get("departLane", "").startswith(EDGES[0] + "_")
                    and trip.get("arrivalLane", "").startswith(EDGES[-1] + "_")):
                completed[kind][trip.attrib["id"]] = float(trip.attrib["duration"])
        if depart < 0:
            counts[kind, "waiting"] += 1
    rows = [(kind, counts[kind, "planned"], counts[kind, "actual"], counts[kind, "waiting"])
            for kind in TYPES]
    return plan, rows, completed


def travel_times(completed, sections):
    """同一批完程车辆的实际全程、各路段及内部连接平均用时，单位为秒。"""
    rows = []
    for kind in TYPES:
        count = 0
        total = 0.0
        seconds = Counter()
        for vehicle, duration in completed[kind].items():
            observed = sections[vehicle]
            # 1 s 步长下，缺段或采样断开的行程（如传送）不参与平均。
            if not all(observed[edge] for edge in EDGES) or sum(observed.values()) != duration:
                continue
            count += 1
            total += duration
            seconds.update(observed)
        values = (total, *(seconds[edge] for edge in EDGES), seconds["internal"])
        rows.append(("→".join(EDGES), kind, count, *(v / count if count else None for v in values)))
    return rows


def read_edge_times(path, sections):
    """每段单独筛选在采集窗口内进入且正常驶出的车辆，无需完成整条路线。"""
    samples = defaultdict(list)
    for vehicle in ET.parse(path).iter("vehicle"):
        entry = float(vehicle.attrib["depart"])
        kind = vehicle.attrib["type"]
        observed = sections[vehicle.attrib["id"]]
        route = vehicle.find("route")
        edges = route.attrib["edges"].split()
        exits = route.attrib["exitTimes"].split()
        if len(edges) != len(exits):
            raise ValueError(f"{vehicle.attrib['id']} 的路段与离开时刻数量不一致")
        for edge, value in zip(edges, exits):
            leave = float(value)
            if leave < 0:  # 当前路段尚未驶出，已走完的前序路段仍计入
                break
            elapsed = leave - entry
            if edge in EDGES and BEGIN <= entry < leave < END and observed[edge] == elapsed:
                samples[edge, kind].append(elapsed)
                samples[edge, "ALL"].append(elapsed)
            # 即使是路口内部连接，也用其离开时刻作为下一段的进入时刻。
            entry = leave

    rows = []
    for edge in EDGES:
        for kind in ("ALL", *TYPES):
            times = samples[edge, kind]
            rows.append((edge, kind, len(times), fmean(times) if times else None))
    return rows


def read_samples(path):
    """按 1 秒步长累计实际在道时间，同一车辆反复换入同一车道只计一辆。"""
    vehicles = defaultdict(set)
    seconds = Counter()
    sections = defaultdict(Counter)
    with path.open(encoding="utf-8", newline="") as f:
        records = csv.reader(f, delimiter=";")
        next(records, None)
        for time, vehicle, kind, lane in records:
            if not BEGIN <= float(time) < END:
                continue
            edge = lane.rsplit("_", 1)[0]
            sections[vehicle]["internal" if edge.startswith(":") else edge] += 1
            if edge not in EDGES:
                continue
            for key in ((edge, "ALL"), (lane, kind)):
                vehicles[key].add(vehicle)
                seconds[key] += 1
    return (vehicles, seconds), sections


def read_measures(path, samples):
    vehicles, seconds = samples
    edges, lanes = [], []
    for interval in ET.parse(path).iter("interval"):
        if (float(interval.attrib["begin"]), float(interval.attrib["end"])) != (BEGIN, END):
            raise ValueError(f"{path} 的统计时段有误")
        kind = interval.attrib["id"]
        tag, rows = ("edge", edges) if kind == "ALL" else ("lane", lanes)
        for item in interval.iter(tag):
            key = (item.attrib["id"], kind)
            n = len(vehicles[key])
            values = (None,) * 6
            if n:
                speed = float(item.attrib["speed"])
                loss = float(item.attrib["timeLoss"])
                travel = item.get("traveltime")
                values = (speed, speed * 3.6, seconds[key] / n,
                          float(travel) if travel else None, loss / n, loss)
            rows.append((*key, n, *values))
    if len(edges) != len(EDGES) or len(lanes) != len(EDGES) * 3 * len(TYPES):
        raise ValueError(f"{path} 的路段或车道记录不完整")
    return edges, lanes


def simulate(sumo, scenario, routes, seed):
    folder = routes.parent / f"seed_{seed}" / scenario
    folder.mkdir(parents=True)
    write_detectors(folder)
    network = ROOT / f"3lanes_{scenario}" / "sumo_files" / "net.net.xml"
    config = write_sumocfg(folder, network, routes, seed)
    trips, fcd, exits = folder / TRIPS, folder / FCD, folder / EXITS
    try:
        with (folder / "sumo.log").open("wb") as log:
            result = subprocess.run([sumo, "-c", config.name], cwd=folder,
                                    stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f"SUMO 运行失败，请查看 {folder / 'sumo.log'}")
        # 归档批跑结果，避免日后用 GUI 重跑时覆盖。
        measures = (folder / MEASURES).rename(folder / "measures.xml")
        plan, demand, completed = read_trips(trips)
        samples, sections = read_samples(fcd)
        times = travel_times(completed, sections)
        edge_times = read_edge_times(exits, sections)
        edges, lanes = read_measures(measures, samples)
    finally:
        trips.unlink(missing_ok=True)
        fcd.unlink(missing_ok=True)
        exits.unlink(missing_ok=True)
    return plan, (edges, lanes, demand, times, edge_times)


def run_pair(sumo, routes, seed):
    """仅在同一种子内比对两个路网的计划车辆。"""
    reference = None
    results = {}
    for scenario, label in SCENARIOS.items():
        plan, results[label] = simulate(sumo, scenario, routes, seed)
        if reference is not None and reference != plan:
            raise ValueError("两网的车辆编号、车型、计划发车时刻或速度因子不一致")
        reference = plan
    return results


def run_group(sumo, output, batch):
    row, car, bus = batch
    folder = output / f"row_{row:05d}"
    folder.mkdir()
    routes = folder / "demand.rou.xml"
    write_routes(routes, car, bus)
    runs = {}
    for seed in SEEDS:
        try:
            runs[seed] = run_pair(sumo, routes, seed)
        except Exception as exc:
            raise RuntimeError(f"种子 {seed} 运行失败，{exc}") from exc
    return runs
