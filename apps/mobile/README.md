# 小小 · 手机端（Flutter / Android）

服务器上的大脑 + Mac 上的执行器，手机是**看任务、批方案、收推送**的窗口。
这个目录只有界面与通知，不含任何业务判断：所有状态机、审批凭据、调度都在服务端。

## 三步跑起来

1. Mac 上起服务并允许局域网访问（会打印手机可填的地址）：

   ```bash
   xiaoxiao serve --lan        # 或 xiaoxiao up --lan
   ```

2. 手机上装 APK（下节），打开后第一屏就是设置页，填：

   | 项 | 值 |
   | --- | --- |
   | 服务端地址 | 终端打印的 `http://192.168.x.x:8765`（出门在外就填云服务器 https 地址） |
   | 令牌 | 和 `~/myAgent/.env` 里 `API_TOKEN` 一致 |

3. 点「保存并测试连接」→ 提示「连上了：<模型>，执行器 N 台在线」即通。

## 构建 APK

```bash
cd apps/mobile
./build.sh              # 产物：build/app/outputs/flutter-apk/app-release.apk
```

`build.sh` 里做了三件容易踩的事：设国内 pub / storage 镜像、确保 Android SDK 路径、
没配 keystore 时用 debug 签名（能装、能升级；发布前换成自己的 keystore）。

首次构建要联网下载 Gradle 与依赖，之后增量很快。

## 页面结构（2026-12 起：ChatGPT 式单页 + 抽屉）

首页直接就是**对话页**，没有底部四 Tab。其余功能从**左上角菜单按钮**打开的侧边抽屉进入：

- 抽屉顶部：新对话 / 最近会话列表
- 抽屉底部：会话搜索、任务、Agent、更多、设置

| 页面 | 从哪进 | 能做什么 | 依赖接口 |
| --- | --- | --- | --- |
| 控制台（首页） | 启动即到 | 在跑几个任务、几个待批、Agent/设备状态、最近事件；15 秒自动刷新；九宫格进各管理页 | `/api/overview` |
| 对话 | 控制台快捷入口 / 抽屉 | 说一句话；普通任务自动执行；高风险方案/子任务会暂停并引导到详情页确认 | `POST /api/chat`、`/api/tasks/{id}/approve|reject`、`/api/tasks/{id}/events` |
| 任务 | 控制台 / 抽屉 → 任务 | 列表按状态筛；详情可批准整体方案或逐项批准高风险子任务，并查看运行记录/报告/日志 | `/api/tasks*`、`/api/tasks/{id}/subtasks/{subtask_id}/approve`、`/api/tasks/{id}/report`、`/logs` |
| 审批 | 控制台 → 待审批 / 更多 | 查看所有等待确认的任务；进入详情批准整体方案或逐项确认高风险子任务 | `/api/overview`、`/api/tasks/{id}/approve|reject`、`/api/tasks/{id}/subtasks/{subtask_id}/approve` |
| Agent | 控制台 / 抽屉 → Agent | 谁在待命、会什么、负载多少；启用/禁用；健康检查 | `/api/agents*` |
| 设备 | 控制台 / 更多 | 哪台机器在线、能干什么、在这台跑过哪些任务 | `/api/devices`、`/api/devices/{id}/tasks` |
| Session | 控制台 / 更多 | 运行时会话状态；按状态只亮合法动作（暂停/恢复/打断/结束/交人工/收回） | `/api/sessions*` |
| 自动化 | 控制台 / 更多 | 规则启停、立即触发、删除；最近运行记录 | `/api/automations*` |
| 工具 | 控制台 / 更多 | 统一说明书（种类/风险/权限要求）+ 最近调用审计 | `/api/tools`、`/api/tools/logs` |
| 自我维护 | 控制台 / 更多 | 只读体检、跑质量门禁、看维护提案并批/驳 | `/api/maintenance/*` |
| 更多 | 抽屉 → 更多 | 云端状态、长期记忆、提醒、跨会话搜索、设置 | `/health`、`/api/memories`、`/api/reminders`、`/api/search` |

视觉：ChatGPT 那套黑白灰，**跟随系统深浅色**（`ThemeMode.system` + `Tone` 动态调色板，深色近 #212121 底、浅色白底，强调色深色为白/浅色为黑）。

## 主动推送是怎么实现的

**没有用华为 Push Kit / FCM**：前者要华为开发者账号并把应用签名绑到 AGC，后者在国内收不到。
这里的做法是「App 自己的前台服务挂一条 SSE + 本地通知」：

```
服务端 /api/events（全局事件流，SSE）
        ↑ 一条长连接（带 X-API-Token）
PushService（Android 前台服务，:app 进程内）
        ↓ 解析 data: {...}
NotificationManager → 通知栏
```

- 事件来源：任务状态变化、子任务完成/失败、提醒到点（`reminder_scheduler` 会推到全局流）。
- 通知规则：`reminder` / `subtask_failed` / `subtask_completed` / `task_status` 才弹；`run_log` 太吵，不弹。
- 断线重连：指数退避 3s → 60s；令牌错误（401/403）直接停服务并弹一条「令牌不对」。
- 代价，必须在乎：
  1. 系统要求前台服务常驻一条通知（「小小 正在收消息」），这是 Android 的硬要求；
  2. App 被彻底杀掉 / 手动停掉后台服务就没有推送，重新打开 App 会自动恢复；
  3. 断线期间的事件不补发（服务端不做离线队列），重连后靠拉任务列表自愈。

想让通知更可靠，在系统设置里把「小小」的电池优化设成「不限制」，并允许自启动。

## 代码结构

```
lib/
  main.dart                 入口 + 单例注入；首页 = 控制台（ConsolePage）
  core/config.dart          服务端地址 / 令牌 / 推送开关（SharedPreferences）
  core/api.dart             唯一出口：路径常量、错误翻译、SSE 解析
  core/models.dart          服务端结构（字段由服务端契约测试守住）
  core/push.dart            与原生 PushService 的桥（MethodChannel）
  app/theme.dart            ChatGPT 黑白灰 + 深浅双色板（Tone 动态取值）
  app/widgets.dart          卡片 / 状态点 / 错误块等公共件
  features/                 对话 / 任务 / 任务详情 / Agent / 更多 / 记忆 / 提醒 / 搜索 / 设置
android/app/src/main/kotlin/com/xiaoxiao/app/
  MainActivity.kt           权限申请 + 起停服务
  PushService.kt            SSE 长连接 + 通知
test/app_logic_test.dart    纯逻辑单测（地址规整、状态中文、路径、解析）
```

## 已知限制

- 深浅色跟随系统：想强制某一种，改系统外观设置即可（App 内暂无手动开关）。
- 没有登录页：单用户、单令牌。要多人用就得先有用户表，那是另一个形态的产品。
- 报告用 Markdown 渲染，宽表格在窄屏上会横向挤，长报告建议回 Mac 上看。
