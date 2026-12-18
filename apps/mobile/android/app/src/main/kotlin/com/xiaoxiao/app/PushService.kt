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
import android.util.Log
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

/**
 * 推送服务的生命周期状态。
 *
 * 「服务还在跑」与「SSE 已经连上」是两件事：启动后到首个 200 之间是 STARTING，
 * 断线退避重连期间是 RECONNECTING，只有真的收到事件流响应才是 CONNECTED。
 * 界面和 Flutter 侧都必须用真实状态判断，不能拿 start 成功代替连接成功。
 */
enum class PushState {
    STOPPED,
    STARTING,
    CONNECTED,
    RECONNECTING,
    ERROR;

    /** 服务进程本身还活着（可能正在连接 / 已连接 / 重连中）。 */
    val isLive: Boolean
        get() = this == STARTING || this == CONNECTED || this == RECONNECTING
}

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
 *      用户重开 App 被十几条旧通知糊一脸（真机上实测过）；
 *   4. Android 15 起 dataSync 前台服务在后台有运行时限，到点系统回调 onTimeout，
 *      这里只做正常收尾（释放连接与 Worker）；只有 App 回到前台这种合法时机才由
 *      Flutter 侧重新同步，不在后台偷偷重启、不绕过系统限制。
 */
class PushService : Service() {

    private val stopping = AtomicBoolean(true)
    private val generation = AtomicInteger(0)
    @Volatile private var worker: Thread? = null
    @Volatile private var activeConnection: HttpURLConnection? = null

    // 当前 Worker 实际使用的配置。去重要和「真正跑着的 Worker」比较，不能和
    // companion 里的 activeBaseUrl/activeToken 比较：Flutter 在 startService 前会先调用
    // markStarting(newConfig)，那时 active* 已是新配置而 Worker 还是旧配置，若拿 companion
    // 比较会把「Token/URL 已变更」误判成 same config 而不重建 Worker。
    @Volatile private var workerBaseUrl = ""
    @Volatile private var workerToken = ""

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // START_NOT_STICKY 下不会收到系统重建的空 intent；真收到说明调用方没带参数，
        // 直接停掉，不弹误导性的「没有配置服务端地址」通知。
        if (intent == null) {
            Log.i(TAG, "onStartCommand with null intent; stopping")
            stopSelf(startId)
            return START_NOT_STICKY
        }
        val baseUrl = normalizePushDigestUrl(intent.getStringExtra(EXTRA_BASE_URL).orEmpty())
        val token = normalizePushDigestToken(intent.getStringExtra(EXTRA_TOKEN).orEmpty())
        if (baseUrl.isBlank() || token.isBlank()) {
            Log.w(TAG, "onStartCommand without baseUrl/token; stopping")
            stopSelf(startId)
            return START_NOT_STICKY
        }

        // 同一份配置的 Worker 还活着：不重建、不断开现有 SSE（避免重复连接 / 重复 Worker）。
        // 这里的配置是 Worker 真正在用的那份，而不是可能已被 markStarting 改写的 active*。
        if (worker?.isAlive == true &&
            workerBaseUrl == baseUrl &&
            workerToken == token) {
            Log.i(TAG, "already running with same config; skip restart")
            return START_NOT_STICKY
        }

        createChannels()
        // 前台服务必须 5 秒内 startForeground，否则系统直接杀
        try {
            startForegroundCompat(buildOngoing("正在连接…"))
        } catch (error: Exception) {
            // 系统限制（后台启动 / 权限被撤 / 类型不允许）时不要硬起：
            // 记录原因并退出，等下一次 App 回到前台的合法时机再试。
            Log.e(TAG, "startForeground failed: ${error.javaClass.simpleName}: ${error.message}")
            updateState(
                PushState.ERROR,
                "无法启动前台服务：${error.javaClass.simpleName}",
            )
            stopSelf(startId)
            return START_NOT_STICKY
        }

        // 重复 start 时先关闭旧连接。仅 interrupt 无法可靠唤醒阻塞中的 readLine()。
        stopping.set(false)
        val runGeneration = generation.incrementAndGet()
        activeConnection?.disconnect()
        worker?.interrupt()
        markActiveConfig(baseUrl, token)
        updateState(PushState.STARTING, null)
        workerBaseUrl = baseUrl
        workerToken = token
        Log.i(TAG, "starting SSE worker generation=$runGeneration baseUrl=$baseUrl")

        worker = Thread({ runLoop(baseUrl, token, runGeneration) }, "xiaoxiao-sse-$runGeneration").apply {
            isDaemon = true
            start()
        }
        // 不用 START_STICKY：进程被杀后系统在后台重建前台服务会撞 Android 15 的启动限制，
        // 推送改为「App 回到前台时由 Flutter 侧重新同步」（冷启动 / 温热恢复都走这条路）。
        return START_NOT_STICKY
    }

    /**
     * Android 15+ may time-limit dataSync foreground services while the app is in
     * the background. Stop promptly rather than letting the system crash the app.
     * Long-lived push transport needs a separate platform push design; this callback
     * is a safe shutdown, not a mechanism for bypassing the platform limit.
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "onTimeout startId=$startId fgsType=$fgsType; releasing worker and stopping")
        // 先记 STOPPED + 原因再停：onDestroy 看到非 live 状态就不会把它覆盖掉，
        // 设置页能显示「为什么停了」，Flutter 侧下次回到前台也会据此重新同步。
        updateState(PushState.STOPPED, "系统超时停止（前台服务时限）")
        shutdown()
        stopSelf(startId)
        super.onTimeout(startId, fgsType)
    }

    override fun onDestroy() {
        shutdown()
        if (currentState().isLive) {
            updateState(PushState.STOPPED, lastError)
        }
        Log.i(TAG, "service destroyed")
        super.onDestroy()
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // 用户从最近任务里划掉 App：保持服务存活，推送才有意义
        super.onTaskRemoved(rootIntent)
    }

    /** 释放 Worker 与连接（幂等；onTimeout / onDestroy 都会调）。 */
    private fun shutdown() {
        stopping.set(true)
        generation.incrementAndGet()
        activeConnection?.disconnect()
        worker?.interrupt()
        worker = null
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
                    Log.w(TAG, "SSE rejected with HTTP $status; stopping")
                    postAlert("令牌不对", "推送已停止：检查设置里的 X-API-Token")
                    updateState(PushState.ERROR, "令牌不对（HTTP $status）")
                    stopSelf()
                    return
                }
                if (status >= 400) {
                    throw IllegalStateException("HTTP $status")
                }

                backoffMs = 3000L
                updateState(PushState.CONNECTED, null)
                updateOngoing("已连上，正在收消息")
                Log.i(TAG, "SSE connected generation=$runGeneration after=$after")

                val reader = BufferedReader(InputStreamReader(connection.inputStream, "UTF-8"))
                reader.use { consume(it, runGeneration) }
                if (isCurrent(runGeneration)) {
                    // 服务端正常关流（EOF）：按断线处理并退避，避免紧循环重连
                    updateState(PushState.RECONNECTING, "连接已断开")
                    updateOngoing("连接断了，${backoffMs / 1000} 秒后重连")
                    Thread.sleep(backoffMs)
                    backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
                }
            } catch (interrupted: InterruptedException) {
                return
            } catch (error: Exception) {
                if (!isCurrent(runGeneration)) return
                Log.w(TAG, "SSE error generation=$runGeneration: ${error.javaClass.simpleName}: ${error.message}")
                updateState(PushState.RECONNECTING, "连接失败：${error.message ?: error.javaClass.simpleName}")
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
                if (generation.get() == runGeneration && currentState() == PushState.CONNECTED) {
                    updateState(PushState.RECONNECTING, "连接已断开")
                }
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
        private const val TAG = "XiaoxiaoPush"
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

        /** 与 Dart 侧 `pushConfigDigest()` 对齐的 SHA-256 配置摘要（64 位小写十六进制）。 */
        private fun configDigest(baseUrl: String, token: String): String =
            pushConfigDigest(baseUrl, token)

        private val stateRef = AtomicReference(PushState.STOPPED)
        @Volatile private var activeBaseUrl = ""
        @Volatile private var activeToken = ""
        @Volatile private var activeDigest = ""
        @Volatile private var lastError: String? = null

        private fun currentState(): PushState = stateRef.get()

        private fun updateState(next: PushState, error: String?) {
            val previous = stateRef.getAndSet(next)
            lastError = error
            if (previous != next) Log.i(TAG, "state $previous -> $next" + (error?.let { " ($it)" } ?: ""))
        }

        private fun markActiveConfig(baseUrl: String, token: String) {
            val url = normalizePushDigestUrl(baseUrl)
            val trimmedToken = normalizePushDigestToken(token)
            activeBaseUrl = url
            activeToken = trimmedToken
            activeDigest = configDigest(url, trimmedToken)
        }

        private fun isRunningWithConfig(baseUrl: String, token: String): Boolean {
            val url = normalizePushDigestUrl(baseUrl)
            val trimmedToken = normalizePushDigestToken(token)
            return activeBaseUrl == url &&
                activeToken == trimmedToken &&
                activeDigest == configDigest(url, trimmedToken)
        }

        /** Flutter 侧查「服务本身在不在跑」（STARTING / CONNECTED / RECONNECTING）。 */
        fun isServiceRunning(): Boolean = currentState().isLive

        /** 同一份配置的服务已经在跑：调用方不用再下发 startService。 */
        fun isLiveWithConfig(baseUrl: String, token: String): Boolean =
            currentState().isLive && isRunningWithConfig(baseUrl, token)

        /** startService 发出前先标 STARTING：Flutter 立刻查状态不会误读成未运行。 */
        fun markStarting(baseUrl: String, token: String) {
            markActiveConfig(baseUrl, token)
            updateState(PushState.STARTING, null)
        }

        /** 调用方明确要求停止（用户关推送 / 改配置重建），不等 onDestroy 再改状态。 */
        fun onStopRequested() {
            updateState(PushState.STOPPED, null)
        }

        /** startForegroundService 本身失败（系统限制 / 权限）：记录原因供界面和日志定位。 */
        fun reportStartFailure(error: Throwable) {
            Log.e(TAG, "startForegroundService failed: ${error.javaClass.simpleName}: ${error.message}")
            updateState(PushState.ERROR, "系统不允许启动后台服务：${error.javaClass.simpleName}")
        }

        /** Flutter 侧读的完整状态快照；不包含令牌明文。 */
        fun statusSnapshot(): Map<String, Any?> = mapOf(
            "state" to currentState().name,
            "running" to currentState().isLive,
            "connected" to (currentState() == PushState.CONNECTED),
            "baseUrl" to activeBaseUrl,
            "configDigest" to activeDigest,
            "lastError" to lastError,
        )
    }
}
