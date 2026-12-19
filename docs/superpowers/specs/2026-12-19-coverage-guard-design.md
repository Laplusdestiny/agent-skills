# coverage-guard 設計

- 日付: 2026-12-19
- ステータス: 承認済み（チャットでの合意内容を記録）

## 目的

テストカバレッジの目標値が定められているプロジェクトにおいて、カバレッジが目標値または `main` ブランチのベースラインを下回ったままコミットされることを防ぎ、エージェントに意味のあるテストケースを追加させてカバレッジを回復させる。

単体の Hook だけでは「良いテストを書く戦略・品質基準・打ち切り判断」を表現しにくく、単体の Skill だけではコミット前の確認漏れを防げないため、**軽量な `PreToolUse` Hook（ゲート）＋ `Skill`（計測・回復手順）のハイブリッド構成**で提供する。

## スコープ

- **配布対象**: APM プリミティブとして `.apm/skills/coverage-guard/` と `.apm/hooks/` に配置し、`apm install` で各プロジェクトへ配布する。
- **対象ハーネス**: 主対象は **Claude Code** と **Antigravity**（Copilot 形式も Hook スクリプトで互換出力する）。
  - APM は `.apm/skills/` を `.claude/skills/` と `.agents/skills/` の両方へ展開する。
  - 一方、現時点の APM は `.apm/hooks/` を `.claude/hooks/`（および Copilot 用）へ展開し、Antigravity の `.agents/hooks.json` には自動展開しない。そのため、Hook スクリプト自体は Claude / Antigravity / Copilot の 3 形式に対応させつつ、Antigravity 用の `.agents/hooks.json` 設定スニペットをドキュメントに記載する。
- **対象 VCS**: **Git のみ**（Jujutsu 等は対象外）。
- **対象言語・テストランナー**: Python（`pytest-cov` / `coverage.py`）、TypeScript / JavaScript（`vitest` / `jest`）、Rust（`cargo-llvm-cov` / `cargo-tarpaulin`）、および `lcov` 出力に対応できる任意スタック。
- **対象外**:
  - カバレッジ目標が設定されていないプロジェクトへの登録促進・強制（未設定なら完全 no-op）。
  - コミットメッセージ等による例外バイパス（`wip:` 等。エージェントによる自己回避を防ぐため設けない。どうしても必要な場合はユーザーが手動でコミットする）。

## 設定の検出と有効化ポリシー

プロジェクトに新しい専用ドットファイル（`.coverage-guard.json` 等）は増やさず、**既存の設定ファイルのみ**で管理する。

### 有効 / 無効の決定ルール

1. 対象プロジェクトの既存設定ファイルからカバレッジ目標値を検出する。
2. 明示的に `enabled = false`（または `disabled` マーカー）が書かれていれば **無効（no-op）**。
3. 目標値が 1 つ以上検出できれば **自動で有効**。
4. 目標値がどこにも見つからなければ **無効（no-op）**。
   - ただし、ユーザーがチャットから明示的に `coverage-guard` スキルを呼び出した場合は、設定が見つからない旨と代表的な設定例を案内して終了する（チャットで一時的な目標%が渡された場合はその値で実行可）。

### 言語別の検出先と上書きセクション

| 言語 / 構成 | 目標値の自動検出先 | 有効/無効・オプション上書き（同じ既存ファイル内） |
|---|---|---|
| **Python** | `pyproject.toml`（`[tool.coverage.report] fail_under`、`[tool.pytest.ini_options] addopts` の `--cov-fail-under`）、`.coveragerc`、`setup.cfg`（`[coverage:report] fail_under`） | `pyproject.toml` の `[tool.coverage-guard]` |
| **TypeScript / JS** | `vitest.config.*`（`test.coverage.thresholds`）、`jest.config.*`、`package.json`（`jest.coverageThreshold`） | `package.json` の `"coverageGuard"` |
| **Rust** | `tarpaulin.toml`（`fail-under`）、`Cargo.toml` | `Cargo.toml` の `[package.metadata.coverage-guard]` または `[workspace.metadata.coverage-guard]` |
| **汎用 / Markdown** | `AGENTS.md` / `CLAUDE.md` の定型マーカー（例: `<!-- coverage-guard: target=80 -->`） | 同マーカー（例: `<!-- coverage-guard: disabled -->`） |

### 上書きセクションで指定できる項目（すべて任意）

| キー | 型 | 既定値 | 説明 |
|---|---|---|---|
| `enabled` | `bool` | 目標検出時 `true` | `false` にすると、CI 用に閾値が残っていてもエージェントのガードを無効化する |
| `target` | `number` | 自動検出値 | 目標カバレッジ（%）。標準設定ファイルがない `cargo-llvm-cov` 等で使用 |
| `command` | `string` | 自動検出コマンド | カバレッジ計測コマンドを明示指定する |
| `reportPath` | `string` | 自動検出 | `command` 実行後に出力されるレポートファイルのパス |
| `reportFormat` | `string` | 自動判別 | `coverage-py` / `istanbul` / `llvm-cov` / `lcov` |
| `baseBranch` | `string` | `main` → `master` | ベースライン比較に使う基準ブランチ名 |
| `maxRounds` | `int` | `3` | Skill のテスト追加・再計測ループの最大回数 |

優先順位は「上書きセクションの明示値 > 標準設定ファイルからの自動検出値 > Markdown マーカー」。目標値を標準設定ファイル（例: `pyproject.toml` の `fail_under`）に任せ、上書きセクションには必要な項目だけ書けるため、数値の二重管理を避けられる。

## 合格判定ルール

主指標は **Line coverage** とする（`vitest.config.*` や `jest.config.*` で `branches` / `statements` / `functions` の閾値も明示されている場合は、それらのメトリクスも併せてチェック対象とする）。比較精度は小数点以下 2 桁丸め。

### 判定マトリクス

| 条件 | 合格（PASS）条件 |
|---|---|
| `main` ベースライン >= 目標値 | `total >= max(target, main_baseline)`（目標値以上かつ `main` から下げない） |
| `main` ベースライン < 目標値（ラチェット＋変更ファイル基準） | `total >= main_baseline`（`main` から下げない）**かつ** 今回変更・追加した各ソースファイルのカバレッジ >= `target` |
| 基準ブランチが存在しない（初回コミット前など） | `total >= target` のみで判定 |

- 変更ファイル集合にソースコードが 1 件も含まれない場合（テストのみの追加・リファクタ等）は、トータル条件のみで判定する。

### `main` ベースラインの取得とキャッシュ

- `check_coverage.py` が基準ブランチのコミット SHA（`git rev-parse <baseBranch>`）を解決する。
- `<git-common-dir>/coverage-guard/baseline-<sha>.json` にキャッシュがあれば即利用し、再計測しない（worktree 間でもキャッシュを共有する）。
- キャッシュがない場合、一時ディレクトリに `git worktree add --detach` で基準ブランチを展開して 1 回だけ計測し、完了後に `git worktree remove --force` で後片付けする。
- 依存関係・ビルド時間の節約:
  - **Python**: 親リポの `.venv`（または `uv` / `poetry` 環境）を worktree の cwd で実行して再利用する。
  - **TypeScript / JS**: lockfile（`package-lock.json` / `pnpm-lock.yaml` / `yarn.lock` / `bun.lock*`）が `main` と同一なら親リポの `node_modules` をシンボリックリンクして流用する。
  - **Rust**: `CARGO_TARGET_DIR` に親リポの `target/` を渡してクレートの再コンパイルを最小化する。
- 依存差分や環境問題で worktree 計測が失敗した場合は、黙ってスキップせず失敗理由を明示したうえでユーザーへ報告する（`--skip-baseline` のような暗黙回避はエージェントに許可しない）。

## `PreToolUse` Hook（`coverage_gate.py`）の仕様

### スタンプ（レシート）方式

Python / TypeScript / Rust のカバレッジ計測は数十秒〜数分かかるため、Hook 内で直接テストを実行しない。代わりに **Skill 側の計測スクリプトが発行した検証スタンプの鮮度と結果だけを確認する**（実行時間 <100ms）。

### 動作フロー

1. 入力 JSON をパースし、シェル実行ツールかつ `git commit` を含むコマンドか判定する（`git -C <path> commit`, `git commit -m ...`, `git commit -a`, `git commit --amend` 等の複合コマンド内セグメントも対象）。該当しなければ即終了（出力なし）。
2. コミット対象リポジトリのルートを解決し、設定検出を実行する。目標未設定または `enabled = false` なら即終了（出力なし）。
3. 今回のコミット対象（ステージ済みファイル。`-a` / `--all` 指定時は tracked の変更ファイルも含む）にソースコード変更があるか確認する。ドキュメント（`*.md` 等）や設定ファイルのみでソース変更がゼロなら即終了（出力なし）。
4. `<git-dir>/coverage-guard/stamp.json` を読み込み、現在の作業ツリー fingerprint と照合する。
   - **fingerprint の計算方法**: `HEAD` のコミット SHA ＋ 作業ツリー内の変更済み tracked ファイルおよび untracked（非 gitignore）のソース・テスト・設定ファイルの相対パスと SHA-256 ダイジェストをソートして結合したハッシュ。
   - これにより `計測 → git add → git commit` の間はファイル内容が変わらないためスタンプが有効なまま通過し、計測後に 1 行でも編集すると即座に stale（期限切れ）になる。
5. 判定結果に応じて出力を返す:
   - **最新 & `passed: true`** → 出力なし（通常どおり通過）。
   - **スタンプなし / stale** → `deny`。理由文に「コミット前に `coverage-guard` スキルでカバレッジ計測を実行してください」と記載。
   - **最新 & `passed: false`** → `deny`。理由文に現在値・目標値・`main` ベースライン・未達ファイル一覧を含め、`coverage-guard` スキルに従ってテストを追加するよう指示。

### ハーネス別の入出力

`coverage_gate.py` は stdin の JSON キーからハーネスを自動判別する。

| ハーネス | 入力判別キー | コマンド取得元 | `deny` 出力形式 |
|---|---|---|---|
| **Antigravity** | `toolCall` | `toolCall.args.CommandLine` | `{"decision": "deny", "reason": "..."}` |
| **Copilot** | `toolName` | `toolArgs.command`（JSON 文字列もパース） | `{"permissionDecision": "deny", "permissionDecisionReason": "..."}` |
| **Claude Code** | `tool_name` | `tool_input.command` | `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "..."}}` |

### エラー処理

既存の `guardrails` と同様に、Hook 自体で想定外の例外が発生した場合は stderr に警告を出して exit 0（fail-open）とする。

## Skill（`coverage-guard`）および計測スクリプトの仕様

### `check_coverage.py`（計測・判定・スタンプ発行）

エージェントがコマンドとして呼び出す CLI スクリプト（Python 3.8+、標準ライブラリのみ）。

- 主な役割:
  1. 既存設定ファイルから目標値・計測コマンド・オプションを解決する。
  2. 言語・ランナー別のデフォルト計測コマンドを実行し、一時ファイルへ JSON / LCOV レポートを出力させる（作業ツリーを汚さない）。
     - **Python**: `pytest --cov --cov-report=json:<tmp>`（`uv run` / `.venv/bin/pytest` / `poetry run` / `pytest` を検出）
     - **TypeScript / JS**: Vitest（`vitest run --coverage --coverage.reporter=json-summary --coverage.reporter=json`）または Jest（`jest --coverage --coverageReporters=json-summary --coverageReporters=json`）を検出したパッケージマネージャ（`pnpm` / `yarn` / `bun` / `npx`）で実行
     - **Rust**: `cargo llvm-cov --json --output-path <tmp>`（`tarpaulin.toml` がある or `llvm-cov` 不在時は `cargo tarpaulin --out Json`）
  3. 出力レポート（`coverage-py` / `istanbul` / `llvm-cov` / `lcov`）を共通データ構造（トータル%、ファイル別%、未カバー行リスト）に正規化する。
  4. `main` ベースラインを取得（またはキャッシュ読み込み）し、合格判定を行う。
  5. `<git-dir>/coverage-guard/stamp.json` を書き込み、エージェント向けに人間・AI 両方が読みやすい要約（現在値・基準値・未達ファイルと未カバー行番号）を標準出力へ出す。

### 回復ループ（`SKILL.md`）

1. `check_coverage.py` を実行して現状を計測する。`PASS` なら終了。
2. `FAIL` の場合、未カバー箇所のレポートを読み、**今回変更・追加したファイルおよび関数を最優先**にしてテストケースを設計・追加する。
3. テスト追加後、再度 `check_coverage.py` を実行してテスト成功とカバレッジ回復を確認する。
4. 合格するまで繰り返す（最大 `maxRounds` 回、既定 3 回）。

### テスト品質ガードレール（Gaming 防止）

`SKILL.md` に以下の禁止事項を明記する：

- **設定改ざんの禁止**: カバレッジ閾値の引き下げ、`enabled = false` の勝手な追加、カバレッジ除外対象（`omit` / `exclude`）の無断拡大を禁止する。
- **除外コメント乱用の禁止**: `# pragma: no cover` / `/* v8 ignore */` / `/* istanbul ignore */` / `#[cfg(not(tarpaulin_include))]` 等をユーザー承認なしに追加しない。
- **数字稼ぎテストの禁止**: アサーションのない「行を通すだけ」のテスト、実装詳細を丸ごとモックして本来の振る舞いを検証しないテストを書かない。
- **プロダクトコード歪曲の禁止**: テストを通すためだけに仕様やエラーハンドリングを曲げない。
- **スコープ制限**: 原則として変更関連ファイルを優先し、無関係なレガシーファイルへテスト追加を広げない。

### 打ち切り条件（無限ループ防止）

以下のいずれかに該当したらループを中断し、**現在値・目標値・`main` ベースライン・残りの未カバー箇所とテスト困難な理由**をユーザーに報告して判断を仰ぐ：

1. ラウンド数が `maxRounds`（既定 3）に達した。
2. 直前ラウンドからの改善幅が **+0.1% 未満**（停滞）。
3. 残りの未カバー箇所が到達不能コード、OS/環境固有の防御的分岐、モック困難な外部 I/O のみと判断された。

## アーキテクチャ

### ディレクトリ構成

```
.apm/
  skills/
    coverage-guard/
      SKILL.md
      scripts/
        check_coverage.py
  hooks/
    coverage-guard.json           # PreToolUse。command と bash を併記、timeout/timeoutSec: 10
    scripts/
      coverage_gate.py            # 単体完結（.apm/skills/ 側に import 依存しない）
tests/
  test_coverage_guard.py          # unittest（設定パース、判定ロジック、スタンプ、Hook E2E）
```

- APM は `.apm/hooks/` と `.apm/skills/` を別ディレクトリへ展開するため、`coverage_gate.py` は `.apm/skills/` 配下のモジュールに import 依存せず単体で完結させる（設定検出ロジックのうち軽量な最小部分のみを保持、または `.apm/hooks/scripts/` 内完結にする）。
- 互換性: Python 3.8+、標準ライブラリのみ（TOML は 3.11+ の `tomllib` を優先し、3.8〜3.10 向けに軽量フォールバックパーサーを用意する）。

### スタンプファイルのスキーマ（`<git-dir>/coverage-guard/stamp.json`）

```json
{
  "version": 1,
  "timestamp": "2026-12-19T01:56:00+09:00",
  "head": "b7067fd...",
  "fingerprint": "sha256:...",
  "baseBranch": "main",
  "baseSha": "b7067fd...",
  "target": 80.0,
  "baseline": 82.4,
  "current": 83.1,
  "passed": true,
  "summary": "PASS: total 83.10% >= required 82.40% (target 80.00%, main 82.40%)",
  "failedFiles": []
}
```

### Antigravity 用 `.agents/hooks.json` スニペット

APM が `.agents/hooks.json` を自動生成するようになるまでの間、Antigravity でコミット前ゲートを有効化したいプロジェクトでは以下を `.agents/hooks.json` に追記する（スキル本体は `apm install` で `.agents/skills/coverage-guard/` に自動配置される）：

```json
{
  "coverage-guard": {
    "PreToolUse": [
      {
        "matcher": "run_command",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ./.claude/hooks/agent-skills/scripts/coverage_gate.py",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

## テスト

`tests/test_coverage_guard.py`（`python3 -m unittest discover -s tests`、既存 CI `.github/workflows/test-hooks.yml` の Python 3.8 / 3.12 で自動実行）で以下を検証する：

- 設定検出テスト: `pyproject.toml`（`fail_under` / `addopts` / `[tool.coverage-guard]`）、`package.json`、`vitest.config.ts`、`jest.config.js`、`Cargo.toml`（`[package.metadata.coverage-guard]`）、`tarpaulin.toml`、`AGENTS.md` マーカー、未設定および `enabled = false` 時の no-op。
- 合格判定テスト: `main >= target`、`main < target`（案α：ラチェット＋変更ファイル判定）、`main` 不在時の境界値テスト。
- レポートパーサーテスト: `coverage-py` JSON / `istanbul` `coverage-summary.json` / `llvm-cov` JSON / `lcov.info` の各サンプル入力。
- `coverage_gate.py` E2E テスト: 一時 Git リポジトリ上で「未計測 deny」「計測→`git add`→`git commit` 通過」「計測後の再編集で stale deny」「FAIL スタンプで deny」「ドキュメントのみ変更で素通り」「未設定リポで素通り」を Claude / Antigravity / Copilot の 3 形式すべてで検証。
- 不正 JSON 入力での fail-open（exit 0・出力なし）。

## ドキュメント

実装時に `README.md` へ以下を追加する：

- 自作スキル一覧に `coverage-guard` を追加
- `coverage-guard` hooks 節（設定方法、判定ルール、Antigravity 向け `.agents/hooks.json` スニペット、制限事項）
