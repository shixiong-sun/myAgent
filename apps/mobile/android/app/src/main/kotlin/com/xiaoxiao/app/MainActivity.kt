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
 * 只做三件事：申请通知权限、起/停后台推送服务、回答服务是否在跑。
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
                    "start" -> startPush(
                        call.argument<String>("baseUrl") ?: "",
                        call.argument<String>("token") ?: "",
                    ).also { result.success(it) }
                    "stop" -> {
                        stopService(Intent(this, PushService::class.java))
                        result.success(true)
                    }
                    "isRunning" -> result.success(PushService.running)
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
        if (baseUrl.isBlank()) return false
        val intent = Intent(this, PushService::class.java).apply {
            putExtra(PushService.EXTRA_BASE_URL, baseUrl)
            putExtra(PushService.EXTRA_TOKEN, token)
        }
        // 前台服务必须走 startForegroundService（Android 8+）
        ContextCompat.startForegroundService(this, intent)
        return true
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // 冷启动时把 App 拉起来的是服务还没跑的情况（例如刚装完），这里不额外处理
    }

    companion object {
        private const val CHANNEL = "xiaoxiao/push"
        private const val REQUEST_NOTIFICATIONS = 1001
    }
}
