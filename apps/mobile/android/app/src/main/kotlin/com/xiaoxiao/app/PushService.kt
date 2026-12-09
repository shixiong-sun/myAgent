package com.xiaoxiao.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/**
 * 后台推送服务：一条长连接 + 本地通知。
 *
 * 为什么不接厂商推送：
 *   华为 Push Kit 需要开发者账号、应用签名与 agconnect 配置绑定；FCM 在国内收不到。
 *   而「小小」的推送源只有自己家的一台服务器，用 SSE 直连最直接：
 *   不依赖任何第三方通道，服务端也不需要额外发推能力。
 *
 * 代价（必须在产品上说清楚，不能骗用户）：
 *   1. Android 要求前台服务常驻一条通知，所以会一直看到「小小 正在收消息」；
 *   2. App 被系统杀掉 / 关掉后台服务后就没有推送，重启 App 会自动恢复；
 *   3. 断线期间的事件靠服务端 `?after=<last_id>` 补投；本地把最近一次收到的
 *      事件 id 落盘，重连从这里续订 —— 不落盘就会每次重放最近 200 条，
 *      用户重开 App 被十几条旧通知糊一脸（真机上实测过）。
 */
class PushService : Service() {

    private val stopping = AtomicBoolean(false)
    private var worker: Thread? = null

    /**
     * 当前这条 SSE 连接必须存在字段里，不能只是 runLoop 的局部变量。
     *
     * `readLine()` 阻塞在系统调用上，`Thread.interrupt()` 对它无效。onDestroy /
     * onTimeout 时如果不先 disconnect，worker 线程会永远卡在 readLine，服务对象
     * 和 socket 一起泄漏（系统还以为服务在跑）。
     */
    @Volatile
    private var connection: HttpURLConnection? = null

    /**
     * worker 代次：每启动一次就 +1。
     *
     * 光靠 `stopping` 布尔量治不了「重启 / 切换服务器地址」这条路径：onStartCommand
     * 里把 stopping 复位成 false 之后，老线程恰好被 disconnect 放出来，会看到 false
     * 继续 while 循环，于是老线程还在连旧地址、新线程又开一条 —— 重复订阅。
     * 让每个 worker 记住自己的代次，代次不是当前值就直接退出，停止/切换才是确定的。
     */
    private val generation = AtomicInteger(0)

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val baseUrl = intent?.getStringExtra(EXTRA_BASE_URL).orEmpty()
        val token = intent?.getStringExtra(EXTRA_TOKEN).orEmpty()

        createChannels()
        // 前台服务必须 5 秒内 startForeground，否则系统直接杀
        startForegroundCompat(buildOngoing("正在等待事件"))

        if (baseUrl.isBlank()) {
            postAlert("没有配置服务端地址", "打开小小 → 更多 → 设置，填上地址与令牌")
            stopSelf()
            return START_NOT_STICKY
        }

        stopping.set(false)
        // 重启 / 换地址：先作废老代次并掐断老连接，再起新线程。顺序不能反。
        val myGeneration = generation.incrementAndGet()
        stopCurrentWorker()
        worker = Thread(
            { runLoop(baseUrl.trimEnd('/'), token, myGeneration) },
            "xiaoxiao-sse",
        ).apply {
            isDaemon = true
            start()
        }
        return START_STICKY
    }

    override fun onDestroy() {
        stopping.set(true)
        // 作废旧代次：disconnect 之后老线程即使被放出来也不会再连一轮
        generation.incrementAndGet()
        stopCurrentWorker()
        running = false
        super.onDestroy()
    }

    /**
     * 掐断当前连接并回收线程。
     *
     * 顺序不能反：先 disconnect 把阻塞在 readLine 上的线程放出来，再 interrupt。
     * 只 interrupt 的话，线程卡在系统调用上根本不响应中断（真机验证过）。
     */
    private fun stopCurrentWorker() {
        try {
            connection?.disconnect()
        } catch (_: Exception) {
            // 连接可能已经自己断了，忽略
        }
        connection = null
        worker?.interrupt()
        worker = null
    }

    /**
     * Android 15（API 35）起，前台服务到达到类型配额时系统会回调这里。
     *
     * 本服务用的是 `specialUse`（不受 dataSync 的「每 24 小时 6 小时」限制），
     * 正常情况不会走到这个回调；但万一被系统催停，必须几秒内 stopSelf()，
     * 否则系统直接抛 RemoteServiceException 把进程干掉 —— 那比「推送停了」严重得多。
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        updateOngoing("后台连接已到期，重新打开小小即可恢复")
        stopSelf(startId)
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // 用户从最近任务里划掉 App：保持服务存活，推送才有意义
        super.onTaskRemoved(rootIntent)
    }

    // ---------------------------------------------------------------- 网络
    private fun runLoop(baseUrl: String, token: String, myGeneration: Int) {
        var backoffMs = 3000L
        while (alive(myGeneration)) {
            var local: HttpURLConnection? = null
            try {
                val after = lastEventId()
                val url = URL("$baseUrl/api/events" + if (after > 0L) "?after=$after" else "")
                local = (url.openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    setRequestProperty("Accept", "text/event-stream")
                    if (token.isNotEmpty()) setRequestProperty("X-API-Token", token)
                    connectTimeout = 15000
                    readTimeout = 0 // 服务端每 15 秒发心跳，不需要读超时
                }
                // 先登记到字段，onDestroy 才有东西可 disconnect
                connection = local
                val status = local.responseCode
                if (status == 401 || status == 403) {
                    postAlert("令牌不对", "推送已停止：检查设置里的 X-API-Token", kind = "auth")
                    stopSelf()
                    return
                }
                if (status >= 400) {
                    throw IllegalStateException("HTTP $status")
                }

                running = true
                backoffMs = 3000L
                updateOngoing("已连上，正在收消息")

                val reader = BufferedReader(InputStreamReader(local.inputStream, "UTF-8"))
                reader.use { consume(it, myGeneration) }
            } catch (interrupted: InterruptedException) {
                return
            } catch (error: Exception) {
                if (!alive(myGeneration)) return
                updateOngoing("连接断了，${backoffMs / 1000} 秒后重连")
                try {
                    Thread.sleep(backoffMs)
                } catch (interrupted: InterruptedException) {
                    return
                }
                // 指数退避，最长 60 秒：Wi-Fi 断了别把电耗光
                backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
            } finally {
                local?.disconnect()
                if (connection === local) connection = null
                running = false
            }
        }
    }

    /** 这个 worker 是否还是「当前这一代」：服务没在停，且没被新的启动顶掉。 */
    private fun alive(myGeneration: Int): Boolean =
        !stopping.get() && generation.get() == myGeneration

    /** 逐行读 SSE：`data: {json}` 才是事件，`:` 开头是心跳注释。 */
    private fun consume(reader: BufferedReader, myGeneration: Int) {
        var frameId = 0L
        while (alive(myGeneration)) {
            val line = reader.readLine() ?: return
            when {
                line.startsWith("id:") ->
                    frameId = line.removePrefix("id:").trim().toLongOrNull() ?: 0L
                line.startsWith("data:") -> {
                    val payload = line.removePrefix("data:").trim()
                    if (payload.isNotEmpty()) handleEvent(payload)
                    // 只有库回放的事件带 id：落盘后下次重连从这里续订。
                    // 实时事件没有 id（要等批量入库），所以不更新游标。
                    if (frameId > 0L) {
                        rememberEventId(frameId)
                        frameId = 0L
                    }
                }
            }
        }
    }

    private fun handleEvent(payload: String) {
        val json = try {
            JSONObject(payload)
        } catch (error: Exception) {
            return
        }
        val kind = json.optString("kind")
        val raw = json.optString("message")
        val tag = json.optString("task_id").ifBlank { null }
        val body = plainText(raw)
        if (body.isBlank()) return
        when (kind) {
            "reminder" -> postAlert("提醒", body, tag = tag, kind = kind)
            "subtask_failed" -> postAlert("子任务出错", body, tag = tag, kind = kind)
            "subtask_completed" -> postAlert("子任务完成", body, tag = tag, kind = kind)
            // 中间状态（planning / running / approved）一条任务会连发四五个，
            // 全弹出来通知栏就被同一件事刷满。只在终态通知一次。
            "task_status" -> if (TERMINAL_STATUS.containsMatchIn(raw)) {
                postAlert("任务结束", body, tag = tag, kind = "task_status")
            }
            // 其余（run_log / subtask_started）太吵，不进通知栏
            else -> Unit
        }
    }

    /**
     * 事件正文是 markdown（`## 总体结论`、`**succeeded**`、代码块），
     * 直接塞进通知栏会满屏星号和井号，所以先转成纯文本再截断。
     */
    private fun plainText(raw: String): String {
        var text = raw
        // 代码块整段丢掉：通知栏里放不了，留着只会是一堆符号
        text = text.replace(Regex("""```[\s\S]*?```"""), " ")
        // 图片丢、链接留文字（Kotlin 原始字符串里分组引用写成 ${'$'}1）
        text = text.replace(Regex("""!\[[^\]]*\]\([^)]*\)"""), " ")
        text = text.replace(Regex("""\[([^\]]*)\]\([^)]*\)"""), "${'$'}1")
        // 行首列表符号换成中点，其余 markdown 标记直接去掉
        text = text.replace(Regex("""(?m)^\s*[-*+]\s+"""), "· ")
        text = text.replace(Regex("""[#*`>~]+"""), "")
        text = text.replace(Regex("""\s+"""), " ").trim()
        return if (text.length > NOTIFICATION_MAX_CHARS) {
            text.take(NOTIFICATION_MAX_CHARS - 1) + "…"
        } else {
            text
        }
    }

    private fun lastEventId(): Long =
        getSharedPreferences(PREFS, Context.MODE_PRIVATE).getLong(KEY_LAST_EVENT_ID, 0L)

    private fun rememberEventId(id: Long) {
        getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putLong(KEY_LAST_EVENT_ID, id)
            .apply()
    }

    // ---------------------------------------------------------------- 通知
    private fun createChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL_EVENTS, "任务与提醒", NotificationManager.IMPORTANCE_DEFAULT).apply {
                description = "任务完成、子任务失败、到点提醒"
            }
        )
        manager.createNotificationChannel(
            NotificationChannel(CHANNEL_ONGOING, "后台连接", NotificationManager.IMPORTANCE_MIN).apply {
                description = "保持与小小的连接以接收推送"
            }
        )
    }

    private fun startForegroundCompat(notification: Notification) {
        // 类型为什么是 specialUse 而不是 dataSync：
        //   targetSdk >= 35 的 App，dataSync 型前台服务在任意 24 小时内累计只能跑
        //   6 小时，到点系统回调 onTimeout()，不 stopSelf 就抛
        //   RemoteServiceException（"did not stop within its timeout"）直接炸进程。
        //   这个服务的用途是「常驻一条自己服务器的 SSE」，不是短时数据同步，
        //   用 dataSync 等于给自己埋一颗 6 小时定时炸弹。
        //   specialUse 不在该限制的适用类型里（Android 14 起可用），
        //   清单里已声明 PROPERTY_SPECIAL_USE_FGS_SUBTYPE 说明用途。
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                NOTIFICATION_ONGOING,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE,
            )
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            // Android 10–13：没有 specialUse 类型，也没有 6 小时限制，dataSync 合适
            startForeground(
                NOTIFICATION_ONGOING,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(NOTIFICATION_ONGOING, notification)
        }
    }

    private fun updateOngoing(text: String) {
        val manager = getSystemService(NotificationManager::class.java)
        manager.notify(NOTIFICATION_ONGOING, buildOngoing(text))
    }

    private fun buildOngoing(text: String): Notification =
        NotificationCompat.Builder(this, CHANNEL_ONGOING)
            .setContentTitle("小小")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.stat_notify_sync)
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_MIN)
            .setContentIntent(openAppIntent())
            .build()

    /**
     * 弹一条通知。
     *
     * `tag` 传任务 id：同一件事的多条通知会互相覆盖，而不是在通知栏里堆成一摞。
     * `kind` 参与 id 计算：同任务的「子任务出错」和「子任务完成」是两件不同的事，
     *   只按 tag 取 id 会让后到的把先到的吞掉（以前就这样，用户只看到最后一条）。
     */
    private fun postAlert(title: String, body: String, tag: String? = null, kind: String = "") {
        if (body.isBlank()) return
        val notification = NotificationCompat.Builder(this, CHANNEL_EVENTS)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setAutoCancel(true)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setContentIntent(openAppIntent())
            .build()
        val notifyId = if (tag != null) {
            "$tag|$kind".hashCode()
        } else {
            (System.currentTimeMillis() % 100000).toInt()
        }
        getSystemService(NotificationManager::class.java).notify(notifyId, notification)
    }

    private fun openAppIntent(): PendingIntent {
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        return PendingIntent.getActivity(
            this,
            0,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    companion object {
        const val EXTRA_BASE_URL = "baseUrl"
        const val EXTRA_TOKEN = "token"
        private const val CHANNEL_EVENTS = "xiaoxiao.events"
        private const val CHANNEL_ONGOING = "xiaoxiao.ongoing"
        private const val NOTIFICATION_ONGOING = 1
        private const val PREFS = "xiaoxiao.push"
        private const val KEY_LAST_EVENT_ID = "last_event_id"
        private const val NOTIFICATION_MAX_CHARS = 180

        /** 任务终态：只有这些才值得弹通知，中间状态太吵。 */
        private val TERMINAL_STATUS =
            Regex("""→\s*(succeeded|failed|partial|cancelled|rejected)""")

        /** Flutter 侧查「服务在不在跑」用的进程内标记。 */
        @Volatile
        var running: Boolean = false
            private set
    }
}
