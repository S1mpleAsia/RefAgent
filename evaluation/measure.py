"""Compilation rate, test pass rate and DesigniteJava smell reduction of a finished run.

Usage: python -m evaluation.measure <project> [--run-name NAME]

Smells are counted on two copies of the project: the original, and one where every accepted
refactoring replaces the original class. Reduction = (before - after) / before * 100.
"""
import argparse
import csv
import glob
import json
import os
import shutil
import subprocess
import sys

DESIGNITE_JAR = "code_smells/DesigniteJava.jar"

csv.field_size_limit(sys.maxsize)


def pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else None


def load_records(out_dir):
    records = []
    for path in sorted(glob.glob(os.path.join(out_dir, "*", "metrics"))):
        with open(path) as f:
            records.append(dict(json.load(f), _dir=os.path.dirname(path)))
    return records


def rates(records):
    attempted = [r for r in records if r["rounds"]]
    with_tests = [r for r in attempted if r.get("has_tests")]
    n = len(attempted)

    def within(k, key):
        return pct(sum(1 for r in attempted if any(x.get(key) for x in r["rounds"][:k])), n)

    max_rounds = max((len(r["rounds"]) for r in attempted), default=0)
    return {
        "classes_run": len(records),
        "planner_said_no_change": sum(1 for r in records if r.get("needs_refactoring") is False),
        "errors": sum(1 for r in records if r.get("error")),
        "attempted": n,
        "compilation_rate_%": pct(sum(1 for r in attempted if r["Compilation"]), n),
        "test_pass_rate_%": pct(sum(1 for r in attempted if r["Test passed"]), n),
        "attempted_with_tests": len(with_tests),
        "test_pass_rate_classes_with_tests_%": pct(sum(1 for r in with_tests if r["Test passed"]), len(with_tests)),
        "judged_improved_by_llm_%": pct(sum(1 for r in attempted if r["is improved"]), n),
        "mean_rounds": round(sum(len(r["rounds"]) for r in attempted) / n, 2) if n else None,
        "by_round": {f"within_{k}": {"compilation_%": within(k, "compiled"), "test_pass_%": within(k, "tests_passed")}
                     for k in (1, 3, 5, 10, 20) if k <= max(max_rounds, 1)},
        "llm_calls": sum(r.get("llm", {}).get("calls", 0) for r in records),
        "prompt_tokens": sum(r.get("llm", {}).get("prompt_tokens", 0) for r in records),
        "completion_tokens": sum(r.get("llm", {}).get("completion_tokens", 0) for r in records),
        "hours": round(sum(r.get("seconds", 0) for r in records) / 3600, 2),
    }


def make_trees(project, records, eval_dir):
    trees = {}
    for name in ("before", "after"):
        trees[name] = os.path.join(eval_dir, name)
        shutil.rmtree(trees[name], ignore_errors=True)
        shutil.copytree(f"projects/before/{project}", trees[name], ignore=shutil.ignore_patterns("target", ".git"))
    applied = []
    for r in records:
        accepted = os.path.join(r["_dir"], "accepted_java_code.java")
        if os.path.exists(accepted):
            shutil.copyfile(accepted, os.path.join(trees["after"], r["file"]))
            applied.append(r["class"])
    return trees, applied


def designite_smells(tree, out):
    """List of (kind, fully qualified class, smell name)."""
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    subprocess.run(["java", "-jar", DESIGNITE_JAR, "-i", tree, "-o", out], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    smells = []
    for kind in ("design", "implementation"):
        path = os.path.join(out, f"{kind}CodeSmells.csv")
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    smells.append((kind, f"{row['Package Name'].strip()}.{row['Type Name'].strip()}",
                                   row["Code Smell"].strip()))
    return smells


def smell_report(trees, applied, eval_dir):
    before = designite_smells(trees["before"], os.path.join(eval_dir, "designite_before"))
    after = designite_smells(trees["after"], os.path.join(eval_dir, "designite_after"))
    refactored = set(applied)

    def compare(only):
        entry = {}
        for kind in ("all", "design", "implementation"):
            b, a = (sum(1 for k, cls, _ in smells if kind in ("all", k) and (only is None or cls in only))
                    for smells in (before, after))
            entry[kind] = {"before": b, "after": a, "reduction_%": round(100.0 * (b - a) / b, 2) if b else None}
        return entry

    by_smell = {}
    for column, smells in enumerate((before, after)):
        for _, cls, smell in smells:
            if cls in refactored:
                by_smell.setdefault(smell, [0, 0])[column] += 1
    return {"whole_project": compare(None), "refactored_classes": compare(refactored),
            "refactored_classes_by_smell": {k: {"before": v[0], "after": v[1]}
                                            for k, v in sorted(by_smell.items(), key=lambda kv: -kv[1][0])}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("--run-name", default="")
    args = parser.parse_args()

    out_dir = f"results/{args.project}" + (f"__{args.run_name}" if args.run_name else "")
    records = load_records(out_dir)
    if not records:
        raise SystemExit(f"No results in {out_dir}")
    eval_dir = f"projects/eval/{os.path.basename(out_dir)}"
    trees, applied = make_trees(args.project, records, eval_dir)
    summary = {"run": out_dir, "mode": records[0]["mode"], "model": records[0]["model"], "rates": rates(records),
               "accepted_refactorings": len(applied), "code_smells": smell_report(trees, applied, eval_dir)}
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
