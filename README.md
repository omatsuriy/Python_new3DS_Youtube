# New 3DS HLS Streamer

New ニンテンドー3DS / New 3DS LL の標準インターネットブラウザー向けに、YouTube 動画および Windows デスクトップ画面をリアルタイムで HLS（`.m3u8` / `.ts`）変換して配信するローカルストリーミングサーバーです。

## 主な機能

* **YouTube キーワード検索:** YouTube Data API v3 (`search.list`) を使用した公式仕様準拠の動画検索と、New 3DS ブラウザ向けサムネイル中継表示
* **YouTube 動画再生:** 検索結果の選択または URL・動画 ID の直接入力による再生（H.264 Main@L3.1 / 640×360 / 30fps にリアルタイム変換）
* **PC デスクトップミラーリング:** Windows プライマリモニターの画面および音声のリアルタイム配信
* **自動リソース管理:** 3DS 側からのアクセスが 60 秒間途絶えると配信プロセスと一時ファイルを自動的に破棄

---

## 動作環境

* **サーバー側 PC:** Windows 11
* **クライアント側:** New ニンテンドー3DS / New 3DS LL（標準インターネットブラウザー）
ただし、フィルタリング設定が過去に解除されている必要がある。
* **ネットワーク:** サーバー PC と New 3DS が同じローカルネットワーク（同一 Wi-Fi ルーター配下）に接続されていること

---

## セットアップ手順

### 1. 事前準備（初回のみ）

#### ① 必要ツールのインストール
* **パッケージ管理ツール（どちらか一方）:**
  * **推奨:** [uv](https://docs.astral.sh/uv/)（Python 本体の自動取得・仮想環境構築まで自動で行えます）
  * **代替:** Python 3.10 以降（標準の `pip` および `venv` を使用する場合）
* **仮想オーディオデバイス（音声を配信する場合）:**
  * [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) をインストールし、PC を再起動します。
  * *補足:* 音声なしで映像のみ配信する場合はインストール不要です。

#### ② YouTube Data API v3 キーの取得（キーワード検索を使う場合）
1. [Google Cloud Console](https://console.cloud.google.com/) でプロジェクトを作成します。
2. 「API とサービス」→「ライブラリ」から **YouTube Data API v3** を有効化します。
3. 「認証情報」→「認証情報を作成」→「API キー」からキーを発行します。
   * *補足:* API キーを設定しない場合でも、URL・動画 ID の直接入力による再生および PC デスクトップミラーリングは利用できます。

---

### 2. リポジトリの取得とパッケージインストール

リポジトリをクローンしたあと、**パターン A（`uv`）** または **パターン B（`pip`）** のいずれかで環境を構築します。

```bash
git clone [https://github.com/](https://github.com/)<username>/<repository>.git
cd <repository>
```

#### パターン A: `uv` を使用する場合（推奨）

```bash
# 依存パッケージのインストール
uv sync

# 映像キャプチャ用 Chromium のインストール
uv run playwright install chromium
```

#### パターン B: 標準の `pip` を使用する場合

```bash
# 仮想環境の作成と有効化
python -m venv .venv
.venv\Scripts\activate

# 依存パッケージのインストール
pip install -r requirements.txt

# 映像キャプチャ用 Chromium のインストール
playwright install chromium
```

---

### 3. 環境変数（`.env`）の設定

#### ① 仮想オーディオデバイス ID の確認（音声を配信する場合）
以下のコマンドを実行すると、FFmpeg が認識している DirectShow デバイス一覧が表示されます。

* **`uv` の場合:**
  ```bash
  uv run python -c "import imageio_ffmpeg, subprocess; subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-list_devices', 'true', '-f', 'dshow', '-i', 'dummy'])"
  ```
* **`pip`（仮想環境有効化済み）の場合:**
  ```bash
  python -c "import imageio_ffmpeg, subprocess; subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-list_devices', 'true', '-f', 'dshow', '-i', 'dummy'])"
  ```

出力内の `(audio)` セクションにある `CABLE Output (VB-Audio Virtual Cable)` の直下の行（`@device_cm_...` から始まる文字列）をコピーします。

#### ② `.env` ファイルの作成と編集
`.env.example` をコピーして `.env` を作成し、取得した値を記入します。

```bash
copy .env.example .env
```

```env
YOUTUBE_API_KEY=取得したAPIキー
AUDIO_DEVICE=@device_cm_{...}\wave_{...}
```

---

### 4. Windows 音声ルーティング設定（VB-CABLE 使用時）

1. Windows の **「設定」→「システム」→「サウンド」→「音量ミキサー」** を開きます。
2. 配信中に起動する Chromium（または出力デバイス全体）の「出力デバイス」を **CABLE Input (VB-Audio Virtual Cable)** に設定します。
   * PC のスピーカーからも同時に音を聴きたい場合は、Windows の「サウンドの詳細設定」→「録音」タブ → `CABLE Output` のプロパティ →「聴く」タブで「このデバイスを聴く」にチェックを入れてください。

---

## 使い方

### 1. サーバーの起動

* **`uv` の場合:**
  ```bash
  uv run python main.py
  ```
* **`pip`（仮想環境有効化済み）の場合:**
  ```bash
  python main.py
  ```

初回起動時に Windows Defender ファイアウォールの確認ダイアログが表示された場合は、**「プライベート ネットワーク」のみにチェックを入れて**アクセスを許可してください。

### 2. サーバー PC の IP アドレス確認

別のコマンドプロンプトまたは PowerShell で `ipconfig` を実行し、接続中ネットワークの **IPv4 アドレス**（例: `192.168.11.15`）を確認します。

### 3. New 3DS からの接続

New 3DS のインターネットブラウザーを開き、アドレスバーに以下を入力してアクセスします。

```text
http://<サーバーPCのIPv4アドレス>:8080/
```

* **PC デスクトップ配信:** 画面上部の「PCデスクトップをミラーリング」をタップします。
* **YouTube 再生:** 検索欄から動画を検索してタップするか、画面下部のフォームに動画 URL または 11 桁の動画 ID を入力して「再生」をタップします。
* **配信の停止:** プレーヤー画面の「停止して戻る」をタップするか、ブラウザーを閉じて 60 秒経過すると PC 側の配信処理が自動停止します。

---

## 注意事項（セキュリティ・利用規約）

* 本アプリケーションは認証機能を持たないローカル HTTP サーバー（`0.0.0.0:8080`）として動作します。**必ず自宅などの信頼できるプライベートネットワーク内でのみ使用し、公衆 Wi-Fi 上での起動やインターネットへのポート開放は行わないでください。**
* YouTube Data API v3 および YouTube プレーヤーの利用にあたっては、Google / YouTube の利用規約およびデベロッパーポリシーを遵守してください。