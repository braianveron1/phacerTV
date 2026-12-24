#!/usr/bin/env python3
import argparse, gzip, io, ipaddress, json, os, re, shutil, socket, subprocess, threading, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PORT = 8765
HERE = os.path.dirname(os.path.abspath(__file__))
APP = next((p for p in (os.path.join(HERE, "public", "index.html"), os.path.join(HERE, "mis-canales.html")) if os.path.exists(p)), "")
LOCAL_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
MAX_XML_BYTES = 64 * 1024 * 1024
ALLOW_LAN = False
FFMPEG_PATH = shutil.which("ffmpeg")
FFPROBE_PATH = shutil.which("ffprobe")
DEFAULT_USER_AGENT = "VLC/3.0.21 LibVLC/3.0.21"

def env_list(name):
    return {v.strip().rstrip("/").lower() for v in os.environ.get(name, "").split(",") if v.strip()}

# Modo publicado (Render): se activa solo cuando hay un dominio público
PUBLIC_HOSTS = env_list("PUBLIC_HOSTS") | env_list("RENDER_EXTERNAL_HOSTNAME")
PUBLIC = bool(PUBLIC_HOSTS)
# Webs que pueden usar este backend (tu URL de Vercel) y el propio dominio
ALLOWED_ORIGINS = env_list("ALLOWED_ORIGINS") | {f"https://{h}" for h in PUBLIC_HOSTS}
TRANSCODES = threading.BoundedSemaphore(int(os.environ.get("MAX_TRANSCODES", "1")))

def origin_of(url):
    p = urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""

def safe_target(url):
    """Publicado, no permite que el proxy llegue a direcciones internas."""
    if not PUBLIC:
        return True
    try:
        host = urlsplit(url).hostname
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
        return all(ip.is_global and not ip.is_multicast for ip in (ipaddress.ip_address(a.split("%")[0]) for a in addresses))
    except (OSError, ValueError, TypeError):
        return False

class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not safe_target(newurl):
            raise URLError("redireccion no permitida")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

urlopen = build_opener(SafeRedirect).open

def get_lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return None

def allowed_host(host_header):
    if not host_header:
        return False
    if host_header in LOCAL_HOSTS or host_header.lower() in PUBLIC_HOSTS:
        return True
    if not ALLOW_LAN:
        return False
    host = host_header.rsplit(":", 1)[0].strip("[]")
    if host in ("localhost", "127.0.0.1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return host.endswith(".local")

def via_proxy(base, u):
    return "/proxy?url=" + quote(urljoin(base, u), safe="")

def rewrite(text, base):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{via_proxy(base, m[1])}"', line)
        elif line:
            line = via_proxy(base, line)
        out.append(line)
    return "\n".join(out) + "\n"

def rewrite_mpd(text, base):
    def base_url(match):
        value = match.group(2).strip()
        return match.group(1) + (via_proxy(base, value) if value else value) + match.group(3)
    text = re.sub(r'(<BaseURL\b[^>]*>)(.*?)(</BaseURL>)', base_url, text, flags=re.I | re.S)
    def attr_url(match):
        value = match.group(2)
        return match.group(1) + via_proxy(base, value) + match.group(3)
    return re.sub(r'((?:media|initialization|sourceURL|href)\s*=\s*[\"\'])([^\"\']+)([\"\'])', attr_url, text, flags=re.I)

def decompress_capped(raw):
    chunks, total = [], 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        while chunk := gz.read(65536):
            total += len(chunk)
            if total > MAX_XML_BYTES:
                raise ValueError("EPG demasiado grande")
            chunks.append(chunk)
    return b"".join(chunks)

def build_upstream_headers(req_headers, url):
    headers = {
        "User-Agent": req_headers.get("User-Agent") or DEFAULT_USER_AGENT,
        "Accept": req_headers.get("Accept", "*/*"),
        "Connection": "keep-alive",
    }
    if req_headers.get("X-VLC-UA") == "1" or "/get.php" in url or url.lower().endswith((".ts", ".m3u8", ".mkv", ".avi", ".flv")):
        headers["User-Agent"] = DEFAULT_USER_AGENT
    if req_headers.get("Range"):
        headers["Range"] = req_headers["Range"]
    if req_headers.get("If-Range"):
        headers["If-Range"] = req_headers["If-Range"]
    return headers

def stream_ffmpeg_transcode(handler, url, mode="auto"):
    if not FFMPEG_PATH:
        body = json.dumps({"error": "FFmpeg no esta instalado en este equipo."}).encode("utf-8")
        handler.send_response(501)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return
    cmd = [
        FFMPEG_PATH, "-hide_banner", "-loglevel", "error",
        "-err_detect", "ignore_err", "-analyzeduration", "1000000", "-probesize", "1000000",
        "-fflags", "+genpts+discardcorrupt",
    ]
    low_url = url.lower()
    if low_url.startswith("rtsp://"):
        cmd += ["-rtsp_transport", "tcp"]
    elif low_url.startswith(("http://", "https://")):
        cmd += ["-user_agent", DEFAULT_USER_AGENT, "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3"]
    # sin "file": un stream remoto no puede hacer leer archivos del servidor
    cmd += ["-protocol_whitelist", "http,https,httpproxy,tcp,tls,crypto,rtsp,rtp,udp,rtmp,rtmps,mmsh,mmst,hls", "-i", url]
    if mode == "copy":
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    elif mode == "audio":
        cmd += ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ac", "2"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-r", "30", "-crf", "22", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-af", "aresample=async=1"]
    cmd += ["-muxdelay", "0", "-muxpreload", "0", "-flush_packets", "1", "-movflags", "frag_keyframe+empty_moov+default_base_moof", "-f", "mp4", "pipe:1"]
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        handler.send_response(200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.end_headers()
        while chunk := proc.stdout.read(32768):
            handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        pass
    finally:
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def end_headers(self):
        origin = self.headers.get("Origin") if self.headers else None
        if not PUBLIC:
            self.send_header("Access-Control-Allow-Origin", "*")
        elif origin and origin.lower() in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        super().end_headers()
    def allowed_request(self):
        if not allowed_host(self.headers.get("Host")):
            return False
        if self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin"):
            return True
        source = self.headers.get("Origin") or origin_of(self.headers.get("Referer"))
        return source.lower() in ALLOWED_ORIGINS
    def head(self, ctype, length=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("X-Content-Type-Options", "nosniff")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if self.path.startswith("/proxy"):
            self.send_header("Content-Security-Policy", "sandbox")
        self.end_headers()
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range, If-Range, Accept, User-Agent")
        self.end_headers()
    def do_HEAD(self):
        if not allowed_host(self.headers.get("Host")):
            return self.send_error(403)
        p = urlsplit(self.path)
        if p.path == "/status":
            return self.head("application/json; charset=utf-8", 0)
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
    def do_GET(self):
        if not self.allowed_request():
            return self.send_error(403)
        p = urlsplit(self.path)
        if p.path == "/":
            if not APP:
                return self.send_error(404)
            with open(APP, "rb") as f:
                body = f.read()
            self.head("text/html; charset=utf-8", len(body))
            return self.wfile.write(body)
        if p.path == "/status":
            body = json.dumps({"ok": True, "proxy": True, "ffmpeg": bool(FFMPEG_PATH), "ffprobe": bool(FFPROBE_PATH), "userAgent": DEFAULT_USER_AGENT}).encode("utf-8")
            self.head("application/json; charset=utf-8", len(body))
            return self.wfile.write(body)
        qs = parse_qs(p.query)
        url = qs.get("url", [""])[0].strip()
        if p.path == "/transcode":
            if not url or not re.match(r"^(https?|rtsp|rtmp|rtmps|udp|rtp|mms|mmsh)://", url, re.I):
                return self.send_error(400)
            mode = qs.get("mode", ["auto"])[0]
            if mode not in ("auto", "audio", "copy"):
                mode = "auto"
            if not safe_target(url):
                return self.send_error(403)
            if not TRANSCODES.acquire(blocking=False):
                return self.send_error(503, "FFmpeg ocupado")
            try:
                return stream_ffmpeg_transcode(self, url, mode=mode)
            finally:
                TRANSCODES.release()
        if p.path != "/proxy" or not url.lower().startswith(("http://", "https://")):
            return self.send_error(404)
        if not safe_target(url):
            return self.send_error(403)
        try:
            req = Request(url, headers=build_upstream_headers(self.headers, url))
            with urlopen(req, timeout=30) as r:
                first = r.read(7)
                ctype = r.headers.get("Content-Type", "application/octet-stream")
                cenc = (r.headers.get("Content-Encoding") or "").lower()
                is_gzip = first[:2] == b"\x1f\x8b" or "gzip" in cenc or urlsplit(url).path.lower().endswith(".gz")
                if first == b"#EXTM3U":
                    data = first + r.read()
                    if b"#EXT-X-" in data:
                        data = rewrite(data.decode("utf-8", "replace"), r.geturl()).encode("utf-8")
                    self.send_response(r.status); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(data))); self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers()
                    return self.wfile.write(data)
                if urlsplit(url).path.lower().endswith(".mpd") or "dash+xml" in ctype.lower():
                    raw = first + r.read(MAX_XML_BYTES + 1)
                    if len(raw) > MAX_XML_BYTES:
                        return self.send_error(413)
                    data = rewrite_mpd(raw.decode("utf-8", "replace"), r.geturl()).encode("utf-8")
                    self.send_response(r.status); self.send_header("Content-Type", "application/dash+xml; charset=utf-8"); self.send_header("Content-Length", str(len(data))); self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers()
                    return self.wfile.write(data)
                if is_gzip and ("xml" in ctype.lower() or "gzip" in ctype.lower() or "octet-stream" in ctype.lower() or "mpegurl" in ctype.lower() or urlsplit(url).path.lower().endswith((".gz", ".xml"))):
                    raw = first + r.read(MAX_XML_BYTES + 1)
                    if len(raw) > MAX_XML_BYTES:
                        return self.send_error(413)
                    if raw[:2] == b"\x1f\x8b":
                        data = decompress_capped(raw)
                        if data.startswith(b"#EXTM3U") and b"#EXT-X-" in data:
                            data = rewrite(data.decode("utf-8", "replace"), r.geturl()).encode("utf-8")
                        out_type = "application/xml; charset=utf-8" if data.lstrip()[:5].lower() in (b"<?xml", b"<tv\n", b"<tv ", b"<tv>") else ctype
                        self.send_response(r.status); self.send_header("Content-Type", out_type); self.send_header("Content-Length", str(len(data))); self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers()
                        return self.wfile.write(data)
                    self.send_response(r.status); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(raw))); self.send_header("X-Content-Type-Options", "nosniff"); self.end_headers()
                    return self.wfile.write(raw)
                self.send_response(r.status)
                for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag", "Cache-Control"):
                    value = r.headers.get(name)
                    if value:
                        self.send_header(name, value)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(first)
                while chunk := r.read(65536):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionError, ConnectionResetError, ConnectionAbortedError):
            pass
        except HTTPError as e:
            try:
                self.send_error(e.code, f"El servidor remoto respondio {e.code}")
            except OSError:
                pass
        except URLError as e:
            try:
                self.send_error(502, f"No se pudo conectar al servidor remoto: {e.reason}")
            except OSError:
                pass
        except Exception as e:
            try:
                self.send_error(502, "El servidor de la lista no respondio", type(e).__name__)
            except OSError:
                pass

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Servidor local para PhacerTV")
    parser.add_argument("--lan", action="store_true")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", PORT)))
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()
    PORT = args.port
    LOCAL_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
    ALLOW_LAN = args.lan
    bind_host = "0.0.0.0" if args.lan or PUBLIC else "127.0.0.1"
    srv = ThreadingHTTPServer((bind_host, PORT), H)
    print(f"Abri http://localhost:{PORT}  (Ctrl+C para cerrar)")
    if FFMPEG_PATH:
        print(f"FFmpeg detectado: {FFMPEG_PATH}")
    else:
        print("Aviso: FFmpeg no detectado.")
    if args.lan:
        lan_ip = get_lan_ip()
        if lan_ip:
            print(f"En tu celular o TV: http://{lan_ip}:{PORT}")
    if not args.no_open and not PUBLIC:
        threading.Timer(0.5, webbrowser.open, [f"http://localhost:{PORT}"]).start()
    srv.serve_forever()
