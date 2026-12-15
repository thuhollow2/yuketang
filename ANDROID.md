# Android APK 构建与发布

APK 使用 Chaquopy 运行仓库中的 Python 程序。当前默认版本为 `0.1.5`。
推送到 `main` 会生成 `yuketang-helper-v0.1.5-debug.apk`。推送 `v0.1.5` 标签后，
签名配置完整时会自动发布 `yuketang-helper-v0.1.5.apk`。

## 检查更新

每次冷启动时，应用会在后台向 GitHub 查询一次最新正式版。发现更高版本时，
首页“服务状态”右侧会显示版本号，点击即可在浏览器打开[最新发布页](https://github.com/thuhollow2/yuketang/releases/latest)。
切换页面和从后台返回不会重复检查。无更新或检查失败时保持静默，不会自动下载安装。

## GitHub 自动构建

工作流位于 `.github/workflows/android-apk.yml`，支持：

- 推送到 `main` 或 `master`：自动生成 debug APK。
- 在 Actions 中手动运行 **Build Android APK**：生成所选分支的 debug APK。
- 推送 `vX.Y.Z` 标签：debug 和 release 都使用标签中的版本；签名配置完整时，
  自动生成 signed release APK 并附加到同名 GitHub Release。

分支构建使用 `app/build.gradle` 中的默认版本。`versionCode` 按
`X * 1000000 + Y * 1000 + Z` 生成，`0.1.5` 对应 `1005`。
`Y` 和 `Z` 的范围为 `0–999`。发布后续版本时，请同步递增标签和默认版本。

### 发布 0.1.5

确认当前分支为 `main` 且已检查所有改动后，在 PowerShell 7 中运行以下命令。命令只暂存已跟踪文件的改动，任一步失败都会停止后续操作。

```powershell
Set-Location 'E:\yuketang\public\yuketang' &&
git add -u &&
git diff --cached --check &&
git diff --cached --stat &&
git commit -m "Release Android v0.1.5" &&
git tag -a v0.1.5 -m "Release v0.1.5" &&
git push --atomic origin main refs/tags/v0.1.5
```

上述命令将提交和版本标签一并推送。只发布分支更新时，运行 `git push origin main` 即可触发调试版构建。

在 Actions 的构建记录中下载 `yuketang-debug-apk`；标签发布成功后，
也可在 Releases 下载正式 APK，或下载构建记录中的 `yuketang-release-apk`。

### 正式版签名条件

在 GitHub 仓库 **Settings → Secrets and variables → Actions** 中设置以下 Repository secrets：

| Secret | 内容 |
| --- | --- |
| `ANDROID_KEYSTORE_BASE64` | 正式签名 keystore 文件的 Base64 编码 |
| `ANDROID_KEYSTORE_PASSWORD` | keystore 密码 |
| `ANDROID_KEY_ALIAS` | 签名密钥别名 |
| `ANDROID_KEY_PASSWORD` | 签名密钥密码 |

后续升级必须继续使用同一份正式签名密钥。debug APK 与正式 APK 签名不同，
相互替换安装时可能需要先卸载；同签名且版本号递增的正式版可覆盖升级。

标签构建缺少任一 Secret 时，会在签名检查步骤明确失败，已上传的 debug APK 仍可下载。
普通分支的 debug 构建不需要这些 Secrets。Release 发布使用工作流自带的
`GITHUB_TOKEN`，工作流已声明 `contents: write` 权限。

## APK 中包含什么

构建任务会从仓库根目录同步 `main.py`、`yuketang.py`、`util.py`、`send.py`、
`llm.py`、`draw.py` 和字体 `msyh.ttc`，再与 `app/src/main/python` 合并打包。
因此，根目录 Python 代码提交后会进入新 APK；`README.md` 是仓库说明，无须打包。

Android 界面和 Python 服务共用 `app/src/main/python/config.json` 作为初始配置。首次启动预置一个停用的“测试账号”和一个停用的自定义模型。覆盖安装保留已有配置。升级到 `0.1.5` 后，旧版账号开关不会自动迁移，请按 [README 的账号配置说明](README.md#yuketang) 核对并保存。
根目录 `config.json` 和 `data` 不会打包到 APK。首次启动会在应用私有目录建立配置：

`/data/data/cn.yuketang.runner/files/yuketang/config.json`

在“配置 → 账号”中编辑测试账号或新增账号。账号默认停用，课程和考试开关默认全部关闭。按需勾选功能，打开“启用账号”并保存，再到首页启动服务。运行期间修改配置后，停止并重新启动服务才能生效。

Cookie、二维码和课程文件存储在同目录的 `data` 子目录。

模型预设包含 DeepSeek 和自定义 OpenAI 兼容接口。新配置的模型超时默认
为 300 秒；覆盖安装时保留已保存的设置，旧配置如需改为 300 秒，可在“配置 → 全局”中修改。
新增或编辑账号、通知、模型时，点击弹窗外部不会关闭编辑。名单按班级名称填写，
上课时间表不允许保存同名班级条目（名称首尾空白会忽略）。

## 本地构建

使用 JDK 17 和 Android SDK，通过仓库自带的 Gradle Wrapper 构建：

```powershell
.\gradlew.bat :app:assembleDebug
```

产物为 `app/build/outputs/apk/debug/yuketang-helper-v0.1.5-debug.apk`。
Linux/macOS 使用 `./gradlew :app:assembleDebug`。正式签名版还需设置
`ANDROID_KEYSTORE_PATH`、`ANDROID_KEYSTORE_PASSWORD`、`ANDROID_KEY_ALIAS`、
`ANDROID_KEY_PASSWORD` 环境变量，再运行 `:app:assembleRelease`。

最低支持 Android 7.0（API 24），包含 `arm64-v8a` 和 `x86_64`，
Python 程序在 Android 前台服务中运行。
