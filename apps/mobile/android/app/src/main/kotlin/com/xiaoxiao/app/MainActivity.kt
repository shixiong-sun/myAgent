package com.xiaoxiao.app

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

/**
 * Flutter 侧与原生之间唯一的桥：`xiaoxiao/push`。
 *
 * 只做这些事：申请通知权限、起/停后台推送服务、回答服务真实状态。
 * 真正的网络与通知都在 [PushService] 里，Activity 不掺和，避免页面重建时把连接弄丢。
 */
class MainActivity : FlutterActivity() {

    private var pendingPermissionResult: MethodChannel.Result? = null

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, CHANNEL)
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "ensurePermissions" -> ensureNotificationPermission(result)
                    "start" -> result.success(
                        startPush(
                            call.argument<String>("baseUrl") ?: "",
                            call.argument<String>("token") ?: "",
                        )
                    )
                    "stop" -> {
                        PushService.onStopRequested()
                        stopService(Intent(this, PushService::class.java))
                        result.success(true)
                    }
                    "status" -> result.success(PushService.statusSnapshot())
                    "isRunning" -> result.success(PushService.isServiceRunning())
                    else -> result.notImplemented()
                }
            }
    }

    private fun ensureNotificationPermission(result: MethodChannel.Result) {
        // Android 13 以下没有运行时通知权限，直接算通过
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
            result.success(true)
            return
        }
        val granted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.POST_NOTIFICATIONS,
        ) == PackageManager.PERMISSION_GRANTED
        if (granted) {
            result.success(true)
            return
        }
        pendingPermissionResult = result
        ActivityCompat.requestPermissions(
            this,
            arrayOf(Manifest.permission.POST_NOTIFICATIONS),
            REQUEST_NOTIFICATIONS,
        )
    }

    override fun onRequestPermissionsResult(
        requestCode: Int,
        permissions: Array<out String>,
        grantResults: IntArray,
    ) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == REQUEST_NOTIFICATIONS) {
            val granted = grantResults.isNotEmpty() &&
                grantResults[0] == PackageManager.PERMISSION_GRANTED
            pendingPermissionResult?.success(granted)
            pendingPermissionResult = null
        }
    }

    private fun startPush(baseUrl: String, token: String): Boolean {
        val normalized = normalizePushDigestUrl(baseUrl)
        val trimmedToken = normalizePushDigestToken(token)
        // 地址或令牌为空不得启动推送（调用方应已拦截，这里再兜一层）
        if (normalized.isBlank() || trimmedToken.isBlank()) return false
        // 同一份配置的服务已经在跑：不重复下发 start（restart 会断开现有 SSE、多起一个 Worker）
        if (PushService.isLiveWithConfig(normalized, trimmedToken)) return true
        val intent = Intent(this, PushService::class.java).apply {
            putExtra(PushService.EXTRA_BASE_URL, normalized)
            putExtra(PushService.EXTRA_TOKEN, trimmedToken)
        }
        return try {
            // 先标 STARTING：Flutter 紧接着查状态时不会把「已发启动请求」误读成未运行
            PushService.markStarting(normalized, trimmedToken)
            // 前台服务必须走 startForegroundService（Android 8+）
            ContextCompat.startForegroundService(this, intent)
            true
        } catch (error: Exception) {
            // Android 12+ 后台启动前台服务会抛 ForegroundServiceStartNotAllowedException；
            // 只记录原因并返回失败，等下一次 App 回到前台的合法时机由 Flutter 再同步。
            PushService.reportStartFailure(error)
            false
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // 推送的生命周期同步在 Flutter 侧（冷启动首帧 + App 回到前台），这里不重复处理
    }

    companion object {
        private const val CHANNEL = "xiaoxiao/push"
        private const val REQUEST_NOTIFICATIONS = 1001
    }
}
