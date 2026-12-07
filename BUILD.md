# Build the DropKeeper APK (GitHub Actions)

1. Create a **private** GitHub repository (e.g. `dropkeeper`) and push the contents of this folder to it (the folder with `android/`, `patch/`, `server/`, `.github/` at the top).
2. Create a token: GitHub → Settings → Developer settings → Personal access tokens → **Tokens (classic)** → Generate → tick only `read:packages` → copy it.
   (The app downloads Tonkeeper's ChainKit and Trust Wallet's wallet-core from GitHub Packages, which wants a login even for public packages.)
3. In the repository: Settings → Secrets and variables → Actions → New repository secret, two of them:
   - `GH_PACKAGES_USER` = your GitHub username
   - `GH_PACKAGES_TOKEN` = the token from step 2
4. Actions tab → **Build DropKeeper APK** → Run workflow. It takes 20–40 minutes.
5. When it is green, open the run → Artifacts → **DropKeeper-apk** → download, unzip, install the `.apk` on an arm64 Android phone (allow "install unknown apps").

What the workflow does: sets up Java 21 and the Android SDK, writes `local.properties` from the secrets, writes a placeholder `google-services.json`
(the app needs the file to build; Firebase reporting is switched off in the manifest anyway), downloads the ChainKit libraries and rewrites
`tonapi.io` / `multi.tonkeeper.com` inside them to `keeper.dropgrams.com` (`patch/chainkit_patch.py`), then runs
`./gradlew :apps:wallet:instance:main:assembleDefaultDebug`.

The debug build installs as `com.dropgram.keeper.debug`, named DropKeeper, arm64 only.
