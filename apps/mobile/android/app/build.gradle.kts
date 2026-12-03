import java.io.File
import java.io.FileInputStream
import java.util.Properties

// 发布签名：keystore.properties 不进仓库（见 .gitignore），丢了就没法原地升级，务必备份
// apps/mobile/keystore.jks。文件缺失时回落到 debug 签名，保证 `flutter run` 仍能跑。
// 注意：Gradle 的 rootProject 是 apps/mobile/android，keystore 实际放在上一级 apps/mobile
val mobileDir: File = rootProject.projectDir.parentFile
val keystorePropsFile = File(mobileDir, "keystore.properties")
val keystoreProps = Properties().apply {
    if (keystorePropsFile.exists()) {
        FileInputStream(keystorePropsFile).use { load(it) }
    }
}
val hasReleaseKeystore = keystorePropsFile.exists()

plugins {
    id("com.android.application")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

android {
    namespace = "com.xiaoxiao.app"
    compileSdk = flutter.compileSdkVersion
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    defaultConfig {
        applicationId = "com.xiaoxiao.app"
        // You can update the following values to match your application needs.
        // For more information, see: https://flutter.dev/to/review-gradle-config.
        // Android 7.0 起：再低要处理一堆历史兼容，收益不大
        minSdk = 24
        targetSdk = flutter.targetSdkVersion
        // Uses the version code from pubspec.yaml. When using split APKs, 1000 * ABI_VERSION
        // is added automatically by Flutter. (https://developer.android.com/studio/build/configure-apk-splits#configure-APK-versions)
        // You can force using the value of versionCode by specifying the `-P force-version-code-ignoring-abi=true`
        // flag during build.
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    signingConfigs {
        if (hasReleaseKeystore) {
            create("release") {
                storeFile = File(mobileDir, keystoreProps.getProperty("storeFile", "keystore.jks"))
                storePassword = keystoreProps.getProperty("storePassword")
                keyAlias = keystoreProps.getProperty("keyAlias")
                keyPassword = keystoreProps.getProperty("keyPassword")
            }
        }
    }

    // release 不跑 lint：AGP 9 的 lint 在 JDK 17 上会因 CommentDetector 内部用了
    // JDK 21 才有的 List.removeLast() 直接崩（NoSuchMethodError），
    // 触发点是第三方插件里的 Java 注释解析，不是本项目代码，也不影响产物正确性。
    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }

    buildTypes {
        release {
            // 有 keystore.properties 就用正式签名；没有才回落 debug（只在本地调试该走这条）
            signingConfig = if (hasReleaseKeystore) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

flutter {
    source = "../.."
}
