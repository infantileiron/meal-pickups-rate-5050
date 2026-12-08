from app import deltas, feedback, inventory, journal, observability, policies, release_checks, releases, retro
from app.access import Actor
from app.db import Store
from app.domain.contracts import COMMANDS, DEMOS, OTHER_POLICY, POLICY, PROFILE, RECORDS
from app.errors import BusinessError
from app.jsoncodec import integer, object_value
import platform
import resource
import time
from app.mutations import operate
from app.search import live_search


def _compact_retro_result(result):
    """Keep audit journal details small and JSON-safe for retro commands."""
    if not isinstance(result, dict):
        return {"result": result}
    compact = {key: result[key] for key in (
        "batch_id", "status", "sealed", "inserted", "duplicates", "record_count",
        "declared_count", "replayed", "version", "parent", "complete_batches",
        "reason", "selection_id", "label", "marked", "preset", "noop")
        if key in result}
    report = result.get("report")
    if isinstance(report, dict):
        compact["report"] = {
            "version": report.get("version"),
            "composition": report.get("composition"),
            "difference": report.get("difference"),
            "retention": report.get("retention"),
            "versions": {
                shift: {"raw_rate": view.get("raw_rate"),
                        "standardized_rate": view.get("standardized_rate")}
                for shift, view in report.get("versions", {}).items()},
        }
    if isinstance(result.get("summary"), dict):
        compact["summary"] = result["summary"]
    return compact


class CatalogService:
    def __init__(self, database):
        self.store = Store(database)
        self.store.initialize()

    def seed(self):
        with self.store.transaction(write=True) as db:
            current = releases.active(db)
            if current is not None:
                return {"created": False, **current}
            inventory.ingest(db, [{"id": row["id"], "sequence": 1, "record": row} for row in RECORDS])
            revision = policies.stage(db, POLICY, "seed")["revision"]
            alternate = policies.stage(db, OTHER_POLICY, "seed")["revision"]
            release = releases.publish(db, revision, 0, "seed", "seed")
            journal.append(db, "seed", "seed", release["generation"], {"alternate_revision": alternate})
            return {"created": True, **release}

    def profile(self):
        return {**PROFILE, "operations": COMMANDS, "sample_queries": [item[0] for item in DEMOS]}

    def status(self):
        mode = self.store.check()
        with self.store.transaction() as db:
            release = releases.active(db)
        return {"status": "ok", "python": platform.python_version(), "journal_mode": mode, "generation": release["generation"] if release else 0}

    def info(self, actor):
        actor.require("preview")
        with self.store.transaction() as db:
            return {"current": releases.active(db), "policies": policies.inventory(db),
                    "releases": releases.all_releases(db), "input_high_water": inventory.change_number(db)}

    def search(self, actor, query, observe=False):
        actor.require("search")
        if type(observe) is not bool:
            raise BusinessError("observe must be boolean")
        with self.store.transaction(write=observe) as db:
            result = live_search(db, query, actor)
            if observe:
                result["impression_id"] = feedback.expose(db, actor.name, result["generation"], result)
            return result

    def preview(self, actor, payload):
        actor.require("preview")
        with self.store.transaction() as db:
            return release_checks.preview(db, actor, payload)

    def deltas(self, actor, after=0, ceiling=None, limit=25):
        actor.require("preview")
        with self.store.transaction() as db:
            return deltas.changes_page(db, after, ceiling, limit)

    def events(self, actor, after=0):
        actor.require("audit")
        with self.store.transaction() as db:
            return journal.recent(db, after)

    def measurements(self, actor, generation):
        actor.require("audit")
        with self.store.transaction() as db:
            return observability.measurements(db, generation)

    def add_feedback(self, actor, payload):
        actor.require("feedback")
        with self.store.transaction(write=True) as db:
            return feedback.record(db, actor.name, payload)

    # -- 复盘：班次品类构成标准化、补录、发布与留货决策 -------------------

    def retro_seed(self, actor=None, composition=retro.DEFAULT_PRESET, volume=retro.CANONICAL_VOLUME):
        name = actor.name if actor is not None else "retro-seed"
        with self.store.transaction(write=True) as db:
            result = retro.seed_canonical(db, name, composition, volume)
            journal.append(db, name, "retro_seed",
                           result["version"]["version"] if result.get("version") else None,
                           {"created": result["created"], "record_count": result["record_count"],
                            "composition": composition})
            return result

    def retro_current(self, actor):
        actor.require("search")
        with self.store.transaction() as db:
            return {"version": retro.current_version(db),
                    "selection": retro.current_selection(db)}

    def retro_analyze(self, actor, payload):
        actor.require("search")
        payload = object_value(payload)
        with self.store.transaction() as db:
            return retro.analyze(db, payload)

    def retro_bench(self, actor, iterations=200):
        """Measure the standardized read path and process peak memory."""
        actor.require("search")
        iterations = integer(iterations, "iterations", 1, 2000)
        probe = {"composition": retro.DEFAULT_PRESET}
        for _ in range(5):  # warm caches and connection-free path
            with self.store.transaction() as db:
                retro.analyze(db, probe)
        samples = []
        for _ in range(iterations):
            started = time.perf_counter()
            with self.store.transaction() as db:
                retro.analyze(db, probe)
            samples.append((time.perf_counter() - started) * 1000.0)
        peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        p95 = retro.percentile(samples, 95)
        return {
            "records": self._retro_record_count(),
            "iterations": iterations,
            "p50_ms": retro.percentile(samples, 50),
            "p95_ms": p95,
            "p99_ms": retro.percentile(samples, 99),
            "max_ms": round(max(samples), 4),
            "peak_rss_mb": round(peak_rss_mb, 2),
            "limits": {"p95_ms": 300, "peak_rss_mb": 256},
            "pass": p95 <= 300 and peak_rss_mb <= 256,
        }

    def _retro_record_count(self):
        with self.store.transaction() as db:
            return db.execute(
                "SELECT COUNT(*) FROM retro_exposures").fetchone()[0]

    def _retro_command(self, actor, action, payload, key, permission, apply):
        actor.require(permission)
        payload = object_value(payload)
        with self.store.transaction(write=True) as db:
            def operation():
                result = apply(db, payload)
                current = retro.current_version(db)
                journal.append(db, actor.name, action,
                               current["version"] if current else None,
                               {"summary": _compact_retro_result(result)})
                return result
            return journal.once(db, actor.name, key, action, payload, operation)

    def retro_backfill(self, actor, payload, key):
        return self._retro_command(actor, "retro_backfill", payload, key, "edit",
                                   lambda db, body: retro.backfill(db, actor.name, body))

    def retro_seal(self, actor, payload, key):
        return self._retro_command(actor, "retro_seal", payload, key, "edit",
                                  lambda db, body: retro.seal_batch(db, actor.name, body))

    def retro_select(self, actor, payload, key):
        return self._retro_command(actor, "retro_select", payload, key, "edit",
                                   lambda db, body: retro.choose_composition(db, actor.name, body))

    def retro_publish(self, actor, payload, key):
        return self._retro_command(actor, "retro_publish", payload, key, "publish",
                                  lambda db, body: retro.publish_version(db, actor.name, body))

    def edit(self, actor, action, body, key):
        actor.require("publish" if action in {"publish", "rollback", "retro_publish"} else
                      "workflow" if action == "operate" else "edit")
        body = object_value(body)
        with self.store.transaction(write=True) as db:
            def apply():
                if action == "ingest":
                    output = inventory.ingest(db, body.get("events"))
                elif action == "stage":
                    output = policies.stage(db, body.get("policy"), actor.name)
                elif action == "publish":
                    output = release_checks.publish(db, actor, body)
                elif action == "rollback":
                    current = releases.require_generation(db, body.get("expected_generation"))
                    if current is None:
                        raise BusinessError("No publication to roll back")
                    output = releases.publish(db, current["revision"], current["generation"], actor.name,
                                              "rollback", integer(body.get("target_generation"), "target_generation", 1))
                elif action == "operate":
                    output = operate(db, actor, body.get("command"), body.get("payload", {}),
                                     body.get("expected_generation"))
                elif action == "retro_backfill":
                    output = retro.backfill(db, actor.name, body)
                elif action == "retro_seal":
                    output = retro.seal_batch(db, actor.name, body)
                elif action == "retro_select":
                    output = retro.choose_composition(db, actor.name, body)
                elif action == "retro_publish":
                    output = retro.publish_version(db, actor.name, body)
                else:
                    raise BusinessError("Unknown change operation")
                current = releases.active(db)
                journal.append(db, actor.name, action, current["generation"] if current else None,
                               {"result": {name: item for name, item in output.items() if name != "response"}})
                return output
            return journal.once(db, actor.name, key, action, body, apply)

    def demo(self):
        self.seed()
        actor = Actor("demo-viewer", "viewer")
        examples = []
        for query, expected in DEMOS:
            result = self.search(actor, query)
            actual = result["items"][0]["id"] if result["items"] else None
            examples.append({"query": query, "expected": expected, "actual": actual,
                             "pass": actual == expected, "generation": result["generation"]})
        return {"project": PROFILE["title"], "examples": examples,
                "passed": sum(example["pass"] for example in examples)}
