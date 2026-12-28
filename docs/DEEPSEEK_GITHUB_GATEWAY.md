# DeepSeek GitHub Issue gateway — cloud-only, off-peak

Owner: [Issue #162](https://github.com/kinoko34077/execution-coordinator/issues/162).
This gateway invokes the DeepSeek API from **GitHub-hosted Actions**, never from the local `dev_agent` or Windows computer. Only owner-authored requests on the fixed Issue are accepted. A scheduled cloud-only job drains already queued requests; no automatic new task discovery, auto-merge, model shell tools, or repository mutation by DeepSeek.

## Current operating authorization (2026-12-06)

The owner permits the existing Issue gateway to use DeepSeek **only during off-peak start windows and only with the lower-priced model**. The current fixed model is `deepseek-flash`, non-thinking (`reasoning_effort=none`); Pro, higher-priced models and upward fallback are prohibited. See [the canonical owner conditions](https://github.com/kinoko34077/execution-coordinator/issues/162#issuecomment-7441746807). The existing official pricing observation must also establish Flash is strictly cheaper than Pro in all three off-peak token categories; unknown table shape falls back to the other official language, a known non-cheaper result blocks without fallback. If evidence is missing or stale, hold use. No separate polling service. No automatic model substitution. Existing owner admission, daily cap, queue, privacy and cancellation boundaries remain. The permission is not Controller paid admission, dev_agent qualification or permission for another paid provider.

The owner registered the repository secret and the [nonbillable status receipt](https://github.com/kinoko34077/execution-coordinator/issues/162#issuecomment-7441743667) detected it. The [one bounded live request](https://github.com/kinoko34077/execution-coordinator/issues/162#issuecomment-7441751928) returned OK with 60 input and 1 output tokens (61 total); this verifies the gateway and that credential at the observed time, not the actual invoice, account balance or future availability. No further setup or repeat smoke is required for this gateway.

## One-time GitHub setup (already completed; recovery/reference only)

1. Open [execution-coordinator Actions secrets](https://github.com/kinoko34077/execution-coordinator/settings/secrets/actions). Create repository secret **`DEEPSEEK_API_KEY`** with the API key from your existing DeepSeek account. Never paste the key into Issue comments or chat. Do not set a secret at `dev_agent`; it is not involved in this runtime.
2. **Optional on/off switch:** [execution-coordinator Actions variables](https://github.com/kinoko34077/execution-coordinator/settings/variables/actions) → create repository variable `DEEPSEEK_ENABLED`. `false` = stop future model requests; `true` = permit. When missing, it defaults to `true`, so the switch defaults to ON. Secret presence and ON are prerequisites, not permission to bypass timing, model or owner conditions. Turning OFF does not interrupt a request already in flight.
3. **Optional daily cap:** Variable `DEEPSEEK_DAILY_LIMIT` (integer 1..100), default `20` attempted requests per UTC date. Each request reserves a comment before the API call. Requests with failed or incomplete model output still count; same-comment replay is rejected. Neither variable is a secret.
4. All DeepSeek requests are initiated via an owner-authorized command through the fixed [command Issue #162](https://github.com/kinoko34077/execution-coordinator/issues/162). The initiating GitHub comment must be authored by account ID `79015263`; a connector bot is a transport, not an independent spending principal.

## Commands

Post a new single-line Issue comment:

- `/deepseek status`: reports secret presence (not validity), ON/OFF, current timing decision, reason code, next candidate UTC instant and pricing-evidence expiry. **Does not call the DeepSeek model API**. Public pricing/calendar retrieval is credential-free. A timing candidate requires reevaluation; status is not spending authority.
- `/deepseek ask 日本語で短い質問`: sends one bounded prompt, posts the response as a comment.
- `/deepseek cancel 1234567890`: cancels an unstarted queued request using its original GitHub comment ID. The queue receipt includes the exact command. An API request already started cannot be withdrawn.
- `/deepseek review kinoko34077/execution-coordinator#163`: retrieves a **public** same-owner PR and its complete text patch within one bounded input budget, pins its head SHA, checks that the repository is public and the PR open/current immediately before model submission, obtains an advisory review, rechecks those conditions before publication (including partial review output), then posts the result in Issue #162. This is **not** a native GitHub Formal Review, required review approval, code change, CI result, or merge permission.

Only exact commands are accepted. Pending tasks are resumed by scheduled GitHub Actions after the blocked window, without requiring a second user message. The ChatGPT GitHub connection can submit such comments on the user's behalf when authorized.

## Mandatory peak block

DeepSeek's [official API pricing](https://api-docs.deepseek.com/quick_start/pricing/) identifies peak hours as:

- Monday–Friday **01:00–04:00 UTC** and **06:00–10:00 UTC**.
- In Japan (UTC+9): Monday–Friday **10:00–13:00 JST** and **15:00–19:00 JST**.
- The shared `kinotch-time-policy` package excludes verified Chinese public holidays and weekends (including weekend makeup workdays). An unknown weekday holiday keeps ordinary weekday restrictions; unavailable or expired pricing evidence blocks new starts.
- The user-approved provisional **15-minute start cutoff** makes the actual new-start restriction **09:45–13:00 / 14:45–19:00 JST**, half-open, on ordinary weekdays. It is not a guarantee that an already-started request completes or is billed before peak. See [the queue specification](DEEPSEEK_QUEUE_SPEC.md).
- The UTC gate is checked before processing and immediately before model HTTP. During peak/pre-peak, an authenticated request is **queued by default** and a GitHub Actions schedule tries again every 15 minutes. Scheduler delivery can be delayed/skipped; it does not guarantee exact start time. `DEEPSEEK_ENABLED=false` retains existing queued requests while rejecting new ones; turning it ON resumes future scheduled runs. Requests are also rejected if the API key is not yet configured.

## Technical and privacy boundaries

- Workflow: `.github/workflows/deepseek-transport-preflight.yml` (GitHub UI name: `DeepSeek GitHub Issue gateway`), must exist on `main` to receive issue_comment events.
- Implementation: `scripts/deepseek_queue.py` and `scripts/deepseek_issue_gateway.py`; Python standard library, shared policy from the same GitHub checkout, `https://api.deepseek.com/chat/completions`, `deepseek-flash` and non-thinking mode (`reasoning_effort=none`). No third-party package installation or local PC checkout. Current [official Chat Completions contract](https://api-docs.deepseek.com/api/create-chat-completion/) supports this model and parameter.
- User questions and returned model text appear in the repository's **public Issue**. Do not submit secrets, private repository data, or unpublished sensitive documents. Review mode refuses private repositories, incomplete/non-text diffs and requests exceeding its aggregate input budget.
- Keys are supplied only through Actions secrets; error bodies, keys and raw prompts are not written to Actions logs. Credential-bearing redirects are refused.
- Server-side DeepSeek usage is metered against the user's configured provider account; this gateway cannot prove account-level prepayment/overage settings. The daily cap limits reservations (not a currency amount); ON/OFF, serialized admission and one-use receipts limit unintended or replay usage.
- Before registering the key, check `/deepseek status` and ensure there are no unwanted pending requests. Registration alone does not submit a new command, but an existing unexpired queued command can be drained by the existing schedule when ON and allowed. No separate install, deployment or local PC configuration is required for this GitHub gateway. After registration, `/deepseek status` remains nonbillable. The initial live model call was accepted on 2026-12-06; future requests are limited by the owner's current standing conditions above. The dev_agent's own Provider qualification and budget gates are not changed by registering this repository secret.
- The queue stores request ID and a SHA-256 digest of its contents; edited queued requests are refused. Pending requests expire after **72 hours**. Only the relevant rolling history is read; expired requests cannot execute or occupy pending capacity and need no individual terminal comment. Delayed creation events must match the current original comment; edited or deleted origins are rejected. Cancel via `/deepseek cancel <original-comment-id>` before execution starts. No automatic retries after uncertain provider execution; subsequent submissions need a new owner comment. The queue fails closed if the relevant 72-hour history or daily reservation history exceeds its bounded paging limit. Full historical accumulation no longer consumes that limit. Empty queues skip pricing acquisition.

## Review input sizing

The former 3,500-character single-file, 13,000-character aggregate and 15-file limits are removed. Both existing entry paths use the same review prompt builder. GitHub's native changed-file count, paginated retrieval, unique paths and per-file additions/deletions counts are checked before submission. Oversized GET responses shrink the page at the same offset; the existing 128,000-byte per-response transport cap remains. The native PR files endpoint has a 3,000-file ceiling, and the builder has a 100-read ceiling; incomplete coverage is refused.

The aggregate review budget is 65,536 UTF-8 bytes including a 1,024-byte reserve for protocol/system framing. UTF-8 byte length is a conservative sizing proxy, not an exact tokenizer or a billing ceiling. Rationale: observed rejected public PRs devflow #1347/#1349/#1354 had 29,047/18,033/17,047 characters of diff at the time of measurement; the budget allows these with margin without introducing a tokenizer dependency or an unbounded paid request. At the observed official Flash off-peak cache-miss rate of USD 0.15/M input and USD 0.60/M output, assuming 65,536 input tokens and the pinned 8,192 output token maximum gives an illustrative USD 0.0147456 per request; actual usage and price may differ. The official search index reported a 1M-token context; this is not a reason to allow unbounded paid input. See the [provider pricing](https://api-docs.deepseek.com/quick_start/pricing/) and [token usage](https://api-docs.deepseek.com/quick_start/token_usage/) documentation. No rates are hardcoded as runtime authority; the existing shared pricing gate remains in control.

A request remains one model invocation; a larger input is refused before charging, with no silent truncation, automatic billable chunking or retry. This change does not authorize additional calls, higher-priced models, a new spending limit, or formal Review. The user may decide separately whether a larger task needs explicit bounded review batches.

## Evidence and verification

Owning Issue #162, implementing PR #163. The offline tests in `tests/test_deepseek_issue_gateway.py` validate event ownership, UTC peak boundaries, Japan timezone conversion, OFF switch, zero HTTP calls while blocked, public PR pinning, and response validation. GitHub Actions `verify` runs the suite; the live GitHub-hosted ask path was accepted on 2026-12-06 using the receipt above. PR #266 and its merged-main Verify 47544624300 accepted the nonbillable status diagnostics. No live peak call or arbitrary amendment interpretation was tested.

### 出力制限と不完全結果の扱い
API送信時のmax_tokensはask/reviewともに公式非思考モード既定8,192に固定する（公式既定の将来変更による意図しない費用増を避けるため）。実際の生成トークンが課金対象であり、固定値の全額が課金されるわけではない。観測済みオフピーク出力単価USD 0.60/Mでの上限例は、ask旧600でUSD 0.00036、review旧1,100でUSD 0.00066、新8,192でUSD 0.0049152（いずれも出力のみ）。既定20予約すべてが上限まで生成した場合も出力分USD 0.098304に入力分が加わる。料金は変動し得るため、実適用には費用範囲の承認と現行価格判定を要する。出力は安全なエスケープ後61,440文字以内で、GitHubコメント65,536文字の範囲に固定ヘッダー等を含めて保存し、黙示的に切り捨てない。受信後の破棄は既発生費用を戻さない。正常終了のみを完成回答とする。不完全終了は公式finish_reasonの許可リストと安全なtoken usageを記録し、lengthのみ検証済み上限内の部分本文を「未完了・参考情報のみ」として既存終端receiptに残す。content_filter・unknown・aborted等の本文は取得・公開・再試行しない。部分結果はいかなるReview受入・再課金・再送の許可にもならない。実費用の確認にはproviderの請求情報が必要。

### 処理時間と上流終了

[DeepSeekの公式keep-alive仕様](https://api-docs.deepseek.com/quick_start/rate_limit/) では、非ストリーム応答は待機中に空行を受信し、推論開始前の待機が10分に達すると上流が接続を閉じる。実際の生成完了までの上限・keep-aliveの間隔は規定されていない。したがって、DeepSeek POSTのソケット無通信タイムアウトはこの上流待機境界に合わせ600秒とし、受信が継続する推論を総処理時間で打ち切らない。他のGitHub GET・POSTは従来の35秒を維持。ジョブ全体の旧3分制限は撤廃し、[GitHub Actionsの標準ジョブ制限](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idtimeout-minutes)（既定360分）を最終境界とする。プラットフォーム停止や通信断後の既存予約は一回限りのまま、再課金しない。

これらは開始時刻判定・オフピーク条件、日次予約上限、モデル・単価判定、一回実行、取消、権限、既存の15分余裕の意味を変更しない。ピーク開始前の完了や実課金時点は保証しない。ジョブの直列化は維持し、長い実行中の後続は待機する。長文の実Provider完答は別途承認された実案件でのみ確認する。
