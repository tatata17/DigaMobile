package jp.tatata.digamobile

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.text.InputType
import android.view.WindowManager
import android.view.Gravity
import android.view.View
import android.widget.*
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

class MainActivity : Activity() {
    private val worker = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    private lateinit var root: LinearLayout
    private lateinit var status: TextView
    private lateinit var content: LinearLayout
    private lateinit var dataDir: File
    private lateinit var recordingsDir: File
    private lateinit var python: Python
    private var servers = JSONArray()
    private var selectedServer = JSONObject()
    private var currentFolder = "0"
    private val folderStack = ArrayList<String>()
    private var entries = JSONArray()
    private val selected = LinkedHashMap<String, JSONObject>()
    private val saveQueue = ArrayList<JSONObject>()
    private var savedRows = JSONArray()
    private var active = AtomicBoolean(false)
    private var pendingExport: File? = null
    private var pendingExportMime = "video/mp2t"
    private var pendingExportName = "recording.ts"
    private var currentMode = "browse"
    private var writeSidecar = true
    private var progressLabel = "受信"
    private var saveMode = 0
    private var deleteAfterSend = false
    private val saveModeLabels = listOf("スマホに保存する", "保存しながら自宅PCへ送る", "保存せず自宅PCへ直接送る")
    private val progressPoll = object : Runnable {
        override fun run() {
            if (!active.get()) return
            try {
                val f = File(dataDir, "transfer_progress.json")
                if (f.isFile) {
                    val p = JSONObject(f.readText())
                    val done = p.optBoolean("done")
                    val written = p.optLong("written")
                    val total = p.optLong("total")
                    val pct = if (total > 0) " (${(written * 100 / total).coerceIn(0, 100)}%)" else ""
                    val sentBytes = p.optLong("sent", -1)
                    val sentText = if (sentBytes < 0) "" else " ・ PC送信済み ${if (sentBytes == 0L) "0 MB" else formatSize(sentBytes)}"
                    status.text = if (done) "${progressLabel}完了" else "${progressLabel}中: ${formatSize(written)}${if (total > 0) " / ${formatSize(total)}" else ""}$pct$sentText"
                }
            } catch (_: Throwable) {}
            main.postDelayed(this, 700)
        }
    }
    private var multicastLock: WifiManager.MulticastLock? = null
    private var transferWakeLock: PowerManager.WakeLock? = null
    private val CREATE_EXPORT = 501
    private val OPEN_CREDENTIALS = 502

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        dataDir = File(filesDir, "diga").apply { mkdirs() }
        recordingsDir = File(getExternalFilesDir(null) ?: filesDir, "recordings").apply { mkdirs() }
        val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
        multicastLock = wm.createMulticastLock("diga-ssdp").apply { setReferenceCounted(false); acquire() }
        if (!Python.isStarted()) Python.start(AndroidPlatform(this))
        python = Python.getInstance()
        buildUi()
        runPython("self_test", dataDir.absolutePath) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) showError(r)
            else setStatus("準備完了。資格情報を読み込んでからレコーダーを検索してください。")
        }
    }

    private fun buildUi() {
        root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(16, 14, 16, 10) }
        val title = TextView(this).apply { text = "DIGA 録画取得"; textSize = 22f; setPadding(0,0,0,8) }
        status = TextView(this).apply { text = "起動中…"; textSize = 13f; setPadding(0,4,0,10) }
        val top = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        top.addView(actionButton("レコーダー検索") { discover() })
        top.addView(actionButton("鍵を読み込む") { openCredentials() })
        top.addView(actionButton("ログ出力") { exportLogs() })
        top.addView(actionButton("PC設定") { showPcSettings() })
        val nav = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        nav.addView(actionButton("上のフォルダ") { goUp() })
        nav.addView(actionButton("保存リスト") { showQueue() })
        nav.addView(actionButton("保存済み") { scanSaved() })
        nav.addView(actionButton("CSV出力") { exportCsv() })
        content = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        val scroll = ScrollView(this).apply { addView(content) }
        val sidecar = CheckBox(this).apply { text = "番組情報を .diga.json に保存する"; isChecked = true
            setOnCheckedChangeListener { _, checked -> writeSidecar = checked } }
        saveMode = pcPrefs().getInt("save_mode", 0).coerceIn(0, 2)
        deleteAfterSend = pcPrefs().getBoolean("delete_after_send", false)
        val deleteBox = CheckBox(this).apply {
            text = "PCで一致を確認できたらスマホから削除する"; isChecked = deleteAfterSend
            visibility = if (saveMode == 1) View.VISIBLE else View.GONE
            setOnCheckedChangeListener { _, checked -> deleteAfterSend = checked; pcPrefs().edit().putBoolean("delete_after_send", checked).apply() }
        }
        val modeSpinner = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item, saveModeLabels)
            setSelection(saveMode)
            onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
                override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                    saveMode = position; pcPrefs().edit().putInt("save_mode", position).apply()
                    deleteBox.visibility = if (position == 1) View.VISIBLE else View.GONE
                }
                override fun onNothingSelected(parent: AdapterView<*>?) {}
            }
        }
        val modeRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        modeRow.addView(TextView(this).apply { text = "取得方法: "; textSize = 13f })
        modeRow.addView(modeSpinner, LinearLayout.LayoutParams(0, -2, 1f))
        root.addView(title); root.addView(status); root.addView(top); root.addView(nav); root.addView(sidecar)
        root.addView(modeRow); root.addView(deleteBox)
        root.addView(scroll, LinearLayout.LayoutParams(-1, 0, 1f))
        val bottom = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        bottom.addView(actionButton("選択をリストへ") { addSelectedToQueue() })
        bottom.addView(actionButton("取得開始") { startQueueSave() })
        bottom.addView(actionButton("中断") { cancelSave() })
        root.addView(bottom)
        setContentView(root)
        showWelcome()
    }

    private fun actionButton(label: String, action: () -> Unit): Button = Button(this).apply {
        text = label; textSize = 12f; isAllCaps = false; setOnClickListener { action() }
    }

    private fun setStatus(message: String) { runOnUiThread { status.text = message } }

    private fun runPython(method: String, vararg args: String, done: (String) -> Unit) {
        worker.execute {
            try {
                val result = python.getModule("android_api").callAttr(method, *args).toString()
                main.post { done(result) }
            } catch (t: Throwable) {
                main.post { setStatus("エラー: ${t.message ?: t.javaClass.simpleName}") }
            }
        }
    }

    private fun showWelcome() {
        content.removeAllViews()
        content.addView(TextView(this).apply {
            text = "1. credentials.env を読み込みます。\n2. レコーダー検索で同じWi-Fi内のDIGAを探します。\n3. フォルダを開き、録画を選択して保存リストに追加します。\n4. Stream方式で取得します。録画機側のコピー回数は消費しません。\n\n※ GET Moveは使用しません。取得したTSはアプリ内の録画フォルダに保存されます。"
            textSize = 15f; setPadding(8,16,8,16)
        })
    }

    private fun discover() {
        if (active.get()) return
        setStatus("レコーダーを検索しています…")
        runPython("discover", dataDir.absolutePath) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            servers = r.optJSONArray("servers") ?: JSONArray()
            content.removeAllViews()
            if (servers.length() == 0) {
                content.addView(TextView(this).apply { text = "レコーダーが見つかりません。スマートフォンとDIGAが同じWi-Fiに接続されているか確認してください。" })
            }
            for (i in 0 until servers.length()) {
                val s = servers.getJSONObject(i)
                val b = Button(this).apply {
                    isAllCaps = false; gravity = Gravity.START
                    text = "${s.optString("name")}\n${s.optString("manufacturer")} ${s.optString("model")} / ${s.optString("profile")}" 
                    setOnClickListener { selectedServer = s; currentFolder = "0"; folderStack.clear(); selected.clear(); browse() }
                }
                content.addView(b)
            }
            setStatus("検索完了: ${servers.length()} 台")
        }
    }

    private fun browse() {
        if (selectedServer.length() == 0) { setStatus("先にレコーダーを検索してください"); return }
        setStatus("フォルダを読み込んでいます…")
        runPython("browse", dataDir.absolutePath, selectedServer.optString("location"), currentFolder) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            entries = r.optJSONArray("entries") ?: JSONArray()
            currentMode = "browse"
            renderEntries()
            setStatus("${selectedServer.optString("name")} / ${entries.length()} 件")
        }
    }

    private fun renderEntries() {
        content.removeAllViews()
        content.addView(TextView(this).apply { text = "${selectedServer.optString("name")}  |  フォルダID: $currentFolder"; textSize = 13f })
        for (i in 0 until entries.length()) {
            val item = entries.getJSONObject(i)
            if (item.optString("kind") == "container") {
                val b = Button(this).apply {
                    text = "📁 ${item.optString("title")} (${item.optInt("child_count")} 件)"; isAllCaps = false; gravity = Gravity.START
                    setOnClickListener { folderStack.add(currentFolder); currentFolder = item.optString("id"); browse() }
                }
                content.addView(b)
            } else {
                val line = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
                val key = selectedServer.optString("location") + "|" + item.optString("id")
                val cb = CheckBox(this).apply {
                    text = "${item.optString("title")}\n${item.optString("date")}  ${item.optString("duration")}  ${item.optString("channel")}\n${formatSize(item.optLong("size"))} / ${item.optString("quality", if (item.optBoolean("original")) "オリジナル" else "画質不明")} / 残り${item.optString("copies", "不明")}回"
                    textSize = 13f; isChecked = selected.containsKey(key)
                    setOnCheckedChangeListener { _, checked -> if (checked) selected[key] = JSONObject(item.toString()).put("location", selectedServer.optString("location")).put("server", selectedServer.optString("name")) else selected.remove(key) }
                }
                line.addView(cb, LinearLayout.LayoutParams(-1, -2))
                content.addView(line)
                content.addView(View(this).apply { setBackgroundColor(0x22000000) }, LinearLayout.LayoutParams(-1, 1))
            }
        }
    }

    private fun goUp() {
        if (folderStack.isNotEmpty()) { currentFolder = folderStack.removeAt(folderStack.lastIndex); browse() }
        else if (currentFolder != "0") { currentFolder = "0"; browse() }
    }

    private fun addSelectedToQueue() {
        var added = 0
        selected.values.forEach { item ->
            if (saveQueue.none { it.optString("location") == item.optString("location") && it.optString("id") == item.optString("id") }) {
                saveQueue.add(JSONObject(item.toString())); added++
            }
        }
        selected.clear()
        setStatus("保存リストに ${added} 件追加しました（合計 ${saveQueue.size} 件）")
        if (currentMode == "browse") renderEntries()
    }

    private fun showQueue() {
        currentMode = "queue"; content.removeAllViews()
        content.addView(TextView(this).apply { text = "保存リスト (${saveQueue.size} 件)"; textSize = 18f })
        saveQueue.forEachIndexed { i, item ->
            val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
            row.addView(TextView(this).apply { text = "${i+1}. ${item.optString("title")}\n${item.optString("server")} / ${item.optString("date")}"; textSize = 13f }, LinearLayout.LayoutParams(0,-2,1f))
            row.addView(actionButton("削除") { saveQueue.removeAt(i); showQueue() })
            content.addView(row)
        }
        content.addView(actionButton("リストを空にする") { saveQueue.clear(); showQueue() })
        setStatus("保存リスト: ${saveQueue.size} 件")
    }

    private fun startQueueSave() {
        if (active.get()) return
        if (saveQueue.isEmpty()) { setStatus("保存リストが空です"); return }
        if (!File(dataDir, "pydtcpip/credentials.env").isFile) { setStatus("先に資格情報ファイルを読み込んでください"); return }
        val mode = saveMode
        val pcMode = when (mode) { 1 -> "tee"; 2 -> "direct"; else -> "" }
        val pcHost = pcPrefs().getString("host", "") ?: ""
        val pcPort = pcPrefs().getString("port", "8765") ?: "8765"
        val pcToken = pcPrefs().getString("token", "") ?: ""
        val pcDelete = deleteAfterSend
        if (mode != 0 && (pcHost.isBlank() || pcToken.isBlank())) { setStatus("先に「PC設定」で自宅PCのアドレスと合言葉を設定してください"); return }
        active.set(true)
        progressLabel = "受信"
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        transferWakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "DigaMobile:transfer").apply { acquire(6 * 60 * 60 * 1000L) }
        main.post(progressPoll)
        worker.execute {
            var success = 0
            val failed = ArrayList<String>()
            val notes = ArrayList<String>()
            for ((idx, item) in saveQueue.toList().withIndex()) {
                val safeTitle = item.optString("title", "recording").replace(Regex("[^\\p{L}\\p{N}._ -]"), "_").take(70).ifBlank { "recording" }
                val stamp = System.currentTimeMillis()
                val dest = File(recordingsDir, "${safeTitle}_$stamp.ts")
                main.post { setStatus("取得中 ${idx+1}/${saveQueue.size}: ${item.optString("title")}") }
                try {
                    val raw = python.getModule("android_api").callAttr("save", dataDir.absolutePath,
                        item.optString("location"), item.optString("id"), dest.absolutePath, writeSidecar,
                        pcMode, pcHost, pcPort, pcToken, pcDelete).toString()
                    val result = JSONObject(raw)
                    if (result.optBoolean("ok")) {
                        success++
                        val pc = result.optJSONObject("pc")
                        if (pc != null && !pc.optBoolean("sent")) notes.add("${item.optString("title")}: スマホには保存しましたが、自宅PCへは送れていません（${pc.optString("message")}）")
                        else if (pc != null && pc.optString("message").isNotEmpty()) notes.add("${item.optString("title")}: ${pc.optString("message")}")
                    } else failed.add("${item.optString("title")}: ${result.optJSONObject("error")?.optString("message")}")
                } catch (t: Throwable) { failed.add("${item.optString("title")}: ${t.message}") }
            }
            active.set(false)
            main.removeCallbacks(progressPoll)
            try { transferWakeLock?.release() } catch (_: Throwable) {}
            transferWakeLock = null
            main.post {
                window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                saveQueue.clear()
                val where = when (mode) {
                    2 -> "保存先: 自宅PC"
                    1 -> if (pcDelete) "保存先: 自宅PC" else "保存先: 自宅PC とスマホ"
                    else -> "保存先: ${recordingsDir.absolutePath}"
                }
                val summary = "取得終了: 成功 ${success} 件 / 失敗 ${failed.size} 件" + (if (notes.isEmpty()) "" else " / 要確認 ${notes.size} 件") + "。$where"
                if (failed.isEmpty() && notes.isEmpty()) {
                    if (mode == 2) {
                        content.removeAllViews()
                        content.addView(TextView(this).apply { text = "すべて自宅PCに届き、内容の一致も確認できました。スマホには保存していません。"; textSize = 14f })
                        setStatus(summary)
                    } else scanSaved { setStatus(summary) }
                } else {
                    val lines = ArrayList<String>()
                    if (failed.isNotEmpty()) lines.add("失敗した番組:\n" + failed.joinToString("\n"))
                    if (notes.isNotEmpty()) lines.add("要確認（「保存済み」から送り直せます）:\n" + notes.joinToString("\n"))
                    content.removeAllViews()
                    content.addView(TextView(this).apply { text = lines.joinToString("\n\n"); textSize = 14f; setTextIsSelectable(true) })
                    setStatus(summary)
                }
            }
        }
    }

    private fun cancelSave() {
        try {
            File(dataDir, "cancel.request").writeText("cancel")
            setStatus("中断要求を送りました。現在の処理の区切りで停止します")
        } catch (t: Throwable) { setStatus("中断要求に失敗: ${t.message}") }
    }

    private fun scanSaved(after: (() -> Unit)? = null) {
        setStatus("保存済み録画を確認しています…")
        runPython("scan_saved", dataDir.absolutePath, recordingsDir.absolutePath) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            savedRows = r.optJSONArray("rows") ?: JSONArray()
            currentMode = "saved"; content.removeAllViews()
            content.addView(TextView(this).apply { text = "保存済み (${savedRows.length()} 件)"; textSize = 18f })
            if (savedRows.length() > 0) content.addView(actionButton("すべて自宅PCへ送る") {
                sendToPc((0 until savedRows.length()).map { savedRows.getJSONObject(it) })
            })
            for (i in 0 until savedRows.length()) {
                val item = savedRows.getJSONObject(i)
                val row = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(0,8,0,8) }
                row.addView(TextView(this).apply { text = "${item.optString("title")}\n${item.optString("date")}  ${formatSize(item.optLong("size"))}\n${item.optString("name")}"; textSize = 13f })
                row.addView(actionButton("このTSを端末へ書き出す") { exportFile(File(item.optString("path")), "video/mp2t", item.optString("name")) })
                row.addView(actionButton("自宅PCへ送る") { sendToPc(listOf(item)) })
                content.addView(row)
            }
            setStatus("保存済み: ${savedRows.length()} 件")
            after?.invoke()
        }
    }

    private fun pcPrefs() = getSharedPreferences("pc_send", MODE_PRIVATE)

    private fun showPcSettings() {
        if (active.get()) return
        currentMode = "pc"; content.removeAllViews()
        val prefs = pcPrefs()
        fun field(hint: String, value: String, type: Int) = EditText(this).apply {
            this.hint = hint; setText(value); inputType = type; setSingleLine(true); textSize = 15f
        }
        val host = field("PCのアドレス (例: 100.101.102.103)", prefs.getString("host", "") ?: "", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        val port = field("ポート", prefs.getString("port", "8765") ?: "8765", InputType.TYPE_CLASS_NUMBER)
        val token = field("合言葉", prefs.getString("token", "") ?: "", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD)
        fun store() {
            prefs.edit().putString("host", host.text.toString().trim()).putString("port", port.text.toString().trim())
                .putString("token", token.text.toString().trim()).apply()
        }
        content.addView(TextView(this).apply {
            text = "自宅PCへの送信設定\nPCで「DigaMobile PC受信」を起動し、その画面に出ている3つを入力してください。スマホとPCの両方でTailscaleを接続しておきます。"
            textSize = 14f; setPadding(8,8,8,8)
        })
        content.addView(TextView(this).apply { text = "PCのアドレス"; textSize = 12f }); content.addView(host)
        content.addView(TextView(this).apply { text = "ポート"; textSize = 12f }); content.addView(port)
        content.addView(TextView(this).apply { text = "合言葉"; textSize = 12f }); content.addView(token)
        val result = TextView(this).apply { textSize = 14f; setPadding(8,12,8,8) }
        val buttons = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        buttons.addView(actionButton("保存") { store(); setStatus("PC設定を保存しました") })
        buttons.addView(actionButton("保存して接続テスト") {
            store(); result.text = ""; setStatus("自宅PCに接続しています…")
            runPython("pc_ping", dataDir.absolutePath, host.text.toString().trim(), port.text.toString().trim(), token.text.toString().trim()) { raw ->
                val r = JSONObject(raw)
                if (!r.optBoolean("ok")) {
                    setStatus("接続テスト失敗"); result.text = r.optJSONObject("error")?.optString("message") ?: raw
                } else if (!r.optBoolean("folder_ok")) {
                    setStatus("PCには接続できましたが、保存先が使えません")
                    result.text = "PC側の保存先フォルダが見つかりません。外付けHDDの接続か、PC受信ソフトの保存先設定を確認してください。\n保存先: ${r.optString("folder")}"
                } else {
                    setStatus("接続テスト成功")
                    result.text = "自宅PCに接続できました。\n保存先: ${r.optString("folder")}\n空き容量: ${formatSize(r.optLong("free"))}"
                }
            }
        })
        content.addView(buttons); content.addView(result)
        setStatus("PC設定")
    }

    private fun sendToPc(items: List<JSONObject>) {
        if (active.get()) { setStatus("ほかの処理が実行中です"); return }
        val prefs = pcPrefs()
        val host = prefs.getString("host", "") ?: ""
        val port = prefs.getString("port", "8765") ?: "8765"
        val token = prefs.getString("token", "") ?: ""
        if (host.isBlank() || token.isBlank()) { setStatus("先に「PC設定」で自宅PCのアドレスと合言葉を設定してください"); return }
        if (items.isEmpty()) return
        active.set(true)
        progressLabel = "送信"
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        transferWakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "DigaMobile:pcsend").apply { acquire(12 * 60 * 60 * 1000L) }
        try { File(dataDir, "transfer_progress.json").delete() } catch (_: Throwable) {}
        setStatus("自宅PCへ送信を開始します（${items.size} 件）")
        main.postDelayed(progressPoll, 700)
        worker.execute {
            var sent = 0
            var already = 0
            var cancelled = false
            val failed = ArrayList<String>()
            for (item in items) {
                try {
                    val raw = python.getModule("android_api").callAttr("pc_send", dataDir.absolutePath, host, port, token, item.optString("path")).toString()
                    val r = JSONObject(raw)
                    if (r.optBoolean("ok")) { if (r.optBoolean("already")) already++ else sent++ }
                    else if (r.optBoolean("cancelled")) { cancelled = true }
                    else failed.add("${item.optString("title")}: ${r.optJSONObject("error")?.optString("message")}")
                } catch (t: Throwable) { failed.add("${item.optString("title")}: ${t.message}") }
                if (cancelled) break
            }
            active.set(false)
            main.removeCallbacks(progressPoll)
            try { transferWakeLock?.release() } catch (_: Throwable) {}
            transferWakeLock = null
            val wasCancelled = cancelled
            val sentCount = sent
            val alreadyCount = already
            main.post {
                window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
                setStatus("送信終了: 送信 ${sentCount} 件 / 送信済みだった ${alreadyCount} 件 / 失敗 ${failed.size} 件" + if (wasCancelled) "（中断しました。次回は続きから送ります）" else "")
                content.removeAllViews()
                val lines = ArrayList<String>()
                if (failed.isEmpty() && !wasCancelled) lines.add("すべて自宅PCに届き、内容の一致も確認できました。スマホ側のファイルは残してあります。")
                if (wasCancelled) lines.add("中断しました。もう一度「自宅PCへ送る」を押すと、続きから送ります。")
                if (failed.isNotEmpty()) lines.add("失敗した番組:\n" + failed.joinToString("\n"))
                content.addView(TextView(this).apply { text = lines.joinToString("\n\n"); textSize = 14f; setTextIsSelectable(true) })
            }
        }
    }

    private fun openCredentials() { startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).apply { addCategory(Intent.CATEGORY_OPENABLE); type = "*/*" }, OPEN_CREDENTIALS) }

    @Deprecated("Deprecated in Android API; result API kept for broad device compatibility")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (resultCode != RESULT_OK || data?.data == null) return
        val uri = data.data!!
        if (requestCode == OPEN_CREDENTIALS) {
            try {
                val text = contentResolver.openInputStream(uri)!!.bufferedReader(Charsets.UTF_8).use { it.readText() }
                require(text.contains("PYDTCPIP_CERTIFICATE=") && text.contains("PYDTCPIP_PRIVATE_KEY=")) { "credentials.envに必要な2項目がありません" }
                val target = File(dataDir, "pydtcpip/credentials.env"); target.parentFile?.mkdirs(); target.writeText(text, Charsets.UTF_8)
                target.setReadable(false, false); target.setReadable(true, true); target.setWritable(false, false); target.setWritable(true, true)
                setStatus("資格情報をアプリ内の保護領域へ保存しました（画面・ログには値を表示しません）")
            } catch (t: Throwable) { setStatus("資格情報の読み込み失敗: ${t.message}") }
        } else if (requestCode == CREATE_EXPORT) {
            val file = pendingExport ?: return
            try {
                contentResolver.openOutputStream(uri, "w")!!.use { out -> file.inputStream().use { it.copyTo(out) } }
                setStatus("書き出しました: ${uri.lastPathSegment}")
            } catch (t: Throwable) { setStatus("書き出し失敗: ${t.message}") }
            pendingExport = null
        }
    }

    private fun exportFile(file: File, mime: String, name: String) {
        if (!file.isFile) { setStatus("ファイルが見つかりません: ${file.name}"); return }
        pendingExport = file; pendingExportMime = mime; pendingExportName = name
        startActivityForResult(Intent(Intent.ACTION_CREATE_DOCUMENT).apply {
            addCategory(Intent.CATEGORY_OPENABLE); type = mime; putExtra(Intent.EXTRA_TITLE, name)
        }, CREATE_EXPORT)
    }

    private fun exportCsv() {
        runPython("export_csv", dataDir.absolutePath, recordingsDir.absolutePath, File(cacheDir, "diga_saved.csv").absolutePath) { raw ->
            val r = JSONObject(raw)
            if (!r.optBoolean("ok")) { showError(r); return@runPython }
            exportFile(File(r.optString("path")), "text/csv", "diga_saved.csv")
        }
    }

    private fun exportLogs() {
        runPython("log_path", dataDir.absolutePath) { path ->
            val p = path.trim().trim('"')
            exportFile(File(p), "text/plain", "diga-mobile.log")
        }
    }

    private fun showError(r: JSONObject) {
        val e = r.optJSONObject("error")
        setStatus("${e?.optString("type") ?: "エラー"}: ${e?.optString("message") ?: r}")
        content.removeAllViews()
        val details = e?.optString("traceback") ?: r.toString(2)
        content.addView(TextView(this).apply { text = details; textSize = 11f; setTextIsSelectable(true) })
    }

    private fun formatSize(bytes: Long): String = when {
        bytes <= 0 -> "サイズ不明"
        bytes >= 1024L*1024*1024 -> String.format("%.2f GB", bytes / (1024.0*1024*1024))
        else -> String.format("%.0f MB", bytes / (1024.0*1024))
    }

    override fun onDestroy() {
        try { multicastLock?.release() } catch (_: Throwable) {}
        try { transferWakeLock?.release() } catch (_: Throwable) {}
        worker.shutdownNow()
        super.onDestroy()
    }
}
