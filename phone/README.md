# DartCam phone app (Android)

Play X01 and Cricket on the phone without a camera: you tap what you hit (Double / Triple + number, 25, Bull, Miss).
Every game is kept on the phone and uploaded to the DartCam server as its own device
(`<device name>/history.db`, the same file and format a PC uploads with `cloudsync.py`).
So the games show up in the statistics of every PC and of the server. The app reads the statistics of all devices
from the server: overview (`/api/stats`), a player with every dart for the heatmap (`/api/stats/player?...&throws=1`)
and one game with its rounds (`/api/stats/game?id=N`).

Settings → Developer mode shows the test mode on the start screen (like on the PC); test games are never uploaded.

- `www/game.js`: X01, Cricket and the test mode, ported 1:1 from `modes.py` / `x01.py`. **Change it together with modes.py.**
- `www/heat.js`: the dartboard heatmap (same frame, blur and colours as `stats.heatmap_rgba`)
- `www/db.js`: writes the phone's `history.db` (schema and filling like `history.py`)
- `www/app.js`: screens, local storage, sync, statistics
- `android/`: the Capacitor Android project (generated, plus `MainActivity.java` and the manifest edits:
  plain HTTP, vibration, and Android 17's `ACCESS_LOCAL_NETWORK` permission)
- `publish_apk.py`: builds the APK and puts it on the server for download

## Updates

The app updates itself from the DartCam server, like the PCs: commit and push to GitHub, the server takes the new
commit (every 30 min or "Check GitHub now"), and the phone fetches the changed files of `phone/www/`
(`GET /api/phone`, `/api/phone/file/<path>`). The check runs at every app start (and in Settings → Check for updates);
"New version ready — tap to update" on the home screen switches to the new version.

- Only `phone/www/` is updated this way. A change in `android/` (Java, manifest, permissions) needs a new APK:
  raise `NATIVE_LEVEL` in `MainActivity.java` and `"native"` in `www/update.json` together, then phones with the old
  APK do not take that update.
- A version that does not start twice in a row (its app.js never calls `Updater.started()`) falls back to the files in
  the APK and is not downloaded again. Settings → "Use built-in version" does the same by hand.
- A newly installed APK always starts with its own files (every build gets a new versionCode).

## Checks

    node phone/test_game.js 2000   # random games: modes.py and game.js give the same throws / visits / state
    node phone/test_db.js          # the phone history.db imported with history.py gives the same statistics

## Install on a phone

Open the DartCam server's web page on the phone (e.g. http://192.168.0.182:8765), log in with the access key,
Status → **Phone app** → **Download DartCam.apk**, open it and install. In the app: allow "Nearby devices" (Android 17
needs it to reach the server in the home network), then Settings: the same server address(es) and access key as on
the PC (Settings → Server).

## Put a new APK on the server

Only needed after changes in `android/` (everything in `www/` reaches the phones by itself, see Updates).
Needs Node and Android Studio (its SDK and the JDK in its `jbr` folder):

    py phone/publish_apk.py              # builds the APK and uploads it to the server (settings.json)
    py phone/publish_apk.py --no-build   # uploads the last build

The phones install it from the web page again; their games stay. It has to be built on the same PC every time
(debug signing key in `%USERPROFILE%\.android`), otherwise Android refuses to install it over the old one.
