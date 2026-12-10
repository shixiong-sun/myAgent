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

    // 权限回调的 Result 不放实例字段：转屏/深色切换/系统回收都会重建 Activity，
    // 实例字段一丢，Dart 侧那个 await 就永远等不到结果（表现为 App 卡在启动图）。
    // 放 companion（进程级）+ onDestroy 主动收尾，两头都堵住。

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

    override fun onDestroy() {
        // 系统弹着权限框时 Activity 被重建：结果永远不会回到新实例，
        // 这里主动 resolve(false)。幂等 —— 正常回调路径已经把它置 null 了。
        pendingPermissionResult?.success(false)
        pendingPermissionResult = null
        super.onDestroy()
    }

    companion object {
        private const val CHANNEL = "xiaoxiao/push"
        private const val REQUEST_NOTIFICATIONS = 1001

        /** 等待中的通知权限回调。进程级，跨 Activity 重建存活。 */
        @Volatile
        private var pendingPermissionResult: MethodChannel.Result? = null
    }
}
