# 録画便（Rokuga-Bin）Android版（開発中）

レコーダーの録画をスマホで受け取り、自宅PCまで届けるアプリです。旧名は「DIGA録画取得」（DigaMobile）。アプリの内部ID `jp.tatata.digamobile` は、上書き更新を続けられるよう旧名のままにしています。

対象: Android 8.0以降 / ARM64。主な確認対象は Sony SOG06 / Android 14、Panasonic TZ-BT9000BW。

## 現在の実装範囲

- DLNA/SSDPレコーダー検索
- フォルダ階層の閲覧
- 録画一覧と複数選択
- フォルダをまたぐ保存リスト
- DTCP-IP **Stream** による受信（GET Moveは呼び出さない）
- オリジナル優先、選択できない場合のMove専用リソース除外フォールバック
- `.part` を使った一時保存と確定
- 受信中断要求、進捗ファイル
- TS同期バイト等の簡易検査
- 番組情報 `.ts.diga.json` 保存
- 保存済み録画一覧、CSV出力、TSファイルの書き出し
- ログローテーション、例外スタックトレース、ログ書き出し
- credentials.envのファイル選択読み込み。鍵はアプリの内部領域に保存し、画面・ログには出さない
- SSDP検索時のAndroid Wi-Fi MulticastLock
- 保存済みTSを自宅PCへ送る機能（Tailscale経由、途中再開、SHA-256照合。PC側は `pc_receiver/` の受信ソフト）
- 取得・送信中の通知欄表示（進み具合つき。処理中はフォアグラウンドサービスでアプリを保持）と、終了時の通知
- 保存リストは取得後も残り、項目ごとに「終わりました／失敗／要確認」を表示
- 自宅PCへ送った録画の記録（スマホから消した録画も「保存済み」とCSVに出る）
- 画面を「レコーダー／保存リスト／保存済み／設定」の4タブに整理
- 取得方法の選択: スマホに保存する / 保存しながら自宅PCへ送る（照合後にスマホ側を自動削除するオプションあり）/ 保存せず自宅PCへ直接送る

## リリースとアップデート

- `v0.3.0` のようなタグをpushするか、Actionsの「Android APK」を版番号つきで手動実行すると、固定の署名鍵でビルドしたAPKがGitHub Releasesに公開されます。
- 署名鍵はリポジトリのSecrets（`KEYSTORE_BASE64` と `KEYSTORE_PASSWORD`）から読みます。鍵そのものはリポジトリに置きません。
- アプリの「設定」→「アップデートを確認」で、公開中の最新版を調べてインストールできます。同じ鍵で署名した版どうしなら、鍵・設定・保存済み録画を残したまま上書きできます。

## 未完了・未検証

これはまだ完成APKではありません。次の項目は実装・実機確認が残っています。

- Windows版のタブ式複数フォルダ閲覧、一覧の列ソート、保存済み番組の再照合
- 保存前プレビュー（Windows版のVLCパイプ相当）
- Android SAFへの保存先フォルダ選択を含む保存先UI
- TZ-BT9000BWでのSSDP発見、DIDL解析、DR/HEVCリソース選択、DTCP-IP実受信
- Android ARM64用の依存wheel整合性。提供元pydtcpipの現在の要件は `aiohttp>=3.14.5` と `cryptography>=50.0.2`。公開されているAndroid ARM64 wheel indexで確認できたCPython 3.13版は、aiohttp 3.14.0、cryptography 43.0.1が中心。現状のGradle設定はこの2版を仮採用してビルド可能性を調べる構成だが、上流が宣言する最低版を満たさないため、API互換性・セキュリティ・DTCP-IP実通信は未検証。これを完成扱いにはしない
- Android SDK/Gradleでの実ビルド、APK署名、SOG06での動作確認

## ビルド構成

- Android Gradle Plugin 8.13.2
- Chaquopy 17.2.0
- CPython 3.13
- Android向けwheel暫定版: aiohttp 3.14.0 / cryptography 43.0.1（pydtcpip上流の宣言要件未満。実機検証前の仮設定）
- ARM64 (`arm64-v8a`)
- `minSdk 26`, `targetSdk 35`

`.github/workflows/android.yml` はGitHub Actions上でDebug APKをビルドしてArtifactにするためのワークフローです。現状この作業環境にはAndroid SDK/Gradleがなく、ネットワークDNSも使えないため、ここでAPKのビルド・検証はできていません。

## 資格情報

`credentials.env` はアプリ内の `files/diga/pydtcpip/credentials.env` に保存します。必要な行名は次の2つです。

- `PYDTCPIP_CERTIFICATE=`
- `PYDTCPIP_PRIVATE_KEY=`

ファイルをAPKに同梱しないでください。SRMは `files/diga/pydtcpip/srm.bin` に保存します。

## StreamとMove

本アプリは `DTCPClient.stream()` のみを使います。GET Moveは録画のコピー回数を消費し得るため実装経路から除外しています。pydtcpipの上流ソースとMITライセンス表記は同梱しています。DTCP-IP関連の第三者特許・技術ライセンスまでMITライセンスで許諾されるものではありません。
