"""按开放场景的借道行为分组，在同一种子内逐车匹配不开放场景。"""

import os
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean

if os.environ.get("SUMO_HOME"):
    sys.path.append(str(Path(os.environ["SUMO_HOME"]) / "tools"))

import traci
import traci.constants as tc
from sumolib.miscutils import getFreeSocketPort

GROUPS = {
    "CAR_A": "从未借道",
    "CAR_B": "借道后最终回到普通车道",
    "CAR_C": "借道后沿公交车道到达",
    "CAR_D": "曾换出受阻（与B/C重叠）",
}
METRICS = ("全程行驶时间(s)", "全程延误(s)", "全程平均速度(km/h)")
FIELDS = (
    "分组", "定义", "开放社会车总数(辆)", "组内车辆数(辆)", "每次仿真平均组内车辆数(辆)",
    "占开放社会车比例(%)", "有车种子数", "组内受阻车辆数(辆)", "组内车均受阻时间(s)",
    *("开放全样本车均" + m for m in METRICS), "配对车辆数(辆)", "开放未配对数(辆)",
    *(prefix + m for m in METRICS for prefix in ("配对不开放车均", "配对开放车均", "配对变化量（开放减不开放）")),
)
VEHICLE_FIELDS = ("车辆ID", "开放分组", "CAR_D受阻标记", "换出受阻时间(s)", "配对成功",
                  *("开放" + m for m in METRICS), *("不开放" + m for m in METRICS))


def monitor_open(cmd, folder, log, begin, end, sim_end):
    """独立连接只读订阅 E0_0。按 1 秒步长统计向左换出意图与左侧阻挡同时出现的秒数。"""
    port = getFreeSocketPort()
    if port is None:
        raise RuntimeError("找不到可用的 TraCI 端口")
    blocked = Counter()
    with subprocess.Popen([*cmd, "--remote-port", str(port)], cwd=folder,
                          stdout=log, stderr=subprocess.STDOUT) as proc:
        try:
            if os.name == "nt":  # 避免 Windows 在 SUMO 尚未监听时触发较长的连接重试
                time.sleep(0.15)
            conn = traci.connect(port, host="127.0.0.1", proc=proc, waitBetweenRetries=0.1)
            conn.lane.subscribe("E0_0", [tc.LAST_STEP_VEHICLE_ID_LIST])
            conn.simulationStep(float(begin))
            for t in range(begin, sim_end):
                conn.simulationStep()
                ids = conn.lane.getSubscriptionResults("E0_0")[tc.LAST_STEP_VEHICLE_ID_LIST]
                for vehicle in ids:
                    if vehicle.startswith("car"):  # write_routes 中的 car1、car2 两条 flow
                        state = conn.vehicle.getLaneChangeState(vehicle, 1)[0]
                        if state & tc.LCA_LEFT and state & tc.LCA_BLOCKED_LEFT:
                            blocked[vehicle] += 1
                if t >= end and t % 60 == 0 and not conn.simulation.getMinExpectedNumber():
                    conn.simulationStep(float(sim_end))
                    break
            conn.close()
        finally:
            if proc.poll() is None:
                proc.terminate()
    if proc.returncode:
        raise RuntimeError(f"SUMO 运行失败，请查看 {folder / 'sumo.log'}")
    return blocked


@dataclass
class Car:
    vehicle: str
    group: str
    blocked: int
    opened: tuple
    closed: tuple | None

    def values(self):
        return (self.vehicle, self.group, int(self.blocked > 0), self.blocked, int(self.closed is not None),
                *self.opened, *(self.closed or (None,) * len(METRICS)))


def classify(opened, closed, blocked):
    cars = []
    for vehicle, trip in opened.items():
        if trip.kind != "CAR":
            continue
        used = any(lane.endswith("_0") for lane in trip.lanes)
        group = "CAR_A" if not used else ("CAR_C" if trip.arrival_lane == "E2_0" else "CAR_B")
        seconds = blocked.get(vehicle, 0)
        if seconds > trip.lanes.get("E0_0", (0,))[0]:
            raise ValueError(f"{vehicle} 的受阻秒数超过 E0_0 观测秒数")
        before = closed.get(vehicle)
        cars.append(Car(vehicle, group, seconds, trip.metrics(), before.metrics() if before else None))
    return cars


def summary(by_seed):
    """同一流量各次仿真合并，车辆等权。D 是附加标签，A+B+C 等于开放社会车数。"""
    total = sum(map(len, by_seed.values()))
    for group, definition in GROUPS.items():
        rows = []
        present = 0
        for cars in by_seed.values():
            selected = [c for c in cars if c.group == group or (group == "CAR_D" and c.blocked)]
            rows.extend(selected)
            present += bool(selected)
        n = len(rows)
        pairs = [c for c in rows if c.closed is not None]
        values = [group, definition, total, n, n / len(by_seed), 100 * n / total if total else None,
                  present, sum(c.blocked > 0 for c in rows), fmean(c.blocked for c in rows) if n else None]
        for i in range(len(METRICS)):
            values.append(fmean(c.opened[i] for c in rows) if n else None)
        values.extend((len(pairs), n - len(pairs)))
        for i in range(len(METRICS)):
            if pairs:
                before = fmean(c.closed[i] for c in pairs)
                after = fmean(c.opened[i] for c in pairs)
                values.extend((before, after, after - before))
            else:
                values.extend((None, None, None))
        yield tuple(round(x, 6) if isinstance(x, float) else x for x in values)
