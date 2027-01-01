"""Daily answer-check: score last night's snapshotted forecast against the actual
19:00–05:00 counts, per store.

Runs ~06:10 JST (after the night ends at 05:00). For each store it aligns the
snapshot's predicted curve with the realized `logs` totals on the same 15-minute
slots and computes the LIVE forecast MAE — the real-world error users experienced,
distinct from the training holdout MAE. Results are written per-night and appended
to a rolling summary in Supabase Storage so error can be tracked over time (and the
impact of changes like the weather fix can be seen as a real-world number).
See plan/FORECAST_ACCURACY.md.

Storage layout (reuses the existing model bucket):
    <bucket>/accuracy/snapshots/<YYYYMMDD>.json  (written by snapshot_forecasts.py)
    <bucket>/accuracy/scores/<YYYYMMDD>.json
    <bucket>/accuracy/scores/summary.json        (rolling, newest first)

Capture-contamination detection (2026-07-18, B1 固定バグ#1):
    snapshot は 18:10 JST 発火（開店前・tonight-anchoring 無しの純粋な forward
    forecast を捉える設計）が前提だが、GHA `schedule:` の遅延実測で実際の発火が
    19:22〜21:16 JST にずれ込んでいた（8夜、遅延72〜186分）。この間に本番の
    tonight-anchoring が既にかかった予測を「開店前スナップショット」として保存して
    しまうと、答え合わせが事後の実測を覗いた自己採点（カンニング）になり、精度カード・
    blend_weights.json（配信への self-flattery loop）・v2-vs-A比較を汚染する。
    対処: snapshot の `captured_at_utc` が「18:10 + 30分猶予 = 18:40 JST」の
    カットオフを過ぎていたら、その夜を `contaminated_capture=true` として
    accuracy/scores/<date>.json と summary.json の該当夜エントリに記録する
    （provenance のため夜次スコア自体は引き続き書く）。ローリング集計
    （live_mae の直近履歴・blend_weights 算出に使う night_dates）からは
    `_uncontaminated_recent()` で除外する。過去分（このフィールド追加より前の夜）は
    遡及的に汚染判定しない＝非汚染扱い（後方互換。既存分は別途 dry-run で確認する）。

Stdlib only. Requires SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# scripts/_supabase_common.py（.env 読み込み・Storage GET/PUT の共有実装、stdlib のみ）を
# シブリングとしてベアインポートする。
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _ops_notify import notify_ops  # noqa: E402
from _stores_common import all_slugs, slug_to_store_id, slug_to_store_id_map  # noqa: E402
from _supabase_common import _load_env, auth_headers, storage_get, storage_put  # noqa: E402

# ログ接頭辞だけを固定した別名。既存テストの monkeypatch.setattr(sf, "_storage_get", ...)
# がそのまま効くよう、モジュール変数名は従来どおり `_storage_get` / `_storage_put`。
_storage_get = functools.partial(storage_get, log_prefix="[score]")
_storage_put = functools.partial(storage_put, log_prefix="[score]")

JST = timezone(timedelta(hours=9))
SLOT_MIN = 15
SUMMARY_KEEP = 60
FETCH_PAGE_SIZE = 1000     # PostgREST 1リクエスト最大行数と揃える（build_templates.pyと同一）
FETCH_ABSURD_ROWS = 50_000  # 1店・1夜でこれを超えたら暴走クエリを疑い、大声で警告する

# 汚染検知（上のモジュールdocstring参照）: snapshot の目標発火時刻は 18:10 JST、
# カットオフは 18:10 + CAPTURE_GRACE_MIN(30分) = 18:40 JST。
CAPTURE_TARGET_HOUR = 18
CAPTURE_TARGET_MIN = 10
CAPTURE_GRACE_MIN = 30


def _parse_iso(s: str) -> datetime | None:
    if not isinstance(s, str) or not s.strip():
        return None
    t = s.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _slot_key(dt: datetime) -> str:
    """Floor a datetime to the JST 15-minute slot; stable string key."""
    j = dt.astimezone(JST)
    j = j.replace(minute=(j.minute // SLOT_MIN) * SLOT_MIN, second=0, microsecond=0)
    return j.strftime("%Y-%m-%dT%H:%M")


def _fetch_actuals(url: str, key: str, store_id: str, start_iso: str, end_iso: str) -> list[dict]:
    """1店・1ウィンドウ分の実測行を ts.asc キーセットページネーションで全件取得する。

    以前は limit=5000 の単発フェッチだったため、1 夜の行数がそれを超えると
    サイレントに切り捨てられ、答え合わせ(A vs v2 scoring)が静かに壊れる恐れがあった。
    scripts/build_templates.py の _fetch_store_rows と同じ規約
    (ts=gt.<cursor> で 1000 行/ページ、短いページで終了)を採用する。
    select/フィルタ(store_id・gte/lte の時間窓)/order は完全不変、完全性だけを直す。
    """
    endpoint = f"{url}/rest/v1/logs"
    headers = auth_headers(key, accept_json=True)
    rows: list[dict] = []
    cursor: str | None = None
    pages = 0
    while True:
        params = [
            ("select", "ts,total,men,women"),
            ("store_id", f"eq.{store_id}"),
            ("ts", f"gte.{start_iso}" if cursor is None else f"gt.{cursor}"),
            ("ts", f"lte.{end_iso}"),
            ("order", "ts.asc"),
            ("limit", str(FETCH_PAGE_SIZE)),
        ]
        full = endpoint + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(full, headers=headers)

        payload = None
        for attempt in range(1, 4):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    payload = json.loads(resp.read().decode())
                break
            except Exception:  # noqa: BLE001
                if attempt < 3:
                    # 意図的に線形（2, 4 秒）。1 夜ぶんを店舗×ページで直列に取り切る
                    # ジョブなので、1ページの失敗で長く止めない旧実装を維持する。
                    time.sleep(2 * attempt)
        pages += 1
        if not isinstance(payload, list):
            print(f"[score][fetch] {store_id}: page {pages} gave up after retries — stopping pagination.")
            break
        rows.extend(r for r in payload if isinstance(r, dict))
        if len(payload) < FETCH_PAGE_SIZE:
            break
        cursor = payload[-1].get("ts")
        if not cursor:
            break

    print(f"[score][fetch] {store_id}: rows={len(rows)} pages={pages}")
    if len(rows) > FETCH_ABSURD_ROWS:
        print(
            f"[score][fetch][WARN] {store_id}: {len(rows)} rows for a single window "
            f"(> {FETCH_ABSURD_ROWS}) — possible runaway query / bad date filter, investigate."
        )
    return rows


def _actual_total(row: dict) -> float | None:
    for k in ("total",):
        v = row.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    men, women = row.get("men"), row.get("women")
    try:
        if men is not None and women is not None:
            return float(men) + float(women)
    except (TypeError, ValueError):
        pass
    return None


def _slot_means(rows: list[dict]) -> dict[str, float]:
    """Average actual total per 15-min JST slot (multiple 5-min rows collapse into one)."""
    by_slot: dict[str, list[float]] = {}
    for r in rows:
        dt = _parse_iso(r.get("ts", ""))
        tot = _actual_total(r)
        if dt is None or tot is None:
            continue
        by_slot.setdefault(_slot_key(dt), []).append(tot)
    return {k: sum(v) / len(v) for k, v in by_slot.items()}


def _alert(message: str) -> None:
    """Post to OPS_NOTIFY_WEBHOOK_URL (Slack/Discord); no-op if unset. This is the
    'Act' in the answer-check PDCA loop: when the live forecast degrades or stops
    beating the naive baseline in production, ping a human to investigate/retrain.
    送信形式(slack/discord)の切り替えは scripts/_ops_notify.py が持つ。"""
    notify_ops(message, prefix="[score][alert]")


def _store_id_for(slug: str) -> str:
    """score の per_store キー(slug)を serving が使う store_id に変換する。
    stores.json が正本（scripts/_stores_common.py）。snapshot_forecasts.py と同一規約。
    """
    return slug_to_store_id(slug)


def _capture_lateness(
    captured_at: datetime | None, night_midnight_jst: datetime
) -> tuple[float | None, bool]:
    """snapshot の captured_at_utc が 18:10 JST 目標から何分遅れたか、および
    汚染判定(18:40 JST カットオフ超過)を返す。

    captured_at が無い（旧スナップショット/フィールド欠如）場合は (None, False) —
    判定不能を「非汚染」として扱う後方互換（過去分を誤って一律除外しない）。
    汚染 = 遅延 > CAPTURE_GRACE_MIN 分（ちょうど18:40は非汚染、境界は厳密に超過のみ）。
    """
    if captured_at is None:
        return None, False
    target_jst = night_midnight_jst.replace(
        hour=CAPTURE_TARGET_HOUR, minute=CAPTURE_TARGET_MIN, second=0, microsecond=0
    )
    target_utc = target_jst.astimezone(timezone.utc)
    minutes_late = (captured_at - target_utc).total_seconds() / 60.0
    return round(minutes_late, 1), minutes_late > CAPTURE_GRACE_MIN


def _uncontaminated_recent(nights: list[dict], limit: int = 7) -> list[dict]:
    """summary.json の nights（新しい順）から contaminated_capture=true の夜を除いた
    直近 limit 件を返す。ローリング live_mae 集計・blend_weights 算出の入力を
    ここに統一する。フィールドが無い夜（この修正より前の履歴）は非汚染として扱う
    （後方互換 — 遡及的な再判定はしない）。
    """
    out: list[dict] = []
    for n in nights:
        if n.get("contaminated_capture") is True:
            continue
        out.append(n)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------- #
# プロダクト・スコアカード（純関数・ネットワーク無し）
#   A / v2 / baseline を同一スロットマッチングで、MAE 以外の実用指標でも採点する。
# --------------------------------------------------------------------------- #
PEAK_HIT_TOLERANCE_MIN = 30  # ピーク時刻の許容ズレ（<=30 分で hit）
PEAK_MIN_SLOTS = 20          # ピーク判定を有効化する最低マッチスロット数
PEAK_MIN_PEOPLE = 5.0        # 実測ピークがこれ未満の夜はピーク判定対象外
GHOST_LATE_START_HOUR = 23   # ゴースト判定の深夜帯開始（23:00〜翌05:00）
GHOST_LATE_END_HOUR = 5


def _peak_index(values: list[float | None]) -> int | None:
    best: float | None = None
    bi: int | None = None
    for i, v in enumerate(values):
        if v is None:
            continue
        if best is None or v > best:
            best = v
            bi = i
    return bi


def peak_time_hit30(
    times_min: list[int],
    actuals: list[float | None],
    preds: list[float | None],
    *,
    min_slots: int = PEAK_MIN_SLOTS,
    min_peak: float = PEAK_MIN_PEOPLE,
    tol_min: int = PEAK_HIT_TOLERANCE_MIN,
) -> bool | None:
    """予測ピークスロットが実測ピークスロットと <=tol_min 分か（店-夜ごとの bool）。

    有効条件: マッチスロットが min_slots 以上 かつ 実測ピークが min_peak 人以上。
    条件を満たさない夜は None（対象外）。times_min は各スロットの絶対分（同順配列）。
    """
    if len(actuals) < min_slots:
        return None
    a_i = _peak_index(actuals)
    if a_i is None or (actuals[a_i] or 0.0) < min_peak:
        return None
    p_i = _peak_index(preds)
    if p_i is None:
        return None
    return abs(times_min[p_i] - times_min[a_i]) <= tol_min


def ghost_index(
    actuals: list[float | None],
    preds: list[float | None],
    late_flags: list[bool],
) -> float | None:
    """深夜帯(23:00以降)で実測が実質ゼロのスロットでの平均予測総数（過剰予測=ゴースト）。

    「実質ゼロ」= 実測 <= max(1.0, その夜の実測ピークの5%)。対象スロットが無ければ None。
    """
    peak = max((a for a in actuals if a is not None), default=0.0)
    thr = max(1.0, 0.05 * peak)
    vals = [
        preds[i]
        for i in range(len(actuals))
        if late_flags[i]
        and actuals[i] is not None
        and actuals[i] <= thr
        and preds[i] is not None
    ]
    if not vals:
        return None
    return sum(vals) / len(vals)


def band_coverage(
    actuals: list[float | None],
    p10s: list[float | None],
    p90s: list[float | None],
) -> float | None:
    """p10 <= 実測 <= p90 を満たすマッチスロットの割合（v2 の帯の当たり率）。無ければ None。"""
    total = 0
    covered = 0
    for a, lo, hi in zip(actuals, p10s, p90s):
        if a is None or lo is None or hi is None:
            continue
        total += 1
        if lo <= a <= hi:
            covered += 1
    return (covered / total) if total else None


def _slot_min(dt: datetime) -> int:
    """スロット時刻を JST 15 分に丸め、ピーク距離計算用の絶対分（epoch 分）にする。"""
    j = dt.astimezone(JST)
    j = j.replace(minute=(j.minute // SLOT_MIN) * SLOT_MIN, second=0, microsecond=0)
    return int(j.timestamp() // 60)


def _is_late_slot(dt: datetime) -> bool:
    h = dt.astimezone(JST).hour
    return h >= GHOST_LATE_START_HOUR or h < GHOST_LATE_END_HOUR


def _mean_opt(values: list) -> float | None:
    nums = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(sum(nums) / len(nums), 3) if nums else None


def _rate_opt(values: list) -> float | None:
    bools = [1.0 if v else 0.0 for v in values if v is not None]
    return round(sum(bools) / len(bools), 3) if bools else None


def _num_or_none(v: object) -> float | None:
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if (f != f or f in (float("inf"), float("-inf"))) else f


def _round_opt(v: float | None) -> float | None:
    return round(v, 3) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _fleet_scorecard(scorecard_per_store: dict[str, dict]) -> dict:
    """店別スコアカードを艦隊レベルに集計する（A/v2/baseline）。

    peak_hit30 は対象店の hit 率、ghost / band_coverage は対象店の平均。None（対象外）は除外。
    """
    def collect(pipeline: str, metric: str) -> list:
        return [
            sc[pipeline].get(metric)
            for sc in scorecard_per_store.values()
            if isinstance(sc.get(pipeline), dict)
        ]

    return {
        "a": {"peak_hit30": _rate_opt(collect("a", "peak_hit30")), "ghost": _mean_opt(collect("a", "ghost"))},
        "baseline": {
            "peak_hit30": _rate_opt(collect("baseline", "peak_hit30")),
            "ghost": _mean_opt(collect("baseline", "ghost")),
        },
        "v2": {
            "peak_hit30": _rate_opt(collect("v2", "peak_hit30")),
            "ghost": _mean_opt(collect("v2", "ghost")),
            "band_coverage": _mean_opt(collect("v2", "band_coverage")),
        },
    }


def blend_weight(ml_mae: float, baseline_mae: float, nights: int) -> float:
    """逆誤差ブレンド重み w_ml。

    w = baseline_mae / (ml_mae + baseline_mae) — ML が強い(誤差小)ほど 1 に、
    ベースラインが強いほど 0 に寄る。夜数が 4 未満のときは 0.5 へ収縮
    （w = (n*w + (4-n)*0.5)/4）し、最後に [0.15, 0.9] にクランプする。
    """
    try:
        ml = float(ml_mae)
        bl = float(baseline_mae)
    except (TypeError, ValueError):
        return 0.5
    denom = ml + bl
    w = (bl / denom) if denom > 0 else 0.5
    n = max(0, int(nights))
    if n < 4:
        w = (n * w + (4 - n) * 0.5) / 4
    return max(0.15, min(0.9, w))


def compute_blend_weights(
    bucket: str, supabase_url: str, key: str, night_dates: list[str]
) -> dict[str, float]:
    """直近最大7夜の本番スコア(accuracy/scores/<date>.json)を読み、店舗別に
    live_mae / live_baseline_mae を平均して逆誤差ブレンド重み {store_id: w_ml} を返す。

    ネットワーク I/O を伴うため、純粋な重み計算は blend_weight() に切り出してある
    （こちらは集計＋取得のオーケストレーション）。取得失敗した夜はスキップする。
    """
    agg: dict[str, dict[str, list[float]]] = {}
    for d in night_dates[:7]:
        raw = _storage_get(bucket, f"accuracy/scores/{d}.json", supabase_url, key)
        if raw is None:
            continue
        try:
            doc = json.loads(raw.decode())
        except Exception:  # noqa: BLE001
            continue
        per_store = doc.get("per_store") if isinstance(doc, dict) else None
        if not isinstance(per_store, dict):
            continue
        for slug, entry in per_store.items():
            if not isinstance(entry, dict):
                continue
            ml = entry.get("live_mae")
            bl = entry.get("live_baseline_mae")
            if not isinstance(ml, (int, float)) or not isinstance(bl, (int, float)):
                continue
            store_id = _store_id_for(slug)
            a = agg.setdefault(store_id, {"ml": [], "bl": []})
            a["ml"].append(float(ml))
            a["bl"].append(float(bl))

    weights: dict[str, float] = {}
    for store_id, a in agg.items():
        n = len(a["ml"])
        if n == 0:
            continue
        ml_mae = sum(a["ml"]) / n
        bl_mae = sum(a["bl"]) / n
        weights[store_id] = round(blend_weight(ml_mae, bl_mae, n), 4)
    return weights


# --------------------------------------------------------------------------- #
# 重み凍結 (2026-08-22 重み凍結。設計討議: plan/FORECAST_FREEZE_DEBATE_FINDINGS.md F-1/F-3、
# 統合裁定: plan/FORECAST_FREEZE_DEBATE_2026-08-22.md 末尾【統合裁定】)
#
#   従来 compute_blend_weights() の結果（= 上の「legacy candidate」）は毎晩無条件で
#   配信 canonical (accuracy/blend_weights.json) に上書きされていた。だが score 自身が
#   汚染された成績（capture汚染・重みの効果そのものが未計測）を翌晩の重みへそのまま
#   フィードバックする self-flattery loop になっていたため、配信値をいったん凍結する。
#
#   BLEND_WEIGHTS_MODE=frozen（既定・未設定/空文字も frozen）では canonical への
#   PUT は常に 0 回。legacy candidate は毎晩計算はするが、observe 専用の
#   shadow（accuracy/blend_weights_shadow/legacy.json）へ書くだけ。
#   legacy_daily は緊急ロールバック専用（正常な解除は将来の weekly writer 実装後に
#   frozen -> weekly で行う。legacy_daily に戻すことを「解除」とは呼ばない。F-7）。
#   上記2値以外（"weekly" 含む・typo含む）は fail-closed: canonical には触れず、
#   shadow 等できる範囲は書いた上で最終的にジョブを RED にする。
#
#   compute_blend_weight() / blend_weight() 自体（重みの算出式）はここでは一切変更しない。
# --------------------------------------------------------------------------- #
BLEND_WEIGHTS_MODE_DEFAULT = "frozen"
BLEND_WEIGHTS_MODE_ALLOWED = ("frozen", "legacy_daily")

CANONICAL_BLEND_WEIGHTS_PATH = "accuracy/blend_weights.json"
SHADOW_BLEND_WEIGHTS_PATH = "accuracy/blend_weights_shadow/legacy.json"
FREEZE_GENERATIONS_PREFIX = "accuracy/blend_weights_freeze/generations/"
FREEZE_MANIFEST_PATH = "accuracy/blend_weights_freeze/current.json"
SHADOW_NIGHTS_KEEP = 60  # summary.json の SUMMARY_KEEP と同じ流儀の直近60夜cap


def _resolve_blend_weights_mode(raw: str) -> tuple[str, bool]:
    """BLEND_WEIGHTS_MODE を解決する。未設定/空文字は既定 "frozen"。

    許可値は "frozen" と "legacy_daily" のみ。それ以外（"weekly"（将来の正常解除先だが
    今回は未実装）・typo含む）は無効とし、(raw の strip 済み文字列, False) を返す
    ―― 呼び出し側は False のとき canonical に一切触れず fail-closed する。
    """
    stripped = (raw or "").strip()
    if stripped == "":
        return BLEND_WEIGHTS_MODE_DEFAULT, True
    if stripped in BLEND_WEIGHTS_MODE_ALLOWED:
        return stripped, True
    return stripped, False


def _read_manifest_doc(bucket: str, url: str, key: str) -> dict | None:
    """freeze manifest (accuracy/blend_weights_freeze/current.json) を読む。
    無い/壊れていれば None（呼び出し側は「manifest 無し」＝ inactive 相当として扱う）。
    """
    raw = _storage_get(bucket, FREEZE_MANIFEST_PATH, url, key)
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return doc if isinstance(doc, dict) else None


def _read_active_freeze_id(bucket: str, url: str, key: str) -> str | None:
    """manifest が active なら freeze_id を、そうでなければ None を返す（読み取り専用）。"""
    manifest = _read_manifest_doc(bucket, url, key)
    if isinstance(manifest, dict) and manifest.get("state") == "active":
        fid = manifest.get("freeze_id")
        return fid if isinstance(fid, str) else None
    return None


def _known_store_ids() -> set[str] | None:
    """店舗マスタ(stores.json)から既知の store_id 集合を返す。読めなければ None
    （legacy_daily の candidate 検証はこの場合 fail-closed=無効として扱う）。"""
    try:
        return set(slug_to_store_id_map().values())
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] warn: store master unavailable for candidate validation ({str(exc)[:120]})")
        return None


def _candidate_valid(weights: dict, known_ids: set[str] | None) -> bool:
    """legacy candidate が canonical へ書ける状態か: 非空・全キーが既知 store_id・
    全値が有限で 0..1。店舗マスタが読めない(known_ids is None)場合も fail-closed で
    無効扱いにする（検証できないものを配信へは出さない）。"""
    if not isinstance(weights, dict) or not weights:
        return False
    if known_ids is None:
        return False
    for store_id, v in weights.items():
        if store_id not in known_ids:
            return False
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return False
        fv = float(v)
        if fv != fv or fv in (float("inf"), float("-inf")):
            return False
        if not (0.0 <= fv <= 1.0):
            return False
    return True


def _run_frozen_cycle(bucket: str, url: str, key: str) -> tuple[str | None, bool]:
    """BLEND_WEIGHTS_MODE=frozen の毎晩の状態機械。canonical には一切書き込まない。

    戻り値は (この実行後にactiveなfreeze_id または None, 成功したか)。
    正常系は3通り: (1) 初回/inactive後の再凍結 -> 新しい世代を作りmanifestをactive化、
    (2) 既にactiveで同じsha -> 冪等(何もしない)、(3) canonicalがまだ一度も存在しない
    (bootstrap) -> 何もせず成功扱い(凍結対象自体が無いだけで異常ではない)。
    異常系は1通り: activeなのにcanonicalのバイト列が変わっていた(凍結中の改変)
    -> 何も書かずexit1相当で失敗を返す。
    """
    manifest = _read_manifest_doc(bucket, url, key)
    manifest_active = isinstance(manifest, dict) and manifest.get("state") == "active"

    raw = _storage_get(bucket, CANONICAL_BLEND_WEIGHTS_PATH, url, key)
    if raw is None:
        if manifest_active:
            # 一度でも凍結された(=canonicalが存在していたはず)のに今は消えている ->
            # bootstrap ではなく実害のある異常。
            print(
                "[score][freeze][ALERT] frozen: canonical blend_weights.json is missing while a "
                f"freeze is active (freeze_id={manifest.get('freeze_id')}) — investigate immediately."
            )
            return manifest.get("freeze_id"), False
        print("[score][freeze] frozen: no canonical blend_weights.json yet (bootstrap) — nothing to freeze this cycle.")
        return None, True
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        print("[score][freeze] frozen: canonical blend_weights.json is not valid JSON — refusing to touch it.")
        return (manifest.get("freeze_id") if manifest_active else None), False
    if not isinstance(doc, dict) or not isinstance(doc.get("weights"), dict):
        print("[score][freeze] frozen: canonical blend_weights.json has no dict 'weights' — refusing to touch it.")
        return (manifest.get("freeze_id") if manifest_active else None), False

    sha = hashlib.sha256(raw).hexdigest()

    if manifest_active:
        if manifest.get("freeze_id") == sha:
            print(f"[score][freeze] frozen: idempotent (freeze_id={sha} already active).")
            return sha, True
        print(
            "[score][freeze][ALERT] frozen: canonical blend_weights.json changed while frozen! "
            f"manifest freeze_id={manifest.get('freeze_id')} but current sha={sha} — refusing to "
            "overwrite manifest/backup, investigate immediately."
        )
        return manifest.get("freeze_id"), False

    # manifest 無し or inactive -> 新しい世代(sha付きpath)を作る。sha が変われば path も
    # 変わるので、旧世代を誤って掴む(存在したらskipする)ことはない。
    gen_path = f"{FREEZE_GENERATIONS_PREFIX}{sha}.json"
    try:
        _storage_put(bucket, gen_path, raw, url, key)
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] frozen: backup PUT failed: {str(exc)[:150]}")
        return None, False
    readback = _storage_get(bucket, gen_path, url, key)
    if readback is None or hashlib.sha256(readback).hexdigest() != sha:
        print("[score][freeze] frozen: backup read-back hash mismatch — manifest not written, canonical untouched.")
        return None, False

    store_count = len(doc.get("weights") or {})
    manifest_payload = {
        "schema": 1,
        "state": "active",
        "freeze_id": sha,
        "activated_at": datetime.now(timezone.utc).isoformat(),
        "source_generated_at": doc.get("generated_at"),
        "backup_path": gen_path,
        "store_count": store_count,
    }
    try:
        _storage_put(
            bucket, FREEZE_MANIFEST_PATH,
            json.dumps(manifest_payload, ensure_ascii=False).encode("utf-8"), url, key,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] frozen: manifest PUT failed after backup succeeded: {str(exc)[:150]}")
        return None, False
    print(f"[score][freeze] frozen: activated new freeze_id={sha} (store_count={store_count}).")
    return sha, True


def _run_legacy_daily_cycle(
    bucket: str, url: str, key: str, weights: dict[str, float], weights_payload: dict,
) -> tuple[str | None, bool]:
    """BLEND_WEIGHTS_MODE=legacy_daily（緊急ロールバック専用）。

    candidate が非空・既知store_id・0..1有限のときだけ canonical へ PUT + read-back
    検証する。無効(空含む)なら canonical には一切触れず失敗を返す
    （旧実装は重み0件でも空 JSON を書いていた——ここで回帰させない）。
    有効 PUT に成功したら、freeze manifest が active なら inactive 化する。
    """
    manifest = _read_manifest_doc(bucket, url, key)
    manifest_active = isinstance(manifest, dict) and manifest.get("state") == "active"
    prior_active_id = manifest.get("freeze_id") if manifest_active else None

    known_ids = _known_store_ids()
    if not _candidate_valid(weights, known_ids):
        print("[score][freeze] legacy_daily: candidate is empty/invalid — canonical left untouched, treating as failure.")
        return prior_active_id, False

    payload_bytes = json.dumps(weights_payload, ensure_ascii=False).encode("utf-8")
    try:
        _storage_put(bucket, CANONICAL_BLEND_WEIGHTS_PATH, payload_bytes, url, key)
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] legacy_daily: canonical PUT failed: {str(exc)[:150]}")
        return prior_active_id, False
    readback = _storage_get(bucket, CANONICAL_BLEND_WEIGHTS_PATH, url, key)
    try:
        readback_ok = readback is not None and json.loads(readback.decode("utf-8")) == weights_payload
    except Exception:  # noqa: BLE001
        readback_ok = False
    if not readback_ok:
        print("[score][freeze] legacy_daily: canonical read-back mismatch after PUT — investigate.")
        return prior_active_id, False
    print(f"[score] blend_weights: published to canonical (legacy_daily mode), {len(weights)} stores.")

    if manifest_active:
        deactivated = dict(manifest)
        deactivated["state"] = "inactive"
        try:
            _storage_put(
                bucket, FREEZE_MANIFEST_PATH,
                json.dumps(deactivated, ensure_ascii=False).encode("utf-8"), url, key,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[score][freeze] legacy_daily: manifest deactivate PUT failed: {str(exc)[:150]}")
            return prior_active_id, False
        print(f"[score][freeze] legacy_daily: manifest freeze_id={manifest.get('freeze_id')} marked inactive.")
        return None, True
    return prior_active_id, True


def _write_blend_shadow(
    bucket: str, url: str, key: str,
    night_date: str, weights: dict[str, float], nights_used: int,
    active_freeze_id: str | None,
) -> bool:
    """legacy candidate を毎晩 shadow(observe専用)へ書く。全モード共通・
    publish_eligible は常に false（canonical への昇格材料ではないことを明示する）。
    同じ night_date は上書き(upsert)し、直近 SHADOW_NIGHTS_KEEP 夜だけ残す。
    """
    existing = _storage_get(bucket, SHADOW_BLEND_WEIGHTS_PATH, url, key)
    nights: dict = {}
    if existing is not None:
        try:
            loaded = json.loads(existing.decode("utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("nights"), dict):
                nights = loaded["nights"]
        except Exception:  # noqa: BLE001
            nights = {}
    nights[night_date] = {"weights": weights, "nights_used": nights_used}
    kept_keys = sorted(nights.keys(), reverse=True)[:SHADOW_NIGHTS_KEEP]
    nights = {k: nights[k] for k in kept_keys}

    payload = {
        "schema": 1,
        "publish_eligible": False,
        "source_metric": "served_live_mae_legacy",
        "freeze_id": active_freeze_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "nights": nights,
    }
    try:
        _storage_put(
            bucket, SHADOW_BLEND_WEIGHTS_PATH,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"), url, key,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] shadow PUT failed: {str(exc)[:150]}")
        return False
    return True


def _write_step_summary(
    night_date: str,
    overall: float | None,
    overall_baseline: float | None,
    per_store: dict[str, dict],
    weights: dict[str, float],
    nights_used: int,
) -> None:
    """GITHUB_STEP_SUMMARY に艦隊 ML vs ベースライン、負け店一覧、ブレンド重み幅を書く。
    未設定(ローカル実行)や書き込み失敗時は何もしない。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    losing = [
        (s, v)
        for s, v in per_store.items()
        if isinstance(v.get("live_baseline_mae"), (int, float)) and v["live_mae"] > v["live_baseline_mae"]
    ]
    verdict = "✅ ML beating baseline"
    if overall is not None and overall_baseline is not None and overall > overall_baseline:
        verdict = "❌ ML LOSING to baseline"
    lines: list[str] = []
    lines.append(f"## Forecast accuracy — night {night_date}\n\n")
    lines.append(f"- Fleet live MAE: **{overall}** vs seasonal-naive baseline MAE: **{overall_baseline}**\n")
    lines.append(f"- Verdict: **{verdict}**\n")
    lines.append(f"- Stores losing to baseline: **{len(losing)}** / {len(per_store)}\n")
    if weights:
        ws = sorted(weights.values())
        lines.append(
            f"- Blend weights w_ml: min **{ws[0]:.2f}**, max **{ws[-1]:.2f}** "
            f"(stores={len(ws)}, nights_used={nights_used})\n"
        )
    else:
        lines.append("- Blend weights: (none computed yet)\n")
    if losing:
        lines.append("\n| store | live MAE | baseline MAE |\n|---|---|---|\n")
        for s, v in sorted(losing, key=lambda kv: kv[1]["live_mae"] - kv[1]["live_baseline_mae"], reverse=True)[:15]:
            lines.append(f"| {s} | {v['live_mae']} | {v['live_baseline_mae']} |\n")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("".join(lines))
    except Exception as exc:  # noqa: BLE001
        print(f"[score] step summary write failed: {str(exc)[:120]}")


def _read_recent_scorecards(
    bucket: str, url: str, key: str, night_dates: list[str]
) -> dict[str, dict[str, list]]:
    """直近夜の scores/<date>.json から艦隊スコアカードを集めてローリング集計用に返す。"""
    acc: dict[str, dict[str, list]] = {
        "a": {"peak": [], "ghost": []},
        "v2": {"peak": [], "ghost": [], "cov": []},
        "baseline": {"peak": [], "ghost": []},
    }
    for d in night_dates[:7]:
        raw = _storage_get(bucket, f"accuracy/scores/{d}.json", url, key)
        if raw is None:
            continue
        try:
            doc = json.loads(raw.decode())
        except Exception:  # noqa: BLE001
            continue
        sc = doc.get("scorecard") if isinstance(doc, dict) else None
        if not isinstance(sc, dict):
            continue
        for pl in ("a", "v2", "baseline"):
            blk = sc.get(pl)
            if not isinstance(blk, dict):
                continue
            if isinstance(blk.get("peak_hit30"), (int, float)):
                acc[pl]["peak"].append(blk["peak_hit30"])
            if isinstance(blk.get("ghost"), (int, float)):
                acc[pl]["ghost"].append(blk["ghost"])
            if pl == "v2" and isinstance(blk.get("band_coverage"), (int, float)):
                acc["v2"]["cov"].append(blk["band_coverage"])
    return acc


def _write_scorecard_summary(
    night_date: str,
    overall: float | None,
    overall_v2: float | None,
    overall_baseline: float | None,
    fleet: dict,
    bucket: str,
    url: str,
    key: str,
    nights: list[dict],
) -> None:
    """GITHUB_STEP_SUMMARY に A vs v2 vs baseline の夜次スコアカード + 直近7夜ローリングを書く。

    未設定(ローカル実行)や失敗時は何もしない。v2 は shadow なので exit code には一切影響しない。
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return

    def fmt(x: object) -> str:
        return "—" if x is None else str(x)

    a, v2, bl = fleet.get("a", {}), fleet.get("v2", {}), fleet.get("baseline", {})
    lines: list[str] = []
    lines.append(f"\n## Forecast v2 shadow scorecard — night {night_date}\n\n")
    lines.append("| metric | A (prod) | v2 (shadow) | baseline |\n|---|---|---|---|\n")
    lines.append(f"| MAE (lower=better) | {fmt(overall)} | {fmt(overall_v2)} | {fmt(overall_baseline)} |\n")
    lines.append(
        f"| peak_hit30 (higher=better) | {fmt(a.get('peak_hit30'))} | "
        f"{fmt(v2.get('peak_hit30'))} | {fmt(bl.get('peak_hit30'))} |\n"
    )
    lines.append(
        f"| ghost_index (lower=better) | {fmt(a.get('ghost'))} | "
        f"{fmt(v2.get('ghost'))} | {fmt(bl.get('ghost'))} |\n"
    )
    lines.append(f"| band_coverage (v2) | — | {fmt(v2.get('band_coverage'))} | — |\n")
    try:
        # 汚染夜(contaminated_capture=true)はローリング集計から除外する
        # （モジュールdocstring参照）。
        rolling_nights = _uncontaminated_recent(nights, 7)
        ra = _mean_opt([n.get("overall_live_mae") for n in rolling_nights])
        rv2 = _mean_opt([n.get("overall_v2_mae") for n in rolling_nights])
        rbl = _mean_opt([n.get("overall_baseline_mae") for n in rolling_nights])
        dates = [n.get("night_date") for n in rolling_nights if n.get("night_date")]
        rsc = _read_recent_scorecards(bucket, url, key, dates)
        lines.append(f"\n### Rolling last-{len(dates)} nights (contaminated capture除外)\n\n")
        lines.append("| metric | A | v2 | baseline |\n|---|---|---|---|\n")
        lines.append(f"| MAE | {fmt(ra)} | {fmt(rv2)} | {fmt(rbl)} |\n")
        lines.append(
            f"| peak_hit30 | {fmt(_mean_opt(rsc['a']['peak']))} | "
            f"{fmt(_mean_opt(rsc['v2']['peak']))} | {fmt(_mean_opt(rsc['baseline']['peak']))} |\n"
        )
        lines.append(
            f"| ghost_index | {fmt(_mean_opt(rsc['a']['ghost']))} | "
            f"{fmt(_mean_opt(rsc['v2']['ghost']))} | {fmt(_mean_opt(rsc['baseline']['ghost']))} |\n"
        )
        lines.append(f"| band_coverage | — | {fmt(_mean_opt(rsc['v2']['cov']))} | — |\n")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"\n(rolling aggregation failed: {str(exc)[:100]})\n")
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("".join(lines))
    except Exception as exc:  # noqa: BLE001
        print(f"[score] scorecard summary write failed: {str(exc)[:120]}")


def _summary_night_entry(
    *,
    night_date: str,
    overall: float | None,
    overall_baseline: float | None,
    stores_scored: int,
    overall_v2: float | None,
    captured_at: datetime | None,
    capture_minutes_late: int | None,
    contaminated_capture: bool,
) -> dict:
    """ローリング summary.json に積む「今夜1行」を組み立てる。

    `overall_v2` 以降は後方互換の追加キー（_fetch_live_accuracy は無視する）。
    `captured_at_utc` / `capture_minutes_late` / `contaminated_capture` は
    「開店後に撮ってしまったスナップショット」を後から見分けるための provenance。
    """
    return {
        "night_date": night_date,
        "overall_live_mae": overall,
        "overall_baseline_mae": overall_baseline,
        "stores_scored": stores_scored,
        "overall_v2_mae": overall_v2,
        "captured_at_utc": captured_at.isoformat() if captured_at is not None else None,
        "capture_minutes_late": capture_minutes_late,
        "contaminated_capture": contaminated_capture,
    }


def _merge_summary_nights(existing_nights: list[dict], entry: dict) -> list[dict]:
    """今夜の行を先頭に置き、同じ夜の古い行を落として SUMMARY_KEEP 件で打ち切る。"""
    night_date = entry.get("night_date")
    return (
        [entry] + [n for n in existing_nights if n.get("night_date") != night_date]
    )[:SUMMARY_KEEP]


# --- 2026-10-31: 偽陽性/部分採点の昇格を断つための判定部品（純関数） ---------------------
# 既定 5%: 直近52夜の「ML - baseline」相対差の中央値は -16%。±5% 以内は3夜だけで、うち 2026-10-13 の
# +0.3%（live 7.61 vs baseline 7.59）が 10/14 の単発 failure メールの正体。真の劣化（2026-09-24 の +30.6%）は残る。
BASELINE_LOSS_TOLERANCE_PCT_DEFAULT = 5.0
COVERAGE_MIN_RATIO = 0.9


def _baseline_loss_tolerance() -> float:
    """ACCURACY_BASELINE_LOSS_TOLERANCE_PCT（既定 5）を比率で返す。0 で従来どおり「1でも負けたら失敗」。
    空・不正値・負・100超は既定へ戻す（打ち間違いで黙る側に倒れないようにする）。"""
    raw = (os.environ.get("ACCURACY_BASELINE_LOSS_TOLERANCE_PCT") or "").strip()
    try:
        pct = float(raw) if raw else BASELINE_LOSS_TOLERANCE_PCT_DEFAULT
    except ValueError:
        pct = BASELINE_LOSS_TOLERANCE_PCT_DEFAULT
    if pct != pct or pct < 0 or pct > 100:
        pct = BASELINE_LOSS_TOLERANCE_PCT_DEFAULT
    return pct / 100.0


def _baseline_loss(live: float | None, baseline: float | None, tol: float = 0.0) -> bool:
    """live が baseline を tol(比率) を超えて上回る（＝ML の負け）か。tol=0 なら従来と同じ。"""
    return live is not None and baseline is not None and live > baseline * (1.0 + tol)


def _coverage_failure(expected: int, stores_scored: int) -> bool:
    """採点できた店が期待の 90% 未満か。expected==0（snapshot が空）は別枠でここでは失敗にしない。"""
    return expected > 0 and stores_scored < expected * COVERAGE_MIN_RATIO


def _paired_means(per_store: dict[str, dict]) -> tuple[float | None, float | None, int]:
    """ML と baseline の両方を持つ店だけで平均した (live, baseline, 店数)。

    overall_live_mae は「採点できた全店」、overall_baseline_mae は「先週の実測もある店だけ」の平均で、
    店の集合が違う。先週が欠測の店（収集が止まった夜の翌週）が混ざると、同じ土俵でない数字同士を比べて
    偽の負けが出る。勝敗判定はこの対（paired）で行う。公開用の既存フィールドの定義は変えない。"""
    pairs = [(v["live_mae"], v["live_baseline_mae"]) for v in per_store.values() if "live_baseline_mae" in v]
    if not pairs:
        return None, None, 0
    n = len(pairs)
    return round(sum(a for a, _ in pairs) / n, 2), round(sum(b for _, b in pairs) / n, 2), n


def _baseline_comparison(
    *,
    overall: float | None,
    overall_baseline: float | None,
    paired_live: float | None,
    paired_baseline: float | None,
    paired_stores: int | None,
    stores_scored: int,
) -> tuple[float | None, float | None]:
    """艦隊の勝敗判定に使う (ML, baseline) を返す。判定してはいけない夜は (None, None)。

    paired は店の集合こそ揃うが、先週が欠測の店が多い夜は「艦隊」ではなく一部の店の勝敗になる。
    2026-11-05 の夜は 7日前（10/29）にオリエンタル37店の logs が無く、相席屋5店だけの 5.94 vs 2.8 で
    「fleet ML lost」としてジョブを落とした（今夜の精度ではなく、先週の収集停止を数えただけの偽の失敗）。
    採点できた店の 9割以上が対になっている夜だけ判定する（COVERAGE_MIN_RATIO と同じ線）。
    paired を持たない呼び方は従来どおり overall 同士で比べる。"""
    if paired_live is None or paired_baseline is None:
        return overall, overall_baseline
    if paired_stores is not None and paired_stores < stores_scored * COVERAGE_MIN_RATIO:
        return None, None
    return paired_live, paired_baseline


def _collect_accuracy_alerts(
    *,
    overall: float | None,
    overall_baseline: float | None,
    summary_nights: list[dict],
    expected: int,
    stores_scored: int,
    paired_live: float | None = None,
    paired_baseline: float | None = None,
    paired_stores: int | None = None,
    loss_tolerance: float = 0.0,
) -> tuple[list[str], bool]:
    """Act（PDCA を閉じる）: 本番劣化のアラート文面と、カバレッジ失敗かどうかを返す。

    返り値の2つ目 `coverage_failure` は main() の終了コード判定にも使う。
    勝敗は paired（両方を持つ店だけ）があればそれで、無ければ従来の overall/overall_baseline で判定し、
    loss_tolerance(比率)を超えて負けたときだけアラートにする（既定 0 ＝従来どおり）。
    """
    alerts: list[str] = []
    cmp_live, cmp_base = _baseline_comparison(
        overall=overall,
        overall_baseline=overall_baseline,
        paired_live=paired_live,
        paired_baseline=paired_baseline,
        paired_stores=paired_stores,
        stores_scored=stores_scored,
    )
    if _baseline_loss(cmp_live, cmp_base, loss_tolerance):
        alerts.append(f"ML is NOT beating the naive baseline in production (live MAE {cmp_live} vs naive {cmp_base}).")
    # 汚染夜は「直近の中央値」からも除外する（さもないと汚染された過去夜が
    # スパイク検知の基準そのものを歪める）。
    recent = [n.get("overall_live_mae") for n in _uncontaminated_recent(summary_nights[1:], 7)
              if isinstance(n.get("overall_live_mae"), (int, float))]
    if overall is not None and recent:
        med = sorted(recent)[len(recent) // 2]
        if med > 0 and overall > med * 1.5:
            alerts.append(f"Live forecast error spiked: tonight {overall} vs recent median {round(med, 2)} (>1.5x).")

    # スナップショットされていた店舗数(expected)に対し、実際に答え合わせできた
    # 店舗数(stores_scored)が 90% 未満なら異常。0 件を含め、監視ジョブが
    # green のまま死ぬのを防ぐ。expected==0（スナップショット自体が空）は
    # 別枠でログのみ（snapshot 側の問題なので score 側の非ゼロ終了はしない）。
    coverage_failure = _coverage_failure(expected, stores_scored)
    if coverage_failure:
        alerts.append(
            f"Only {stores_scored}/{expected} stores were scored (<90% coverage) — "
            "check logs collection / store id mapping."
        )
    return alerts, coverage_failure


def _expected_count(snapshot: dict, by_slug: dict) -> int:
    """coverage 判定の分母（＝その夜「揃っているべきだった」店舗数）を決める。

    2026-08-21 外部レビュー F1: 旧実装は `len(by_slug)`＝スナップショット自身の件数を
    期待数にしていたため、空スナップショットでは coverage 検査が無効化し（expected==0）、
    部分欠落では欠けた店がそのまま分母から消えていた（自己参照）。

    優先順:
      1. snapshot の `expected_slugs`（snapshot_forecasts.py が必ず書く。F1 修正後）
      2. 現在の全店舗集合（`expected_slugs` を持たない古いスナップショットの後方互換。
         フィールドが無いだけでクラッシュしない）
      3. 店舗マスタも読めない異常時のみ `len(by_slug)`（旧挙動）
    """
    exp = snapshot.get("expected_slugs")
    if isinstance(exp, list) and exp:
        return len({s for s in exp if isinstance(s, str) and s.strip()})
    try:
        fleet = all_slugs()
    except Exception as exc:  # noqa: BLE001
        print(f"[score][warn] store master unavailable ({str(exc)[:120]}) — falling back to snapshot size")
        return len(by_slug)
    print(
        "[score] snapshot has no expected_slugs (pre-F1 file) — "
        f"using the current store master ({len(fleet)} stores) as the coverage denominator."
    )
    return len(fleet)


def main() -> int:
    _load_env()
    supabase_url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SERVICE_KEY") or ""
    bucket = (os.environ.get("FORECAST_MODEL_BUCKET") or "ml-models").strip()
    if not supabase_url or not key:
        raise SystemExit("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required")

    # The night that just ended = yesterday (JST), since we run ~06:10 the next morning.
    night_date = (datetime.now(JST) - timedelta(days=1)).strftime("%Y%m%d")
    snap_raw = _storage_get(bucket, f"accuracy/snapshots/{night_date}.json", supabase_url, key)
    if snap_raw is None:
        # snapshot は毎晩 18:10 JST に走る前提なので、無いのは異常。サイレントに
        # green で終わらせず、監視が拾えるようアラート + 非ゼロ終了にする。
        msg = f"[MEGRIBI forecast accuracy] night {night_date}: no snapshot found — snapshot job may not have run."
        print(f"[score] no snapshot for {night_date} — nothing to score (snapshot job may not have run).")
        # 失敗メールの本文は「Run failed」だけで理由が載らない。Actions 画面に出る注釈で原因を名指しする
        # （2026-10-27〜29 は PC が未ログオンで MEGRIBI-snapshot が走らず、3日連続でこの経路に入った）。
        print(
            f"::error title=score: no snapshot::night {night_date}: accuracy/snapshots/{night_date}.json is missing. "
            "Check the owner PC (Task Scheduler MEGRIBI-snapshot runs only while the user is logged on)."
        )
        _alert(msg)
        return 1
    snapshot = json.loads(snap_raw.decode())
    by_slug = snapshot.get("by_slug") or {}
    expected = _expected_count(snapshot, by_slug)

    base = datetime.strptime(night_date, "%Y%m%d").replace(tzinfo=JST)

    # 汚染検知（モジュールdocstring参照）: snapshot が 18:10+30分猶予=18:40 JST の
    # カットオフを過ぎて取得されていたら、tonight-anchoring 後の答え覗きを疑い
    # contaminated_capture=true にする。captured_at_utc が無い旧スナップショットは
    # 判定不能として非汚染扱い（後方互換）。
    captured_at = _parse_iso(snapshot.get("captured_at_utc"))
    capture_minutes_late, contaminated_capture = _capture_lateness(captured_at, base)
    if captured_at is not None:
        print(
            f"[score] night={night_date} captured_at_utc={captured_at.isoformat()} "
            f"capture_minutes_late={capture_minutes_late} contaminated_capture={contaminated_capture}"
        )
    else:
        print(
            f"[score] night={night_date} captured_at_utc missing from snapshot — "
            "capture timing unknown, treating as NOT contaminated (back-compat)."
        )

    start = base.replace(hour=19, minute=0, second=0, microsecond=0)
    end = (start + timedelta(days=1)).replace(hour=5, minute=0, second=0, microsecond=0)
    start_iso = start.astimezone(timezone.utc).isoformat()
    end_iso = end.astimezone(timezone.utc).isoformat()

    # 7-days-earlier window for the LIVE seasonal-naive baseline ("same slot last week")
    start_prev_iso = (start - timedelta(days=7)).astimezone(timezone.utc).isoformat()
    end_prev_iso = (end - timedelta(days=7)).astimezone(timezone.utc).isoformat()

    # v2 SHADOW: snapshot_forecasts.py が同じ夜の JSON に併記した v2 予測（無ければ空）。
    v2_all = snapshot.get("v2") or {}

    per_store: dict[str, dict] = {}
    v2_per_store: dict[str, dict] = {}
    scorecard_per_store: dict[str, dict] = {}
    for slug, preds in by_slug.items():
        if not isinstance(preds, list) or not preds:
            continue
        # 相席屋は slug == store_id ("ay_*")。オリエンタルは短縮 slug なので "ol_" を付与。
        store_id = slug if slug.startswith("ay_") else f"ol_{slug}"
        slot_now = _slot_means(_fetch_actuals(supabase_url, key, store_id, start_iso, end_iso))
        slot_prev = _slot_means(_fetch_actuals(supabase_url, key, store_id, start_prev_iso, end_prev_iso))

        # --- A (本番、既存ロジックは不変) の MAE + A/baseline スコアカード用配列を収集 ---
        ml_err: list[float] = []
        base_err: list[float] = []
        a_times: list[int] = []
        a_actual: list[float | None] = []
        a_pred: list[float | None] = []
        a_late: list[bool] = []
        b_actual: list[float | None] = []
        b_pred: list[float | None] = []
        b_late: list[bool] = []
        for p in preds:
            dt = _parse_iso(p.get("ts", ""))
            if dt is None:
                continue
            actual = slot_now.get(_slot_key(dt))
            if actual is None:
                continue
            try:
                pred_total = float(p.get("total_pred") or 0.0)
            except (TypeError, ValueError):
                continue
            ml_err.append(abs(pred_total - actual))
            naive = slot_prev.get(_slot_key(dt - timedelta(days=7)))  # same clock slot, last week
            if naive is not None:
                base_err.append(abs(naive - actual))
            # スコアカード用（A と baseline は同一グリッド。baseline は naive のある slot のみ）。
            a_times.append(_slot_min(dt))
            a_actual.append(actual)
            a_pred.append(pred_total)
            a_late.append(_is_late_slot(dt))
            b_actual.append(actual if naive is not None else None)
            b_pred.append(naive)
            b_late.append(_is_late_slot(dt))
        if ml_err:
            entry = {"live_mae": round(sum(ml_err) / len(ml_err), 2), "matched_slots": len(ml_err)}
            if base_err:
                b = sum(base_err) / len(base_err)
                entry["live_baseline_mae"] = round(b, 2)
                if b > 0:
                    # >0 means ML beats "same slot last week" in production; <=0 means it does not
                    entry["ml_vs_baseline_live_pct"] = round((b - entry["live_mae"]) / b * 100.0, 1)
            # 追加(additive, rank3 fix): 実測(REALIZED)の夜間平均。ml_err と同じマッチ済み
            # スロット群(a_actual)の実測値平均であり、/api/forecast_accuracy が相対誤差
            # (relative_mae)の分母に使う「想定夜間来客数」を、予測総数の平均（過大予測ほど
            # 分母が膨らみ不当に高精度化する自己参照バグの原因）ではなく実測ベースにする。
            if a_actual:
                entry["realized_night_avg"] = round(sum(a_actual) / len(a_actual), 2)
            per_store[slug] = entry

        # --- v2 (shadow) の MAE + 帯カバレッジ + スコアカード用配列 ---
        v2_entry = v2_all.get(slug)
        v2_times: list[int] = []
        v2_actual: list[float | None] = []
        v2_pred: list[float | None] = []
        v2_late: list[bool] = []
        v2_p10: list[float | None] = []
        v2_p90: list[float | None] = []
        v2_err: list[float] = []
        if isinstance(v2_entry, dict) and isinstance(v2_entry.get("data"), list):
            for p in v2_entry["data"]:
                if not isinstance(p, dict):
                    continue
                dt = _parse_iso(p.get("ts", ""))
                if dt is None:
                    continue
                actual = slot_now.get(_slot_key(dt))
                if actual is None:
                    continue
                try:
                    pt = float(p.get("total_pred") or 0.0)
                except (TypeError, ValueError):
                    continue
                v2_err.append(abs(pt - actual))
                v2_times.append(_slot_min(dt))
                v2_actual.append(actual)
                v2_pred.append(pt)
                v2_late.append(_is_late_slot(dt))
                v2_p10.append(_num_or_none(p.get("p10")))
                v2_p90.append(_num_or_none(p.get("p90")))
            if v2_err:
                v2e: dict = {
                    "v2_mae": round(sum(v2_err) / len(v2_err), 2),
                    "matched_slots": len(v2_err),
                    "night_type": v2_entry.get("night_type"),
                    "special_block": v2_entry.get("special_block"),
                    "fallback": v2_entry.get("template_fallback"),
                    # v2.1 観測性: この夜の v2 スケールが blend50 か scale_ref か（snapshot 由来）。
                    "scale_source": v2_entry.get("scale_source"),
                }
                cov = band_coverage(v2_actual, v2_p10, v2_p90)
                if cov is not None:
                    v2e["band_coverage"] = round(cov, 3)
                v2_per_store[slug] = v2e

        # --- 店別スコアカード（A / v2 / baseline を同一マッチングで） ---
        if ml_err:
            sc: dict = {
                "a": {
                    "peak_hit30": peak_time_hit30(a_times, a_actual, a_pred),
                    "ghost": _round_opt(ghost_index(a_actual, a_pred, a_late)),
                },
                "baseline": {
                    "peak_hit30": peak_time_hit30(a_times, a_actual, b_pred),
                    "ghost": _round_opt(ghost_index(b_actual, b_pred, b_late)),
                },
            }
            if v2_times:
                sc["v2"] = {
                    "peak_hit30": peak_time_hit30(v2_times, v2_actual, v2_pred),
                    "ghost": _round_opt(ghost_index(v2_actual, v2_pred, v2_late)),
                    "band_coverage": _round_opt(band_coverage(v2_actual, v2_p10, v2_p90)),
                }
            scorecard_per_store[slug] = sc

    maes = [v["live_mae"] for v in per_store.values()]
    overall = round(sum(maes) / len(maes), 2) if maes else None
    base_maes = [v["live_baseline_mae"] for v in per_store.values() if "live_baseline_mae" in v]
    overall_baseline = round(sum(base_maes) / len(base_maes), 2) if base_maes else None
    v2_maes = [v["v2_mae"] for v in v2_per_store.values() if "v2_mae" in v]
    overall_v2 = round(sum(v2_maes) / len(v2_maes), 2) if v2_maes else None
    fleet_scorecard = _fleet_scorecard(scorecard_per_store)
    # 勝敗判定用の paired（両方を持つ店だけ）と、部分採点の夜かどうか（昇格ガード）。
    paired_live, paired_baseline, paired_n = _paired_means(per_store)
    loss_tol = _baseline_loss_tolerance()
    partial_night = _coverage_failure(expected, len(per_store))
    result = {
        "night_date": night_date,
        "scored_at_utc": datetime.now(timezone.utc).isoformat(),
        # --- 汚染検知(provenance): この夜の snapshot がいつ取得されたか、18:10+30分
        # 猶予=18:40 JST カットオフに対して何分遅れたか、汚染判定（モジュールdocstring参照）。
        "captured_at_utc": captured_at.isoformat() if captured_at is not None else None,
        "capture_minutes_late": capture_minutes_late,
        "contaminated_capture": contaminated_capture,
        "overall_live_mae": overall,
        "overall_baseline_mae": overall_baseline,
        "stores_scored": len(per_store),
        "paired_live_mae": paired_live,
        "paired_baseline_mae": paired_baseline,
        "paired_stores": paired_n,
        "per_store": per_store,
        # --- 追加(後方互換): v2 と scorecard を別キーで併記。既存 consumer は無視できる。 ---
        "v2": {
            "overall_v2_mae": overall_v2,
            "overall_baseline_mae": overall_baseline,
            "stores_scored": len(v2_per_store),
            "per_store": v2_per_store,
        },
        "scorecard": {**fleet_scorecard, "per_store": scorecard_per_store},
    }
    # 壊れた成果物を正規パスへ昇格させない（CLAUDE.md §3）: 採点できた店が期待の90%未満の夜
    # （例: 2026-10-30 はオリエンタル37店の logs が無く相席屋5店だけ）は、正規パスにも summary.json にも
    # 載せず `_partial/` へ退避する。載せると /api/forecast_accuracy の「直近夜の店数」と per_store が
    # 5店になり、mae_7d にも混ざる（snapshot 側の `_partial/` と同じ規約）。ジョブは従来どおり失敗させる。
    score_path = f"accuracy/scores/_partial/{night_date}.json" if partial_night else f"accuracy/scores/{night_date}.json"
    if partial_night:
        print(
            f"[score][ERROR] partial coverage {len(per_store)}/{expected} stores — NOT promoted: wrote {score_path}, "
            "summary.json left untouched."
        )
        print(
            f"::error title=score: partial coverage::night {night_date}: only {len(per_store)}/{expected} stores had "
            "actuals in logs. Check the collector (/tasks/multi_collect) per brand."
        )
    _storage_put(bucket, score_path, json.dumps(result, ensure_ascii=False).encode("utf-8"), supabase_url, key)

    # rolling summary (newest first, capped)
    summary = {"nights": []}
    existing = _storage_get(bucket, "accuracy/scores/summary.json", supabase_url, key)
    if existing is not None:
        try:
            loaded = json.loads(existing.decode())
            if isinstance(loaded, dict) and isinstance(loaded.get("nights"), list):
                summary = loaded
        except Exception:  # noqa: BLE001
            pass
    summary["nights"] = _merge_summary_nights(
        summary["nights"],
        _summary_night_entry(
            night_date=night_date,
            overall=overall,
            overall_baseline=overall_baseline,
            stores_scored=len(per_store),
            overall_v2=overall_v2,
            captured_at=captured_at,
            capture_minutes_late=capture_minutes_late,
            contaminated_capture=contaminated_capture,
        ),
    )
    summary["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
    if not partial_night:
        _storage_put(bucket, "accuracy/scores/summary.json", json.dumps(summary, ensure_ascii=False).encode("utf-8"), supabase_url, key)

    # --- closed-loop feedback: 直近最大7夜の本番スコアから店舗別ブレンド重み(legacy
    # candidate)を算出する（本丸③）。2026-08-22 重み凍結（上のヘルパー群のdocstring参照）
    # により、これを配信 canonical (accuracy/blend_weights.json) へ書くかどうかは
    # BLEND_WEIGHTS_MODE 次第で、既定(frozen)では書かない。
    weights: dict[str, float] = {}
    recent_dates: list[str] = []
    freeze_ok = True
    try:
        # 汚染夜(contaminated_capture=true)はブレンド重み算出から除外する
        # （self-flattery loop into serving を断つ。モジュールdocstring参照）。
        recent_dates = [
            n.get("night_date") for n in _uncontaminated_recent(summary["nights"], 7)
            if n.get("night_date") and not (partial_night and n.get("night_date") == night_date)
        ]
        excluded_contaminated = [
            n.get("night_date") for n in summary["nights"][:7]
            if n.get("contaminated_capture") is True and n.get("night_date")
        ]
        weights = compute_blend_weights(bucket, supabase_url, key, recent_dates)
        weights_payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "nights_used": len(recent_dates),
            # provenance: どの夜が汚染検知で除外されたか。
            "nights_excluded_contaminated": excluded_contaminated,
            "weights": weights,
        }
        if weights:
            ws = sorted(weights.values())
            print(f"[score] blend_weights candidate: {len(weights)} stores, w_ml {ws[0]:.2f}..{ws[-1]:.2f} (nights_used={len(recent_dates)})")
        else:
            print("[score] blend_weights candidate: no per-store scores yet (empty)")
    except Exception as exc:  # noqa: BLE001 — 重み算出失敗自体は scoring 本体(score/summary)を
        # 落とさないが、凍結パイプラインの整合性としては失敗扱いにする(下のexit code配線)。
        print(f"[score] blend_weights compute failed: {str(exc)[:150]}")
        weights_payload = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "nights_used": 0,
            "nights_excluded_contaminated": [],
            "weights": {},
        }
        freeze_ok = False

    # --- BLEND_WEIGHTS_MODE 分岐: frozen(既定)は canonical に一切書かない、
    # legacy_daily は緊急ロールバック専用、未知値は fail-closed。---
    active_freeze_id: str | None = None
    mode_raw = os.environ.get("BLEND_WEIGHTS_MODE") or ""
    mode, mode_valid = _resolve_blend_weights_mode(mode_raw)
    try:
        if not mode_valid:
            print(f"[score][freeze] unknown BLEND_WEIGHTS_MODE={mode_raw!r} — canonical left untouched (fail-closed).")
            active_freeze_id = _read_active_freeze_id(bucket, supabase_url, key)
            freeze_ok = False
        elif mode == "frozen":
            active_freeze_id, mode_ok = _run_frozen_cycle(bucket, supabase_url, key)
            freeze_ok = freeze_ok and mode_ok
        else:  # "legacy_daily"
            active_freeze_id, mode_ok = _run_legacy_daily_cycle(bucket, supabase_url, key, weights, weights_payload)
            freeze_ok = freeze_ok and mode_ok
    except Exception as exc:  # noqa: BLE001 — 凍結パイプラインの想定外failureも exit code へ
        print(f"[score][freeze] mode={mode!r} pipeline failed: {str(exc)[:150]}")
        freeze_ok = False

    # --- shadow: 全モード共通、observe専用（publish_eligible=false固定）。---
    try:
        shadow_ok = _write_blend_shadow(
            bucket, supabase_url, key, night_date, weights, len(recent_dates), active_freeze_id,
        )
        freeze_ok = freeze_ok and shadow_ok
    except Exception as exc:  # noqa: BLE001
        print(f"[score][freeze] shadow write failed: {str(exc)[:150]}")
        freeze_ok = False

    # --- Act (close the PDCA loop): alert on production degradation ---
    stores_scored = len(per_store)
    alerts, coverage_failure = _collect_accuracy_alerts(
        overall=overall,
        overall_baseline=overall_baseline,
        summary_nights=summary["nights"],
        expected=expected,
        stores_scored=stores_scored,
        paired_live=paired_live,
        paired_baseline=paired_baseline,
        paired_stores=paired_n,
        loss_tolerance=loss_tol,
    )

    if alerts:
        worst = sorted(per_store.items(), key=lambda kv: kv[1]["live_mae"], reverse=True)[:5]
        worst_str = ", ".join(f"{s}={v['live_mae']}" for s, v in worst)
        _alert(f"[MEGRIBI forecast accuracy] night {night_date}: " + " ".join(alerts) + f" Worst stores: {worst_str}")

    print(f"[score] night={night_date} overall_live_mae={overall} baseline={overall_baseline} stores_scored={stores_scored}/{expected}")
    for slug in sorted(per_store, key=lambda s: per_store[s]["live_mae"], reverse=True):
        v = per_store[slug]
        print(f"  {slug:<16} live_mae={v['live_mae']:>6}  slots={v['matched_slots']}")
    if not per_store:
        print("[score] no stores could be scored (no overlapping actual slots).")

    print(f"[score] v2(shadow) overall_v2_mae={overall_v2} stores_v2={len(v2_per_store)} "
          f"scorecard={json.dumps(fleet_scorecard, ensure_ascii=True)}")

    # GitHub Actions のジョブ画面に艦隊サマリを表示（PDCAの可視化）。
    # nights_used は blend_weights が実際に使った夜数（汚染夜を除いた recent_dates）と揃える。
    _write_step_summary(
        night_date, overall, overall_baseline, per_store, weights, len(recent_dates),
    )
    # 追加: A vs v2 vs baseline の夜次スコアカード + 直近7夜のローリング集計。
    _write_scorecard_summary(
        night_date, overall, overall_v2, overall_baseline, fleet_scorecard,
        bucket, supabase_url, key, summary["nights"],
    )

    # 艦隊 ML がナイーブ・ベースラインに負けた夜はジョブを RED にして notify-on-failure を
    # 発火させる（Act 断線の修理）。ACCURACY_FAIL_ON_BASELINE_LOSS=0 で無効化可。
    cmp_live, cmp_baseline = _baseline_comparison(
        overall=overall,
        overall_baseline=overall_baseline,
        paired_live=paired_live,
        paired_baseline=paired_baseline,
        paired_stores=paired_n,
        stores_scored=stores_scored,
    )
    if cmp_live is None and paired_n:
        print(
            f"::notice title=score: baseline not judged::night {night_date}: only {paired_n}/{stores_scored} stores "
            "have last week's actuals, so the fleet win/loss against the baseline is not judged."
        )
    baseline_loss = _baseline_loss(cmp_live, cmp_baseline, loss_tol)
    fail_on_loss = os.environ.get("ACCURACY_FAIL_ON_BASELINE_LOSS", "1").strip() == "1"

    if coverage_failure:
        return 1
    if baseline_loss and fail_on_loss:
        print(f"[score] FAIL: fleet ML lost to baseline (paired live {paired_live} > baseline {paired_baseline} "
              f"x{1 + loss_tol:g}; stores={paired_n}). Set ACCURACY_FAIL_ON_BASELINE_LOSS=0 to silence, "
              "ACCURACY_BASELINE_LOSS_TOLERANCE_PCT to tune.")
        return 1
    # 重み凍結パイプライン(mode分岐/backup世代/manifest/shadow)のintegrity失敗は、
    # 広い except で握りつぶさずここで最終戻り値に反映する
    # （plan/FORECAST_FREEZE_DEBATE_FINDINGS.md F-1 §4 exit code配線）。
    if not freeze_ok:
        print("[score] FAIL: blend-weight freeze/shadow/backup integrity check failed (see [score][freeze] logs above).")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
