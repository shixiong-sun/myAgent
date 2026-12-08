#!/usr/bin/env python3
"""把 flutter test --reporter json 的结果 + 用例元数据整理成 Excel。

用法：python3 scripts/build_excel.py
产物：build/APP功能测试报告.xlsx
"""
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
META = json.loads((BUILD / "test_cases_meta.json").read_text())

# ---- 解析 JSON reporter ----
starts = {}      # testID -> {name, time, suiteID}
dones = {}       # testID -> {result, time}
suites = {}      # suiteID -> path
for line in (BUILD / "test_results.json").read_text().splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        continue
    t = e.get("type")
    if t == "suite":
        suites[e["suite"]["id"]] = e["suite"]["path"]
    elif t == "testStart":
        te = e["test"]
        starts[te["id"]] = {"name": te["name"], "time": e["time"], "suite": te.get("suiteID")}
    elif t == "testDone":
        dones[e["testID"]] = {"result": e.get("result"), "time": e["time"],
                              "skipped": e.get("skipped", False)}

RESULT_CN = {"success": "通过", "failure": "失败", "error": "错误"}
ID_RE = re.compile(r"\b((?:CFG|PATH|ERR|SLB|SCL|THO|PTM|STI|SISO|GRP|UI|REC)-\d{2})\b")

# 按 ID 建索引；同名 ID 在一次运行里只会出现一次
by_id = {}
for m in META:
    by_id[m["id"]] = m

rows = []
unmatched = []
for tid, done in dones.items():
    st = starts.get(tid, {})
    name = st.get("name", "")
    mm = ID_RE.search(name)
    if not mm:
        continue  # loading 事件等
    cid = mm.group(1)
    meta = by_id.get(cid)
    if not meta:
        unmatched.append(name)
        continue
    ms = max(0, round(done["time"] - st.get("time", done["time"])))
    result = RESULT_CN.get(done["result"], done["result"])
    if done.get("skipped"):
        result = "跳过"
    rows.append({
        "id": cid, "module": meta["module"], "name": meta["name"],
        "given": meta["given"], "expect": meta["expect"],
        "result": result, "ms": ms,
        "file": Path(suites.get(st.get("suite"), "")).name,
    })

# 补上没跑到的用例（理论上没有）
ran_ids = {r["id"] for r in rows}
for m in META:
    if m["id"] not in ran_ids:
        rows.append({"id": m["id"], "module": m["module"], "name": m["name"],
                     "given": m["given"], "expect": m["expect"],
                     "result": "未执行", "ms": 0, "file": m["file"]})

rows.sort(key=lambda r: (r["module"], r["id"]))

# ---- 样式 ----
HEAD_FILL = PatternFill("solid", fgColor="1F4E78")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=11)
PASS_FILL = PatternFill("solid", fgColor="E2EFDA")
FAIL_FILL = PatternFill("solid", fgColor="FCE4D6")
ERR_FILL = PatternFill("solid", fgColor="FFF2CC")
TITLE_FONT = Font(bold=True, size=14, color="1F4E78")
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center")
LEFT = Alignment(horizontal="left", vertical="center", wrap_text=True)

HEADERS = ["用例编号", "功能模块", "用例名称", "前置条件/输入", "预期结果", "实际结果", "耗时(ms)", "所在文件"]


def style_header(ws, row=1):
    for c in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=row, column=c)
        cell.fill = HEAD_FILL
        cell.font = HEAD_FONT
        cell.alignment = CENTER
        cell.border = BORDER


def write_detail(ws, data, title=None):
    r = 1
    if title:
        ws.cell(1, 1, title).font = TITLE_FONT
        r = 3
    for i, h in enumerate(HEADERS, 1):
        ws.cell(r, i, h)
    style_header(ws, r)
    for j, d in enumerate(data, r + 1):
        vals = [d["id"], d["module"], d["name"], d["given"], d["expect"],
                d["result"], d["ms"], d["file"]]
        for i, v in enumerate(vals, 1):
            cell = ws.cell(j, i, v)
            cell.border = BORDER
            cell.alignment = LEFT if i in (3, 4, 5, 8) else CENTER
        fill = PASS_FILL if d["result"] == "通过" else ERR_FILL if d["result"] == "跳过" else FAIL_FILL
        ws.cell(j, 6).fill = fill
    widths = [12, 18, 26, 24, 22, 10, 11, 26]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(r + 1, 1)


wb = Workbook()

# ---- 汇总页 ----
ws = wb.active
ws.title = "测试汇总"
ws.cell(1, 1, "myAgent 手机端 APP 功能测试报告").font = Font(bold=True, size=16, color="1F4E78")
ws.cell(2, 1, f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}　|　测试命令：flutter test --reporter json").font = Font(size=10, color="666666")

total = len(rows)
passed = sum(1 for r in rows if r["result"] == "通过")
failed = sum(1 for r in rows if r["result"] == "失败")
errors = sum(1 for r in rows if r["result"] == "错误")
skipped = sum(1 for r in rows if r["result"] == "跳过")
notrun = sum(1 for r in rows if r["result"] == "未执行")
total_ms = sum(r["ms"] for r in rows)

overview = [
    ("用例总数", total), ("通过", passed), ("失败", failed), ("错误", errors),
    ("跳过", skipped), ("未执行", notrun),
    ("通过率", f"{passed / total * 100:.1f}%" if total else "0%"),
    ("累计耗时(ms)", total_ms),
]
for i, (k, v) in enumerate(overview, 4):
    ws.cell(i, 1, k).font = Font(bold=True)
    ws.cell(i, 2, v)
    if k in ("通过", "失败", "错误", "跳过", "未执行"):
        ws.cell(i, 2).fill = {"通过": PASS_FILL, "失败": FAIL_FILL, "错误": ERR_FILL,
                              "跳过": ERR_FILL, "未执行": ERR_FILL}[k]

# 分模块统计表
start = 14
ws.cell(start, 1, "各模块统计").font = TITLE_FONT
mod_headers = ["功能模块", "用例数", "通过", "失败", "错误", "跳过", "通过率", "平均耗时(ms)"]
for i, h in enumerate(mod_headers, 1):
    ws.cell(start + 1, i, h)
for c in range(1, len(mod_headers) + 1):
    cell = ws.cell(start + 1, c)
    cell.fill = HEAD_FILL
    cell.font = HEAD_FONT
    cell.alignment = CENTER
    cell.border = BORDER

modules = []
for m in META:
    if m["module"] not in modules:
        modules.append(m["module"])
rr = start + 2
for mod in modules:
    sub = [r for r in rows if r["module"] == mod]
    p = sum(1 for r in sub if r["result"] == "通过")
    f = sum(1 for r in sub if r["result"] == "失败")
    e = sum(1 for r in sub if r["result"] == "错误")
    s = sum(1 for r in sub if r["result"] == "跳过")
    avg = round(sum(r["ms"] for r in sub) / len(sub), 1) if sub else 0
    vals = [mod, len(sub), p, f, e, s, f"{p / len(sub) * 100:.0f}%" if sub else "0%", avg]
    for i, v in enumerate(vals, 1):
        cell = ws.cell(rr, i, v)
        cell.border = BORDER
        cell.alignment = LEFT if i == 1 else CENTER
    rr += 1
ws.column_dimensions["A"].width = 24
ws.column_dimensions["B"].width = 14
for col in "CDEFGH":
    ws.column_dimensions[col].width = 14

# ---- 全部明细页 ----
write_detail(wb.create_sheet("全部用例明细"), rows, "全部 550 个用例明细")

# ---- 每模块一页 ----
for mod in modules:
    sub = [r for r in rows if r["module"] == mod]
    sheet = wb.create_sheet(mod[:31])
    write_detail(sheet, sub, f"{mod} — {len(sub)} 个用例")

out = BUILD / "APP功能测试报告.xlsx"
wb.save(out)
print(f"已生成：{out}")
print(f"用例 {total} | 通过 {passed} | 失败 {failed} | 错误 {errors} | 跳过 {skipped}")
if unmatched:
    print(f"未匹配 {len(unmatched)} 条（多为 loading 事件），忽略")
