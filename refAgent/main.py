"""RefAgent pipeline: planner -> generator -> compiler -> tester, per class (arXiv 2511.03153).

--mode single runs the single-agent baseline: one prompt, no feedback.
--mode openrewrite runs a rule-based tool without any LLM.
All modes use the same compile and test check.
"""
import argparse
import csv
import json
import os
import random
import shutil
import subprocess
import time
import traceback

from settings import Settings
from refAgent import project_tools as pt
from refAgent.LLM import OpenAILLM, LLMError
from refAgent.agents import PlannerAgent, RefactoringGeneratorAgent, CompilerAgent, TestAgent, extract_java
from refAgent.java_metrics_calculator import JavaMetricsCalculator

DESIGNITE_JAR = "./code_smells/DesigniteJava.jar"

SINGLE_AGENT_PROMPT = """ Instruction
                    You are a powerful model specialized in refactoring Java code. Code refactoring is the process of improving the internal structure, readability, and
                    maintainability of a software codebase without altering its external behavior or functionality. You must output a refactored version of the code.
                    Don't return natural langiage explanations
                    """


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def parse_bool(reply, default):
    text = str(reply).lower()
    if ("true" in text) != ("false" in text):
        return "true" in text
    return default


def select_classes(before_root, max_class_tokens):
    """Production classes under the token limit."""
    selected = []
    for dirpath, dirnames, filenames in os.walk(before_root):
        dirnames[:] = sorted(d for d in dirnames if d not in ("target", ".git"))
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, before_root).replace(os.sep, "/")
            if not name.endswith(".java") or "/src/main/java/" not in "/" + rel or "test" in rel.lower():
                continue
            tokens = pt.count_tokens(pt.read_text(path))
            if tokens < max_class_tokens and pt.extract_class_name(path) == name[:-5]:
                selected.append({"rel": rel, "class": name[:-5], "tokens": tokens})
    return selected


def designite_metrics(java_code, class_name, tag):
    """Metrics of one class from DesigniteJava. Returns (dict, text)."""
    input_path, output_path = f"code_smells/project/{tag}", f"./code_smells/tmp/{tag}"
    shutil.rmtree(input_path, ignore_errors=True)
    shutil.rmtree(output_path, ignore_errors=True)
    pt.write_text(f"{input_path}/{class_name}.java", java_code)
    calculator = JavaMetricsCalculator(input_path, output_path, DESIGNITE_JAR)
    try:
        return calculator.compute_metrics_for_class(), calculator.as_string()
    except Exception as e:
        return {}, f"(metrics unavailable: {e})"


def project_smell_counts(before_root, project):
    """Smells per class in the original project, from one DesigniteJava run (cached)."""
    cache = f"projects/smells/{project}.json"
    if os.path.exists(cache):
        return json.loads(pt.read_text(cache))
    out = f"projects/smells/{project}"
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    subprocess.run(["java", "-jar", DESIGNITE_JAR, "-i", before_root, "-o", out], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    counts = {}
    for name in ("designCodeSmells.csv", "implementationCodeSmells.csv"):
        with open(f"{out}/{name}", newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                fqn = f"{row['Package Name'].strip()}.{row['Type Name'].strip()}"
                counts[fqn] = counts.get(fqn, 0) + 1
    pt.write_text(cache, json.dumps(counts))
    return counts


def designite_smells(tag):
    """Smells DesigniteJava reported in the last designite_metrics(..., tag) run, one per line."""
    counts = {}
    for name in ("designCodeSmells.csv", "implementationCodeSmells.csv"):
        path = f"./code_smells/tmp/{tag}/{name}"
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.DictReader(f):
                    if row["Code Smell"].strip() == "Unutilized Abstraction":   # false alarm when one file is analyzed alone
                        continue
                    where = f"method {row['Method Name']}" if row.get("Method Name") else f"class {row['Type Name']}"
                    key = f"{row['Code Smell'].strip()} in {where.strip()}"
                    counts[key] = counts.get(key, 0) + 1
    return "\n".join(f"- {k}" + (f" (x{n})" if n > 1 else "") for k, n in counts.items()) or "(none)"


def llm_usage(llms):
    return {"calls": sum(l.calls for l in llms),
            "prompt_tokens": sum(l.prompt_tokens for l in llms),
            "completion_tokens": sum(l.completion_tokens for l in llms)}


class ClassRun:
    """One target class: its tests, the compile/test check, and its result record."""

    def __init__(self, args, index, item, before_root, after_root, out_dir, evosuite_dir):
        self.args, self.index, self.item, self.after_root = args, index, item, after_root
        self.after_file = os.path.join(after_root, item["rel"])
        self.original = pt.read_text(os.path.join(before_root, item["rel"]))
        self.fqn = index.fqn_of(self.after_file) or item["class"]
        self.dir = os.path.join(out_dir, self.fqn)
        self.dev_tests, self.has_evosuite, self.evosuite = [], False, None
        self.test_timeout = args.test_timeout
        if args.evosuite != "off":
            self.evosuite = pt.EvoSuiteTests(index, self.fqn, self.after_file, evosuite_dir,
                                             search_budget=args.evosuite_budget, seed=args.seed)
        self.record = {"class": self.fqn, "file": item["rel"], "tokens": item["tokens"], "mode": args.mode,
                       "model": args.model, "rounds": []}

    def restore(self):
        pt.write_text(self.after_file, self.original)

    def prepare_tests(self):
        """Related developer tests that pass on the original code, plus the EvoSuite tests."""
        related = self.index.related_tests(self.fqn)
        names = sorted({t.split(".")[-1] for t in related[: self.args.max_dev_tests]})
        dropped = []
        if names:
            self.restore()
            started = time.time()
            ok, out, _ = pt.run_tests(names, self.after_root, clean=True, timeout=self.args.test_timeout)
            # a change that makes the tests hang is cut off at twice the time they need on the original code
            self.test_timeout = min(self.args.test_timeout, max(180, int(2 * (time.time() - started))))
            if not ok:
                dropped = sorted(pt.failing_test_classes(out)) or names
                names = [n for n in names if n not in dropped]
        self.dev_tests = names
        status = self.evosuite.status() if self.evosuite else None
        self.has_evosuite = bool(status and status["available"])
        self.record.update(related_dev_tests=len(related), dev_tests=names, dev_tests_dropped=dropped,
                           evosuite=status, has_tests=bool(names) or self.has_evosuite)

    def check(self, code):
        """Compile and test a candidate. The original file is restored on failure."""
        r = {"compiled": False, "tests_passed": None, "failure_stage": None, "errors": ""}
        if f"class {self.item['class']}" not in code:
            r.update(failure_stage="generation", errors="The reply did not contain the complete Java class.")
            return r
        pt.write_text(self.after_file, code)
        ok, out = pt.compile_project(self.after_root)
        stage = None if ok else "compile"
        r["compiled"] = ok
        if ok and self.dev_tests:
            ok, out, timed_out = pt.run_tests(self.dev_tests, self.after_root, timeout=self.test_timeout)
            r["dev_tests_run"] = pt.count_tests_run(out)
            failing = [] if ok or timed_out else sorted(pt.failing_test_classes(out))
            if failing:   # some project tests are flaky (sockets, timing): rerun the failing ones once
                r["dev_tests_retried"] = failing
                ok, retry_out, _ = pt.run_tests(failing, self.after_root, timeout=self.test_timeout)
                out = out if ok else retry_out
            stage = None if ok else "developer tests"
        if ok and self.has_evosuite:
            if not self.dev_tests:
                ok, out = pt.compile_tests(self.after_root)
                stage = None if ok else "the project's test code"
        if ok and self.has_evosuite:
            ok, out = self.evosuite.run()
            stage = None if ok else "EvoSuite tests"
        if stage:
            r.update(failure_stage=stage, errors=pt.error_excerpt(out))
            if stage != "compile":
                r["tests_passed"] = False
            self.restore()
        else:
            r["tests_passed"] = True
        return r

    def finish(self, accepted_code, last_code):
        self.restore()
        self.record["Compilation"] = any(r["compiled"] for r in self.record["rounds"])
        self.record["Test passed"] = self.record["accepted"] = accepted_code is not None
        self.record.setdefault("is improved", False)
        pt.write_text(f"{self.dir}/original_java_code.java", self.original)
        if last_code:
            pt.write_text(f"{self.dir}/improved_java_code.java", last_code)
        if accepted_code is not None:
            pt.write_text(f"{self.dir}/accepted_java_code.java", accepted_code)
        pt.write_text(f"{self.dir}/metrics", json.dumps(self.record, indent=4, default=str))


def run_refagent(run, config):
    args, rec = run.args, run.record
    planner = PlannerAgent(config.API_KEY, args.model)
    generator = RefactoringGeneratorAgent(config.API_KEY, args.model)
    compiler = CompilerAgent(config.API_KEY, args.model)
    tester = TestAgent(config.API_KEY, args.model)
    accepted, last_code = None, None
    try:
        before_metrics, before_metrics_text = designite_metrics(run.original, run.item["class"], "before")
        rec["CKO metrics"] = before_metrics
        if args.planner_smells:
            rec["smells_before"] = before_smells = designite_smells("before")
            before_metrics_text += (f"\n\nCode smells detected by DesigniteJava in this class:\n{before_smells}\n"
                                    "Plan refactorings that remove these smells without introducing new ones.")
        context, rec["dependents_in_context"], rec["dependents_omitted"] = \
            run.index.dependent_context(run.fqn, args.context_tokens)

        instruction = planner.analyze_methods(run.original, before_metrics_text, dependents=context)
        rec["Instruction"] = instruction
        decision = planner.send(None, f"""
                            Output: True or false

                            From this set of instructoin to improve all these methods does as least one method need improvement:

                            Instruction: {instruction}

                            Don't return any natural language explanation
                            """)
        rec["needs_refactoring"] = parse_bool(decision, default=True)
        if not rec["needs_refactoring"]:
            log("  planner: no method needs refactoring")
            return accepted, last_code

        dependents_block = (f"\nSource code of the dependent classes (classes that use this class):\n{context}\n"
                            if context else "")
        smells_block = (f"\nCode smells to remove (do not introduce new ones):\n{before_smells}\n"
                        if args.planner_smells else "")
        query = f"""
                                Following the instruction Instructions:{instruction}  and CKO metrics {before_metrics} and dependent classes, improve the provided java code {run.original} and improve the
                                CKO metrics. You can assume that the given class and methods are functionally correct. Ensure that you do not
                                Alter the behaviour of the external method while maintaining the behaviour of the method, maintaining both syntactic
                                and semantic corectness. Don't remove any comments or annotations.
                                Provide the java class within code block. Avoid using natural langiage explanations
                                {dependents_block}{smells_block}"""
        for i in range(args.max_iterations):
            started = time.time()
            code = last_code = generator.run(query)
            r = run.check(code)
            stage, summary = r["failure_stage"], ""
            if stage == "compile":
                summary = compiler.summarize(r["errors"], run.original, code)
                query = (f"The refactored class does not compile. Error summary and fixing instructions:\n{summary}\n"
                         f"Provide the corrected, complete java class within code block.")
            elif stage == "generation":
                query = "Your reply did not contain the complete java class. Provide the complete refactored java class within code block."
            elif stage:
                summary = tester.summarize(r["errors"], run.original, code)
                query = (f"The refactored class compiles but {stage} fail. Failure summary and suggestions:\n{summary}\n"
                         f"Provide the corrected, complete java class within code block.")
            else:
                accepted = code
                after_metrics, _ = designite_metrics(code, run.item["class"], "after")
                before_shown, after_shown = before_metrics, after_metrics
                if args.planner_smells:
                    r["smells_after"] = after_smells = designite_smells("after")
                    before_shown = f"{before_metrics}\nCode smells:\n{before_smells}"
                    after_shown = f"{after_metrics}\nCode smells:\n{after_smells}"
                verdict = planner.send(None, """
                            Given the Java code before and after the proposed changes, along with their corresponding CKO metrics,
                            assess whether the code has improved. Analyze both versions of the code and compare the CKO metrics.
                            Determine if the changes resulted in better code quality, readability, maintainability, and performance.
                            Java code before improvement :{}
                            CKO metrics before improvement : {}

                            Java code after Improvement: {}
                            CKO metrics after Improvement: {}

                            Return True or False.
                            Avoid using natural lanquage explanation
                            """.format(run.original, before_shown, code, after_shown))
                r["improved"] = parse_bool(verdict, default=False)
                if r["improved"]:
                    rec["is improved"], rec["CKO metrics After"] = True, after_metrics
                query = (f"The refactored class compiles and passes the tests, but its metrics did not improve.\n"
                         f"CKO metrics before: {before_shown}\nCKO metrics after: {after_shown}\n"
                         f"Improve the class further following the instructions. Provide the complete java class within code block.")
            r.update(round=i, feedback=summary[:2000], seconds=round(time.time() - started))
            rec["rounds"].append(r)
            log(f"  round {i}: compiled={r['compiled']} tests={r['tests_passed']} improved={r.get('improved')} "
                f"stage={stage} ({r['seconds']}s)")
            if r.get("improved"):
                break
    except LLMError as e:
        rec["error"] = f"LLM error: {e}"
        log(f"  LLM error: {e}")
    finally:
        rec["llm"] = llm_usage([planner.llm, generator.llm, compiler.llm, tester.llm])
    return accepted, last_code


def run_single_agent(run, config):
    """Up to --attempts independent tries (Pass@k), stopping at the first that passes."""
    args, rec = run.args, run.record
    accepted, last_code, llms = None, None, []
    rec["needs_refactoring"] = True
    context = ""
    if args.single_context:
        context, rec["dependents_in_context"], rec["dependents_omitted"] = \
            run.index.dependent_context(run.fqn, args.context_tokens)
    query = """
                unrefactored code snippet(java)::
                {}
                {}
                # refactored version of the same code snippet:
                """.format(run.original, f"\n# source code of the classes that use it:\n{context}\n" if context else "")
    try:
        for i in range(args.attempts):
            started = time.time()
            llms.append(OpenAILLM(config.API_KEY))
            code = last_code = extract_java(llms[-1].query_llm(
                SINGLE_AGENT_PROMPT, query, model=args.model, max_tokens=config.REFRACTORING_GENERATOR_MAX_TOKENS))
            r = run.check(code)
            r.update(round=i, seconds=round(time.time() - started))
            rec["rounds"].append(r)
            log(f"  attempt {i}: compiled={r['compiled']} tests={r['tests_passed']} stage={r['failure_stage']} ({r['seconds']}s)")
            if r["tests_passed"]:
                accepted = code
                break
    except LLMError as e:
        rec["error"] = f"LLM error: {e}"
        log(f"  LLM error: {e}")
    finally:
        rec["llm"] = llm_usage(llms)
    return accepted, last_code


def run_openrewrite(run, tree):
    """The tool's version of the class, checked once like any other candidate."""
    rec = run.record
    code = pt.read_text(os.path.join(tree, run.item["rel"]))
    rec["needs_refactoring"] = code != run.original
    if not rec["needs_refactoring"]:
        log("  openrewrite: no change")
        return None, None
    started = time.time()
    r = run.check(code)
    r.update(round=0, seconds=round(time.time() - started))
    rec["rounds"].append(r)
    log(f"  compiled={r['compiled']} tests={r['tests_passed']} stage={r['failure_stage']} ({r['seconds']}s)")
    return (code if r["tests_passed"] else None), code


def main():
    parser = argparse.ArgumentParser(description="Refactor a Java project with RefAgent")
    parser.add_argument("project_name", help="folder name under projects/before/")
    parser.add_argument("--mode", choices=["refagent", "single", "openrewrite"], default="refagent")
    parser.add_argument("--single-context", action="store_true",
                        help="single mode: also give the LLM the dependent classes' source")
    parser.add_argument("--recipe", default="org.openrewrite.staticanalysis.CommonStaticAnalysis",
                        help="openrewrite mode: recipe to apply")
    parser.add_argument("--planner-smells", action="store_true",
                        help="refagent mode: also give the agents the class's DesigniteJava smells (not in the paper)")
    parser.add_argument("--run-name", default="", help="suffix of the results folder")
    parser.add_argument("--min-smells", type=int, default=0,
                        help="sample only among classes with at least this many DesigniteJava smells")
    parser.add_argument("--max-classes", type=int, default=0, help="random sample size; 0 = all eligible classes")
    parser.add_argument("--classes", default="", help="comma separated class names to run instead of a sample")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-iterations", type=int, default=20)
    parser.add_argument("--attempts", type=int, default=3, help="single mode: independent attempts")
    parser.add_argument("--max-class-tokens", type=int, default=4096)
    parser.add_argument("--context-tokens", type=int, default=6000, help="budget for dependent classes' source")
    parser.add_argument("--evosuite", choices=["off", "missing", "all"], default="all",
                        help="generate EvoSuite tests: never, only for classes without developer tests, or always")
    parser.add_argument("--evosuite-budget", type=int, default=30, help="search budget in seconds")
    parser.add_argument("--max-dev-tests", type=int, default=15, help="cap on related developer test classes")
    parser.add_argument("--test-timeout", type=int, default=1200)
    parser.add_argument("--resume", action="store_true", help="skip classes that already have results")
    args = parser.parse_args()

    config = Settings()
    args.model = "openrewrite" if args.mode == "openrewrite" else config.MODEL_NAME
    project = args.project_name
    before_root, after_root = f"projects/before/{project}", f"projects/after/{project}"
    default_suffix = {"refagent": "smells" if args.planner_smells else "",
                      "single": "single-context" if args.single_context else "single",
                      "openrewrite": "openrewrite"}[args.mode]
    if args.min_smells:   # a different sample, so a different results folder
        default_suffix = f"min{args.min_smells}" + (f"-{default_suffix}" if default_suffix else "")
    suffix = args.run_name or default_suffix
    out_dir = f"results/{project}" + (f"__{suffix}" if suffix else "")

    if not os.path.isdir(after_root):
        shutil.copytree(before_root, after_root)
    log(f"Building {after_root} ...")
    ok, out = pt.build_project(after_root)
    if not ok:
        raise SystemExit("Build failed:\n" + (pt.error_excerpt(out, 4000) or out[-3000:]))

    index = pt.ProjectIndex(after_root)
    log(f"Indexed {len(index.sources)} classes, {index.build_graph()} dependency edges")

    eligible = select_classes(before_root, args.max_class_tokens)
    log(f"{len(eligible)} classes under {args.max_class_tokens} tokens")
    if args.min_smells:
        counts = project_smell_counts(before_root, project)
        for c in eligible:
            c["smells"] = counts.get(c["rel"].split("/src/main/java/")[1][:-5].replace("/", "."), 0)
        eligible = [c for c in eligible if c["smells"] >= args.min_smells]
        log(f"{len(eligible)} of them have at least {args.min_smells} smells ({sum(c['smells'] for c in eligible)} in total)")
    if args.classes:
        wanted = {c.strip() for c in args.classes.split(",")}
        chosen = [c for c in eligible if c["class"] in wanted]
    elif 0 < args.max_classes < len(eligible):
        chosen = sorted(random.Random(args.seed).sample(eligible, args.max_classes), key=lambda c: c["rel"])
    else:
        chosen = eligible
    log(f"{len(eligible)} eligible classes; running {len(chosen)}")
    pt.write_text(f"{out_dir}/selection.json",
                  json.dumps({"args": vars(args), "eligible": len(eligible), "chosen": chosen}, indent=2))

    runs = [ClassRun(args, index, item, before_root, after_root, out_dir, f"data/evosuite/{project}")
            for item in chosen]

    rewritten = f"projects/openrewrite/{project}"
    if args.mode == "openrewrite":
        log(f"Running OpenRewrite recipe {args.recipe} ...")
        ok, out = pt.run_openrewrite(before_root, rewritten, args.recipe)
        if not ok:
            raise SystemExit("OpenRewrite failed:\n" + (pt.error_excerpt(out, 4000) or out[-3000:]))

    # EvoSuite needs the original compiled code, so generate before any class is refactored.
    for n, run in enumerate(runs, 1):
        if args.evosuite == "off":
            continue
        if not run.evosuite.needs_prepare():
            run.evosuite.prepare()   # loads the cached status
            continue
        if args.evosuite == "missing" and index.related_tests(run.fqn):
            continue
        status = run.evosuite.prepare()
        log(f"EvoSuite {n}/{len(runs)} {run.fqn}: "
            f"{'%d tests' % status['tests'] if status['available'] else status['reason'][:120]}")

    for n, run in enumerate(runs, 1):
        if args.resume and os.path.exists(f"{run.dir}/metrics"):
            continue
        log(f"=== {n}/{len(runs)} {run.fqn} ({run.item['tokens']} tokens)")
        started = time.time()
        accepted, last_code = None, None
        try:
            run.prepare_tests()
            log(f"  tests: {len(run.dev_tests)} developer test classes, EvoSuite={'yes' if run.has_evosuite else 'no'}")
            if args.mode == "openrewrite":
                accepted, last_code = run_openrewrite(run, rewritten)
            elif args.mode == "single":
                accepted, last_code = run_single_agent(run, config)
            else:
                accepted, last_code = run_refagent(run, config)
        except Exception:
            run.record["error"] = traceback.format_exc()
            log("  ERROR:\n" + run.record["error"])
        run.record["seconds"] = round(time.time() - started)
        run.finish(accepted, last_code)
        log(f"  => accepted={accepted is not None} improved={run.record['is improved']} ({run.record['seconds']}s)")


if __name__ == "__main__":
    main()
