package de.dartcam.phone;

import android.app.Activity;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.webkit.JavascriptInterface;
import androidx.activity.EdgeToEdge;
import androidx.activity.SystemBarStyle;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import com.getcapacitor.BridgeActivity;
import android.util.Base64;
import java.io.File;
import java.io.FileOutputStream;

public class MainActivity extends BridgeActivity {

    // Raise when the native side gets something new the web files rely on. An update from the server
    // (phone/www/update.json "native") that needs more than this waits for a new APK.
    public static final int NATIVE_LEVEL = 1;

    // Android 17+: connections to the local network (the DartCam server at home, 192.168.x.x / 10.x.x.x)
    // need this permission, otherwise they hang without an error.
    private static final String LOCAL_NETWORK = "android.permission.ACCESS_LOCAL_NETWORK";
    private static final String CAP_PREFS = "CapWebViewSettings";   // com.getcapacitor.plugin.WebView
    private static final String CAP_PATH = "serverBasePath";
    private static final String PREFS = "dartcam";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        // Updated web files that did not start twice in a row (bootOk never came): back to the built-in ones.
        SharedPreferences p = getSharedPreferences(PREFS, Activity.MODE_PRIVATE);
        SharedPreferences cap = getSharedPreferences(CAP_PREFS, Activity.MODE_PRIVATE);
        int boots = p.getInt("boots", 0);
        String path = cap.getString(CAP_PATH, "");
        if (path != null && !path.isEmpty() && boots >= 2) {
            cap.edit().putString(CAP_PATH, "").apply();
            p.edit().putString("failed", new File(path).getName()).putInt("boots", 0).apply();
        } else {
            p.edit().putInt("boots", boots + 1).apply();
        }
        super.onCreate(savedInstanceState);
        // dark app: light status bar / navigation bar icons
        EdgeToEdge.enable(this, SystemBarStyle.dark(Color.TRANSPARENT), SystemBarStyle.dark(Color.TRANSPARENT));
        getBridge().getWebView().addJavascriptInterface(new Native(), "DartCamNative");
        if (Build.VERSION.SDK_INT >= 37
                && ContextCompat.checkSelfPermission(this, LOCAL_NETWORK) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[] { LOCAL_NETWORK }, 1);
        }
    }

    /** window.DartCamNative in the web page (app.js: the self update). */
    class Native {
        @JavascriptInterface
        public int nativeLevel() { return NATIVE_LEVEL; }

        @JavascriptInterface
        public String appVersion() {
            try {
                return getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
            } catch (Exception e) {
                return "";
            }
        }

        /** The page started fine: the web files in use are good. */
        @JavascriptInterface
        public void bootOk() {
            getSharedPreferences(PREFS, Activity.MODE_PRIVATE).edit().putInt("boots", 0).apply();
        }

        /** Folder of the web files in use ("" = the ones built into the APK). */
        @JavascriptInterface
        public String webPath() {
            return getSharedPreferences(CAP_PREFS, Activity.MODE_PRIVATE).getString(CAP_PATH, "");
        }

        /** Name of the folder that failed to start (and was dropped), "" = none; cleared by reading it. */
        @JavascriptInterface
        public String takeFailed() {
            SharedPreferences p = getSharedPreferences(PREFS, Activity.MODE_PRIVATE);
            String f = p.getString("failed", "");
            p.edit().remove("failed").apply();
            return f;
        }

        // ---- the downloaded versions: <app files>/web/<name>/...
        private File webRoot() { return new File(getFilesDir(), "web"); }

        private boolean plain(String s) { return s != null && s.matches("[A-Za-z0-9_.-]+") && !s.startsWith("."); }

        /** An empty folder for version `name`; returns its path ("" = bad name). */
        @JavascriptInterface
        public String prepareWeb(String name) {
            if (!plain(name)) return "";
            File d = new File(webRoot(), name);
            delete(d);
            d.mkdirs();
            return d.getAbsolutePath();
        }

        /** Write one file (base64) into version `name`; rel = "app.js" or "img/x.png". */
        @JavascriptInterface
        public boolean writeWeb(String name, String rel, String base64) {
            if (!plain(name) || rel == null) return false;
            for (String part : rel.split("/")) if (!plain(part)) return false;
            File f = new File(new File(webRoot(), name), rel);
            f.getParentFile().mkdirs();
            try (FileOutputStream out = new FileOutputStream(f)) {
                out.write(Base64.decode(base64, Base64.DEFAULT));
                return true;
            } catch (Exception e) {
                return false;
            }
        }

        /** Delete every downloaded version except `keep1` and `keep2`. */
        @JavascriptInterface
        public void cleanupWeb(String keep1, String keep2) {
            File[] all = webRoot().listFiles();
            if (all == null) return;
            for (File d : all) if (!d.getName().equals(keep1) && !d.getName().equals(keep2)) delete(d);
        }

        private void delete(File f) {
            File[] kids = f.listFiles();
            if (kids != null) for (File k : kids) delete(k);
            f.delete();
        }

        /** Use the web files in folder `path` from now on ("" = the built-in ones) and reload the page. */
        @JavascriptInterface
        public void useWeb(final String path) {
            if (!path.isEmpty() && !new File(path, "index.html").isFile()) return;
            getSharedPreferences(CAP_PREFS, Activity.MODE_PRIVATE).edit().putString(CAP_PATH, path).apply();
            getSharedPreferences(PREFS, Activity.MODE_PRIVATE).edit().putInt("boots", 0).apply();
            runOnUiThread(() -> {
                if (path.isEmpty()) recreate();
                else getBridge().setServerBasePath(path);
            });
        }
    }
}
