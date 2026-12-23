# MuseLatch 离线签批器 Android App（源码工程）

当前版本 **0.4.6**（`versionCode 3`；debug 构建自动加 `.debug` 包名后缀与 `-debug` 版本后缀）。本工程将 MuseLatch 0.4.5 离线签批器（批量勾选一次签、一页闭环、玻璃气泡界面）封装为独立 Android App，并加入**多密钥钥匙环**：

- **多把钥匙起名切换**：例如两个 Muse 账号各一把钥匙，起名「一号」「二号」，在密钥区钥匙环列表点「切换」换当前钥匙；顶部胶囊醒目显示当前昵称与 `key_id`。
- **生成不覆盖**：生成新钥匙时填昵称与 `key_id`；`key_id` 已存在会被拒绝，不会覆盖已有钥匙。
- **导入加入钥匙环**：导入旧版单钥匙备份会加入钥匙环（不覆盖已有）；`key_id` 重复且公钥相同则切换到已有那把，公钥不同则拒绝导入并提示。导入前可在昵称框填好名字（与当前钥匙不同才采用），否则自动起名一号/二号/…
- **每把单独导出**：钥匙环列表里每把钥匙可单独「导出备份」，文件名 `muselatch-key-<key_id>.json`，内容为旧版单钥匙 JSON 格式，旧版 App 也能导入；「导出当前钥匙备份」按钮保留。
- **挑战 key_id 拦截**：粘贴挑战码后若其 `key_id` 与当前钥匙不一致，红字警告并阻止签发（批量签批同样拦截）；钥匙环里有匹配钥匙时可一键切换。
- **向后兼容迁移**：旧版保存在 App 私有目录的单把钥匙，首次打开 0.4.6 会自动迁移为钥匙环第一把（昵称默认「一号」），不会丢钥匙。
- **数据格式**：钥匙环以一个 JSON 存回原 App 私有目录文件（复用原桥 `saveKeyToPrivate`/`loadKeyFromPrivate`）：`{format:"muselatch-keyring/v1", active_key_id, keys:[{nickname,key_id,algorithm,private_seed_b64,public_key_b64}]}`。无 Android 桥的网页环境下钥匙环只存内存，靠导出/导入备份文件保管。
- **升级务必覆盖安装、不要卸载**：升级前先在旧版导出一次私钥备份到 `Documents/MuseLatchKeys/`；然后直接覆盖安装新版 APK（包名不变，App 私有目录与钥匙保留）。**不要先卸载**——卸载会删掉 App 私有目录里的钥匙，只能靠备份文件重新导入。

- **零联网权限**：`AndroidManifest.xml` **不声明 `INTERNET` 权限**，且关闭 `allowBackup="false"`，从 Android 系统层杜绝私钥联网或被云备份同步。
- **私钥自动保存（免手动挪文件）**：生成或导入密钥后，自动保存到 **App 私有隔离目录**，下次打开 App 自动载入。
- **一键创建/选定备份文件夹**：调用 Android 原生 SAF 目录选择器，在用户选定位置自动创建 `MuseLatchKeys/` 文件夹并一键导出私钥备份 JSON。
- **高效日常签批**：支持**一键粘贴挑战码**、**一键清空挑战码**（同步清掉旧预览与旧批准码）、公私钥配对自动校验、`key_id` 一致性核对提醒，以及原生剪贴板**一键复制批准码**。

---

## 方式一：2 分钟云端自动出 APK（免装 Android Studio，推荐）

1. 在 GitHub 新建一个**私有仓库**，把本文件夹全部内容上传进去。
2. 进入仓库顶部的 **Actions** → 左侧点击 **Build MuseLatch Approver APK** → 点击右侧 **Run workflow**：
   - **首次试装**：保持默认 `release-selfsigned`，点击绿色按钮运行，约 2 分钟后在页面底部 **Artifacts** 下载 `MuseLatch-Approver-APK` 解压即可得到可直接安装的 `.apk`。
   - **长期固定签名（推荐，支持后续直接覆盖升级不丢私钥）**：
     1. 在本机执行一次以下命令生成你的个人签名密钥（妥善保存，以后升级都用它）：
        ```bash
        keytool -genkeypair -v -keystore muselatch-release.jks -alias muselatch \
          -keyalg RSA -keysize 2048 -validity 10000
        base64 -w 0 muselatch-release.jks
        ```
     2. 在仓库 **Settings → Secrets and variables → Actions** 中添加 4 个 Secret：`MUSELATCH_KEYSTORE_BASE64`、`MUSELATCH_KEYSTORE_PASSWORD`、`MUSELATCH_KEY_ALIAS`（填 `muselatch`）、`MUSELATCH_KEY_PASSWORD`。
     3. 运行 Workflow 时选择 `release-with-secrets` 即可产出你专属签名的正式 APK。

---

## 方式二：本机 Android Studio / Gradle 直接编译

1. 用 Android Studio 打开本目录，等待 Gradle 同步完成。
2. 菜单栏点击 **Build → Build Bundle(s) / APK(s) → Build APK(s)**（或在终端运行 `gradle assembleDebug` / `gradle assembleRelease`）。
3. 编译好的 APK 位于 `app/build/outputs/apk/`。

---

## 手机安装与签名注意事项

1. **Android 强制要求 APK 必须签名**：无签名 APK 无法安装；本工程通过上述个人自签名即可直接侧载安装，完全免费，无需上架商店。
2. **首次侧载安装**：在安卓手机上允许“安装未知来源应用”；国产手机若弹出“未上架应用风险提示”，选择“仍要安装”即可（安装后可在系统权限页确认本 App 无网络权限）。
3. **升级覆盖提醒**：升级前先导出一次备份，再用同一把签名 keystore **覆盖安装**（不要卸载），App 私有目录里的钥匙环会保留，旧版单钥匙会自动迁移。更换签名需先卸载旧版，卸载会删私有目录钥匙，卸载前务必先把每把钥匙都**「导出备份」**到 `Documents/MuseLatchKeys/`，装好新版后逐把导入加入钥匙环。

## 0.3.1 新增特性（面向日常正式使用）
- **一键自建默认备份文件夹（零额外权限）**：Android 10+ 自动通过系统 `MediaStore` 创建并写入 `内部存储/Documents/MuseLatchKeys/`，无需每次手动在目录树中寻找路径，重装 App 后备份文件依然保留。
- **App 内直接查看与复制文件夹地址**：界面固定显示完整可读路径（`内部存储/Documents/MuseLatchKeys/`）并提供「复制文件夹路径」。
- **App 内打开文件夹 + 内置备份文件清单**：点击「打开备份文件夹」可直接拉起手机文件管理器定位该目录；同时在 App 内直接列出已存的 `.json` 私钥备份文件名与时间，支持一键「直接导入」，即使部分国产 ROM 限制外部跳转子目录也能轻松找到备份。
