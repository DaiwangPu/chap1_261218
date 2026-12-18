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

from openpyxl import load_workbook

from simulation import BEGIN, END, ROOT, SCENARIOS, run_pair

WORKERS = min(4, os.cpu_count() or 1)
HEADERS = ("社会车总流量（辆/h）", "公交车流量（辆/h）", "随机种子（选填）")
BATCH = ("Excel行号", *HEADERS[:2], "随机种子")
WINDOW = ("采集开始(s)", "采集结束(s)")
COMMON = (*BATCH, "公交道开放状态", *WINDOW)
METRICS = ("车型", "观测车辆数(辆)", "平均速度(m/s)", "平均速度(km/h)", "车均在道时间(s)",
           "估算全长行驶时间(s)", "车均延误(s/辆)", "累计延误(s)")
FILES = {
    "edges.csv": (*COMMON, "路段", *METRICS),
    "lanes.csv": (*COMMON, "车道", *METRICS),
    "demand.csv": (*COMMON, "车型", "计划发车数(辆)", "实际入网数(辆)", "结束时待入网数(辆)"),
}
COMPARISON = (*BATCH, *WINDOW, "路段或车道", "车型", "不开放观测车辆数(辆)", "开放观测车辆数(辆)",
              *(state + metric for metric in METRICS[3:7]
                for state in ("不开放", "开放", "变化量（开放减不开放）")))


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
        rows = book.worksheets[0].iter_rows(max_col=3, values_only=True)
        header = next(rows, ())
        if header[:2] != HEADERS[:2] or header[2] not in (None, HEADERS[2]):
            raise ValueError(f"请检查输入表首行，列名应为 {'、'.join(HEADERS)}")
        batches = []
        for row, (car, bus, seed) in enumerate(rows, 2):
            if car is None and bus is None and seed is None:
                continue
            car = number(car, row, "社会车总流量")
            bus = number(bus, row, "公交车流量")
            seed = number(42 if seed is None else seed, row, "随机种子")
            if not seed.is_integer() or seed > 2147483647:
                raise ValueError(f"第 {row} 行随机种子应为 0 至 2147483647 的整数")
            if bus > 3600000 or car > 7200000:
                raise ValueError(f"第 {row} 行的平均车头时距短于 SUMO 的 1 毫秒时间精度")
            batches.append((row, car, bus, int(seed)))
        if not batches:
            raise ValueError("请在 flow_batches.xlsx 第 2 行起填写两项流量")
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


def compare(results):
    """按位置和车型配对。任一场景缺样本时，指标差值留空。"""
    def by_location(scenario):
        edges, lanes, _ = results[SCENARIOS[scenario]]
        return {row[:2]: row[2:] for row in edges + lanes}

    opened = by_location("open")
    for key, before in by_location("close").items():
        after = opened[key]
        values = [*key, before[0], after[0]]
        for a, b in zip(before[2:6], after[2:6]):
            values.extend((a, b, None if a is None or b is None else round(b - a, 6)))
        yield values


def main():
    sumo = find_sumo()
    batches = read_batches(ROOT / "flow_batches.xlsx")
    output = ROOT / "results" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output.mkdir(parents=True)
    print(f"共 {len(batches)} 组，每组运行两个场景。输出目录 {output}", flush=True)
    failed = 0
    with ExitStack() as stack:
        writers, files = {}, []
        for name, fields in {**FILES, "comparison.csv": COMPARISON}.items():
            f = stack.enter_context((output / name).open("w", newline="", encoding="utf-8-sig"))
            files.append(f)
            writers[name] = csv.writer(f)
            writers[name].writerow(fields)

        # 并行仿真，按 Excel 顺序写入。中断后取消尚未开始的批次。
        pool = ThreadPoolExecutor(max_workers=WORKERS)
        stack.callback(pool.shutdown, cancel_futures=True)
        jobs = deque(pool.submit(run_pair, sumo, output, batch) for batch in batches)
        for index, batch in enumerate(batches, 1):
            progress = f"[{index}/{len(batches)}] Excel 第 {batch[0]} 行"
            try:
                results = jobs.popleft().result()
            except Exception as exc:
                failed += 1
                message = f"{progress} 失败，{exc}"
                with (output / "errors.log").open("a", encoding="utf-8") as log:
                    print(message, file=log)
                print(message, flush=True)
                continue
            for scenario, tables in results.items():
                for name, rows in zip(FILES, tables):
                    writers[name].writerows((*batch, scenario, BEGIN, END, *row) for row in rows)
            writers["comparison.csv"].writerows((*batch, BEGIN, END, *r) for r in compare(results))
            for f in files:
                f.flush()
            print(f"{progress} 完成，计划车辆一致", flush=True)
    if failed:
        raise SystemExit(f"{failed} 组未通过，请检查 {output / 'errors.log'}")
    print(f"全部完成，结果保存在 {output}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
