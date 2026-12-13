package cn.yuketang.runner

import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

private const val REPOSITORY = "thuhollow2/yuketang"
internal const val LATEST_RELEASE_URL = "https://github.com/$REPOSITORY/releases/latest"

// Match the versionCode calculation in app/build.gradle.
internal fun newerVersion(tag: String, currentCode: Int): String? {
    val version = tag.removePrefix("v")
    if (!version.matches(Regex("""\d{1,4}\.\d{1,3}\.\d{1,3}"""))) return null
    val (major, minor, patch) = version.split('.').map { it.toLong() }
    val code = major * 1_000_000 + minor * 1_000 + patch
    return "v$version".takeIf { code > currentCode && code <= 2_100_000_000 }
}

// Cache even a failed check until the next cold start.
internal val availableUpdate: String? by lazy {
    runCatching {
        val url = URL("https://api.github.com/repos/$REPOSITORY/releases/latest")
        val connection = url.openConnection() as HttpURLConnection
        try {
            connection.connectTimeout = 5000
            connection.readTimeout = 5000
            connection.setRequestProperty("Accept", "application/vnd.github+json")
            connection.setRequestProperty("User-Agent", "Yuketang-Android/${BuildConfig.VERSION_NAME}")
            if (connection.responseCode != HttpURLConnection.HTTP_OK) return@runCatching null
            val release = connection.inputStream.bufferedReader().use { JSONObject(it.readText()) }
            if (release.optBoolean("draft") || release.optBoolean("prerelease")) return@runCatching null
            newerVersion(release.optString("tag_name"), BuildConfig.VERSION_CODE)
        } finally {
            connection.disconnect()
        }
    }.getOrNull()
}
