#!/usr/bin/env python3
"""Shunt Lab A/B harness.

Answers one question the original shunt benchmarks leave open: when large
reads are delegated to a cheaper worker model, do the answers stay correct?

For every task in tasks.json it runs:
  baseline      the main model sees the full files (line-numbered, the way
                Claude Code's Read tool shows them) and answers directly
  shunt@T       files over T lines go through the real plugin scripts
                (plugin/scripts/bulk-read or code-write) to the worker model;
                the main model sees only the worker's answer plus any files
                under T lines

and records real token usage from the API, cost, latency and a deterministic
grade (regex checks for Q&A tasks, pytest for code-write tasks).

Standard library only. Usage:
  python3 lab/shunt_ab.py --target-dir /path/to/requests
  python3 lab/shunt_ab.py --target-dir ... --thresholds 150,350,800 --reps 3
  python3 lab/shunt_ab.py --target-dir ... --dry-run     # no API key, mock server
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
REPO_DIR = LAB_DIR.parent
PLUGIN_DIR = REPO_DIR / "plugin"
DEFAULT_API_URL = "https://api.anthropic.com/v1/messages"

MAIN_SYSTEM = (
    "You are a coding agent answering a question about a codebase. "
    "Answer precisely and concisely. Use exact identifiers, values and line numbers."
)
MAIN_SYSTEM_CODE = (
    "You are a coding agent. Output only the requested Python file contents. "
    "No explanations and no markdown fences."
)


# ── API ──────────────────────────────────────────────────────────────────────

def call_api(api_url: str, api_key: str, model: str, system: str, user: str,
             max_tokens: int = 4000, retries: int = 5) -> dict:
    body = json.dumps({
        "model": model, "max_tokens": max_tokens, "temperature": 0,
        "system": system, "messages": [{"role": "user", "content": user}],
    }).encode()
    req_headers = {
        "x-api-key": api_key, "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    delay = 2.0
    for attempt in range(retries + 1):
        started = time.time()
        try:
            req = urllib.request.Request(api_url, data=body, headers=req_headers)
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.load(resp)
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            usage = data.get("usage", {})
            return {
                "text": text,
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "seconds": round(time.time() - started, 2),
            }
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 529) and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(f"API error {e.code}: {e.read()[:300]!r}") from e


# ── Pricing ──────────────────────────────────────────────────────────────────

def cost_usd(pricing: dict, model: str, in_tok: int, out_tok: int) -> float | None:
    p = pricing["models"].get(model)
    if not p:
        return None
    lc = p.get("long_context")
    if lc and in_tok > lc["threshold_tokens"]:
        p = lc
    return (in_tok * p["input"] + out_tok * p["output"]) / 1_000_000


# ── Prompt building ──────────────────────────────────────────────────────────

def line_count(path: Path) -> int:
    with path.open("rb") as f:
        return sum(1 for _ in f)


def numbered(path: Path, label: str) -> str:
    """Render a file the way Claude Code's Read tool does: right-aligned line numbers + tab."""
    lines = path.read_text(encoding="utf-8").splitlines()
    body = "\n".join(f"{i:>6}\t{line}" for i, line in enumerate(lines, 1))
    return f'<file path="{label}">\n{body}\n</file>\n'


def strip_fences(text: str) -> str:
    return "\n".join(l for l in text.splitlines() if not l.startswith("```")).strip() + "\n"


# ── Grading ──────────────────────────────────────────────────────────────────

def grade_qa(task: dict, answer: str) -> dict:
    results = []
    for alternatives in task["checks"]:
        results.append(any(re.search(alt, answer, re.IGNORECASE) for alt in alternatives))
    passed = sum(results)
    return {"score": passed / len(results), "passed": all(results), "checks": results}


def grade_code(task: dict, code: str, src_dir: Path) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        test_file = Path(tmp) / f"test_{task['id'].lower()}.py"
        test_file.write_text(code, encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(src_dir), PYTHONDONTWRITEBYTECODE="1")
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=no", "-p", "no:cacheprovider",
                 "--rootdir", tmp, str(test_file)],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=180,
            )
            out = proc.stdout + proc.stderr
        except subprocess.TimeoutExpired:
            out = "timeout"
    counts = {k: 0 for k in ("passed", "failed", "error", "errors")}
    for n, kind in re.findall(r"(\d+) (passed|failed|errors?)", out):
        counts[kind] += int(n)
    errors = counts["error"] + counts["errors"]
    ran = counts["passed"] + counts["failed"] + errors
    score = counts["passed"] / ran if ran else 0.0
    return {
        "score": round(score, 3),
        "passed": ran >= task["min_tests"] and counts["failed"] == 0 and errors == 0,
        "tests_passed": counts["passed"], "tests_failed": counts["failed"], "tests_errored": errors,
        "pytest_tail": out.strip().splitlines()[-1][:200] if out.strip() else "",
    }


# ── Arms ─────────────────────────────────────────────────────────────────────

class Runner:
    def __init__(self, args, pricing: dict, src_dir: Path):
        self.args = args
        self.pricing = pricing
        self.src = src_dir

    def _paths(self, task):
        return [(p, self.src / p) for p in task["paths"]]

    def _main(self, system, user, max_tokens=4000):
        return call_api(self.args.api_url, self.args.api_key, self.args.main_model, system, user, max_tokens)

    def _plugin_env(self, usage_log: Path) -> dict:
        return dict(
            os.environ,
            ANTHROPIC_API_KEY=self.args.api_key,
            SHUNT_API_URL=self.args.api_url,
            SHUNT_MODEL=self.args.worker_model,
            SHUNT_USAGE_LOG=str(usage_log),
        )

    def _worker_usage(self, usage_log: Path) -> tuple[int, int]:
        if not usage_log.exists():
            return 0, 0
        rows = [json.loads(l) for l in usage_log.read_text().splitlines() if l.strip()]
        return sum(r["input_tokens"] for r in rows), sum(r["output_tokens"] for r in rows)

    def baseline(self, task) -> dict:
        files = "".join(numbered(full, label) for label, full in self._paths(task))
        if task["category"] == "code-write":
            r = self._main(MAIN_SYSTEM_CODE, f"{files}\nTask: {task['spec']}", max_tokens=8000)
            grade = grade_code(task, strip_fences(r["text"]), self.src)
        else:
            r = self._main(MAIN_SYSTEM, f"{files}\nQuestion: {task['question']}")
            grade = grade_qa(task, r["text"])
        return self._record(task, "baseline", None, r, 0, 0, [], grade)

    def shunt(self, task, threshold: int) -> dict:
        delegated = [(l, f) for l, f in self._paths(task) if line_count(f) > threshold]
        direct = [(l, f) for l, f in self._paths(task) if line_count(f) <= threshold]
        if not delegated:
            # Nothing crosses the threshold: the hook allows the read, same as baseline.
            rec = self.baseline(task)
            rec.update(arm=f"shunt@{threshold}", threshold=threshold, delegated=[])
            return rec

        with tempfile.TemporaryDirectory() as tmp:
            usage_log = Path(tmp) / "usage.jsonl"
            env = self._plugin_env(usage_log)
            started = time.time()

            if task["category"] == "code-write":
                target = Path(tmp) / "out.py"
                proc = subprocess.run(
                    [str(PLUGIN_DIR / "scripts" / "code-write"), "--spec", task["spec"],
                     "--reference", str(delegated[0][1]), "--target", str(target)],
                    env=env, capture_output=True, text=True, timeout=600,
                )
                code = target.read_text() if target.exists() else ""
                w_in, w_out = self._worker_usage(usage_log)
                # In a real session Claude writes a short spec and the code lands on
                # disk; its own context cost is the spec plus the confirmation line.
                r = {"text": code, "input_tokens": 0, "output_tokens": 0,
                     "seconds": round(time.time() - started, 2)}
                grade = grade_code(task, code, self.src) if proc.returncode == 0 else {
                    "score": 0.0, "passed": False, "error": proc.stderr.strip()[-300:]}
                return self._record(task, f"shunt@{threshold}", threshold, r, w_in, w_out,
                                    [l for l, _ in delegated], grade)

            proc = subprocess.run(
                [str(PLUGIN_DIR / "scripts" / "bulk-read"), "--question", task["question"],
                 "--paths", *[str(f) for _, f in delegated]],
                env=env, capture_output=True, text=True, timeout=600,
            )
            worker_answer = proc.stdout.strip() if proc.returncode == 0 else f"[bulk-read failed: {proc.stderr.strip()[-300:]}]"
            # bulk-read sends absolute paths; show the main model the repo-relative labels.
            for label, full in delegated:
                worker_answer = worker_answer.replace(str(full), label)
            w_in, w_out = self._worker_usage(usage_log)

            parts = "".join(numbered(f, l) for l, f in direct)
            parts += (f'<bulk_read_result files="{", ".join(l for l, _ in delegated)}">\n'
                      f"{worker_answer}\n</bulk_read_result>\n")
            r = self._main(MAIN_SYSTEM, f"{parts}\nQuestion: {task['question']}")
            r["seconds"] = round(time.time() - started, 2)
            grade = grade_qa(task, r["text"])
            rec = self._record(task, f"shunt@{threshold}", threshold, r, w_in, w_out,
                               [l for l, _ in delegated], grade)
            rec["worker_answer"] = worker_answer
            return rec

    def _record(self, task, arm, threshold, r, w_in, w_out, delegated, grade) -> dict:
        main_cost = cost_usd(self.pricing, self.args.main_model, r["input_tokens"], r["output_tokens"])
        worker_cost = cost_usd(self.pricing, self.args.worker_model, w_in, w_out) if w_in else 0.0
        total = None if main_cost is None or worker_cost is None else round(main_cost + worker_cost, 6)
        return {
            "task": task["id"], "category": task["category"], "arm": arm, "threshold": threshold,
            "delegated": delegated,
            "main_input_tokens": r["input_tokens"], "main_output_tokens": r["output_tokens"],
            "worker_input_tokens": w_in, "worker_output_tokens": w_out,
            "cost_usd": total, "seconds": r["seconds"],
            "score": grade["score"], "passed": grade["passed"], "grade": grade,
            "answer": r["text"][:4000],
        }


# ── Summary ──────────────────────────────────────────────────────────────────

def summarize(records: list[dict], args) -> dict:
    arms = sorted({r["arm"] for r in records}, key=lambda a: (a != "baseline", int(a.split("@")[1]) if "@" in a else 0))
    by_arm = {a: [r for r in records if r["arm"] == a] for a in arms}
    base = by_arm.get("baseline", [])
    base_ctx = sum(r["main_input_tokens"] for r in base) or 1
    base_cost = sum(r["cost_usd"] or 0 for r in base) or None

    def pass_map(rows):
        out = {}
        for r in rows:
            out.setdefault(r["task"], []).append(r["passed"])
        return {k: sum(v) / len(v) for k, v in out.items()}

    base_pass = pass_map(base)
    summary = {"run": vars_public(args), "arms": {}}
    for a, rows in by_arm.items():
        ctx = sum(r["main_input_tokens"] for r in rows)
        cost = sum(r["cost_usd"] or 0 for r in rows)
        cats = {}
        for r in rows:
            cats.setdefault(r["category"], []).append(r["passed"])
        pm = pass_map(rows)
        regressions = sorted(t for t, p in pm.items() if base_pass.get(t, 0) > p)
        improvements = sorted(t for t, p in pm.items() if base_pass.get(t, 1) < p)
        summary["arms"][a] = {
            "runs": len(rows),
            "pass_rate": round(sum(r["passed"] for r in rows) / len(rows), 3),
            "mean_score": round(statistics.mean(r["score"] for r in rows), 3),
            "pass_rate_by_category": {c: round(sum(v) / len(v), 3) for c, v in sorted(cats.items())},
            "main_context_tokens": ctx,
            "main_context_savings_pct": round(100 * (1 - ctx / base_ctx), 1) if a != "baseline" else 0.0,
            "worker_tokens": sum(r["worker_input_tokens"] + r["worker_output_tokens"] for r in rows),
            "total_cost_usd": round(cost, 4),
            "cost_savings_pct": round(100 * (1 - cost / base_cost), 1) if base_cost and a != "baseline" else 0.0,
            "median_seconds": statistics.median(r["seconds"] for r in rows),
            "regressions_vs_baseline": regressions,
            "improvements_vs_baseline": improvements,
        }
    return summary


def vars_public(args) -> dict:
    return {k: (str(v) if isinstance(v, Path) else v)
            for k, v in vars(args).items() if k != "api_key"}


def render_md(summary: dict) -> str:
    rows = summary["arms"]
    cats = sorted({c for a in rows.values() for c in a["pass_rate_by_category"]})
    out = ["# Shunt Lab results", "",
           f"Main model `{summary['run']['main_model']}`, worker `{summary['run']['worker_model']}`, "
           f"reps {summary['run']['reps']}.", "",
           "| Arm | Pass rate | Mean score | Main-context tokens | Context saved | Cost (USD) | Cost saved | Regressions |",
           "|---|---|---|---|---|---|---|---|"]
    for a, s in rows.items():
        out.append(f"| {a} | {s['pass_rate']:.0%} | {s['mean_score']:.2f} | {s['main_context_tokens']:,} | "
                   f"{s['main_context_savings_pct']}% | {s['total_cost_usd']:.4f} | {s['cost_savings_pct']}% | "
                   f"{', '.join(s['regressions_vs_baseline']) or '—'} |")
    out += ["", "## Pass rate by category", "", "| Arm | " + " | ".join(cats) + " |",
            "|---|" + "---|" * len(cats)]
    for a, s in rows.items():
        out.append(f"| {a} | " + " | ".join(
            f"{s['pass_rate_by_category'].get(c, 0):.0%}" for c in cats) + " |")
    return "\n".join(out) + "\n"


# ── Dry-run mock API ─────────────────────────────────────────────────────────

class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        user = body["messages"][0]["content"]
        if "Spec:" in user or "Task: Write a pytest" in user:
            text = "\n".join(f"def test_mock_{i}():\n    assert True\n" for i in range(12))
        else:
            text = "- mock answer for: " + user.rsplit("Question:", 1)[-1].strip()[:200]
        resp = json.dumps({
            "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": {"input_tokens": len(json.dumps(body)) // 4, "output_tokens": len(text) // 4},
        }).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)


def start_mock() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/v1/messages"


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target-dir", required=True, type=Path, help="checkout of the target repo (psf/requests)")
    ap.add_argument("--tasks", type=Path, default=LAB_DIR / "tasks.json")
    ap.add_argument("--only", default="", help="comma-separated task ids or categories")
    ap.add_argument("--thresholds", default="350", help="comma-separated line thresholds, e.g. 150,350,800")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--main-model", default="claude-sonnet-5-5")
    ap.add_argument("--worker-model", default="claude-haiku-5-5")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--out", type=Path, default=REPO_DIR / "results")
    ap.add_argument("--api-url", default=os.environ.get("SHUNT_API_URL", DEFAULT_API_URL))
    ap.add_argument("--dry-run", action="store_true", help="use a local mock API: checks the pipeline, grades are meaningless")
    args = ap.parse_args()

    spec = json.loads(args.tasks.read_text())
    src = args.target_dir / spec["target"]["root"]
    if not src.is_dir():
        sys.exit(f"target root not found: {src}")
    try:
        head = subprocess.run(["git", "-C", str(args.target_dir), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
    except FileNotFoundError:
        head = ""
    if head and head != spec["target"]["commit"]:
        print(f"warning: target is at {head[:10]}, golden answers were verified at "
              f"{spec['target']['commit'][:10]}", file=sys.stderr)

    if args.dry_run:
        args.api_url = start_mock()
        args.api_key = "dry-run"
    else:
        args.api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not args.api_key:
            sys.exit("ANTHROPIC_API_KEY is not set (or use --dry-run)")

    only = {x.strip() for x in args.only.split(",") if x.strip()}
    tasks = [t for t in spec["tasks"] if not only or t["id"] in only or t["category"] in only]
    thresholds = [int(x) for x in args.thresholds.split(",")]
    pricing = json.loads((LAB_DIR / "pricing.json").read_text())
    runner = Runner(args, pricing, src)

    jobs = []
    for rep in range(args.reps):
        for t in tasks:
            jobs.append((rep, t, None))
            jobs += [(rep, t, th) for th in thresholds]

    run_id = ("dryrun-" if args.dry_run else "") + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = args.out / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    records, lock = [], threading.Lock()

    def work(job):
        rep, t, th = job
        try:
            rec = runner.baseline(t) if th is None else runner.shunt(t, th)
        except Exception as e:  # keep the run going; record the failure
            rec = {"task": t["id"], "category": t["category"], "arm": "baseline" if th is None else f"shunt@{th}",
                   "threshold": th, "delegated": [], "main_input_tokens": 0, "main_output_tokens": 0,
                   "worker_input_tokens": 0, "worker_output_tokens": 0, "cost_usd": 0, "seconds": 0,
                   "score": 0.0, "passed": False, "grade": {"error": str(e)[:300]}, "answer": ""}
        rec["rep"] = rep
        with lock:
            records.append(rec)
            mark = "PASS" if rec["passed"] else "FAIL"
            print(f"  [{len(records):>3}/{len(jobs)}] {rec['task']:<4} {rec['arm']:<10} {mark}  "
                  f"ctx={rec['main_input_tokens']:>6}  worker={rec['worker_input_tokens']:>6}", flush=True)
        return rec

    print(f"Running {len(jobs)} jobs ({len(tasks)} tasks × (baseline + {len(thresholds)} thresholds) × {args.reps} reps)")
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(work, jobs))

    records.sort(key=lambda r: (r["rep"], r["task"], r["arm"]))
    with (out_dir / "records.jsonl").open("w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    summary = summarize(records, args)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    (out_dir / "summary.md").write_text(render_md(summary))
    print("\n" + render_md(summary))
    print(f"Wrote {out_dir}")


if __name__ == "__main__":
    main()
