"""Exercise the production C# 302/range downloader and filename selection."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from tests.test_client_icon_refresh_winforms import find_csharp_compiler
from tests.test_client_variant_icon_windows import fixture_source


DATA = b"MZ" + bytes(range(256)) * 8192


class Cloud302DownloadWindowsTests(unittest.TestCase):
    def test_signed_redirect_download_preserves_name_and_rejects_html(self):
        if os.name != "nt":
            self.skipTest("Windows desktop required")
        compiler = find_csharp_compiler()
        if not compiler:
            self.skipTest("C# compiler required")
        hits = Counter()
        lock = threading.Lock()
        leaked_keys = []
        refresh_requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                refresh_requests.append(body)
                files = [{"id": "unrelated", "name": "wrong.exe", "url": "http://127.0.0.1/unused"},
                         {"id": "tt-file", "name": "TT多开器.exe",
                          "url": f"http://127.0.0.1:{self.server.server_port}/x/returned?apiKeySign=a%2Bb&keep=1",
                          "headers": {"Referer": "https://share.example/"}}]
                reply = json.dumps({"files": files}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def do_GET(self):
                with lock:
                    hits[self.path] += 1
                    if self.headers.get("X-API-Key"):
                        leaked_keys.append(self.path)
                if self.path == "/x/returned?apiKeySign=a%2Bb&keep=1":
                    self.send_response(302)
                    self.send_header("Location", "/cdn/random-id?sig=keep%2Bme&part=1")
                    self.end_headers()
                    return
                if self.path in ("/html", "/xhtml"):
                    body = b"<!doctype html><html>404 NotFound</html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xhtml+xml" if self.path == "/xhtml" else "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/short":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"MZshort")
                    self.close_connection = True
                    return
                if self.path == "/expired":
                    self.send_error(403)
                    return
                if self.path != "/cdn/random-id?sig=keep%2Bme&part=1":
                    self.send_error(404)
                    return
                header = self.headers.get("Range", "")
                start, end = 0, len(DATA) - 1
                if header:
                    left, right = header.removeprefix("bytes=").split("-")
                    start, end = int(left), int(right) if right else end
                body = DATA[start:end + 1]
                self.send_response(206 if header else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                if header:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        runner = r'''
internal static class CloudDownloadRunner
{
    [STAThread]
    private static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        try
        {
            using (var form = new ToolboxClient.ToolboxForm(args[0] + "/api/toolbox/config?key=fixture"))
                form.RunCloudDownloadFixture(args[0], args[1]);
            return 0;
        }
        catch (Exception ex) { Console.Error.WriteLine(ex); return 1; }
    }
}
'''
        methods = r'''
        public void RunCloudDownloadFixture(string root, string directory)
        {
            string parseFailure = CloudResolverErrorMessage(new Exception("{\"error\":\"解析服务返回文件列表为空\",\"code\":\"QAIU_FILES_EMPTY\"}"));
            if (!parseFailure.Contains("QAIU_FILES_EMPTY") || parseFailure.StartsWith("{"))
                throw new Exception("Specific resolver error was lost");
            string name = "TT多开器.exe";
            var raw = CreateRawDownloadRequest(root + "/x/returned?apiKeySign=a%2Bb&keep=1", name, true);
            if (raw.FileName != name || raw.BrowserOnly) throw new Exception("Resolver filename lost or browser requested");
            var task = new DownloadTask(raw.Url, raw.FileName, Path.Combine(directory, raw.FileName), raw.Url);
            task.CloudResolverDownload = true;
            DownloadFileAttempt(task, 1);
            if (!File.Exists(task.Path)) throw new Exception("No file saved");
            var html = new DownloadTask(root + "/html", "404.exe", Path.Combine(directory, "404.exe"));
            bool rejected = false;
            try { DownloadFileAttempt(html, 1); }
            catch (Exception ex) { rejected = IsDownloadRetryStopFailure(ex); }
            if (!rejected || File.Exists(html.Path)) throw new Exception("HTML accepted or retry not stopped");
            var xhtml = new DownloadTask(root + "/xhtml", "xhtml.exe", Path.Combine(directory, "xhtml.exe"));
            rejected = false;
            try { DownloadFileSingleConnection(xhtml, 1); }
            catch (Exception ex) { rejected = IsDownloadRetryStopFailure(ex); }
            if (!rejected || File.Exists(xhtml.Path)) throw new Exception("XHTML accepted");
            var shortFile = new DownloadTask(root + "/short", "short.exe", Path.Combine(directory, "short.exe"));
            rejected = false;
            try { DownloadFileSingleConnection(shortFile, 1); }
            catch (Exception) { rejected = true; }
            if (!rejected) throw new Exception("Incomplete HTTP body accepted");
            var expired = new DownloadTask(root + "/expired", name, Path.Combine(directory, "refresh.exe"));
            expired.CloudResolverDownload = true;
            expired.CloudButtonId = "tt-button";
            expired.CloudFileId = "tt-file";
            Exception failure = null;
            try { DownloadFileAttempt(expired, 1); }
            catch (Exception ex) { failure = ex; }
            if (failure == null || !CanRefreshCloudDownload(expired, failure)) throw new Exception("Expired link not refreshable");
            File.WriteAllText(expired.Path, "stale partial bytes");
            RefreshCloudDownload(expired);
            if (expired.CloudRefreshCount != 1 || CanRefreshCloudDownload(expired, failure)) throw new Exception("Refresh limit failed");
            if (File.Exists(expired.Path)) throw new Exception("Old partial data retained");
            if (expired.Url != raw.Url || expired.DownloadHeaders["Referer"] != "https://share.example/") throw new Exception("Wrong file or signed URL after refresh");
            DownloadFileAttempt(expired, 1);
            if (!File.Exists(expired.Path)) throw new Exception("Refresh did not download");
            Console.WriteLine("302 downloaded; API filename kept; HTML rejected before save");
        }
'''
        try:
            with tempfile.TemporaryDirectory() as temp:
                src = Path(temp) / "Cloud302.cs"
                exe = src.with_suffix(".exe")
                src.write_text(fixture_source("audio", extra_methods=methods, runner=runner), encoding="utf-8-sig")
                args = [compiler, "-codepage:65001", "-target:exe", "-main:CloudDownloadRunner", "-out:" + str(exe)]
                args += ["-r:" + name + ".dll" for name in ("System", "System.Core", "System.Windows.Forms", "System.Drawing", "System.Web.Extensions", "System.IO.Compression", "System.IO.Compression.FileSystem")]
                built = subprocess.run(args + [str(src)], capture_output=True, text=True, errors="replace", timeout=60)
                self.assertEqual(0, built.returncode, built.stdout + built.stderr)
                result = subprocess.run([str(exe), f"http://127.0.0.1:{server.server_port}", temp], capture_output=True, text=True, errors="replace", timeout=40)
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                saved = (Path(temp) / "TT多开器.exe").read_bytes()
                self.assertEqual(hashlib.sha256(saved).hexdigest(), hashlib.sha256(DATA).hexdigest())
                self.assertEqual((Path(temp) / "refresh.exe").read_bytes(), DATA)
                self.assertEqual(refresh_requests, [{"buttonId": "tt-button", "fileId": "tt-file"}])
                self.assertEqual(hits["/x/returned?apiKeySign=a%2Bb&keep=1"], 2)
                self.assertEqual(hits["/html"], 1)
                self.assertFalse(leaked_keys)
                self.assertEqual(hits["/cdn/random-id?sig=keep%2Bme&part=1"], 66)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
