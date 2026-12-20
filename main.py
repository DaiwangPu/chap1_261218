"""编辑 flow_batches.xlsx 后运行 python main.py。"""

import csv
import math
import os
import shutil
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from statistics import fmean

from openpyxl import load_workbook

import borrowing
from simulation import BEGIN, EDGES, END, ROOT, SCENARIOS, SEEDS, run_group

WORKERS = min(4, os.cpu_count() or 1)
HEADERS = ("社会车总流量（辆/h）", "公交车流量（辆/h）",
           "小汽车平均载客人数（人/辆）", "公交车平均载客人数（人/辆）")
BATCH = ("Excel行号", *HEADERS)
SEED_LABEL = "、".join(map(str, SEEDS))
WINDOW = ("实际发车起点（含）(s)", "实际发车终点（不含）(s)")
COMMON = ("公交道开放状态", *WINDOW)
METRICS = ("车型", "观测车辆数(辆)", "平均速度(m/s)", "平均速度(km/h)", "车均在道时间(s)",
           "估算全长行驶时间(s)", "车均延误(s/辆)", "累计延误(s)")
TRAVEL_METRICS = ("实际平均全程行驶时间(s)", *(f"{edge}平均行驶时间(s)" for edge in EDGES),
                  "路口内部平均行驶时间(s)")
EDGE_TIME = "实际平均行驶时间(s)"
PASSENGER_METRICS = ("总人均出行时间(s/人)", "社会车辆总人均出行时间(s/人)", "公交车人均出行时间(s/人)",
                     "小汽车估算完程人数(人)", "公交车估算完程人数(人)",
                     "全体乘客总出行时间(人·秒)", "社会车乘客总出行时间(人·秒)", "公交车乘客总出行时间(人·秒)")
FILES = {
    "edges.csv": (*COMMON, "路段", *METRICS),
    "lanes.csv": (*COMMON, "车道", *METRICS),
    "demand.csv": (*COMMON, "车型", "计划发车数(辆)", "实际入网数(辆)", "4200秒待入网数(辆)",
                   "有效完程数(辆)", "其中清空阶段完程数(辆)", "未完程或轨迹异常数(辆)"),
    "travel_times.csv": (*COMMON, "路线", "车型", "完程车辆数(辆)", *TRAVEL_METRICS),
    "edge_travel_times.csv": (*COMMON, "路段", "车型", "完整通过车辆数(辆)", EDGE_TIME),
    "passenger_times.csv": (*COMMON, "路线", "车型", "完程车辆数(辆)", *PASSENGER_METRICS),
    "edge_passenger_times.csv": (*COMMON, "路段", "车型", "完程车辆数(辆)", *PASSENGER_METRICS),
}


def comparison_fields(location, count, metrics):
    return (*WINDOW, location, "车型", "不开放" + count, "开放" + count,
            *(state + metric for metric in metrics
              for state in ("不开放", "开放", "变化量（开放减不开放）")),
            "不开放有车种子数", "开放有车种子数")


COMPARISONS = {
    "comparison.csv": (None, comparison_fields("路段或车道", "观测车辆数(辆)", METRICS[3:7])),
    "travel_time_comparison.csv": ("travel_times.csv", comparison_fields("路线", "完程车辆数(辆)", TRAVEL_METRICS)),
    "edge_travel_time_comparison.csv": (
        "edge_travel_times.csv", comparison_fields("路段", "完整通过车辆数(辆)", [EDGE_TIME])),
    "passenger_time_comparison.csv": (
        "passenger_times.csv", comparison_fields("路线", "完程车辆数(辆)", PASSENGER_METRICS)),
    "edge_passenger_time_comparison.csv": (
        "edge_passenger_times.csv", comparison_fields("路段", "完程车辆数(辆)", PASSENGER_METRICS)),
}


def number(value, row, name):
    try:
        result = float(value)
    except (ValueError, TypeError):
        result = math.nan
    if isinstance(value, bool) or not math.isfinite(result) or result < 0:
        raise ValueError(f"第 {row} 行的{name}须填写非负数字")
    return result


def read_batches(path):
    book = load_workbook(path, read_only=True)
    try:
        rows = book.worksheets[0].iter_rows(max_col=len(HEADERS), values_only=True)
        header = next(rows, ())
        if header != HEADERS:
            raise ValueError(f"请检查输入表首行，列名应为 {'、'.join(HEADERS)}")
        batches = []
        for row, values in enumerate(rows, 2):
            if all(value is None for value in values):
                continue
            car, bus, car_load, bus_load = (number(value, row, name)
                                            for value, name in zip(values, HEADERS))
            if bus > 3600000 or car > 7200000:
                raise ValueError(f"第 {row} 行的平均车头时距短于 SUMO 的 1 毫秒时间精度")
            batches.append((row, car, bus, car_load, bus_load))
        if not batches:
            raise ValueError("请在 flow_batches.xlsx 第 2 行起填写两类车的流量和平均载客人数")
        return batches
    finally:
        book.close()


def find_sumo():
    binary = shutil.which("sumo")
    if binary:
        return binary
    home = Path(os.environ.get("SUMO_HOME", "")) / "bin" / "sumo.exe"
    if home.is_file():
        return str(home.resolve())
    raise FileNotFoundError("未找到 SUMO，请设置 SUMO_HOME 或将 sumo 加入 PATH")


def passenger_times(times, car_load, bus_load):
    """按路线或路段分别计算。只用分车型记录，避免重复计入 ALL。"""
    groups = {}
    for location, kind, count, duration, *_ in times:
        if kind != "ALL":
            groups.setdefault(location, {})[kind] = (count, duration)
    rows = []
    for location, trips in groups.items():
        cars, car_time = trips["CAR"]
        buses, bus_time = trips["BUS"]
        car_people, bus_people = cars * car_load, buses * bus_load
        people = car_people + bus_people
        car_total = car_time * car_people if car_people else 0
        bus_total = bus_time * bus_people if bus_people else 0
        total = car_total + bus_total
        rows.append((location, "ALL", cars + buses, total / people if people else None,
                     car_time if car_people else None, bus_time if bus_people else None,
                     car_people, bus_people, total, car_total, bus_total))
    return rows


def mean_table(tables, key_size):
    """按位置和车型对齐，每个种子权重相同。缺测不补零，也不缩小分母。"""
    indexed = [{row[:key_size]: row[key_size:] for row in table} for table in tables]
    keys = indexed[0].keys()
    if any(m.keys() != keys or len(m) != len(t) for m, t in zip(indexed, tables)):
        raise ValueError("不同种子的统计记录缺失或重复")
    result = []
    for key in keys:
        rows = [m[key] for m in indexed]
        means = [None if None in col else round(fmean(col), 6) for col in zip(*rows)]
        if key_size == 2:  # 路段、车道和全程表的第一项数值是车辆数
            means.append(sum(row[0] > 0 for row in rows))
        result.append((*key, *means))
    return result


def average_group(runs):
    if runs.keys() != set(SEEDS):
        raise ValueError("随机种子不完整，无法汇总")
    results = {}
    for label in SCENARIOS.values():
        tables = zip(*(runs[seed][label] for seed in SEEDS))
        results[label] = tuple(mean_table(rows, 1 if name == "demand.csv" else 2)
                               for name, rows in zip(FILES, tables))
    return results


def compare(results, source=None):
    """按位置和车型配对。任一场景缺样本时，指标差值留空。"""
    def by_location(scenario):
        tables = dict(zip(FILES, results[SCENARIOS[scenario]]))
        rows = tables[source] if source else tables["edges.csv"] + tables["lanes.csv"]
        return {row[:2]: row[2:] for row in rows}

    metrics = slice(1, -1) if source else slice(2, 6)
    opened = by_location("open")
    for key, before in by_location("close").items():
        after = opened[key]
        values = [*key, before[0], after[0]]
        for a, b in zip(before[metrics], after[metrics]):
            values.extend((a, b, None if a is None or b is None else round(b - a, 6)))
        yield (*values, before[-1], after[-1])


def write_tables(writers, batch, results):
    for scenario, tables in results.items():
        for name, rows in zip(FILES, tables):
            writers[name].writerows((*batch, scenario, BEGIN, END, *row) for row in rows)


def main():
    sumo = find_sumo()
    batches = read_batches(ROOT / "flow_batches.xlsx")
    output = ROOT / "results" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output.mkdir(parents=True)
    details = output / "by_seed"
    details.mkdir()
    print(f"共 {len(batches)} 组，每组 {len(SEEDS)} 个种子、{len(SCENARIOS)} 个场景，"
          f"合计 {len(batches) * len(SEEDS) * len(SCENARIOS)} 次仿真。输出目录 {output}", flush=True)
    failed = 0
    with ExitStack() as stack:
        files = []

        def open_csv(path, header):
            f = stack.enter_context(path.open("w", newline="", encoding="utf-8-sig"))
            files.append(f)
            writer = csv.writer(f)
            writer.writerow(header)
            return writer

        groups = open_csv(output / "car_borrowing.csv", (*BATCH, "随机种子组", *WINDOW, *borrowing.FIELDS))
        seed_groups = open_csv(details / "car_borrowing.csv", (*BATCH, "随机种子", *WINDOW, *borrowing.FIELDS))
        vehicles = open_csv(details / "car_borrowing_vehicles.csv", (*BATCH, "随机种子", *borrowing.VEHICLE_FIELDS))
        summary, raw = {}, {}
        for name, fields in FILES.items():
            extra = () if name == "demand.csv" else ("有车种子数",)
            summary[name] = open_csv(output / name, (*BATCH, "随机种子组", *fields, *extra))
            raw[name] = open_csv(details / name, (*BATCH, "随机种子", *fields))
        comparisons = {source: open_csv(output / name, (*BATCH, "随机种子组", *fields))
                       for name, (source, fields) in COMPARISONS.items()}

        # 并行仿真，按 Excel 顺序写入。中断后取消尚未开始的批次。
        pool = ThreadPoolExecutor(max_workers=WORKERS)
        stack.callback(pool.shutdown, cancel_futures=True)
        jobs = deque(pool.submit(run_group, sumo, output, batch[:3]) for batch in batches)
        for index, batch in enumerate(batches, 1):
            progress = f"[{index}/{len(batches)}] Excel 第 {batch[0]} 行"
            try:
                runs, cars = jobs.popleft().result()
                for pair in runs.values():
                    for label, tables in pair.items():
                        data = dict(zip(FILES, tables))
                        pair[label] = (*tables, passenger_times(data["travel_times.csv"], *batch[3:]),
                                       passenger_times(data["edge_travel_times.csv"], *batch[3:]))
                results = average_group(runs)
            except Exception as exc:
                failed += 1
                message = f"{progress} 失败，{exc}"
                with (output / "errors.log").open("a", encoding="utf-8") as log:
                    print(message, file=log)
                print(message, flush=True)
                continue
            for seed, pair in runs.items():
                write_tables(raw, (*batch, seed), pair)
                seed_groups.writerows((*batch, seed, BEGIN, END, *row)
                                      for row in borrowing.summary({seed: cars[seed]}))
                vehicles.writerows((*batch, seed, *car.values()) for car in cars[seed])
            write_tables(summary, (*batch, SEED_LABEL), results)
            prefix = (*batch, SEED_LABEL, BEGIN, END)
            groups.writerows((*prefix, *row) for row in borrowing.summary(cars))
            for source, writer in comparisons.items():
                writer.writerows((*prefix, *row) for row in compare(results, source))
            for f in files:
                f.flush()
            print(f"{progress} 完成，{len(SEEDS)} 个种子均已配对并汇总", flush=True)
    if failed:
        raise SystemExit(f"{failed} 组未通过，请检查 {output / 'errors.log'}")
    print(f"全部完成，结果保存在 {output}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
