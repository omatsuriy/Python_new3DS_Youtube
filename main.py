"""
New 3DS ブラウザ向け YouTube / Windows デスクトップ HLS ストリーミングサーバー

構成概要:
- Web UI / 配信サーバー: Flask (HTTP / HLS .m3u8 & .ts 配信)
- YouTube 検索: YouTube Data API v3 (search.list) + インメモリサムネイル中継
- YouTube 映像取得: Playwright (Chromium DevTools Protocol の Page.startScreencast)
- デスクトップ取得: FFmpeg gdigrab (プライマリモニターのみ)
- 音声キャプチャ: DirectShow 仮想オーディオデバイス (VB-CABLE 等)
"""

from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
import atexit
import base64
import ctypes
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

from flask import Flask, Response, redirect, render_template, request, send_from_directory, url_for
from playwright.sync_api import sync_playwright
import imageio_ffmpeg

# Windows のディスプレイ拡大率（DPIスケーリング）によるキャプチャ解像度・座標のズレを防止
try:
    ctypes.windll.user32.SetProcessDPIAware()
except Exception:
    pass


# ==============================================================================
# 環境設定の読み込みとグローバル状態管理
# ==============================================================================

def load_dotenv_file():
    """同階層の .env ファイルから環境変数を読み込む（未設定のキーのみ上書き）"""
    env_path = Path(__file__).parent / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv_file()

app = Flask(__name__)

FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "").strip()
AUDIO_DEVICE = os.environ.get("AUDIO_DEVICE", "").strip()

# 3DS側からのHLSセグメント取得が途絶えてから配信を自動停止するまでの秒数
IDLE_TIMEOUT_SEC = 60

# 現在稼働中のFFmpegプロセスと停止シグナル
current_process = {"ffmpeg": None, "stop_event": None}

# APIクォータ節約用の検索結果キャッシュ（LRU: 最大30件・10分間保持）
search_cache = OrderedDict()
# APIレスポンス由来の正規サムネイルURLキャッシュ（LRU: 最大500件）
thumb_url_cache = OrderedDict()
cache_lock = threading.Lock()

# 3DSブラウザから最後にHLSリクエストがあった時刻（無通信タイムアウト判定用）
last_client_access = time.time()

# Win32 GetSystemMetrics 用定数（プライマリモニターの解像度取得）
SM_CXSCREEN = 0
SM_CYSCREEN = 1

# YouTube動画ID（英数字・ハイフン・アンダースコアの11文字）の厳密検証用
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


# ==============================================================================
# 一時ファイル管理・プロセス停止処理
# ==============================================================================

def cleanup_stale_temp_dirs():
    """前回の強制終了や異常終了で残った古い一時フォルダを起動時に削除する"""
    temp_root = Path(tempfile.gettempdir())
    for old_dir in temp_root.glob("3ds-stream-hls-*"):
        shutil.rmtree(old_dir, ignore_errors=True)


cleanup_stale_temp_dirs()
STREAM_DIR = Path(tempfile.mkdtemp(prefix="3ds-stream-hls-"))


def cleanup():
    """サーバー終了時に配信プロセスと一時ディレクトリをすべて破棄する"""
    stop_current_stream()
    shutil.rmtree(STREAM_DIR, ignore_errors=True)


atexit.register(cleanup)


def stop_current_stream():
    """稼働中の配信スレッドとFFmpegプロセスを安全に停止する"""
    if current_process["stop_event"]:
        current_process["stop_event"].set()
    proc = current_process["ffmpeg"]
    if proc and proc.poll() is None:
        try:
            # image2pipe入力のEOFを通知してFFmpegを正常終了させる
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    current_process["ffmpeg"] = None
    current_process["stop_event"] = None


# ==============================================================================
# YouTube URL解析・サムネイル検証・Data API v3 検索
# ==============================================================================

def is_allowed_thumb_url(url):
    """SSRF対策およびAPI規約遵守のため、公式サムネイルドメインのHTTPS URLのみ許可する"""
    if not url:
        return False
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname is not None
        and (parsed.hostname.endswith(".ytimg.com") or parsed.hostname.endswith(".ggpht.com"))
    )


def register_thumb_url(video_id, thumb_url):
    """動画IDとAPIレスポンスから得たサムネイルURLをLRUキャッシュへ登録する"""
    if not is_allowed_thumb_url(thumb_url):
        return
    thumb_url_cache[video_id] = thumb_url
    thumb_url_cache.move_to_end(video_id)
    while len(thumb_url_cache) > 500:
        thumb_url_cache.popitem(last=False)


def get_video_id(url_or_id):
    """各種YouTube URL（watch / youtu.be / embed / shorts）または11桁IDから動画IDを抽出する"""
    if not url_or_id:
        return None
    text = url_or_id.strip()
    if VIDEO_ID_RE.fullmatch(text):
        return text

    parsed = urlparse(text)
    if parsed.hostname in {"youtu.be", "www.youtu.be"}:
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid if VIDEO_ID_RE.fullmatch(vid) else None

    if parsed.hostname in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if parsed.path == "/watch":
            vid = parse_qs(parsed.query).get("v", [None])[0]
            return vid if vid and VIDEO_ID_RE.fullmatch(vid) else None
        if parsed.path.startswith("/embed/") or parsed.path.startswith("/shorts/"):
            parts = parsed.path.split("/")
            vid = parts[2] if len(parts) > 2 else ""
            return vid if VIDEO_ID_RE.fullmatch(vid) else None

    return None


def search_youtube_api(query, limit=10):
    """YouTube Data API v3 (search.list) で動画を検索し、結果を10分間キャッシュする"""
    if not YOUTUBE_API_KEY:
        return [], "YOUTUBE_API_KEY が未設定です。.env に設定してください（下部のURL直接入力は利用可能です）。"

    cache_key = f"{query.lower()}:{limit}"
    now = time.time()
    with cache_lock:
        if cache_key in search_cache:
            cached_at, cached_items = search_cache[cache_key]
            if now - cached_at < 600:
                search_cache.move_to_end(cache_key)
                for item in cached_items:
                    register_thumb_url(item["id"], item.get("thumb_url", ""))
                return cached_items, None

    params = urlencode({
        "part": "snippet",
        "q": query,
        "type": "video",
        "maxResults": limit,
        "regionCode": "JP",
        "relevanceLanguage": "ja",
        "key": YOUTUBE_API_KEY,
    })
    api_url = f"https://www.googleapis.com/youtube/v3/search?{params}"

    try:
        req = urllib.request.Request(api_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        reason = f"HTTP {e.code}"
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            msg = err_body.get("error", {}).get("message")
            if msg:
                reason = f"APIエラー ({e.code}): {msg}"
        except Exception:
            pass
        return [], reason
    except Exception as e:
        return [], f"通信エラー: {e}"

    results = []
    with cache_lock:
        for item in payload.get("items", []):
            vid = item.get("id", {}).get("videoId")
            if not vid or not VIDEO_ID_RE.fullmatch(vid):
                continue
            snippet = item.get("snippet", {})
            thumbnails = snippet.get("thumbnails", {})
            raw_thumb_url = (
                (thumbnails.get("medium") or thumbnails.get("default") or thumbnails.get("high") or {})
                .get("url", "")
                .strip()
            )
            thumb_url = raw_thumb_url if is_allowed_thumb_url(raw_thumb_url) else ""
            if thumb_url:
                register_thumb_url(vid, thumb_url)

            results.append({
                "id": vid,
                "title": html.unescape(snippet.get("title") or "無題"),
                "channel": html.unescape(snippet.get("channelTitle") or ""),
                "thumb_url": thumb_url,
            })

        search_cache[cache_key] = (time.time(), results)
        if len(search_cache) > 30:
            search_cache.popitem(last=False)

    return results, None


# ==============================================================================
# FFmpeg HLS エンコード設定（New 3DS ブラウザ互換プロファイル）
# ==============================================================================

def append_audio_and_hls_args(ffmpeg_cmd, m3u8_path, video_filter=None):
    """
    FFmpegコマンドに音声入力とNew 3DS向けのHLS出力オプションを付与する。
    - 映像: H.264 baseline@L3.1 / yuv420p / 30fps（New 3DSハードウェアデコーダ上限に準拠）
    - 音声: AAC-LC 44.1kHz ステレオ（AUDIO_DEVICE未設定時は無音トラックを自動生成）
    - 配信: 2秒単位のTSセグメントを直近8本（16秒分）保持し、古いセグメントは自動削除
    """
    if AUDIO_DEVICE:
        ffmpeg_cmd.extend([
            "-thread_queue_size", "1024",
            "-rtbufsize", "100M",
            "-f", "dshow",
            "-i", f"audio={AUDIO_DEVICE}",
        ])
    else:
        ffmpeg_cmd.extend([
            "-re",
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        ])

    if video_filter:
        ffmpeg_cmd.extend(["-vf", video_filter])

    ffmpeg_cmd.extend([
        "-c:v", "libx264",
        "-profile:v", "baseline",
        "-level", "3.1",
        "-pix_fmt", "yuv420p",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-b:v", "800k",
        "-maxrate", "1000k",
        "-bufsize", "1600k",
        "-r", "30",
        "-g", "60",
        "-af", "aresample=async=1000",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "44100",
        "-ac", "2",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "8",
        "-hls_flags", "delete_segments",
        str(m3u8_path),
    ])


# ==============================================================================
# 補助エンドポイント（サムネイル中継・YouTube IFrame 埋め込みホスト）
# ==============================================================================

@app.route("/favicon.ico")
def favicon():
    return "", 204


@app.route("/thumb/<video_id>")
def thumbnail_proxy(video_id):
    """古いTLS仕様のNew 3DSブラウザで表示できるよう、HTTPSサムネイルをローカルHTTPで中継する"""
    if not VIDEO_ID_RE.fullmatch(video_id):
        return "", 404

    with cache_lock:
        thumb_url = thumb_url_cache.get(video_id)
        if thumb_url:
            thumb_url_cache.move_to_end(video_id)

    if not is_allowed_thumb_url(thumb_url):
        return "", 404

    try:
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read()
        return Response(data, mimetype="image/jpeg")
    except Exception:
        return "", 404


@app.route("/embed_host/<video_id>")
def embed_host(video_id):
    """
    YouTube IFrame Player API を全画面表示するホストHTMLを返す。
    - 裏画面化による再生停止を防ぐため visibilityState を常に visible として扱う
    - HTML5プレーヤーエラー(code=5)等でストリームが途絶えた場合は停止位置から自動再ロードする
    """
    if not VIDEO_ID_RE.fullmatch(video_id):
        return "", 400

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <title>3DS_YT_PLAYER</title>
  <style>
    html, body {{ margin: 0; padding: 0; width: 100%; height: 100%; background: #000; overflow: hidden; }}
    #player, iframe {{
      position: fixed;
      top: 0;
      left: 0;
      width: 100vw;
      height: 100vh;
      border: none;
    }}
  </style>
  <script>
    try {{
      Object.defineProperty(document, 'hidden', {{ get: function() {{ return false; }} }});
      Object.defineProperty(document, 'visibilityState', {{ get: function() {{ return 'visible'; }} }});
      document.hasFocus = function() {{ return true; }};
      window.addEventListener('visibilitychange', function(e) {{ e.stopImmediatePropagation(); }}, true);
      document.addEventListener('visibilitychange', function(e) {{ e.stopImmediatePropagation(); }}, true);
    }} catch (e) {{}}
  </script>
</head>
<body>
  <div id="player"></div>
  <script src="https://www.youtube.com/iframe_api"></script>
  <script>
    var player;
    var lastTime = 0;
    var hasStarted = false;
    var recoveryCount = 0;
    var isRecovering = false;

    function disableCaptions(p) {{
      try {{ p.unloadModule('captions'); }} catch (e) {{}}
      try {{ p.unloadModule('cc'); }} catch (e) {{}}
    }}

    function recoverPlayback() {{
      if (isRecovering || recoveryCount >= 10) return;
      isRecovering = true;
      recoveryCount++;
      var resumeSec = Math.floor(lastTime);
      setTimeout(function() {{
        try {{
          if (player && typeof player.loadVideoById === 'function') {{
            player.loadVideoById({{
              videoId: '{video_id}',
              startSeconds: resumeSec
            }});
          }}
        }} catch (e) {{}}
        isRecovering = false;
      }}, 1000);
    }}

    function onYouTubeIframeAPIReady() {{
      player = new YT.Player('player', {{
        videoId: '{video_id}',
        playerVars: {{
          autoplay: 1,
          rel: 0,
          iv_load_policy: 3,
          playsinline: 1
        }},
        events: {{
          onReady: function(event) {{
            event.target.playVideo();
            disableCaptions(event.target);
          }},
          onStateChange: function(event) {{
            if (event.data === YT.PlayerState.PLAYING) {{
              hasStarted = true;
              recoveryCount = 0;
              disableCaptions(event.target);
            }}
          }},
          onError: function(event) {{
            console.error('[3DS_YT_ERROR] code=' + event.data);
            if (event.data === 5 || event.data === 2) {{
              recoverPlayback();
            }}
          }}
        }}
      }});

      setInterval(function() {{
        try {{
          if (!player || typeof player.getPlayerState !== 'function') return;
          var state = player.getPlayerState();
          var t = (typeof player.getCurrentTime === 'function') ? player.getCurrentTime() : 0;

          if (t > 0.5) {{
            lastTime = t;
            hasStarted = true;
          }}

          if (state === YT.PlayerState.PAUSED) {{
            player.playVideo();
          }} else if (hasStarted && state === -1 && lastTime > 2) {{
            recoverPlayback();
          }}
        }} catch (e) {{}}
      }}, 1000);
    }}
  </script>
</body>
</html>"""


# ==============================================================================
# 映像キャプチャ・ストリーミング実行（YouTube / Windows デスクトップ）
# ==============================================================================

def turn_off_subtitles_if_enabled(page):
    """動画開始時にYouTube側の字幕(CC)が自動有効化されていた場合はオフにする"""
    try:
        frame = page.frame_locator("iframe")
        cc_btn = frame.locator("button.ytp-subtitles-button")
        if cc_btn.count() > 0:
            pressed = cc_btn.first.get_attribute("aria-pressed", timeout=3000)
            if pressed == "true":
                cc_btn.first.click()
                time.sleep(0.1)
    except Exception:
        pass
    finally:
        try:
            page.mouse.move(-100, -100)
        except Exception:
            pass


def pipe_writer_loop(frame_state, frame_lock, proc, stop_event, writer_stop):
    """CDPから受け取った最新JPEGフレームを30fps間隔でFFmpegのstdinへ書き込む"""
    has_winmm = False
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
        has_winmm = True
    except Exception:
        pass

    frame_interval = 1.0 / 30.0
    next_frame_time = time.perf_counter()
    try:
        while not stop_event.is_set() and not writer_stop.is_set() and proc.poll() is None:
            with frame_lock:
                jpeg_bytes = frame_state["jpeg"]

            if jpeg_bytes:
                try:
                    proc.stdin.write(jpeg_bytes)
                    proc.stdin.flush()
                except Exception:
                    break

            next_frame_time += frame_interval
            now = time.perf_counter()
            sleep_time = next_frame_time - now
            if sleep_time > 0:
                time.sleep(sleep_time)
            elif now - next_frame_time > 0.1:
                next_frame_time = now
    finally:
        if has_winmm:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass


def run_youtube_stream(video_id, output_dir, stop_event):
    """
    Playwrightで専用ブラウザウィンドウを起動し、CDP Screencast経由で400x224映像を取得してHLS化する。
    - 最初の映像フレームが届いてからFFmpegを起動し、映像と音声の開始タイミングを一致させる
    - --enable-automation を除外してプレーヤー側の自動操作検知エラーを防止
    - 配信終了時は専用プロファイルと一時セグメントを即座に削除
    """
    host_url = f"http://127.0.0.1:8080/embed_host/{video_id}"
    m3u8_path = output_dir / "index.m3u8"
    profile_dir = output_dir / "chrome_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    target_w, target_h = 400, 224

    try:
        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=False,
                no_viewport=True,
                ignore_default_args=["--enable-automation"],
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--autoplay-policy=no-user-gesture-required",
                    "--force-device-scale-factor=1",
                    "--high-dpi-support=1",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-background-media-suspend",
                    "--disable-features=CalculateNativeWinOcclusion,BackgroundVideoTrackOptimization",
                    f"--app={host_url}",
                    "--window-position=20,20",
                    "--window-size=440,280",
                ]
            )
            context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
            )

            page = context.pages[0] if context.pages else context.new_page()

            cdp = context.new_cdp_session(page)
            cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": target_w,
                "height": target_h,
                "deviceScaleFactor": 1,
                "mobile": False,
            })

            frame_state = {"jpeg": None}
            frame_lock = threading.Lock()
            first_frame_event = threading.Event()

            def on_screencast_frame(params):
                try:
                    raw_jpeg = base64.b64decode(params["data"])
                    with frame_lock:
                        frame_state["jpeg"] = raw_jpeg
                    first_frame_event.set()
                except Exception:
                    pass
                finally:
                    try:
                        cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                    except Exception:
                        pass

            cdp.on("Page.screencastFrame", on_screencast_frame)
            cdp.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": 85,
                "maxWidth": target_w,
                "maxHeight": target_h,
                "everyNthFrame": 1,
            })

            # 最初の映像フレームが届くまで待機してからFFmpegを起動（初期音ズレ防止）
            wait_deadline = time.time() + 10.0
            while not first_frame_event.is_set() and not stop_event.is_set() and time.time() < wait_deadline:
                page.wait_for_timeout(50)

            if stop_event.is_set() or not first_frame_event.is_set():
                try:
                    cdp.send("Page.stopScreencast")
                except Exception:
                    pass
                context.close()
                return

            ffmpeg_cmd = [
                FFMPEG_PATH,
                "-y",
                "-loglevel", "warning",
                "-thread_queue_size", "512",
                "-f", "image2pipe",
                "-vcodec", "mjpeg",
                "-framerate", "30",
                "-i", "pipe:0",
            ]
            append_audio_and_hls_args(ffmpeg_cmd, m3u8_path)

            proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
            current_process["ffmpeg"] = proc

            writer_stop = threading.Event()
            writer_thread = threading.Thread(
                target=pipe_writer_loop,
                args=(frame_state, frame_lock, proc, stop_event, writer_stop),
                daemon=True,
            )
            writer_thread.start()

            try:
                elapsed_ms = 0
                subtitle_checked = False
                while not stop_event.is_set() and proc.poll() is None:
                    if time.time() - last_client_access > IDLE_TIMEOUT_SEC:
                        stop_event.set()
                        break
                    page.wait_for_timeout(200)
                    elapsed_ms += 200
                    if not subtitle_checked and elapsed_ms >= 2500:
                        turn_off_subtitles_if_enabled(page)
                        subtitle_checked = True
            finally:
                writer_stop.set()
                try:
                    cdp.send("Page.stopScreencast")
                except Exception:
                    pass
                writer_thread.join(timeout=2)
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
                context.close()
    finally:
        shutil.rmtree(output_dir, ignore_errors=True)


def run_desktop_stream(output_dir, stop_event):
    """Windowsのプライマリモニターのみをgdigrabでキャプチャし、400x224のHLSへ変換する"""
    m3u8_path = output_dir / "index.m3u8"
    user32 = ctypes.windll.user32

    primary_w = user32.GetSystemMetrics(SM_CXSCREEN)
    primary_h = user32.GetSystemMetrics(SM_CYSCREEN)
    primary_w -= primary_w % 2
    primary_h -= primary_h % 2

    ffmpeg_cmd = [
        FFMPEG_PATH,
        "-y",
        "-loglevel", "warning",
        "-thread_queue_size", "512",
        "-f", "gdigrab",
        "-framerate", "30",
        "-draw_mouse", "1",
        "-offset_x", "0",
        "-offset_y", "0",
        "-video_size", f"{primary_w}x{primary_h}",
        "-i", "desktop",
    ]
    scale_filter = "scale=400:224:force_original_aspect_ratio=decrease,pad=400:224:(ow-iw)/2:(oh-ih)/2"
    append_audio_and_hls_args(ffmpeg_cmd, m3u8_path, video_filter=scale_filter)

    proc = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.DEVNULL)
    current_process["ffmpeg"] = proc

    try:
        while not stop_event.is_set() and proc.poll() is None:
            if time.time() - last_client_access > IDLE_TIMEOUT_SEC:
                stop_event.set()
                break
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
        shutil.rmtree(output_dir, ignore_errors=True)


# ==============================================================================
# Flask Web ルーティング・サーバー起動
# ==============================================================================

def wait_for_stream_ready(stream_dir, timeout_sec=20):
    """FFmpegがHLSプレイリスト(.m3u8)と最初のTSセグメント2本を生成するまで待機する"""
    m3u8_file = stream_dir / "index.m3u8"
    for _ in range(int(timeout_sec * 2)):
        if m3u8_file.exists() and len(list(stream_dir.glob("*.ts"))) >= 2:
            return True
        time.sleep(0.5)
    return False


@app.route("/")
def index():
    """トップ画面（キーワード検索・URL直接入力・デスクトップ配信メニュー）"""
    query = request.args.get("q", "").strip()
    videos = []
    error_message = None

    if query:
        videos, error_message = search_youtube_api(query, limit=10)

    return render_template(
        "index.html",
        query=query,
        videos=videos,
        error_message=error_message,
        api_configured=bool(YOUTUBE_API_KEY),
    )


@app.route("/stop")
def stop():
    """現在の配信を停止してトップ画面へ戻る"""
    stop_current_stream()
    return redirect(url_for("index"))


@app.route("/play")
def play():
    """指定されたYouTube動画のHLS配信を開始し、再生ページを返す"""
    global last_client_access
    raw_target = request.args.get("v") or request.args.get("url", "")
    video_id = get_video_id(raw_target)

    if not video_id:
        return "対応していないYouTube URLです。", 400

    stop_current_stream()
    last_client_access = time.time()
    stream_key = f"yt_{video_id}_{int(last_client_access)}"
    video_dir = STREAM_DIR / stream_key
    video_dir.mkdir(parents=True, exist_ok=True)

    stop_event = threading.Event()
    current_process["stop_event"] = stop_event

    threading.Thread(
        target=run_youtube_stream,
        args=(video_id, video_dir, stop_event),
        daemon=True
    ).start()

    if not wait_for_stream_ready(video_dir):
        return "YouTubeストリームの開始がタイムアウトしました。", 504

    return render_template(
        "play.html",
        page_title=f"YouTube - {video_id}",
        stream_url=f"/stream/{stream_key}/index.m3u8",
    )


@app.route("/desktop")
def desktop():
    """Windowsデスクトップのミラーリング配信を開始し、再生ページを返す"""
    global last_client_access
    stop_current_stream()
    last_client_access = time.time()
    stream_key = f"windows_desktop_{int(last_client_access)}"
    desktop_dir = STREAM_DIR / stream_key
    desktop_dir.mkdir(parents=True, exist_ok=True)

    stop_event = threading.Event()
    current_process["stop_event"] = stop_event

    threading.Thread(
        target=run_desktop_stream,
        args=(desktop_dir, stop_event),
        daemon=True
    ).start()

    if not wait_for_stream_ready(desktop_dir):
        return "デスクトップ配信の開始がタイムアウトしました。", 504

    return render_template(
        "play.html",
        page_title="Windows デスクトップ",
        stream_url=f"/stream/{stream_key}/index.m3u8",
    )


@app.route("/stream/<stream_key>/<path:filename>")
def stream_files(stream_key, filename):
    """HLSプレイリスト(.m3u8)および動画セグメント(.ts)を配信し、最終アクセス時刻を更新する"""
    global last_client_access
    last_client_access = time.time()
    target_dir = STREAM_DIR / stream_key
    mimetype = (
        "application/vnd.apple.mpegurl"
        if filename.endswith(".m3u8")
        else "video/MP2T"
    )
    return send_from_directory(target_dir, filename, mimetype=mimetype)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, threaded=True)