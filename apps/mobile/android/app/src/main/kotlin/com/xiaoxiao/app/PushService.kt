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
    private val generation = AtomicInteger(0)
    @Volatile private var worker: Thread? = null
    @Volatile private var activeConnection: HttpURLConnection? = null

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

        // 重复 start 时先关闭旧连接。仅 interrupt 无法可靠唤醒阻塞中的 readLine()。
        stopping.set(false)
        val runGeneration = generation.incrementAndGet()
        activeConnection?.disconnect()
        worker?.interrupt()

        worker = Thread({ runLoop(baseUrl.trimEnd('/'), token, runGeneration) }, "xiaoxiao-sse").apply {
            isDaemon = true
            start()
        }
        return START_STICKY
    }

    /**
     * Android 15+ may time-limit dataSync foreground services while the app is in
     * the background. Stop promptly rather than letting the system crash the app.
     * Long-lived push transport needs a separate platform push design; this callback
     * is a safe shutdown, not a mechanism for bypassing the platform limit.
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        stopping.set(true)
        generation.incrementAndGet()
        activeConnection?.disconnect()
        worker?.interrupt()
        worker = null
        running = false
        stopSelf(startId)
        super.onTimeout(startId, fgsType)
    }

    override fun onDestroy() {
        stopping.set(true)
        generation.incrementAndGet()
        activeConnection?.disconnect()
        worker?.interrupt()
        worker = null
        running = false
        super.onDestroy()
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // 用户从最近任务里划掉 App：保持服务存活，推送才有意义
        super.onTaskRemoved(rootIntent)
    }

    // ---------------------------------------------------------------- 网络
    private fun runLoop(baseUrl: String, token: String, runGeneration: Int) {
        var backoffMs = 3000L
        while (isCurrent(runGeneration)) {
            var connection: HttpURLConnection? = null
            try {
                val after = lastEventId()
                val url = URL("$baseUrl/api/events" + if (after > 0L) "?after=$after" else "")
                connection = (url.openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    setRequestProperty("Accept", "text/event-stream")
                    if (token.isNotEmpty()) setRequestProperty("X-API-Token", token)
                    connectTimeout = 15000
                    readTimeout = 0 // 服务端每 15 秒发心跳，不需要读超时
                }
                if (!isCurrent(runGeneration)) {
                    connection.disconnect()
                    return
                }
                activeConnection = connection
                val status = connection.responseCode
                if (!isCurrent(runGeneration)) return
                if (status == 401 || status == 403) {
                    postAlert("令牌不对", "推送已停止：检查设置里的 X-API-Token")
                    stopSelf()
                    return
                }
                if (status >= 400) {
                    throw IllegalStateException("HTTP $status")
                }

                running = true
                backoffMs = 3000L
                updateOngoing("已连上，正在收消息")

                val reader = BufferedReader(InputStreamReader(connection.inputStream, "UTF-8"))
                reader.use { consume(it, runGeneration) }
            } catch (interrupted: InterruptedException) {
                return
            } catch (error: Exception) {
                if (!isCurrent(runGeneration)) return
                updateOngoing("连接断了，${backoffMs / 1000} 秒后重连")
                try {
                    Thread.sleep(backoffMs)
                } catch (interrupted: InterruptedException) {
                    return
                }
                // 指数退避，最长 60 秒：Wi-Fi 断了别把电耗光
                backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
            } finally {
                connection?.disconnect()
                if (activeConnection === connection) activeConnection = null
                if (generation.get() == runGeneration) running = false
            }
        }
    }

    /** 逐行读 SSE：`data: {json}` 才是事件，`:` 开头是心跳注释。 */
    private fun consume(reader: BufferedReader, runGeneration: Int) {
        var frameId = 0L
        while (isCurrent(runGeneration)) {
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
            "reminder" -> postAlert("提醒", body, tag)
            "subtask_failed" -> postAlert("子任务出错", body, tag)
            "subtask_completed" -> postAlert("子任务完成", body, tag)
            // 中间状态（planning / running / approved）一条任务会连发四五个，
            // 全弹出来通知栏就被同一件事刷满。只在终态通知一次。
            "task_status" -> if (TERMINAL_STATUS.containsMatchIn(raw)) {
                postAlert("任务结束", body, tag)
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

    private fun isCurrent(runGeneration: Int): Boolean =
        !stopping.get() && generation.get() == runGeneration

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
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFICATION_ONGOING, notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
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
     * `tag` 传任务 id：同一个任务的多条通知会互相覆盖，而不是在通知栏里堆成一摞
     * （以前按时间戳取 id，一个任务的四五个状态就是四五条并列通知）。
     */
    private fun postAlert(title: String, body: String, tag: String? = null) {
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
        val notifyId = tag?.hashCode() ?: (System.currentTimeMillis() % 100000).toInt()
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
