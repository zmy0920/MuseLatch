package org.muselatch.approver

import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ContentUris
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.webkit.JavascriptInterface
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.documentfile.provider.DocumentFile
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private val prefs by lazy { getSharedPreferences("muselatch_approver_prefs", Context.MODE_PRIVATE) }

    // Pending export payload if user triggers export before picking a backup folder on Android < 10
    private var pendingExportFilename: String? = null
    private var pendingExportJson: String? = null

    private val pickFolderLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocumentTree()
    ) { treeUri: Uri? ->
        if (treeUri == null) {
            notifyWeb("onNativeFolderPicked", JSONObject().put("ok", false).put("message", "已取消选择文件夹"))
            pendingExportFilename = null
            pendingExportJson = null
            return@registerForActivityResult
        }
        try {
            val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
            contentResolver.takePersistableUriPermission(treeUri, flags)
            prefs.edit().putString(KEY_BACKUP_TREE_URI, treeUri.toString()).apply()

            // Ensure dedicated MuseLatchKeys subfolder exists inside user's chosen directory
            val rootDoc = DocumentFile.fromTreeUri(this, treeUri)
            val subDir = rootDoc?.findFile(BACKUP_DIR_NAME)?.takeIf { it.isDirectory }
                ?: rootDoc?.createDirectory(BACKUP_DIR_NAME)
            val readablePath = formatSafReadablePath(treeUri, rootDoc)

            if (pendingExportFilename != null && pendingExportJson != null) {
                val res = writeBackupToTree(treeUri, pendingExportFilename!!, pendingExportJson!!)
                pendingExportFilename = null
                pendingExportJson = null
                notifyWeb("onNativeExportDone", res)
            } else {
                notifyWeb(
                    "onNativeFolderPicked",
                    JSONObject()
                        .put("ok", true)
                        .put("folder_name", subDir?.name ?: BACKUP_DIR_NAME)
                        .put("folder_path", readablePath)
                        .put("uri", treeUri.toString())
                )
            }
        } catch (e: Exception) {
            notifyWeb("onNativeFolderPicked", JSONObject().put("ok", false).put("message", e.message ?: "授权文件夹失败"))
        }
    }

    private val importKeyLauncher = registerForActivityResult(
        ActivityResultContracts.OpenDocument()
    ) { docUri: Uri? ->
        if (docUri == null) return@registerForActivityResult
        try {
            val content = contentResolver.openInputStream(docUri)?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }
                ?: throw IllegalStateException("无法读取所选文件")
            notifyWeb("onNativeKeyImported", JSONObject().put("ok", true).put("content", content))
        } catch (e: Exception) {
            notifyWeb("onNativeKeyImported", JSONObject().put("ok", false).put("message", e.message ?: "读取私钥文件失败"))
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        webView = WebView(this)
        setContentView(webView)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = false
            allowFileAccess = false
            allowContentAccess = false
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
        }

        // Restrict WebView strictly to local asset page
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val url = request?.url?.toString() ?: return true
                return !url.startsWith("file:///android_asset/")
            }
        }

        webView.addJavascriptInterface(ApproverJsBridge(), "AndroidApproverBridge")
        webView.loadUrl("file:///android_asset/approver.html")
    }

    private fun privateKeyFile(): File {
        val dir = File(filesDir, "keys")
        if (!dir.exists()) dir.mkdirs()
        return File(dir, "active_key.json")
    }

    private fun formatSafReadablePath(treeUri: Uri, rootDoc: DocumentFile?): String {
        val docId = try {
            DocumentsContract.getTreeDocumentId(treeUri)
        } catch (_: Exception) {
            ""
        }
        if (docId.startsWith("primary:")) {
            val rel = docId.removePrefix("primary:").trim('/')
            return if (rel.isEmpty()) {
                "内部存储/$BACKUP_DIR_NAME/"
            } else if (rel.endsWith(BACKUP_DIR_NAME)) {
                "内部存储/$rel/"
            } else {
                "内部存储/$rel/$BACKUP_DIR_NAME/"
            }
        }
        val base = rootDoc?.name ?: "已选目录"
        return if (base == BACKUP_DIR_NAME) "$base/" else "$base/$BACKUP_DIR_NAME/"
    }

    private fun getActiveSafTree(): Pair<Uri, DocumentFile>? {
        val treeStr = prefs.getString(KEY_BACKUP_TREE_URI, null)
        if (treeStr.isNullOrBlank()) return null
        return try {
            val uri = Uri.parse(treeStr)
            val doc = DocumentFile.fromTreeUri(this, uri)
            if (doc != null && doc.canWrite()) Pair(uri, doc) else null
        } catch (_: Exception) {
            null
        }
    }

    private fun listSafBackupFiles(rootDoc: DocumentFile): JSONArray {
        val arr = JSONArray()
        val targetDir = rootDoc.findFile(BACKUP_DIR_NAME)?.takeIf { it.isDirectory } ?: rootDoc
        val files = targetDir.listFiles()
            .filter { it.isFile && (it.name ?: "").endsWith(".json", ignoreCase = true) }
            .sortedByDescending { it.lastModified() }
        for (f in files) {
            arr.put(
                JSONObject()
                    .put("name", f.name ?: "key-backup.json")
                    .put("size_bytes", f.length())
                    .put("modified_ms", f.lastModified())
                    .put("uri", f.uri.toString())
            )
        }
        return arr
    }

    private fun listMediaStoreBackupFiles(): JSONArray {
        val arr = JSONArray()
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return arr
        try {
            val collection = MediaStore.Files.getContentUri("external")
            val projection = arrayOf(
                MediaStore.MediaColumns._ID,
                MediaStore.MediaColumns.DISPLAY_NAME,
                MediaStore.MediaColumns.SIZE,
                MediaStore.MediaColumns.DATE_MODIFIED,
                MediaStore.MediaColumns.RELATIVE_PATH
            )
            val selection = "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ? AND ${MediaStore.MediaColumns.DISPLAY_NAME} LIKE ?"
            val selectionArgs = arrayOf("$MEDIA_STORE_RELATIVE_PATH%", "%.json")
            val sortOrder = "${MediaStore.MediaColumns.DATE_MODIFIED} DESC"
            contentResolver.query(collection, projection, selection, selectionArgs, sortOrder)?.use { cursor ->
                val idIdx = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns._ID)
                val nameIdx = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns.DISPLAY_NAME)
                val sizeIdx = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns.SIZE)
                val modIdx = cursor.getColumnIndexOrThrow(MediaStore.MediaColumns.DATE_MODIFIED)
                while (cursor.moveToNext()) {
                    val id = cursor.getLong(idIdx)
                    val name = cursor.getString(nameIdx) ?: continue
                    val size = cursor.getLong(sizeIdx)
                    val modSec = cursor.getLong(modIdx)
                    val itemUri = ContentUris.withAppendedId(collection, id)
                    arr.put(
                        JSONObject()
                            .put("name", name)
                            .put("size_bytes", size)
                            .put("modified_ms", modSec * 1000L)
                            .put("uri", itemUri.toString())
                    )
                }
            }
        } catch (_: Exception) {
            // Best-effort listing; never crash UI
        }
        return arr
    }

    private fun findMediaStoreItem(filename: String): Uri? {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return null
        val collection = MediaStore.Files.getContentUri("external")
        val projection = arrayOf(MediaStore.MediaColumns._ID)
        val selection = "${MediaStore.MediaColumns.RELATIVE_PATH} LIKE ? AND ${MediaStore.MediaColumns.DISPLAY_NAME} = ?"
        val selectionArgs = arrayOf("$MEDIA_STORE_RELATIVE_PATH%", filename)
        contentResolver.query(collection, projection, selection, selectionArgs, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                val id = cursor.getLong(cursor.getColumnIndexOrThrow(MediaStore.MediaColumns._ID))
                return ContentUris.withAppendedId(collection, id)
            }
        }
        return null
    }

    private fun ensureMediaStoreFolderExists(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) return false
        val existing = findMediaStoreItem("README.txt")
        if (existing != null) return true
        return try {
            val collection = MediaStore.Files.getContentUri("external")
            val values = ContentValues().apply {
                put(MediaStore.MediaColumns.DISPLAY_NAME, "README.txt")
                put(MediaStore.MediaColumns.MIME_TYPE, "text/plain")
                put(MediaStore.MediaColumns.RELATIVE_PATH, MEDIA_STORE_RELATIVE_PATH)
            }
            val uri = contentResolver.insert(collection, values) ?: return false
            contentResolver.openOutputStream(uri, "wt")?.use { os ->
                val note = "MuseLatch 独立设备离线签批器私钥备份目录。\n" +
                    "请妥善保管此目录中的 *-PRIVATE-KEEP-SAFE.json 私钥备份文件，切勿上传到共享目录或群聊。\n"
                os.write(note.toByteArray(Charsets.UTF_8))
                os.flush()
            }
            true
        } catch (_: Exception) {
            false
        }
    }

    private fun writeBackupToMediaStore(filename: String, jsonContent: String): JSONObject {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            return JSONObject().put("ok", false).put("message", "当前系统版本低于 Android 10，请先选择备份文件夹")
        }
        return try {
            val collection = MediaStore.Files.getContentUri("external")
            val existing = findMediaStoreItem(filename)
            val targetUri = if (existing != null) {
                existing
            } else {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, filename)
                    put(MediaStore.MediaColumns.MIME_TYPE, "application/json")
                    put(MediaStore.MediaColumns.RELATIVE_PATH, MEDIA_STORE_RELATIVE_PATH)
                }
                contentResolver.insert(collection, values)
                    ?: return JSONObject().put("ok", false).put("message", "无法在默认目录创建备份文件")
            }

            contentResolver.openOutputStream(targetUri, "wt")?.use { os ->
                os.write(jsonContent.toByteArray(Charsets.UTF_8))
                os.flush()
            } ?: return JSONObject().put("ok", false).put("message", "写入默认备份目录失败")

            JSONObject()
                .put("ok", true)
                .put("backup_mode", "media_store_default")
                .put("folder_name", "Documents/$BACKUP_DIR_NAME")
                .put("folder_path", DEFAULT_FOLDER_READABLE_PATH)
                .put("filename", filename)
                .put("uri", targetUri.toString())
        } catch (e: Exception) {
            JSONObject().put("ok", false).put("message", e.message ?: "写入默认备份目录失败")
        }
    }

    private fun writeBackupToTree(treeUri: Uri, filename: String, jsonContent: String): JSONObject {
        val rootDoc = DocumentFile.fromTreeUri(this, treeUri)
            ?: return JSONObject().put("ok", false).put("message", "无法访问已选文件夹，请重新选择")
        val targetDir = rootDoc.findFile(BACKUP_DIR_NAME)?.takeIf { it.isDirectory }
            ?: rootDoc.createDirectory(BACKUP_DIR_NAME)
            ?: rootDoc

        // Replace existing file with the same name if present
        targetDir.findFile(filename)?.delete()
        val outFile = targetDir.createFile("application/json", filename)
            ?: return JSONObject().put("ok", false).put("message", "无法在该文件夹创建备份文件")

        contentResolver.openOutputStream(outFile.uri, "wt")?.use { os ->
            os.write(jsonContent.toByteArray(Charsets.UTF_8))
            os.flush()
        } ?: return JSONObject().put("ok", false).put("message", "写入备份文件失败")

        val readablePath = formatSafReadablePath(treeUri, rootDoc)
        return JSONObject()
            .put("ok", true)
            .put("backup_mode", "saf_custom")
            .put("folder_name", targetDir.name ?: BACKUP_DIR_NAME)
            .put("folder_path", readablePath)
            .put("filename", outFile.name ?: filename)
            .put("uri", outFile.uri.toString())
    }

    private fun tryLaunchFolderIntent(targetUri: Uri): Boolean {
        val candidates = listOf(
            Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(targetUri, DocumentsContract.Document.MIME_TYPE_DIR)
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            },
            Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(targetUri, "resource/folder")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
            },
            Intent(Intent.ACTION_OPEN_DOCUMENT_TREE).apply {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    putExtra(DocumentsContract.EXTRA_INITIAL_URI, targetUri)
                }
            }
        )
        for (intent in candidates) {
            try {
                if (intent.resolveActivity(packageManager) != null) {
                    startActivity(intent)
                    return true
                }
            } catch (_: Exception) {
                // Try next fallback
            }
        }
        return false
    }

    private fun notifyWeb(callbackName: String, payload: JSONObject) {
        val quoted = JSONObject.quote(payload.toString())
        val js = "window.$callbackName && window.$callbackName(JSON.parse($quoted));"
        runOnUiThread {
            webView.evaluateJavascript(js, null)
        }
    }

    inner class ApproverJsBridge {

        @JavascriptInterface
        fun getStorageInfo(): String {
            val savedFile = privateKeyFile()
            val saf = getActiveSafTree()
            val backupMode: String
            val folderPath: String
            val backupFiles: JSONArray

            if (saf != null) {
                backupMode = "saf_custom"
                folderPath = formatSafReadablePath(saf.first, saf.second)
                backupFiles = listSafBackupFiles(saf.second)
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                backupMode = "media_store_default"
                folderPath = DEFAULT_FOLDER_READABLE_PATH
                backupFiles = listMediaStoreBackupFiles()
            } else {
                backupMode = "unconfigured"
                folderPath = ""
                backupFiles = JSONArray()
            }

            return JSONObject()
                .put("platform", "android_app")
                .put("app_version", "0.4.6")
                .put("has_private_key", savedFile.exists() && savedFile.length() > 0)
                .put("private_dir_label", "App 私有加密隔离目录")
                .put("backup_mode", backupMode)
                .put("backup_folder_label", folderPath)
                .put("backup_folder_path", folderPath)
                .put("backup_files", backupFiles)
                .toString()
        }

        @JavascriptInterface
        fun ensureDefaultBackupFolder(): String {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                // Switch back to built-in default public Documents/MuseLatchKeys folder
                prefs.edit().remove(KEY_BACKUP_TREE_URI).apply()
                val created = ensureMediaStoreFolderExists()
                val files = listMediaStoreBackupFiles()
                return JSONObject()
                    .put("ok", created)
                    .put("backup_mode", "media_store_default")
                    .put("folder_path", DEFAULT_FOLDER_READABLE_PATH)
                    .put("backup_files", files)
                    .put("message", if (created) "已就绪：$DEFAULT_FOLDER_READABLE_PATH" else "创建默认备份文件夹失败，请改用自选文件夹")
                    .toString()
            }
            pendingExportFilename = null
            pendingExportJson = null
            runOnUiThread {
                pickFolderLauncher.launch(null)
            }
            return JSONObject().put("ok", true).put("picking_folder", true).toString()
        }

        @JavascriptInterface
        fun openBackupFolder(): String {
            val saf = getActiveSafTree()
            if (saf != null) {
                val subDir = saf.second.findFile(BACKUP_DIR_NAME)?.takeIf { it.isDirectory } ?: saf.second
                val readablePath = formatSafReadablePath(saf.first, saf.second)
                val launched = tryLaunchFolderIntent(subDir.uri)
                return if (launched) {
                    JSONObject().put("ok", true).put("folder_path", readablePath).toString()
                } else {
                    JSONObject()
                        .put("ok", false)
                        .put("folder_path", readablePath)
                        .put("message", "当前系统限制外部跳转目录，请在手机「文件管理」打开：$readablePath（也可直接使用下方 App 内备份列表）。")
                        .toString()
                }
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ensureMediaStoreFolderExists()
                val docUri = DocumentsContract.buildDocumentUri(
                    "com.android.externalstorage.documents",
                    "primary:Documents/$BACKUP_DIR_NAME"
                )
                val launched = tryLaunchFolderIntent(docUri)
                return if (launched) {
                    JSONObject().put("ok", true).put("folder_path", DEFAULT_FOLDER_READABLE_PATH).toString()
                } else {
                    JSONObject()
                        .put("ok", false)
                        .put("folder_path", DEFAULT_FOLDER_READABLE_PATH)
                        .put("message", "当前手机系统限制外部直接打开子目录，请在「文件管理」进入：$DEFAULT_FOLDER_READABLE_PATH（下方已直接列出备份文件）。")
                        .toString()
                }
            }

            return JSONObject()
                .put("ok", false)
                .put("message", "请先点击「改选/创建备份文件夹」指定备份目录。")
                .toString()
        }

        @JavascriptInterface
        fun importBackupByUri(uriStr: String): String {
            return try {
                val uri = Uri.parse(uriStr)
                val content = contentResolver.openInputStream(uri)?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }
                    ?: throw IllegalStateException("无法读取该备份文件")
                JSONObject().put("ok", true).put("content", content).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "读取备份文件失败").toString()
            }
        }

        @JavascriptInterface
        fun saveKeyToPrivate(jsonStr: String): String {
            return try {
                // Validate JSON before persisting
                JSONObject(jsonStr)
                val target = privateKeyFile()
                val tmp = File(target.parentFile, "active_key.json.tmp")
                tmp.writeText(jsonStr, Charsets.UTF_8)
                if (!tmp.renameTo(target)) {
                    target.writeText(jsonStr, Charsets.UTF_8)
                    tmp.delete()
                }
                JSONObject().put("ok", true).put("path_label", "App 私有目录/keys/active_key.json").toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "保存到私有目录失败").toString()
            }
        }

        @JavascriptInterface
        fun loadKeyFromPrivate(): String {
            return try {
                val f = privateKeyFile()
                if (!f.exists()) {
                    JSONObject().put("ok", false).put("not_found", true).toString()
                } else {
                    JSONObject().put("ok", true).put("content", f.readText(Charsets.UTF_8)).toString()
                }
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "读取私有目录失败").toString()
            }
        }

        @JavascriptInterface
        fun pickBackupFolder() {
            pendingExportFilename = null
            pendingExportJson = null
            runOnUiThread {
                pickFolderLauncher.launch(null)
            }
        }

        @JavascriptInterface
        fun exportKeyToBackupFolder(filename: String, jsonStr: String): String {
            val saf = getActiveSafTree()
            if (saf != null) {
                return writeBackupToTree(saf.first, filename, jsonStr).toString()
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                return writeBackupToMediaStore(filename, jsonStr).toString()
            }
            // Android < 10 with no persisted folder yet: launch SAF folder picker and auto-write upon selection
            pendingExportFilename = filename
            pendingExportJson = jsonStr
            runOnUiThread {
                pickFolderLauncher.launch(null)
            }
            return JSONObject().put("ok", true).put("picking_folder", true).toString()
        }

        @JavascriptInterface
        fun importKeyFile() {
            runOnUiThread {
                importKeyLauncher.launch(arrayOf("application/json", "text/plain", "*/*"))
            }
        }

        @JavascriptInterface
        fun copyToClipboard(label: String, text: String): String {
            return try {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText(label, text))
                JSONObject().put("ok", true).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "复制失败").toString()
            }
        }

        @JavascriptInterface
        fun readFromClipboard(): String {
            return try {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                val clip = cm.primaryClip
                val text = if (clip != null && clip.itemCount > 0) {
                    clip.getItemAt(0).coerceToText(this@MainActivity)?.toString() ?: ""
                } else ""
                JSONObject().put("ok", true).put("text", text).toString()
            } catch (e: Exception) {
                JSONObject().put("ok", false).put("message", e.message ?: "读取剪贴板失败").toString()
            }
        }
    }

    companion object {
        private const val KEY_BACKUP_TREE_URI = "backup_tree_uri"
        private const val BACKUP_DIR_NAME = "MuseLatchKeys"
        private val MEDIA_STORE_RELATIVE_PATH = "${Environment.DIRECTORY_DOCUMENTS}/$BACKUP_DIR_NAME/"
        private const val DEFAULT_FOLDER_READABLE_PATH = "内部存储/Documents/$BACKUP_DIR_NAME/"
    }
}
