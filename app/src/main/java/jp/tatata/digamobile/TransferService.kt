package jp.tatata.digamobile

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

/** 通知欄への表示をまとめたもの。 */
object Notifier {
    private const val CHANNEL = "transfer"
    const val ONGOING_ID = 41
    private const val DONE_ID = 42

    private fun manager(ctx: Context) = ctx.getSystemService(NotificationManager::class.java)

    private fun ensureChannel(ctx: Context) {
        val nm = manager(ctx)
        if (nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, "取得・送信の進行状況", NotificationManager.IMPORTANCE_LOW))
        }
    }

    private fun openApp(ctx: Context): PendingIntent = PendingIntent.getActivity(
        ctx, 0, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
    )

    /** percent: 0〜100 で進み具合、負の値なら「処理中」の動く表示。 */
    fun ongoing(ctx: Context, title: String, text: String, percent: Int, upload: Boolean): Notification {
        ensureChannel(ctx)
        return Notification.Builder(ctx, CHANNEL)
            .setSmallIcon(if (upload) android.R.drawable.stat_sys_upload else android.R.drawable.stat_sys_download)
            .setContentTitle(title).setContentText(text)
            .setProgress(100, if (percent < 0) 0 else percent, percent < 0)
            .setOngoing(true).setOnlyAlertOnce(true)
            .setContentIntent(openApp(ctx))
            .build()
    }

    fun update(ctx: Context, title: String, text: String, percent: Int, upload: Boolean) {
        try { manager(ctx).notify(ONGOING_ID, ongoing(ctx, title, text, percent, upload)) } catch (_: Throwable) {}
    }

    fun finished(ctx: Context, title: String, text: String) {
        try {
            ensureChannel(ctx)
            val n = Notification.Builder(ctx, CHANNEL)
                .setSmallIcon(android.R.drawable.stat_sys_download_done)
                .setContentTitle(title).setContentText(text)
                .setStyle(Notification.BigTextStyle().bigText(text))
                .setAutoCancel(true).setContentIntent(openApp(ctx))
                .build()
            manager(ctx).notify(DONE_ID, n)
        } catch (_: Throwable) {}
    }
}

/** 取得・送信の間、アプリを裏に回しても処理が止められないようにするためのサービス。処理本体は持たない。 */
class TransferService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val upload = intent?.getBooleanExtra("upload", false) ?: false
        val notification = Notifier.ongoing(this, intent?.getStringExtra("title") ?: "処理中", "準備しています…", -1, upload)
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(Notifier.ONGOING_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(Notifier.ONGOING_ID, notification)
        }
        return START_NOT_STICKY
    }
}
