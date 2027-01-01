# DeepSeekキュー実装（Issue #162）

キー登録済み・ON・所有者認証済みで、ピーク時間等の開始不可時に投稿された `/deepseek ask ...` と `/deepseek review ...` は拒否せず、元コメントIDと本文ハッシュをIssue内へ記録して予約する。予約は、GitHub Actionsの定期実行によりオフピークになった後で処理する。

`/deepseek cancel <元コメントID>` により未実行の予約を取り下げる。送信予約が確定した後にAPI通信を取り消せるとは扱わない。 `DEEPSEEK_ENABLED=false` の間は予約を保持し、APIは呼び出さない。

GitHub Actionsのスケジュールは遅延・欠落し得るため厳密な開始時刻を保証しない。二重起動を防ぐため、コメント起動・定期起動・限定wakeを同一グループで直列化し、開始済みマーカーのある依頼は再実行しない。秘密情報はIssueへ記録しない。

## 現行運用条件

利用許可・モデル制限・実接続証拠の正本は [#162](https://github.com/kinoko34077/execution-coordinator/issues/162) と [Gateway運用手順](DEEPSEEK_GITHUB_GATEWAY.md)。受付・定期排出とも低価格モデル `deepseek-flash` 固定、上位モデルへのfallbackなし。料金資料の時間条件とモデル単価順位の確認は別であり、価格順位不明時は利用を保留する。予約済み依頼のみを既存定期実行または下記限定wakeで排出し、新規依頼の自動生成はしない。

## Owner限定の既存予約wake

既存schedule遅延時には同じGitHub-hosted workflowの `workflow_dispatch` を使用できる。唯一の入力は既存延期元の `source_comment_id`（新規command/promptではない）。main、初回run attempt、owner numeric ID/login・sender・triggering actorを検証する。既存直列化に従い、最古の適格queued originが指定IDと一致するときだけ既存排出処理を呼ぶ。先行予約を飛ばさず、別依頼へfallbackしない。現在読めた元ownerの対象取消指示（元依頼と同時刻以降・有効期間内）が取消receipt作成前でも観測されれば無作用で保留し、通常取消eventを待つ。取消済と偽らない。観測後の編集・取消・削除との原子的保証はない。

OFF、キー、低価格固定モデル、価格、開始時間、72時間、本文digest、予算、公開PR/head、one-useを既存処理で検査する。手動wake自体は新たな支出許可ではなく、既存適格予約への一回の正規起動に限定する。料金・実開始時刻・到達は保証しない。従来の無課金 `/deepseek status` は排出・送信しないまま維持する。


## 2026-12-05 暫定時間判定

共通パッケージ `kinotch_time_policy.runtime.DeepSeekTimePolicy.evaluate_start()` を受付・予約排出・予約直前・モデル送信直前で使用する。通常平日（北京時間）08:45–12:00 / 13:45–18:00 は新規開始禁止。土日（振替出勤を含む）と確認済みの中国祝日は終日オフピーク。休日情報不明なら通常平日の制限、価格資料が未確認・失効なら停止する。15分は開始余裕であり課金完了上限ではない。実行中処理の強制取消・再試行は追加しない。従来の認証・予約・費用・ON/OFF・モデル設定は維持する。共通パッケージは同一checkoutのソースを利用し、別のネットワークインストールを要求しない。

## 履歴読取のサイズ境界（#162）
キューと一回性の確認は同一の固定Issue履歴readerの取得済み完全な72時間履歴を再利用する。初期20件/page、受信上限128000 bytesを超えるGETだけ同じ読取位置で10→5→1件へ縮小する。書込・モデル実行はこの再読取の対象外。総件数1000未満、最大100 GET試行、重複・不正行・不完全取得・単一行の超過は安全側で保留する。固定日次回数を撤廃し、既存の実行開始時に公式残高を確認する。OFF/キー未設定の新規受付では履歴を取得しない。取消に必要な履歴取得、実行直前の予算再確認は維持する。外部からの履歴削除等を含む厳密な原子的snapshotを保証する変更ではない。

## 有効期間に限定した履歴（#235監査対処）
受付・取消・定期排出の履歴取得は既存72時間有効期間（UTC、秒丸め境界1秒余裕）に限定する。GitHub comments sinceは更新時刻で絞り込むため古い編集行が含まれても、元依頼の作成時刻で独立に期限を判定する。期限外の依頼は新規受付も送信も不可、期限外の記録は削除しない。期限外の予約を逐次終了コメントで埋める必要はない。日次回数の独立再取得は不要。既存完全72時間履歴と同一sourceのSTART/FINISH照合を維持する。遅延イベントは現行原文のID・所有者・作成時刻・本文digestと照合し、欠落・編集・不一致を拒否。準備後にも期限を再確認する。空または期限外だけのキューは公式料金取得を起動しない。単一期間内の件数・応答・読取上限は維持し、不完全取得を許可に変えない。削除や同時外部編集に対する原子的snapshotは保証しない。

## 共通自律循環への正常完了投影（#162）

従来の `dsd:v1` は一回性を守る終端receiptであり、成功判定ではない。既存 `state()`、START、取消、期限、OFF、費用・再送境界はそのまま維持する。新しい成功応答では、gateway自身が生成する第2行（モデル本文より前）に限り `<!-- dsd-completion:v1 result=success sha=<元依頼本文digest> -->` を付加する。モデル正常終了・本文検証、レビューの場合は既存head再照合後のみ。失敗・部分応答・legacy終端に付けない。

`scripts.deepseek_queue.successful_completion(rows, source)` は、既存 `records()` の認証済み完全履歴からだけ `(source_comment_id, terminal_comment_id)` を返す読取専用投影。真正owner原文・固定botの発行済みSTARTと一意の成功終端・元本文digestを照合し、旧終端、編集、重複、不明、取消、失敗などは成功として扱わない。任意モデル本文は解析しない。他sourceと確実に識別できる不正receiptは当該成功投影を妨げず、同一source・対象不明は保留する（従来の予約判定の厳密性は不変）。共通側はこの既存識別子を永続状態で一度だけ消費する。共通カウンタ、線形/再判断、抽選、起動・復旧の実装や権限・成果品質の受入はこの投影に含めない。

`verified_terminal(rows, source)` は同じ認証済み完全履歴・厳格なsource/bot identity・digest・一意終端判定を再利用し、 `(source_comment_id, terminal_comment_id, outcome)` を返す。既存成功projectionはsuccessのみを返す互換入口のまま。新規非成功dsdは生成側の固定第2行 `<!-- dsd-nonsuccess:v1 result=<invalid|expired|review-unavailable|failed> sha=<元依頼本文digest> -->` と固定見出しを照合する。legacy dsdに後からその意味を付けず、raw取消だけ・欠落・不明・矛盾はNone。`failed` は真正START後、その他の非成功はSTARTなしを要求。`cancelled` は既存dsc生成固定全文・真正bot・START/別終端なしを要求し、raw候補取消では解放しない。変更済み原文や不一致queue SHAは不明のまま（再送しない）。実行時価格・キュー・一回性の従来receipt第一行は不変。共通側のactive run/generation/digestに未束縛なら、投影だけで解放・成功計数・再送を許可しない。

## レビュー送信前の対象再確認
取得済みPR差分を送信する直前にも、同じ公開repository・open PR・head SHAを既存照合入口で確認する。取得不能・非公開化・head変更はモデル未送信の終端として保持し、予約を再利用しない。応答後の公開性/head再確認（部分応答を含む）も維持する。外部GitHub状態を原子的に固定する保証ではない。
