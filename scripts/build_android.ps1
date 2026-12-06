$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
$FrontendDir = Join-Path $RootDir "frontend"
$AndroidDir = Join-Path $FrontendDir "android"
$OutApkDir = Join-Path $RootDir "backend\data\downloads"
$OutApkPath = Join-Path $OutApkDir "audiohub.apk"

$env:JAVA_HOME = "E:\android-build-tools\jdk17"
$env:ANDROID_KEYSTORE_PATH = if ($env:ANDROID_KEYSTORE_PATH) { $env:ANDROID_KEYSTORE_PATH } else { "E:\android-build-tools\keystores\audiohub-release.jks" }
$env:ANDROID_KEYSTORE_PASSWORD = if ($env:ANDROID_KEYSTORE_PASSWORD) { $env:ANDROID_KEYSTORE_PASSWORD } else { "AudioHubRelease2026!" }
$env:ANDROID_KEY_ALIAS = if ($env:ANDROID_KEY_ALIAS) { $env:ANDROID_KEY_ALIAS } else { "audiohub" }
$env:ANDROID_KEY_PASSWORD = if ($env:ANDROID_KEY_PASSWORD) { $env:ANDROID_KEY_PASSWORD } else { "AudioHubRelease2026!" }

if (-not (Test-Path $env:ANDROID_KEYSTORE_PATH)) {
    throw "Release keystore not found at $env:ANDROID_KEYSTORE_PATH"
}

Write-Host "==> Building frontend bundle..."
Push-Location $FrontendDir
try {
    npm run build
    if ($LASTEXITCODE -ne 0) { throw "npm run build failed" }

    Write-Host "==> Syncing Capacitor Android project..."
    npx cap sync android
    if ($LASTEXITCODE -ne 0) { throw "npx cap sync android failed" }
} finally {
    Pop-Location
}

Write-Host "==> Assembling signed release APK..."
Push-Location $AndroidDir
try {
    .\gradlew.bat --stop | Out-Null
    .\gradlew.bat assembleRelease --no-daemon
    if ($LASTEXITCODE -ne 0) { throw "Gradle assembleRelease failed" }
} finally {
    Pop-Location
}

$BuiltApk = Join-Path $AndroidDir "app\build\outputs\apk\release\app-release.apk"
if (-not (Test-Path $BuiltApk)) {
    throw "Built APK not found at $BuiltApk"
}

$ApkSigner = Get-ChildItem -Path "E:\android-build-tools\android-sdk\build-tools" -Recurse -Filter "apksigner.bat" | Select-Object -First 1 -ExpandProperty FullName
if ($ApkSigner) {
    Write-Host "==> Verifying APK signature via $ApkSigner..."
    & $ApkSigner verify --verbose --print-certs $BuiltApk
    if ($LASTEXITCODE -ne 0) { throw "apksigner verification failed" }
}

New-Item -ItemType Directory -Force -Path $OutApkDir | Out-Null
Copy-Item -Path $BuiltApk -Destination $OutApkPath -Force
Write-Host "==> Release APK copied to $OutApkPath"

$GradleText = Get-Content (Join-Path $AndroidDir "app\build.gradle") -Raw
$VersionCode = if ($GradleText -match 'versionCode\s+(\d+)') { [int]$Matches[1] } else { $null }
$VersionName = if ($GradleText -match 'versionName\s+"([^"]+)"') { $Matches[1] } else { $null }
$ApkHash = (Get-FileHash -Path $OutApkPath -Algorithm SHA256).Hash.ToLower()
$MetaJson = @{
    filename = "audiohub.apk"
    version_code = $VersionCode
    version_name = $VersionName
    sha256 = $ApkHash
} | ConvertTo-Json
$MetaPath = Join-Path $OutApkDir "apk_meta.json"
[System.IO.File]::WriteAllText($MetaPath, $MetaJson, [System.Text.UTF8Encoding]::new($false))
Write-Host "==> APK metadata written to $MetaPath (v$VersionName / code $VersionCode / $($ApkHash.Substring(0, 12)))"
