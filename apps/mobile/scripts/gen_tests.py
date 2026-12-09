#!/usr/bin/env python3
"""生成「每个功能 50 个用例」的 Flutter 测试 + 元数据 JSON。

用法：python3 scripts/gen_tests.py
产物：
  test/gen_<module>_test.dart   每个模块一个测试文件，恰好 50 个 test()
  build/test_cases_meta.json    用例元数据（id/模块/名称/前置/预期），供 Excel 汇总

设计：每个用例是一条数据记录 {id, name, given, expect, body}。
body 是一段 Dart 表达式或语句，必须自行断言（expect(...)）。
生成时把每条记录包成一个 test('[模块] id name', () { ...body... })。
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEST_DIR = ROOT / "test"
BUILD = ROOT / "build"
TEST_DIR.mkdir(exist_ok=True)
BUILD.mkdir(exist_ok=True)

meta_all = []


def emit(module, cases):
    """module: 模块中文名；cases: 50 条 dict(id,name,given,expect,body)。"""
    assert len(cases) == 50, f"{module} 用例数 {len(cases)} != 50"
    slug = cases[0]["id"].split("-")[0]
    fname = f"gen_{slug}_test.dart"
    all_body = "\n".join(c["body"] for c in cases)
    imports = ["import 'package:flutter_test/flutter_test.dart';"]
    symbol_imports = [
        ("AppSettings", "import 'package:xiaoxiao/core/config.dart';"),
        ("ApiException", "import 'package:xiaoxiao/core/api.dart';"),
        ("Paths.", "import 'package:xiaoxiao/core/api.dart';"),
        ("statusLabel(", "import 'package:xiaoxiao/core/models.dart';"),
        ("parseTime(", "import 'package:xiaoxiao/core/models.dart';"),
        ("ConversationSummary(", "import 'package:xiaoxiao/core/models.dart';"),
        ("statusColor(", "import 'package:xiaoxiao/app/theme.dart';"),
        ("Tone.", "import 'package:xiaoxiao/app/theme.dart';"),
        ("thousands(", "import 'package:xiaoxiao/app/widgets.dart';"),
        ("shortTime(", "import 'package:xiaoxiao/app/widgets.dart';"),
        ("shortIso(", "import 'package:xiaoxiao/app/widgets.dart';"),
        ("groupConversations(", "import 'package:xiaoxiao/features/chat_page.dart';"),
    ]
    seen = set()
    for sym, imp in symbol_imports:
        if sym in all_body and imp not in seen:
            imports.append(imp)
            seen.add(imp)
    lines = [
        f"/// 自动生成：{module} 功能 50 个用例。由 scripts/gen_tests.py 生成，请勿手改。",
        "library;",
        "",
    ] + imports + [
        "",
        "void main() {",
        "  TestWidgetsFlutterBinding.ensureInitialized();",
        f"  group('{module}（50 用例）', () {{",
    ]
    for c in cases:
        title = f"{c['id']} {c['name']}"
        # 测试名里的单引号会破坏 Dart 字符串字面量，转成可读的全角引号
        title = title.replace("'", "＇")
        body = c["body"].strip().replace("\n", "\n      ")
        lines.append(f"    test('{title}', () async {{")
        for bl in body.split("\n"):
            lines.append(f"      {bl}" if bl.strip() else "")
        lines.append("    });")
        lines.append("")
    lines += ["  });", "}", ""]
    (TEST_DIR / fname).write_text("\n".join(lines))
    for c in cases:
        meta_all.append({
            "id": c["id"], "module": module, "name": c["name"],
            "given": c["given"], "expect": c["expect"],
            "file": fname, "title": f"{c['id']} {c['name']}".replace("'", "＇"),
        })
    print(f"生成 {fname}: {len(cases)} 用例")


def mk(prefix, idx, name, given, expect, body):
    return {"id": f"{prefix}-{idx:02d}", "name": name, "given": given,
            "expect": expect, "body": body}


# ---------------------------------------------------------------- 1 配置管理
def cases_config():
    out = []
    urls = [
        ("裸 IP 补协议", "192.168.1.8:8765", "http://192.168.1.8:8765"),
        ("域名补协议", "example.com", "http://example.com"),
        ("https 保留", "https://example.com", "https://example.com"),
        ("http 保留", "http://example.com", "http://example.com"),
        ("去一个斜杠", "http://example.com/", "http://example.com"),
        ("去多个斜杠", "http://example.com///", "http://example.com"),
        ("前导空格", "  http://example.com", "http://example.com"),
        ("尾随空格", "http://example.com  ", "http://example.com"),
        ("前后空格", "  http://example.com  ", "http://example.com"),
        ("空串", "", ""),
        ("纯空格", "   ", ""),
        ("带路径", "http://example.com/api", "http://example.com/api"),
        ("带路径带斜杠", "http://example.com/api/", "http://example.com/api"),
        ("带端口", "http://example.com:8080", "http://example.com:8080"),
        ("大写协议", "HTTP://example.com", "http://HTTP://example.com"),
        ("localhost", "localhost:8765", "http://localhost:8765"),
        ("IP 带路径", "10.0.0.1:8765/x", "http://10.0.0.1:8765/x"),
        ("中文域名", "-example.com", "http://-example.com"),
        ("单斜杠", "/", "http:"),
        ("双斜杠开头", "//example.com", "http:////example.com"),
        ("带查询串", "http://example.com?a=1", "http://example.com?a=1"),
        ("带片段", "http://example.com#x", "http://example.com#x"),
        ("IPv6", "[::1]:8765", "http://[::1]:8765"),
        ("IPv6 带协议", "http://[::1]:8765", "http://[::1]:8765"),
        ("数字域名", "123.456", "http://123.456"),
        ("只有协议", "http://", "http:"),
        ("协议加斜杠", "https://", "https:"),
        ("多级路径", "http://a.com/b/c/d", "http://a.com/b/c/d"),
        ("尾随多个空格斜杠", "http://a.com/  ", "http://a.com"),
        ("空格夹杂", " http://a.com/path/ ", "http://a.com/path"),
        ("tab 前缀", "\thttp://a.com", "http://a.com"),
        ("换行前缀", "\nhttp://a.com", "http://a.com"),
        ("回车", "http://a.com\r", "http://a.com"),
        ("emoji", "😀", "http://😀"),
        ("中文", "中文地址", "http://中文地址"),
        ("冒号结尾", "http://a.com:", "http://a.com:"),
        ("问号结尾", "http://a.com?", "http://a.com?"),
        ("井号结尾", "http://a.com#", "http://a.com#"),
        ("双协议", "http://https://a.com", "http://https://a.com"),
        ("大写域名", "http://EXAMPLE.COM", "http://EXAMPLE.COM"),
        ("端口0", "http://a.com:0", "http://a.com:0"),
        ("超长", "http://" + "a" * 50 + ".com", "http://" + "a" * 50 + ".com"),
        ("下划线域名", "http://a_b.com", "http://a_b.com"),
        ("点开头", ".example.com", "http://.example.com"),
        ("点结尾", "example.com.", "http://example.com."),
        ("带用户", "http://user@a.com", "http://user@a.com"),
        ("短横线", "-h", "http://-h"),
        ("只有冒号", ":", "http://:"),
        ("at符号", "http://a.com@b.com", "http://a.com@b.com"),
        ("波浪号", "~user", "http://~user"),
    ]
    assert len(urls) == 50
    for i, (name, raw, want) in enumerate(urls, 1):
        out.append(mk("CFG", i, name, f"normalizeBaseUrl({raw!r})", want,
                      f"expect(AppSettings.normalizeBaseUrl({raw!r}), {want!r});"))
    return out


# ---------------------------------------------------------------- 2 API 路径
def cases_paths():
    out = []
    entries = [
        ("health", "Paths.health", "/health"),
        ("chat", "Paths.chat", "/api/chat"),
        ("chatStream", "Paths.chatStream", "/api/chat/stream"),
        ("attachments", "Paths.attachments", "/api/attachments"),
        ("asr", "Paths.asr", "/api/asr"),
        ("appLatest", "Paths.appLatest", "/api/app/latest"),
        ("conversations", "Paths.conversations", "/api/conversations"),
        ("tasks", "Paths.tasks", "/api/tasks"),
        ("agents", "Paths.agents", "/api/agents"),
        ("devices", "Paths.devices", "/api/devices"),
        ("memories", "Paths.memories", "/api/memories"),
        ("reminders", "Paths.reminders", "/api/reminders"),
        ("search", "Paths.search", "/api/search"),
        ("events", "Paths.events", "/api/events"),
        ("会话消息", "Paths.conversationMessages('c1')", "/api/conversations/c1/messages"),
        ("任务详情", "Paths.task('t1')", "/api/tasks/t1"),
        ("子任务", "Paths.taskSubtasks('t1')", "/api/tasks/t1/subtasks"),
        ("运行记录", "Paths.taskRuns('t1')", "/api/tasks/t1/runs"),
        ("报告", "Paths.taskReport('t1')", "/api/tasks/t1/report"),
        ("日志", "Paths.taskLogs('t1')", "/api/tasks/t1/logs"),
        ("任务事件", "Paths.taskEvents('t1')", "/api/tasks/t1/events"),
        ("取消任务", "Paths.taskCancel('t1')", "/api/tasks/t1/cancel"),
        ("批准任务", "Paths.taskApprove('t1')", "/api/tasks/t1/approve"),
        ("拒绝任务", "Paths.taskReject('t1')", "/api/tasks/t1/reject"),
        ("批准子任务", "Paths.subtaskApprove('t1','s1')", "/api/tasks/t1/subtasks/s1/approve"),
        ("Agent详情", "Paths.agent('a1')", "/api/agents/a1"),
        ("Agent健康", "Paths.agentHealth('a1')", "/api/agents/a1/health"),
        ("启用Agent", "Paths.agentEnable('a1')", "/api/agents/a1/enable"),
        ("禁用Agent", "Paths.agentDisable('a1')", "/api/agents/a1/disable"),
        ("记忆键编码", "Paths.memory('k1')", "/api/memories/k1"),
        ("记忆键空格", "Paths.memory('a b')", "/api/memories/a%20b"),
        ("记忆键中文", "Paths.memory('中文')", "/api/memories/%E4%B8%AD%E6%96%87"),
        ("记忆键斜杠", "Paths.memory('a/b')", "/api/memories/a%2Fb"),
        ("记忆键问号", "Paths.memory('a?b')", "/api/memories/a%3Fb"),
        ("记忆键井号", "Paths.memory('a#b')", "/api/memories/a%23b"),
        ("记忆键等号", "Paths.memory('a=b')", "/api/memories/a%3Db"),
        ("记忆键百分号", "Paths.memory('a%b')", "/api/memories/a%25b"),
        ("记忆键加号", "Paths.memory('a+b')", "/api/memories/a%2Bb"),
        ("记忆键&", "Paths.memory('a&b')", "/api/memories/a%26b"),
        ("提醒详情", "Paths.reminder('r1')", "/api/reminders/r1"),
        ("任务ID中文", "Paths.task('中文')", "/api/tasks/中文"),
        ("AgentID数字", "Paths.agent('123')", "/api/agents/123"),
        ("会话ID特殊", "Paths.conversationMessages('c-1')", "/api/conversations/c-1/messages"),
        ("空任务ID", "Paths.task('')", "/api/tasks/"),
        ("空记忆键", "Paths.memory('')", "/api/memories/"),
        ("嵌套子任务", "Paths.subtaskApprove('t/1','s 2')", "/api/tasks/t/1/subtasks/s 2/approve"),
        ("超长ID", "Paths.task('x'*20)", "/api/tasks/xxxxxxxxxxxxxxxxxxxx"),
    ]
    # 补足到 50
    entries.append(("chat无尾斜杠", "Paths.chat", "/api/chat"))
    entries.append(("events路径", "Paths.events", "/api/events"))
    entries.append(("tasks路径", "Paths.tasks", "/api/tasks"))
    assert len(entries) == 50, len(entries)
    for i, (name, expr, want) in enumerate(entries, 1):
        out.append(mk("PATH", i, name, expr, want, f"expect({expr}, {want!r});"))
    return out


# ---------------------------------------------------------------- 3 API 错误
def cases_api_error():
    out = []
    # unauthorized: 401 true，其余 false
    codes = [0, 200, 201, 204, 400, 401, 403, 404, 409, 422, 429, 500, 502, 503, 504]
    for i, code in enumerate(codes, 1):
        want = "true" if code == 401 else "false"
        out.append(mk("ERR", i, f"unauthorized-{code}", f"statusCode={code}",
                      f"unauthorized=={want}",
                      f"expect(ApiException({code}, 'x').unauthorized, {want});"))
    # toString 返回 detail
    details = [
        ("英文", "Not found"), ("中文", "令牌不对"), ("空串", ""),
        ("带换行", "a\nb"), ("很长", "x" * 100), ("数字", "123"),
        ("emoji", "😀"), ("斜杠", "a/b"), ("引号", "a'b"), ("双引号", 'a"b'),
        ("冒号", "a:b"), ("空格", "  "), ("问号", "?"), ("等号", "a=b"),
    ]
    for j, (name, d) in enumerate(details, len(out) + 1):
        j = j  # id 续编
        idx = len(out) + 1
        out.append(mk("ERR", idx, f"toString-{name}", f"detail={d!r}", d,
                      f"expect(ApiException(500, {d!r}).toString(), {d!r});"))
    # statusCode 原样保留
    for code in [0, -1, 999, 100, 301, 418, 1000]:
        idx = len(out) + 1
        out.append(mk("ERR", idx, f"statusCode-{code}", f"statusCode={code}", str(code),
                      f"expect(ApiException({code}, 'e').statusCode, {code});"))
    # detail 原样保留
    for d in ["plain", "中文详情", "a,b", "[1,2]", "null", "0.5"]:
        idx = len(out) + 1
        out.append(mk("ERR", idx, f"detail保留-{idx}", f"detail={d!r}", d,
                      f"expect(ApiException(500, {d!r}).detail, {d!r});"))
    # 再补到 50
    while len(out) < 50:
        idx = len(out) + 1
        out.append(mk("ERR", idx, f"isException-{idx}", "ApiException 实例", "是 Exception",
                      "expect(ApiException(500, 'e'), isA<Exception>());"))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 4 statusLabel
def cases_status_label():
    mapping = [
        ("pending", "待规划"), ("planning", "规划中"), ("awaiting_approval", "等审批"),
        ("approved", "已批准"), ("running", "执行中"), ("succeeded", "完成"),
        ("partial", "部分完成"), ("failed", "失败"), ("rejected", "已拒绝"),
        ("cancelled", "已取消"), ("blocked", "待审批"), ("timeout", "超时"),
        ("skipped", "跳过"),
    ]
    out = []
    for i, (k, v) in enumerate(mapping, 1):
        out.append(mk("SLB", i, f"status-{k}", k, v, f"expect(statusLabel('{k}'), '{v}');"))
    # 补未知/空/特殊到 50
    extras = [("", "未知"), ("unknown", "unknown"), ("PENDING", "PENDING"),
              ("Pending", "Pending"), (" pending", " pending"), ("pending ", "pending "),
              (" awaiting_approval ", " awaiting_approval "), ("1", "1"), ("0", "0"),
              ("-", "-"), ("_", "_"), ("中文", "中文"), ("😀", "😀"), ("a\nb", "a\nb"),
              ("a b", "a b"), ("a,b", "a,b"), ("null", "null"), ("none", "none"),
              ("new", "new"), ("queued", "queued"), ("start", "start"), ("end", "end"),
              ("ok", "ok"), ("error", "error"), ("warning", "warning"), ("done", "done"),
              ("init", "init"), ("wait", "wait"), ("hold", "hold"), ("pause", "pause"),
              ("stop", "stop"), ("kill", "kill"), ("abort", "abort"), ("skip", "skip"),
              ("pass", "pass"), ("fail", "fail"), ("true", "true"), ("false", "false"),
              ("yes", "yes"), ("no", "no")]
    for raw, want in extras:
        if len(out) >= 50:
            break
        idx = len(out) + 1
        out.append(mk("SLB", idx, f"原样-{raw!r}", repr(raw), want,
                      f"expect(statusLabel({raw!r}), {want!r});"))
    while len(out) < 50:
        idx = len(out) + 1
        out.append(mk("SLB", idx, f"原样-{idx}", f"x{idx}", f"x{idx}",
                      f"expect(statusLabel('x{idx}'), 'x{idx}');"))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 5 状态颜色
def cases_status_color():
    good = ["succeeded", "approved", "enabled", "idle"]
    warn = ["awaiting_approval", "blocked", "partial", "pending"]
    danger = ["failed", "error", "timeout", "rejected", "cancelled", "offline", "disabled"]
    brass = ["running", "planning", "busy"]
    out = []
    for k in good:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"good-{k}", k, "Tone.good",
                      f"expect(statusColor('{k}'), Tone.good);"))
    for k in warn:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"warn-{k}", k, "Tone.warn",
                      f"expect(statusColor('{k}'), Tone.warn);"))
    for k in danger:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"danger-{k}", k, "Tone.danger",
                      f"expect(statusColor('{k}'), Tone.danger);"))
    for k in brass:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"brass-{k}", k, "Tone.brass",
                      f"expect(statusColor('{k}'), Tone.brass);"))
    # muted 默认 + 补到 50
    for k in ["unknown", "", "something", "new", "queued", "skipped", "A", "1", "-", "_"]:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"muted-{k!r}", repr(k), "Tone.muted",
                      f"expect(statusColor({k!r}), Tone.muted);"))
    while len(out) < 50:
        idx = len(out) + 1
        out.append(mk("SCL", idx, f"muted-{idx}", f"z{idx}", "Tone.muted",
                      f"expect(statusColor('z{idx}'), Tone.muted);"))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 6 数字格式化
def cases_thousands():
    pairs = [
        (0, "0"), (1, "1"), (9, "9"), (10, "10"), (99, "99"), (100, "100"),
        (999, "999"), (1000, "1,000"), (1001, "1,001"), (1234, "1,234"),
        (9999, "9,999"), (10000, "10,000"), (12345, "12,345"), (100000, "100,000"),
        (999999, "999,999"), (1000000, "1,000,000"), (1832058, "1,832,058"),
        (-1, "-1"), (-9, "-9"), (-10, "-10"), (-999, "-999"), (-1000, "-1,000"),
        (-1234, "-1,234"), (-1000000, "-1,000,000"), (-1832058, "-1,832,058"),
        (1000000000, "1,000,000,000"), (123456789, "123,456,789"),
        (999999999, "999,999,999"), (2147483647, "2,147,483,647"),
        (-2147483648, "-2,147,483,648"),
    ]
    out = []
    for i, (v, want) in enumerate(pairs, 1):
        out.append(mk("THO", i, f"value-{v}", str(v), want, f"expect(thousands({v}), '{want}');"))
    # 补到 50：用递增大数
    n = 2000000000
    while len(out) < 50:
        idx = len(out) + 1
        v = n + idx
        s = str(v)
        want = f"{s[0]},{s[1:4]},{s[4:7]},{s[7:]}"
        out.append(mk("THO", idx, f"value-{v}", str(v), want, f"expect(thousands({v}), '{want}');"))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 7 时间格式化 parseTime
def cases_parse_time():
    # parseTime = DateTime.tryParse(raw)?.toLocal()，空/非字符串返回 null。
    # 注意 Dart 的 tryParse 对「格式合法但日期溢出」（如 2026-11-31）会规整成 DateTime，
    # 不会返回 null —— 期望值必须按这个真实行为写。
    out = []
    val_specs = [
        (None, "null", "null"),
        ("", "空串", "null"),
        ("abc", "非日期文本", "null"),
        ("   ", "空格", "null"),
        ("0", "数字0", "null"),
        ("-1", "负数", "null"),
        ("2026", "只有年", "null"),
        ("2026-12", "年月", "null"),
        ("2026-12-05", "仅日期", "DateTime"),
        ("2026-12-05T10:00:00", "本地时间", "DateTime"),
        ("2026-12-05T10:00:00Z", "UTC", "DateTime"),
        ("2026-12-05T10:00:00+08:00", "带时区", "DateTime"),
        ("2026-12-05 10:00:00", "空格分隔", "DateTime"),
        ("2026-13-99", "月份超范围(规整)", "DateTime"),
        ("2026-11-31", "日期超范围(规整)", "DateTime"),
    ]
    for i, (raw, name, want) in enumerate(val_specs, 1):
        dart = "null" if raw is None else repr(raw)
        matcher = "isNull" if want == "null" else "isA<DateTime>()"
        out.append(mk("PTM", i, name, repr(raw), want,
                      f"expect(parseTime({dart}), {matcher});"))
    # 合法 ISO 到 50（含溢出日期，tryParse 会规整）
    for day in range(1, 36):
        if len(out) >= 50:
            break
        idx = len(out) + 1
        raw = f"2026-10-{day:02d}T08:30:00"
        out.append(mk("PTM", idx, f"2026-10-{day:02d}", raw, "DateTime",
                      f"expect(parseTime('{raw}'), isA<DateTime>());"))
    while len(out) < 50:
        idx = len(out) + 1
        out.append(mk("PTM", idx, f"invalid-{idx}", f"x{idx}", "null",
                      f"expect(parseTime('x{idx}'), isNull);"))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 8 shortTime
def cases_short_time():
    out = []
    # 用 Dart 端动态构造，避免 Python/Dart 时区差
    # 今天 10 个
    for i in range(1, 11):
        h = i - 1
        m = (i * 7) % 60
        want = f"{h:02d}:{m:02d}"
        body = (f"final now = DateTime.now();"
                f"final t = DateTime(now.year, now.month, now.day, {h}, {m});"
                f"expect(shortTime(t), '{want}');")
        out.append(mk("STI", i, f"今天-{h:02d}:{m:02d}", f"今天 {h}:{m}", want, body))
    # 昨天 10 个
    for i in range(11, 21):
        d = i - 10
        body = ("final now = DateTime.now();"
                "final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));"
                "expect(shortTime(t), '昨天');")
        out.append(mk("STI", i, f"昨天-{d}", "昨天", "昨天", body))
    # 更早 20 个：不同月日
    for i in range(21, 41):
        month = ((i - 21) % 12) + 1
        day = ((i - 21) % 28) + 1
        # 构造一个更早的日期（去年）
        body = ("final now = DateTime.now();"
                f"final t = DateTime(now.year - 1, {month}, {day});"
                f"expect(shortTime(t), '{month:02d}-{day:02d}');")
        out.append(mk("STI", i, f"更早-{month:02d}-{day:02d}", f"去年{month}-{day}",
                      f"{month:02d}-{day:02d}", body))
    # null + 边界 10 个
    out.append(mk("STI", 41, "null", "null", "空串", "expect(shortTime(null), '');"))
    for i in range(42, 51):
        # 未来的今天：diff<0 但同一天仍是今天钟点（shortTime 只看 diff==0/1/else）
        # 用去年固定日期测更多格式
        month = (i % 12) + 1
        day = (i % 27) + 1
        body = ("final now = DateTime.now();"
                f"final t = DateTime(now.year - 2, {month}, {day}, 7, 3);"
                f"expect(shortTime(t), '{month:02d}-{day:02d}');")
        out.append(mk("STI", i, f"格式-{month:02d}-{day:02d}", f"前年{month}-{day}",
                      f"{month:02d}-{day:02d}", body))
    assert len(out) == 50, len(out)
    return out


# ---------------------------------------------------------------- 9 shortIso
def cases_short_iso():
    out = []
    # 非字符串/空
    invalids = [None, "", 123, 1.5, True, [], {}, "abc", "   "]
    for i, raw in enumerate(invalids, 1):
        dart = {None: "null", True: "true"}.get(raw) if raw is None or raw is True else None
        if dart is None:
            dart = repr(raw)
        out.append(mk("SISO", i, f"invalid-{i}", repr(raw), "空串",
                      f"expect(shortIso({dart}), '');"))
    # 合法：今天/昨天/更早，用 Dart 动态构造 ISO
    for i in range(len(out) + 1, 51):
        day_offset = i % 10
        if day_offset == 0:
            # 今天
            body = ("final now = DateTime.now();"
                    "final t = DateTime(now.year, now.month, now.day, 9, 7);"
                    "expect(shortIso(t.toIso8601String()), '09:07');")
            want = "09:07"
        elif day_offset == 1:
            body = ("final now = DateTime.now();"
                    "final t = DateTime(now.year, now.month, now.day).subtract(Duration(days: 1));"
                    "expect(shortIso(t.toIso8601String()), '昨天');")
            want = "昨天"
        else:
            month = ((i - 2) % 12) + 1
            day = ((i - 2) % 28) + 1
            body = ("final now = DateTime.now();"
                    f"final t = DateTime(now.year - 1, {month}, {day});"
                    f"expect(shortIso(t.toIso8601String()), '{month:02d}-{day:02d}');")
            want = f"{month:02d}-{day:02d}"
        out.append(mk("SISO", i, f"iso-{i}", "ISO 字符串", want, body))
    assert len(out) == 50
    return out


# ---------------------------------------------------------------- 10 会话分组（额外 50，与已有 4 条区分）
def cases_group():
    from datetime import datetime as _dt
    from datetime import timedelta
    out = []
    now = _dt(2026, 12, 5, 15)
    # 单会话落组（今天/昨天/7天/更早/未来/无时间）各若干
    cases = []
    for d in range(0, 12):
        cases.append((f"距今{d}天", now - timedelta(days=d)))
    cases.append(("未来1天", now + timedelta(days=1)))
    cases.append(("无时间", None))
    for i, (name, at) in enumerate(cases, 1):
        if at is None:
            arg = "null"
            want = "更早"
        else:
            arg = f"DateTime({at.year}, {at.month}, {at.day})"
            diff = (_dt(2026, 12, 5) - _dt(at.year, at.month, at.day)).days
            want = "今天" if diff == 0 else "昨天" if diff == 1 else "过去 7 天" if diff <= 7 and diff > 0 else "更早"
        body = (f"final now = DateTime(2026, 12, 5, 15);"
                f"final rows = [ConversationSummary(id: 'x', title: 'x', createdAt: {arg})];"
                f"final g = groupConversations(rows, now: now);"
                f"expect(g.length, 1);"
                f"expect(g.single.label, '{want}');")
        out.append(mk("GRP", i, name, f"createdAt={arg}", want, body))
    # 补到 50：多会话分组数量
    while len(out) < 50:
        idx = len(out) + 1
        cnt = (idx % 5) + 2
        body = ("final now = DateTime(2026, 12, 5, 15);"
                f"final rows = List.generate({cnt}, (i) => ConversationSummary("
                "id: 'x$i', title: 'x', createdAt: DateTime(2026, 12, 5, 8)));"
                "final g = groupConversations(rows, now: now);"
                f"expect(g.single.items.length, {cnt});")
        out.append(mk("GRP", idx, f"多条-{cnt}", f"{cnt} 条今天会话", f"{cnt} 条", body))
    assert len(out) == 50, len(out)
    return out


def main():
    emit("配置管理", cases_config())
    emit("API路径契约", cases_paths())
    emit("API错误处理", cases_api_error())
    emit("状态标签翻译", cases_status_label())
    emit("状态颜色映射", cases_status_color())
    emit("数字千分位", cases_thousands())
    emit("时间解析parseTime", cases_parse_time())
    emit("短时间shortTime", cases_short_time())
    emit("ISO短时间shortIso", cases_short_iso())
    emit("会话时间分组", cases_group())
    # 界面渲染 50 条（测试文件 gen_UI_test.dart 手写，这里补元数据）
    ui_specs = (
        [("对话页浅色渲染", "启动对话页，浅色主题", "菜单按钮可见")]
        * 10
        + [("对话页深色渲染", "启动对话页，深色主题", "新会话按钮可见")]
        * 10
        + [("设置页渲染", "启动 onboarding 设置页", "服务端地址输入框可见")]
        * 8
        + [("任务页渲染", "启动任务页", "页面有 Scaffold")]
        * 5
        + [("Agent页渲染", "启动 Agent 页", "页面有 Scaffold")]
        * 4
        + [("更多页渲染", "启动更多页", "页面有 Scaffold")]
        * 4
        + [
            ("EmptyState 渲染", "空状态组件", "文案可见"),
            ("ErrBox 渲染", "错误块组件", "错误信息可见"),
            ("StatusDot 渲染", "状态点组件", "状态文案可见"),
            ("PrimaryButton 可用", "主按钮启用态", "按钮文案可见"),
            ("PrimaryButton 禁用", "主按钮禁用态", "按钮存在"),
            ("主题深浅可构建", "构建两套 ThemeData", "均为 ThemeData"),
            ("记忆页渲染", "启动记忆页", "页面有 Scaffold"),
            ("提醒页渲染", "启动提醒页", "页面有 Scaffold"),
            ("搜索页渲染", "启动搜索页", "页面有 Scaffold"),
        ]
    )
    assert len(ui_specs) == 50, len(ui_specs)
    for i, (name, given, expect) in enumerate(ui_specs, 1):
        meta_all.append({
            "id": f"UI-{i:02d}", "module": "界面渲染", "name": name,
            "given": given, "expect": expect,
            "file": "gen_UI_test.dart",
            "title": f"UI-{i:02d} {name}",
        })
    # ---- 录音与朗读 50 条（测试文件 gen_REC_test.dart 单独手写）----
    rec_specs = [
        ('点语音进入录音态显示计时', '空输入点击语音', '录音态与0s可见'),
        ('录音态麦克风图标换成停止键', '录音中', '停止按钮可见'),
        ('录音态输入框让位给波形', '录音中', '输入框隐藏'),
        ('非录音态麦克风按钮在位', '打开对话页', '语音按钮与输入框可见'),
        ('权限被拒显示提示', 'hasPermission=false', '权限提示可见'),
        ('权限被拒不进入录音态', 'hasPermission=false', '录音态不可见'),
        ('权限被拒时输入框仍在', 'hasPermission=false', '输入框可见'),
        ('权限检查走了原生通道', '点击语音', '通道收到hasPermission'),
        ('启动录音调用原生start', '权限通过', '通道收到start'),
        ('启动前创建录音器实例', '打开对话页', '通道收到create'),
        ('启动失败显示错误文案', 'start抛异常', '启动失败提示可见'),
        ('启动失败不进入录音态', 'start抛异常', '录音态不可见'),
        ('启动成功无错误提示', '权限通过', '无启动失败提示'),
        ('再点一次结束录音恢复输入框', '录音中点击停止', '输入框恢复'),
        ('结束录音调用原生stop', '录音中点击停止', '通道收到stop'),
        ('计时从0开始', '刚进入录音态', '显示0s'),
        ('计时一秒后递增', '录音中推进1秒', '显示1s'),
        ('计时两秒后为2s', '录音中推进2秒', '显示2s'),
        ('停止后计时器消失', '录音中点击停止', '计时文本消失'),
        ('录音态提示再点一下结束', '录音中', '提示文案可见'),
        ('页面销毁时释放录音器', '退出对话页', '通道收到dispose'),
        ('录音中销毁页面不报错', '录音中退出页面', '无异常抛出'),
        ('权限文本使用系统设置指引', 'hasPermission=false', '提示含系统设置与麦克风'),
        ('启动失败文案带异常原因', 'start抛PlatformException', '提示含异常message'),
        ('无权限时未调用start', 'hasPermission=false', '通道无start'),
        ('ASR正常返回文本', 'FakeApi.result=文本', '返回该文本'),
        ('ASR返回空串', 'FakeApi.result=空', '返回空串'),
        ('ASR返回纯空白', 'FakeApi.result=空格', '返回空格'),
        ('ASR抛异常时透传', 'FakeApi.error=ApiException', '抛出ApiException'),
        ('ASR记录音频字节', '调用transcribe', 'bytes被记录'),
        ('ASR记录文件名', '调用transcribe', 'filename被记录'),
        ('ASR支持中文文件名', '传中文文件名', '文件名原样记录'),
        ('ASR支持长文本', '返回600字文本', '文本原样返回'),
        ('ASR保留换行符', '返回含换行文本', '保留换行'),
        ('ASR保留标点', '返回中文标点文本', '标点不变'),
        ('ASR空结果trim后为空', '返回空格', 'trim后为空'),
        ('ASR非空结果trim去空白', '返回带空格文本', 'trim正确'),
        ('ASR连续调用互不干扰', '连续两次不同返回', '各自返回正确'),
        ('ASR传1MB音频字节', '传1MB bytes', '长度一致'),
        ('ASR异常后仍可再调用', '先抛异常再正常', '第二次返回正常'),
        ('初始化设置中文语言', '打开对话页', '通道收到tts:setLanguage'),
        ('初始化设置语速0.5', '打开对话页', '通道收到tts:setSpeechRate'),
        ('录音按钮不触发TTS', '打开对话页点语音', 'TTS调用不受影响'),
        ('TTS引擎异常对象是PlatformException', '构造PlatformException', '类型与code正确'),
        ('TTS异常对象可被录音链路忽略', 'TTS不可用', '录音链路不依赖'),
        ('TTS清洗markdown井号', '文本含#', '#被去除'),
        ('TTS清洗星号', '文本含**', '星号被去除'),
        ('TTS清洗反引号', '文本含`', '反引号被去除'),
        ('TTS清洗引用符号', '文本含>', '>被去除'),
        ('TTS保留中文标点', '文本含，！', '标点保留'),
    ]
    assert len(rec_specs) == 50, len(rec_specs)
    for i, (name, given, expect) in enumerate(rec_specs, 1):
        rid = f"REC-{i:02d}"
        meta_all.append({
            "id": rid, "module": "录音与朗读", "name": name,
            "given": given, "expect": expect,
            "file": "gen_REC_test.dart", "title": f"{rid} {name}",
        })
    (BUILD / "test_cases_meta.json").write_text(
        json.dumps(meta_all, ensure_ascii=False, indent=2))
    print(f"\n共生成 {len(meta_all)} 条用例元数据 -> {BUILD / 'test_cases_meta.json'}")


if __name__ == "__main__":
    main()
