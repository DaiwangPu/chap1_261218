"""编辑 flow_batches.xlsx 后运行 python main.py。"""

import math
import os
import shutil
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from statistics import fmean, variance

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from simulation import LANES, QUEUE_LANES, ROOT, SCENARIOS, SECTIONS, SECTION_TYPES, SEEDS, run_group

WORKERS = min(8, os.cpu_count() or 1)
HEADERS = ("社会车总流量（辆/h）", "公交车流量（辆/h）",
           "小汽车平均载客人数（人/辆）", "公交车平均载客人数（人/辆）")
DIFF_LABEL = "开放减不开放"
LABELS = {"ALL": "全部", "BUS": "公交车", "CAR": "社会车"}
COLUMNS = tuple(title.replace("（", "\n（") for title in (
    "输入行号", "社会车流量（辆/h）", "公交流量（辆/h）", "车型", "对比项",
    "观测车辆数（辆）", "平均实际行驶时间（s）", "车辆时间个体方差（s²）",
    "车均时间种子间方差（s²）", "平均行驶速度（km/h）",
    "乘客出行总时间（人·s）", "总时间种子间方差（人²·s²）",
    "人均出行时间（s）", "乘客时间个体方差（s²）", "人均时间种子间方差（s²）",
    "小汽车载客量（人/辆）", "公交车载客量（人/辆）", "车均估算延误（s）",
))
WIDTHS = (12, 15, 14, 11, 17, 15, 19, 19, 20, 17, 21, 26, 16, 19, 20, 16, 16, 17)
BORROWING_COLUMNS = (*COLUMNS[:3], "随机种子", "观测社会车数\n（辆）", "借道社会车数\n（去重，辆）",
                     "沿 E0_0 驶出社会车数\n（辆）", "换入 E0_0\n（次）", "换出 E0_0\n（次）")
QUEUE_COLUMNS = (*COLUMNS[:3], "随机种子", "对比项", *(f"{name}\n（m）" for name in QUEUE_LANES))
QUEUE_SHEETS = {"average": "平均排队长度", "mean_peak": "周期平均最大排队长度",
                "maximum": "最大排队长度", "p95": "周期最大排队长度P95"}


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


def avg(data):
    """有种子缺少结果时，均值留空。"""
    return None if None in data else fmean(data)


def across_seeds(rows):
    """个体方差按种子等权平均，种子间方差对各次仿真的时间指标计算。"""
    count, duration, var, speed, total, per_person, passenger_var, delay = zip(*rows, strict=True)

    def between(data):
        return None if None in data or len(data) < 2 else variance(data)

    return (avg(count), avg(duration), avg(var), between(duration), avg(speed),
            avg(total), between(total), avg(per_person), avg(passenger_var), between(per_person),
            avg(delay))


def compare(runs):
    if runs.keys() != set(SEEDS):
        raise ValueError("随机种子不完整，无法汇总")
    for section, kinds in SECTION_TYPES.items():
        for kind in kinds:
            before, after = (across_seeds([runs[seed][scenario][section, kind] for seed in SEEDS])
                             for scenario in ("close", "open"))
            change = tuple(None if a is None or b is None else b - a for a, b in zip(before, after))
            yield section, LABELS[kind], (before, after, change)


def compare_queues(queues, metric):
    """每组先列各车道的种子均值，再列各次配对结果。"""
    def scenario_row(seeds, scenario):
        stats = [queues[s][scenario] for s in seeds]
        lengths = [getattr(item, metric) for item in stats]
        row = tuple(avg([values[name] for values in lengths]) for name in QUEUE_LANES)
        return row, fmean(item.cycle_count for item in stats)

    for label in ("均值", *SEEDS):
        seeds = SEEDS if label == "均值" else (label,)
        before, n_before = scenario_row(seeds, "close")
        after, n_after = scenario_row(seeds, "open")
        change = tuple(None if a is None or b is None else b - a for a, b in zip(before, after))
        if metric != "average":
            before += (n_before,)
            after += (n_after,)
            change += (None,)
        yield label, (before, after, change)


def save_report(path, batches):
    book = Workbook()
    book.remove(book.active)
    header = Font(name="微软雅黑", size=10, color="FFFFFF", bold=True)
    normal = Font(name="微软雅黑", size=10, color="20344A")
    bold = Font(name="微软雅黑", size=10, color="125955", bold=True)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    right = Alignment(horizontal="right", vertical="center")

    def add_sheet(name, columns, widths, freeze):
        sheet = book.create_sheet(name)
        sheet.freeze_panes = freeze
        sheet.sheet_format.defaultRowHeight = 18
        sheet.row_dimensions[1].height = 48
        sheet.append(columns)
        for i, (cell, width) in enumerate(zip(sheet[1], widths), 1):
            sheet.column_dimensions[cell.column_letter].width = width
            cell.font, cell.alignment = header, center
            highlight = 12 <= i <= 14 if name in QUEUE_SHEETS.values() else 11 <= i <= 15
            cell.fill = PatternFill("solid", fgColor="156860" if highlight else "203C59")
        return sheet

    for name in SECTIONS:
        add_sheet(name, COLUMNS, WIDTHS, "F2")
    lane = add_sheet("开放借道", BORROWING_COLUMNS, (*WIDTHS[:3], 13, 17, 17, 24, 15, 15), "E2")
    for name in LANES:
        add_sheet(name, COLUMNS, WIDTHS, "F2")
    for metric, name in QUEUE_SHEETS.items():
        columns = QUEUE_COLUMNS if metric == "average" else (*QUEUE_COLUMNS, "完整周期数")
        widths = (*WIDTHS[:3], 13, 17, *(15,) * 6, *(19,) * 3, 15)
        add_sheet(name, columns, widths, "F2")

    labels = (SCENARIOS["close"], SCENARIOS["open"], DIFF_LABEL)
    for batch, rows, borrowing, queues in batches:
        for section, kind, values in rows:
            for label, data in zip(labels, values):
                book[section].append((*batch[:3], kind, label, *data[:-1], *batch[3:], data[-1]))
        counts = [borrowing[seed] for seed in SEEDS]
        lane.append((*batch[:3], "均值", *map(fmean, zip(*counts, strict=True))))
        for seed, values in zip(SEEDS, counts):
            lane.append((*batch[:3], seed, *values))
        for metric, name in QUEUE_SHEETS.items():
            for seed, values in compare_queues(queues, metric):
                for label, data in zip(labels, values):
                    book[name].append((*batch[:3], seed, label, *data))

    summary_fill = PatternFill("solid", fgColor="E1F3EF")
    open_fill = PatternFill("solid", fgColor="F1F5FA")
    for sheet in book:
        sheet.auto_filter.ref = sheet.dimensions
        is_queue = sheet.title in QUEUE_SHEETS.values()
        centered = (1, 4) if sheet is lane else (1, 4, 5)
        for row in sheet.iter_rows(min_row=2):
            summary = row[3].value == "均值" if sheet is lane else row[4].value == DIFF_LABEL
            for cell in row:
                cell.font = bold if summary else normal
                cell.alignment = center if cell.column in centered else right
                if summary:
                    cell.fill = summary_fill
                elif sheet is not lane and row[4].value == SCENARIOS["open"]:
                    cell.fill = open_fill
                if sheet is lane:
                    if cell.column >= 5:
                        cell.number_format = "#,##0.0" if summary else "#,##0"
                elif is_queue and cell.column == 15:
                    cell.number_format = "General"
                elif cell.column == 6 and not is_queue:
                    cell.number_format = "#,##0.0"
                elif 6 <= cell.column <= 15 or cell.column == 18:
                    small = cell.value is not None and 0 < abs(cell.value) < 0.001
                    cell.number_format = "#,##0.000000" if small else "#,##0.000"
    book.save(path)


def main():
    sumo = find_sumo()
    batches = read_batches(ROOT / "flow_batches.xlsx")
    output = ROOT / "results" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    output.mkdir(parents=True)
    print(f"共 {len(batches)} 组，合计 {len(batches) * len(SEEDS) * len(SCENARIOS)} 次仿真。"
          f"输出目录 {output}", flush=True)
    results = []
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        jobs = [pool.submit(run_group, sumo, output / "runs", batch) for batch in batches]
        for index, (batch, job) in enumerate(zip(batches, jobs), 1):
            progress = f"[{index}/{len(batches)}] Excel 第 {batch[0]} 行"
            try:
                runs, borrowing, queues = job.result()
                results.append((batch, list(compare(runs)), borrowing, queues))
            except KeyboardInterrupt:
                for task in jobs:
                    task.cancel()
                raise
            except Exception as exc:
                message = f"{progress} 失败，{exc}"
                with (output / "errors.log").open("a", encoding="utf-8") as log:
                    print(message, file=log)
                print(message, flush=True)
                continue
            print(f"{progress} 完成", flush=True)
    failed = len(batches) - len(results)
    if results:
        path = output / ("路段对比_部分完成.xlsx" if failed else "路段对比.xlsx")
        save_report(path, results)
        print(f"已保存 {path}")
    if failed:
        raise SystemExit(f"{failed} 组未通过，请检查 {output / 'errors.log'}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
