"""生成一份车流，在两个 SUMO 路网中分别运行并校验需求。"""

import csv
import os
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BEGIN, END = 600, 4200
EDGES = ("E0", "E1", "E2")
SCENARIOS = {"close": "不开放", "open": "开放"}
TYPES = ("CAR", "BUS")
TRIPS, FCD, MEASURES = "trips.xml", "samples.csv", "run.measures.xml"


def write_xml(path, root):
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def write_routes(path, car, bus):
    root = ET.Element("routes")
    ET.SubElement(root, "vType", id="CAR", vClass="passenger")
    ET.SubElement(root, "vType", id="BUS", vClass="bus")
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
    })
    section("time", {"begin": 0, "end": END, "step-length": 1})
    section("report", {"no-step-log": "true"})
    section("fcd_device", {"device.fcd.begin": BEGIN})
    section("random_number", {"seed": seed})
    config = folder / "sumo.sumocfg"
    write_xml(config, root)
    return config


def read_demand(path):
    """仅用 tripinfo 对照输入计划及入网数，不使用整次行程指标。"""
    plan = {}
    counts = Counter()
    for trip in ET.parse(path).iter("tripinfo"):
        kind, depart = trip.attrib["vType"], float(trip.attrib["depart"])
        # 未入网车辆的 depart=-1，SUMO 将发车延迟累计至仿真结束。
        intended = round((END if depart < 0 else depart) - float(trip.attrib["departDelay"]), 3)
        plan[trip.attrib["id"]] = (kind, intended, trip.attrib["speedFactor"])
        if BEGIN <= intended < END:
            counts[kind, "planned"] += 1
        if BEGIN <= depart < END:
            counts[kind, "actual"] += 1
        if depart < 0:
            counts[kind, "waiting"] += 1
    rows = [(kind, counts[kind, "planned"], counts[kind, "actual"], counts[kind, "waiting"])
            for kind in TYPES]
    return plan, rows


def read_samples(path):
    """按 1 秒步长累计实际在道时间，同一车辆反复换入同一车道只计一辆。"""
    vehicles = defaultdict(set)
    seconds = Counter()
    with path.open(encoding="utf-8", newline="") as f:
        records = csv.reader(f, delimiter=";")
        next(records, None)
        for time, vehicle, kind, lane in records:
            edge = lane.partition("_")[0]
            if edge not in EDGES or not BEGIN <= float(time) < END:
                continue
            for key in ((edge, "ALL"), (lane, kind)):
                vehicles[key].add(vehicle)
                seconds[key] += 1
    return vehicles, seconds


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
                values = (speed, round(speed * 3.6, 6), round(seconds[key] / n, 6),
                          float(travel) if travel else None, round(loss / n, 6), loss)
            rows.append((*key, n, *values))
    if len(edges) != len(EDGES) or len(lanes) != len(EDGES) * 3 * len(TYPES):
        raise ValueError(f"{path} 的路段或车道记录不完整")
    return edges, lanes


def simulate(sumo, scenario, routes, seed):
    folder = routes.parent / scenario
    folder.mkdir()
    write_detectors(folder)
    network = ROOT / f"3lanes_{scenario}" / "sumo_files" / "net.net.xml"
    config = write_sumocfg(folder, network, routes, seed)
    trips, fcd = folder / TRIPS, folder / FCD
    try:
        with (folder / "sumo.log").open("wb") as log:
            result = subprocess.run([sumo, "-c", config.name], cwd=folder,
                                    stdout=log, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f"SUMO 运行失败，请查看 {folder / 'sumo.log'}")
        # 归档批跑结果，避免日后用 GUI 重跑时覆盖。
        measures = (folder / MEASURES).rename(folder / "measures.xml")
        plan, demand = read_demand(trips)
        edges, lanes = read_measures(measures, read_samples(fcd))
    finally:
        trips.unlink(missing_ok=True)
        fcd.unlink(missing_ok=True)
    return plan, (edges, lanes, demand)


def run_pair(sumo, output, batch):
    row, car, bus, seed = batch
    folder = output / f"row_{row:05d}"
    folder.mkdir()
    routes = folder / "demand.rou.xml"
    write_routes(routes, car, bus)
    reference = None
    results = {}
    for scenario, label in SCENARIOS.items():
        plan, results[label] = simulate(sumo, scenario, routes, seed)
        if reference is not None and reference != plan:
            raise ValueError("两网的车辆编号、车型、计划发车时刻或速度因子不一致")
        reference = plan
    return results
