"""复盘：班次 × 品类曝光到点率与同一套品类构成标准化。

业务背景（Solo-BingwuYear-11 复盘场景）：

* 老班约九成曝光在酥点（pastry），新班约九成在面包（bread）。
* 两个班次各自的品类到点率完全相同（酥点 40%、面包 90%），但总到点率
  从老班 45% 跳到新班 85% —— 这是品类构成（辛普森悖论）造成的，不是
  品类履约能力变化。
* 补货员选定同一套品类构成（composition weights）后，对两个班次做直接
  标准化，比较“两版”到点率与差额，并按所选酥点占比和计划曝光量确定
  酥点留货量。
* 历史曝光始终保留补录当时的班次与品类编码，不随后续口径调整重分类。

并发与版本语义与目录发布一致：补录按完整批次原子提交；发布在一个写事务
内只收录 status='complete' 且校验和一致的批次，生成不可变版本快照并切换
live 指针；CAS 失败或中途异常都会回滚，旧版结果继续可读；重试由
(actor, key) 幂等表与曝光主键去重共同保证不重复计数。

只使用标准库；所有重统计都下推到 SQLite 聚合，6 万行读取保持在毫秒级、
内存占用平稳。
"""

from fractions import Fraction
import math
import random
import re
from uuid import uuid4

from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, integer, load, object_value, text

# ---------------------------------------------------------------------------
# 领域常量与中英口径
# ---------------------------------------------------------------------------

OLD = "old"
NEW = "new"
SHIFTS = (OLD, NEW)
SHIFT_LABELS = {OLD: "老班", NEW: "新班"}

PASTRY = "pastry"
BREAD = "bread"
CATEGORIES = (PASTRY, BREAD)
CATEGORY_LABELS = {PASTRY: "酥点", BREAD: "面包"}

SHIFT_ALIASES = {
    "old": OLD, "old_shift": OLD, "old-shift": OLD, "oldclass": OLD,
    "老班": OLD, "前班": OLD, "旧日班": OLD,
    "new": NEW, "new_shift": NEW, "new-shift": NEW, "newclass": NEW,
    "新班": NEW, "后班": NEW, "新日班": NEW,
}
CATEGORY_ALIASES = {
    "pastry": PASTRY, "pastries": PASTRY, "cake": PASTRY, "cakes": PASTRY,
    "酥点": PASTRY, "糕点": PASTRY, "点心": PASTRY,
    "bread": BREAD, "loaf": BREAD, "loaves": BREAD, "面包": BREAD, "吐司": BREAD,
}

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")
MAX_BATCH_RECORDS = 5000

# 三套预置构成：老班实测构成、新班实测构成、中性的同一套对半构成。
PRESETS = {
    "old_mix": {
        "label": "老班构成（酥点九成）",
        "weights": {PASTRY: Fraction(9, 10), BREAD: Fraction(1, 10)},
    },
    "new_mix": {
        "label": "新班构成（面包九成）",
        "weights": {PASTRY: Fraction(1, 10), BREAD: Fraction(9, 10)},
    },
    "balanced": {
        "label": "同一套品类构成（酥点/面包各半）",
        "weights": {PASTRY: Fraction(1, 2), BREAD: Fraction(1, 2)},
    },
}
DEFAULT_PRESET = "balanced"

CANONICAL_BATCH_ID = "RETRO-CANONICAL-60K"
CANONICAL_SEED = 20261208
CANONICAL_VOLUME = 60_000


# ---------------------------------------------------------------------------
# 纯计算工具
# ---------------------------------------------------------------------------

def _rate_view(fraction):
    """Rate for JSON output: six decimals, None when denominator is zero."""
    if fraction is None:
        return None
    return round(float(fraction), 6)


def round_half_up(value):
    """Integer rounding of a Fraction with half away-from-zero semantics."""
    if value >= 0:
        return (value.numerator * 2 + value.denominator) // (2 * value.denominator)
    return -round_half_up(Fraction(-value.numerator, value.denominator))


def percentile(samples_ms, percent):
    """Nearest-rank percentile over already-measured millisecond samples."""
    if not samples_ms:
        raise BusinessError("No read samples to summarize")
    if not 0 < percent <= 100:
        raise BusinessError("percent must be between 1 and 100")
    ordered = sorted(samples_ms)
    rank = max(1, math.ceil(percent / 100 * len(ordered)))
    return round(ordered[rank - 1], 4)


def normalize_shift(value):
    if not isinstance(value, str):
        raise BusinessError("shift must be 'old'/'new' or 老班/新班")
    raw = value.strip()
    code = SHIFT_ALIASES.get(raw) or SHIFT_ALIASES.get(raw.lower())
    if code is None:
        raise BusinessError(f"Unknown shift: {value!r}")
    return code


def normalize_category(value):
    if not isinstance(value, str):
        raise BusinessError("category must be 'pastry'/'bread or 酥点/面包")
    raw = value.strip()
    code = CATEGORY_ALIASES.get(raw) or CATEGORY_ALIASES.get(raw.lower())
    if code is None:
        raise BusinessError(f"Unknown category: {value!r}")
    return code


def weights_from_mapping(mapping):
    """Validate a category->weight mapping and return exact Fractions."""
    if not isinstance(mapping, dict) or not mapping:
        raise BusinessError("composition weights must be a non-empty object")
    weights = {}
    for key, value in mapping.items():
        code = normalize_category(key)
        if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise BusinessError(f"Composition weight for {key} must be a finite number")
        weight = Fraction(str(value))
        if weight < 0 or weight > 1:
            raise BusinessError(f"Composition weight for {key} must be within 0..1")
        weights[code] = weight
    if sum(weights.values()) != 1:
        raise BusinessError("Composition weights must sum to exactly 1")
    return weights


def resolve_composition(spec):
    """Return (preset_code_or_None, label, weights Fraction dict)."""
    if spec is None:
        preset = PRESETS[DEFAULT_PRESET]
        return DEFAULT_PRESET, preset["label"], dict(preset["weights"])
    if isinstance(spec, str):
        key = spec.strip()
        preset = PRESETS.get(key)
        if preset is None:
            raise BusinessError(f"Unknown composition preset: {key}")
        return key, preset["label"], dict(preset["weights"])
    if isinstance(spec, dict):
        raw_weights = spec.get("weights", spec)
        weights = weights_from_mapping(raw_weights)
        label = str(spec.get("label") or "自定义品类构成")[:60]
        preset = spec.get("preset") if isinstance(spec.get("preset"), str) else None
        return preset, label, weights
    raise BusinessError("composition must be a preset name or a weight object")


def standardized_fraction(cells, weights):
    """Direct standardization: sum_c w_c * rate_{shift,c}."""
    total = Fraction(0, 1)
    for category, weight in weights.items():
        cell = cells.get(category) or {"n": 0, "on_time": 0}
        if cell["n"] == 0:
            if weight:
                raise BusinessError(
                    f"该班次缺少品类{CATEGORY_LABELS.get(category, category)}的曝光记录，"
                    "无法按所选构成标准化")
            continue
        total += weight * Fraction(cell["on_time"], cell["n"])
    return total


def stats_from_strata(rows):
    """Build {shift: {category: {n, on_time}}} from version strata rows."""
    stats = {shift: {cat: {"n": 0, "on_time": 0} for cat in CATEGORIES} for shift in SHIFTS}
    for row in rows:
        shift, category = row["shift"], row["category"]
        if shift in SHIFTS and category in CATEGORIES:
            stats[shift][category] = {"n": row["total"], "on_time": row["on_time"]}
    return stats


def paradox_analysis(stats):
    """Decompose the raw new-minus-old gap into mix and within-category effects."""
    observed_mix, category_rates = {}, {}
    raw_rates = {}
    for shift in SHIFTS:
        total_n = sum(cell["n"] for cell in stats[shift].values())
        total_on_time = sum(cell["on_time"] for cell in stats[shift].values())
        observed_mix[shift] = {
            cat: (Fraction(stats[shift][cat]["n"], total_n) if total_n else Fraction(0))
            for cat in CATEGORIES}
        category_rates[shift] = {
            cat: (Fraction(stats[shift][cat]["on_time"], stats[shift][cat]["n"])
                  if stats[shift][cat]["n"] else None)
            for cat in CATEGORIES}
        raw_rates[shift] = Fraction(total_on_time, total_n) if total_n else None

    pooled_rates = {}
    for cat in CATEGORIES:
        n = sum(stats[s][cat]["n"] for s in SHIFTS)
        k = sum(stats[s][cat]["on_time"] for s in SHIFTS)
        pooled_rates[cat] = Fraction(k, n) if n else None

    gap = (raw_rates[NEW] - raw_rates[OLD]
           if raw_rates[NEW] is not None and raw_rates[OLD] is not None else None)
    mix_effect = sum(
        (observed_mix[NEW][cat] - observed_mix[OLD][cat]) * pooled_rates[cat]
        for cat in CATEGORIES if pooled_rates[cat] is not None)
    within_effect = (gap - mix_effect) if gap is not None else None
    rate_delta = {}
    unchanged = True
    for cat in CATEGORIES:
        old_rate, new_rate = category_rates[OLD][cat], category_rates[NEW][cat]
        if old_rate is None or new_rate is None or old_rate != new_rate:
            unchanged = False
        rate_delta[cat] = _rate_view(new_rate - old_rate) if old_rate is not None and new_rate is not None else None

    return {
        "raw_rates": {s: _rate_view(raw_rates[s]) for s in SHIFTS},
        "raw_gap_new_minus_old": _rate_view(gap),
        "mix_effect": _rate_view(mix_effect),
        "within_category_rate_effect": _rate_view(within_effect),
        "category_rate_delta": rate_delta,
        "category_rates_unchanged": unchanged,
        "observed_mix": {s: {c: _rate_view(observed_mix[s][c]) for c in CATEGORIES} for s in SHIFTS},
        "pooled_category_rates": {c: _rate_view(pooled_rates[c]) for c in CATEGORIES},
    }


def _shift_view(shift, cells, weights):
    total_n = sum(cell["n"] for cell in cells.values())
    total_on_time = sum(cell["on_time"] for cell in cells.values())
    raw = Fraction(total_on_time, total_n) if total_n else None
    standardized = standardized_fraction(cells, weights)
    categories = {}
    for cat in CATEGORIES:
        cell = cells[cat]
        categories[cat] = {
            "label": CATEGORY_LABELS[cat],
            "exposures": cell["n"],
            "on_time": cell["on_time"],
            "rate": _rate_view(Fraction(cell["on_time"], cell["n"])) if cell["n"] else None,
        }
    return {
        "shift": shift,
        "label": SHIFT_LABELS[shift],
        "exposures": total_n,
        "on_time": total_on_time,
        "raw_rate": _rate_view(raw),
        "mix": {cat: _rate_view(Fraction(cells[cat]["n"], total_n)) if total_n else None
                for cat in CATEGORIES},
        "category_rates": categories,
        "standardized_rate": _rate_view(standardized),
    }, standardized


def build_report(stats, weights, *, label, preset, volume):
    """Assemble the two-version standardized comparison and retention plan."""
    old_view, old_std = _shift_view(OLD, stats[OLD], weights)
    new_view, new_std = _shift_view(NEW, stats[NEW], weights)
    difference = new_std - old_std

    composition_table = []
    for preset_key in ("old_mix", "new_mix", DEFAULT_PRESET):
        preset_def = PRESETS[preset_key]
        old_rate = standardized_fraction(stats[OLD], preset_def["weights"])
        new_rate = standardized_fraction(stats[NEW], preset_def["weights"])
        composition_table.append({
            "preset": preset_key,
            "label": preset_def["label"],
            "weights": {cat: float(weight) for cat, weight in preset_def["weights"].items()},
            "old_standardized_rate": _rate_view(old_rate),
            "new_standardized_rate": _rate_view(new_rate),
            "difference": _rate_view(new_rate - old_rate),
        })

    pastry_weight = weights.get(PASTRY, Fraction(0))
    pastry_demand = round_half_up(Fraction(volume) * pastry_weight)
    pastry_n = sum(stats[s][PASTRY]["n"] for s in SHIFTS)
    pastry_k = sum(stats[s][PASTRY]["on_time"] for s in SHIFTS)
    pastry_rate = Fraction(pastry_k, pastry_n) if pastry_n else None
    expected_on_time = (round(float(Fraction(pastry_demand) * pastry_rate), 6)
                        if pastry_rate is not None else None)

    return {
        "kind": "retro_composition_review",
        "composition": {
            "label": label,
            "preset": preset,
            "weights": {cat: float(weight) for cat, weight in weights.items()},
            "marked": False,
            "selection_id": None,
        },
        "versions": {OLD: old_view, NEW: new_view},
        "difference": {
            "new_minus_old": _rate_view(difference),
            "absolute": _rate_view(abs(difference)),
        },
        "paradox": paradox_analysis(stats),
        "composition_table": composition_table,
        "retention": {
            "volume": volume,
            "category": PASTRY,
            "category_label": CATEGORY_LABELS[PASTRY],
            "composition_weight": float(pastry_weight),
            "expected_exposures": pastry_demand,
            "category_on_time_rate": _rate_view(pastry_rate),
            "expected_on_time": expected_on_time,
            "retention_units": pastry_demand,
            "rule": "retention_units = round_half_up(volume * weights['pastry'])",
        },
    }


# ---------------------------------------------------------------------------
# 确定性的六万次曝光标准场景（精确复现 45% -> 85%）
# ---------------------------------------------------------------------------

def canonical_rows():
    """60,000 rows with exact stratum counts/rates.

    老班 30,000：酥点 27,000（到点 40% = 10,800）+ 面包 3,000（90% = 2,700）
                => 13,500 / 30,000 = 45%
    新班 30,000：酥点 3,000（40% = 1,200）+ 面包 27,000（90% = 24,300）
                => 25,500 / 30,000 = 85%
    两个班次的品类到点率完全一致，差异全部来自品类构成。
    """
    plan = (
        (OLD, PASTRY, 27_000, Fraction(2, 5)),
        (OLD, BREAD, 3_000, Fraction(9, 10)),
        (NEW, PASTRY, 3_000, Fraction(2, 5)),
        (NEW, BREAD, 27_000, Fraction(9, 10)),
    )
    rows = []
    counter = 0
    for shift, category, total, rate in plan:
        on_time_total = int(rate * total)
        flags = [1] * on_time_total + [0] * (total - on_time_total)
        random.Random(f"{CANONICAL_SEED}:{shift}:{category}").shuffle(flags)
        for on_time in flags:
            counter += 1
            rows.append((f"EX-{counter:06d}", shift, category, on_time))
    if counter != CANONICAL_VOLUME:
        raise BusinessError("Canonical scenario must contain exactly 60,000 exposures")
    return rows


# ---------------------------------------------------------------------------
# 批次补录（完整记录单元 + 重试去重）
# ---------------------------------------------------------------------------

def _validate_id(value, field):
    value = text(value, field, 80)
    if not ID_PATTERN.fullmatch(value):
        raise BusinessError(f"{field} must match {ID_PATTERN.pattern}")
    return value


def _strict_bool(value, field, default):
    if value is None:
        return default
    if type(value) is not bool:
        raise BusinessError(f"{field} must be boolean")
    return value


def parse_exposure(raw, index, batch_id, chunk):
    record = object_value(raw, "exposure record")
    shift = normalize_shift(record.get("shift"))
    category = normalize_category(record.get("category"))
    on_time = record.get("on_time")
    if type(on_time) is bool:
        on_time_code = int(on_time)
    elif type(on_time) is int and on_time in (0, 1):
        on_time_code = on_time
    else:
        raise BusinessError(f"records[{index}].on_time must be true/false or 0/1")

    exposure_id = record.get("id") or record.get("exposure_id")
    if exposure_id is None:
        exposure_id = f"{batch_id}:c{chunk}:{index:05d}"
    exposure_id = _validate_id(exposure_id, "exposure id")

    seq = record.get("seq", index + 1)
    if type(seq) is not int or not 1 <= seq <= 10**9:
        raise BusinessError(f"records[{index}].seq must be a positive integer")

    occurred_at = record.get("occurred_at")
    if occurred_at is not None:
        if not isinstance(occurred_at, str) or len(occurred_at) > 40 or any(
                ord(letter) < 32 for letter in occurred_at):
            raise BusinessError(f"records[{index}].occurred_at must be a short timestamp string")
        occurred_at = occurred_at.strip() or None

    return (exposure_id, seq, shift, category, on_time_code, occurred_at, dump(record))


def _identity_checksum(identity_rows):
    return digest(sorted([[exposure_id, shift, category, on_time]
                          for exposure_id, shift, category, on_time in identity_rows]))


def _batch_row(db, batch_id):
    return db.execute("SELECT * FROM retro_batches WHERE batch_id=?", (batch_id,)).fetchone()


def _batch_record_count(db, batch_id):
    return db.execute("SELECT COUNT(*) FROM retro_exposures WHERE batch_id=?",
                      (batch_id,)).fetchone()[0]


def _seal_batch(db, batch_row, declared_count):
    batch_id = batch_row["batch_id"]
    count = _batch_record_count(db, batch_id)
    expected = declared_count if declared_count is not None else batch_row["declared_count"]
    if expected is not None and count != expected:
        raise BusinessError(f"Batch {batch_id} is incomplete: {count}/{expected} records")
    rows = db.execute(
        "SELECT exposure_id,shift,category,on_time FROM retro_exposures "
        "WHERE batch_id=? ORDER BY exposure_id", (batch_id,)).fetchall()
    checksum = digest([[r["exposure_id"], r["shift"], r["category"], r["on_time"]] for r in rows])
    db.execute(
        "UPDATE retro_batches SET record_count=?, checksum=?, status='complete', "
        "declared_count=COALESCE(declared_count, ?), sealed_at=CURRENT_TIMESTAMP "
        "WHERE batch_id=?", (count, checksum, count if expected is None else expected, batch_id))
    return count, checksum


def backfill(db, actor, payload):
    """Atomically append one backfill batch.

    A call either seals a complete batch (default ``complete=true``) or stages an
    ``open`` chunk (``complete=false``) that publish ignores until sealed.
    Stable exposure ids plus INSERT OR IGNORE make retries idempotent even when
    the command-level key layer is bypassed.
    """
    payload = object_value(payload)
    batch_id = payload.get("batch_id") or f"batch-{uuid4().hex[:16]}"
    batch_id = _validate_id(batch_id, "batch_id")
    records = payload.get("records")
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_BATCH_RECORDS:
        raise BusinessError(f"Supply between 1 and {MAX_BATCH_RECORDS} exposure records")
    chunk = integer(payload.get("chunk", 0), "chunk", 0, 10**6)
    seal_requested = _strict_bool(payload.get("seal", payload.get("complete", True)),
                                  "complete/seal", True)
    declared = payload.get("declared_count")
    if declared is not None:
        declared = integer(declared, "declared_count", 1, 10**9)
    note = str(payload.get("note") or "")[:200]

    parsed = [parse_exposure(record, index, batch_id, chunk)
              for index, record in enumerate(records)]
    content_checksum = _identity_checksum(
        [(item[0], item[2], item[3], item[4]) for item in parsed])

    existing = _batch_row(db, batch_id)
    if existing is not None and existing["status"] == "complete":
        if existing["checksum"] == content_checksum:
            return {
                "batch_id": batch_id, "status": "complete", "sealed": True,
                "inserted": 0, "duplicates": len(parsed),
                "record_count": existing["record_count"],
                "declared_count": existing["declared_count"],
                "checksum": existing["checksum"], "replayed": True,
            }
        raise Conflict("Batch id was already sealed with different content",
                       details={"batch_id": batch_id})

    if existing is None:
        if seal_requested and declared is not None and declared != len(parsed):
            raise BusinessError("declared_count must equal the record count of a complete batch")
        db.execute(
            "INSERT INTO retro_batches(batch_id,actor,declared_count,record_count,checksum,status,note) "
            "VALUES (?,?,?,?,?, 'open',?)",
            (batch_id, actor, declared, 0, None, note))
    elif existing["status"] == "complete":  # pragma: no cover - guarded above
        raise Conflict("Batch is already complete", details={"batch_id": batch_id})

    inserted = duplicates = 0
    for exposure_id, seq, shift, category, on_time, occurred_at, raw in parsed:
        cursor = db.execute(
            "INSERT OR IGNORE INTO retro_exposures"
            "(exposure_id,batch_id,seq,shift,category,on_time,occurred_at,raw) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (exposure_id, batch_id, seq, shift, category, on_time, occurred_at, raw))
        if cursor.rowcount == 1:
            inserted += 1
        else:
            duplicates += 1

    record_count = _batch_record_count(db, batch_id)
    if seal_requested:
        sealed_count, checksum = _seal_batch(db, _batch_row(db, batch_id), declared)
        status = "complete"
    else:
        checksum = None
        db.execute("UPDATE retro_batches SET record_count=? WHERE batch_id=?",
                   (record_count, batch_id))
        sealed_count = record_count
        status = "open"

    return {
        "batch_id": batch_id, "status": status, "sealed": seal_requested,
        "inserted": inserted, "duplicates": duplicates,
        "record_count": sealed_count,
        "declared_count": declared if declared is not None else (
            existing["declared_count"] if existing is not None else sealed_count),
        "checksum": checksum, "replayed": False,
    }


def seal_batch(db, actor, payload):
    """Seal an open chunked batch once its declared record count is present."""
    payload = object_value(payload)
    batch_id = _validate_id(payload.get("batch_id"), "batch_id")
    declared = payload.get("declared_count")
    if declared is not None:
        declared = integer(declared, "declared_count", 1, 10**9)
    row = _batch_row(db, batch_id)
    if row is None:
        raise Missing("Backfill batch does not exist")
    if row["status"] == "complete":
        return {"batch_id": batch_id, "status": "complete", "sealed": True,
                "record_count": row["record_count"], "checksum": row["checksum"],
                "replayed": True}
    count, checksum = _seal_batch(db, row, declared)
    return {"batch_id": batch_id, "status": "complete", "sealed": True,
            "inserted": 0, "duplicates": 0, "record_count": count,
            "declared_count": declared if declared is not None else row["declared_count"] or count,
            "checksum": checksum, "replayed": False}


# ---------------------------------------------------------------------------
# 发布版本（只含完整批次的不可变快照 + CAS + live 指针）
# ---------------------------------------------------------------------------

def _complete_batches(db):
    return db.execute(
        "SELECT * FROM retro_batches WHERE status='complete' ORDER BY batch_id").fetchall()


def _verify_complete_batch(db, batch):
    actual = _batch_record_count(db, batch["batch_id"])
    if actual != batch["record_count"]:
        raise Conflict("Published batch record count diverged from its manifest",
                       details={"batch_id": batch["batch_id"], "manifest": batch["record_count"],
                                "actual": actual})
    rows = db.execute(
        "SELECT exposure_id,shift,category,on_time FROM retro_exposures "
        "WHERE batch_id=? ORDER BY exposure_id", (batch["batch_id"],)).fetchall()
    checksum = digest([[r["exposure_id"], r["shift"], r["category"], r["on_time"]] for r in rows])
    if checksum != batch["checksum"]:
        raise Conflict("Published batch checksum detects storage divergence",
                       details={"batch_id": batch["batch_id"]})


def _aggregate_strata(db):
    return [dict(row) for row in db.execute(
        "SELECT e.shift AS shift, e.category AS category, COUNT(*) AS total, "
        "COALESCE(SUM(e.on_time), 0) AS on_time "
        "FROM retro_exposures e JOIN retro_batches b ON b.batch_id = e.batch_id "
        "WHERE b.status='complete' GROUP BY e.shift, e.category "
        "ORDER BY e.shift, e.category")]


def build_version_summary(strata, batches):
    stats = stats_from_strata(strata)
    shifts = {}
    for shift in SHIFTS:
        cells = stats[shift]
        total_n = sum(cell["n"] for cell in cells.values())
        total_k = sum(cell["on_time"] for cell in cells.values())
        shifts[shift] = {
            "label": SHIFT_LABELS[shift],
            "exposures": total_n,
            "on_time": total_k,
            "raw_rate": _rate_view(Fraction(total_k, total_n)) if total_n else None,
            "categories": {
                cat: {"label": CATEGORY_LABELS[cat],
                      "exposures": cells[cat]["n"], "on_time": cells[cat]["on_time"],
                      "rate": _rate_view(Fraction(cells[cat]["on_time"], cells[cat]["n"]))
                      if cells[cat]["n"] else None}
                for cat in CATEGORIES},
        }
    return {"record_count": sum(row["total"] for row in strata),
            "complete_batches": len(batches), "shifts": shifts,
            "paradox": paradox_analysis(stats)}


def get_version(db, version):
    version = integer(version, "version", 1)
    row = db.execute("SELECT * FROM retro_versions WHERE version=?", (version,)).fetchone()
    if row is None:
        raise Missing("Retro version does not exist")
    strata = [dict(r) for r in db.execute(
        "SELECT version,shift,category,total,on_time FROM retro_version_strata "
        "WHERE version=? ORDER BY shift,category", (version,))]
    result = dict(row)
    result["summary"] = load(row["summary"])
    result["strata"] = strata
    return result


def current_version(db):
    row = db.execute(
        "SELECT retro_versions.* FROM retro_versions JOIN retro_live "
        "USING(version)").fetchone()
    return get_version(db, row["version"]) if row else None


def publish_version(db, actor, payload):
    """CAS publish a new immutable retro result version.

    The CAS check, snapshot verification, version insert, strata insert and
    live-pointer switch all happen in the caller's single write transaction;
    any failure rolls the whole publication back and leaves the old live
    version (and its readable result) untouched.
    """
    payload = object_value(payload)
    live_row = db.execute("SELECT version FROM retro_live WHERE singleton=1").fetchone()
    current = live_row["version"] if live_row else 0
    if payload.get("expected_version") is not None:
        expected = integer(payload["expected_version"], "expected_version", 0)
    else:
        expected = current
    if expected != current:
        raise Conflict("Retro publication changed",
                       details={"expected_version": expected, "current_version": current})

    reason = text(payload.get("reason", "publish"), "reason", 120)
    batches = _complete_batches(db)
    if not batches:
        raise BusinessError("No complete exposure batch is available to publish")
    for batch in batches:
        _verify_complete_batch(db, batch)

    strata = _aggregate_strata(db)
    if not strata:
        raise BusinessError("Complete batches contain no usable exposure rows")
    checksum = digest({
        "strata": sorted((row["shift"], row["category"], row["total"], row["on_time"])
                         for row in strata),
        "batches": [(batch["batch_id"], batch["record_count"], batch["checksum"])
                    for batch in batches],
    })

    previous = db.execute("SELECT * FROM retro_versions WHERE version=?", (current,)).fetchone() if current else None
    if previous is not None and previous["checksum"] == checksum and reason == "publish":
        result = get_version(db, current)
        result["noop"] = True
        return result

    summary = build_version_summary(strata, batches)
    version = db.execute(
        "INSERT INTO retro_versions(parent,record_count,complete_batches,checksum,summary,reason,actor) "
        "VALUES (?,?,?,?,?,?,?)",
        (current or None, summary["record_count"], len(batches), checksum, dump(summary),
         reason, actor)).lastrowid
    db.executemany(
        "INSERT INTO retro_version_strata(version,shift,category,total,on_time) VALUES (?,?,?,?,?)",
        [(version, row["shift"], row["category"], row["total"], row["on_time"]) for row in strata])
    db.execute(
        "INSERT INTO retro_live(singleton,version) VALUES (1,?) "
        "ON CONFLICT(singleton) DO UPDATE SET version=excluded.version", (version,))
    return get_version(db, version)


# ---------------------------------------------------------------------------
# 同一套品类构成：标准化比较、选择标记与酥点留货量
# ---------------------------------------------------------------------------

def current_selection(db):
    row = db.execute(
        "SELECT * FROM retro_compositions WHERE marked=1 ORDER BY created DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return {
        "selection_id": row["selection_id"],
        "label": row["label"],
        "preset": row["preset"],
        "weights": load(row["weights"]),
        "volume": row["volume"],
        "version": row["version"],
        "actor": row["actor"],
        "created": row["created"],
        "report": load(row["report"]),
    }


def analyze(db, payload):
    """Compute the two-shift standardized comparison for one common composition."""
    payload = object_value(payload)
    if payload.get("version") is not None:
        version_no = integer(payload["version"], "version", 1)
        version_row = get_version(db, version_no)
        marked = None
    else:
        version_row = current_version(db)
        if version_row is None:
            raise Missing("Publish an exposure version before reviewing composition")
        marked = current_selection(db)

    stats = stats_from_strata(version_row["strata"])

    spec = payload.get("composition")
    if spec is None and marked is not None:
        preset, label, weights = marked["preset"], marked["label"], weights_from_mapping(marked["weights"])
        using_marked = True
    else:
        preset, label, weights = resolve_composition(spec)
        using_marked = False

    volume = payload.get("volume")
    if volume is None:
        volume = version_row["record_count"]
    else:
        volume = integer(volume, "volume", 1, 10**9)

    report = build_report(stats, weights, label=label, preset=preset, volume=volume)
    report["version"] = version_row["version"]
    report["version_checksum"] = version_row["checksum"]
    report["composition"]["marked"] = using_marked
    if using_marked:
        report["composition"]["selection_id"] = marked["selection_id"]
    return report


def choose_composition(db, actor, payload):
    """Mark the chosen common composition and persist the decision result."""
    payload = object_value(payload)
    report = analyze(db, payload)
    selection_id = payload.get("selection_id") or f"sel-{uuid4().hex[:12]}"
    selection_id = _validate_id(selection_id, "selection_id")

    existing = db.execute("SELECT selection_id FROM retro_compositions WHERE selection_id=?",
                          (selection_id,)).fetchone()
    if existing is not None:
        saved = current_selection(db)
        if saved is not None and saved["selection_id"] == selection_id:
            return {"selection_id": selection_id, "label": saved["label"],
                    "preset": saved["preset"], "marked": True,
                    "version": saved["version"], "replayed": True, "report": saved["report"]}
        raise Conflict("Selection id already used", details={"selection_id": selection_id})

    report["composition"]["marked"] = True
    report["composition"]["selection_id"] = selection_id
    weights_view = report["composition"]["weights"]
    db.execute("UPDATE retro_compositions SET marked=0 WHERE marked=1")
    db.execute(
        "INSERT INTO retro_compositions(selection_id,label,preset,weights,volume,version,report,marked,actor) "
        "VALUES (?,?,?,?,?,?,?,1,?)",
        (selection_id, report["composition"]["label"], report["composition"]["preset"],
         dump(weights_view), report["retention"]["volume"], report["version"],
         dump(report), actor))
    return {"selection_id": selection_id, "label": report["composition"]["label"],
            "preset": report["composition"]["preset"], "marked": True,
            "version": report["version"], "replayed": False, "report": report}


# ---------------------------------------------------------------------------
# 标准场景一键播种（幂等）
# ---------------------------------------------------------------------------

def seed_canonical(db, actor="retro-seed", composition=DEFAULT_PRESET, volume=CANONICAL_VOLUME):
    existing_batch = _batch_row(db, CANONICAL_BATCH_ID)
    if existing_batch is not None:
        return {"created": False, "batch_id": CANONICAL_BATCH_ID,
                "record_count": existing_batch["record_count"],
                "version": current_version(db), "selection": current_selection(db)}

    rows = canonical_rows()
    checksum = _identity_checksum([(rid, shift, category, on_time)
                                   for rid, shift, category, on_time in rows])
    db.execute(
        "INSERT INTO retro_batches(batch_id,actor,declared_count,record_count,checksum,status,note) "
        "VALUES (?,?,?,?,?, 'complete', ?)",
        (CANONICAL_BATCH_ID, actor, len(rows), len(rows), checksum,
         "Canonical 60k exposure retrospective: old 45% -> new 85%"))
    params = [
        (rid, CANONICAL_BATCH_ID, index, shift, category, on_time, None,
         dump({"id": rid, "shift": shift, "category": category, "on_time": bool(on_time)}))
        for index, (rid, shift, category, on_time) in enumerate(rows, start=1)
    ]
    db.executemany(
        "INSERT INTO retro_exposures"
        "(exposure_id,batch_id,seq,shift,category,on_time,occurred_at,raw) "
        "VALUES (?,?,?,?,?,?,?,?)", params)

    version = publish_version(db, actor, {"reason": "canonical-60k"})
    selection = choose_composition(
        db, actor,
        {"composition": composition, "volume": volume,
         "selection_id": f"sel-canonical-{composition}" if isinstance(composition, str) else None})
    return {"created": True, "batch_id": CANONICAL_BATCH_ID,
            "record_count": len(rows), "version": version, "selection": selection}
