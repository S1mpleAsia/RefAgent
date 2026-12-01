"""Project helpers: token counting, Maven, jdeps dependency graph, EvoSuite tests."""
import glob
import json
import os
import re
import shutil
import signal
import subprocess

import javalang

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MVN_EXTRA_ARGS = os.environ.get("REFAGENT_MVN_ARGS", "-B -Dcheckstyle.skip=true -Drat.skip=true")
EVOSUITE_JAR = os.path.join(REPO_ROOT, "evosuite", "evosuite-1.2.0.jar")
EVOSUITE_RUNTIME_JAR = os.path.join(REPO_ROOT, "evosuite", "evosuite-standalone-runtime-1.2.0.jar")
CLASSPATH_FILE = ".refagent_cp.txt"
OPENREWRITE_PLUGIN = "org.openrewrite.maven:rewrite-maven-plugin:5.47.3"
OPENREWRITE_RECIPES = "org.openrewrite.recipe:rewrite-static-analysis:1.21.1"
OPENREWRITE_EXCLUSIONS = "**/src/main/resources/**,**/src/test/resources/**,**/*.png,**/*.ico,**/*.jar,**/*.zip,**/*.jks"

_encoding = None


def count_tokens(text):
    global _encoding
    if _encoding is None:
        try:
            import tiktoken
            _encoding = tiktoken.get_encoding("o200k_base")
        except Exception:
            _encoding = False
    if _encoding:
        return len(_encoding.encode(text, disallowed_special=()))
    return int(len(text) / 3.5)


def read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def write_text(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def extract_class_name(path):
    """Name of the first class declared in a Java file, or None (interface, enum, unparsable)."""
    try:
        tree = javalang.parse.parse(read_text(path))
        for _, node in tree.filter(javalang.tree.ClassDeclaration):
            return node.name
    except Exception:
        pass
    return None


# ---- Maven

def run_mvn(args, project_dir, timeout=1800, env=None):
    """Returns (returncode, stdout + stderr); 124 on timeout, after killing Maven and the JVMs it forked."""
    p = subprocess.Popen(f"mvn {MVN_EXTRA_ARGS} {args}", shell=True, cwd=project_dir, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace", env=env, start_new_session=True)
    try:
        out = p.communicate(timeout=timeout)[0]
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        out = p.communicate()[0] or ""
        return 124, out + f"\n[ERROR] Maven timed out after {timeout} seconds"


def error_excerpt(output, limit=6000):
    """The lines of a Maven or JUnit log that explain a failure."""
    pattern = re.compile(r"\[ERROR\]|FAIL|Tests run:.*(Failures: [1-9]|Errors: [1-9])|Exception|expected|"
                         r"AssertionError|NoSuchMethod|NoClassDef|^\s+at |^\d+\) ")
    noise = ("re-run Maven", "[Help", "For more information")
    keep = []
    for line in output.splitlines():
        line = line.rstrip()
        if line and pattern.search(line) and line not in keep and not any(n in line for n in noise):
            keep.append(line)
    text = "\n".join(keep)
    return text if len(text) <= limit else text[:limit] + "\n... (truncated)"


def build_project(project_dir):
    """Compile main and test code and write each module's test classpath to CLASSPATH_FILE."""
    code, out = run_mvn(f"clean test-compile dependency:build-classpath -Dmdep.outputFile={CLASSPATH_FILE} "
                        f"-Dmdep.includeScope=test -DskipTests", project_dir)
    return code == 0, out


def compile_project(project_dir):
    code, out = run_mvn("clean compile -DskipTests", project_dir)
    return code == 0, out


def compile_tests(project_dir):
    """Rebuild the test classes that compile_project's clean removed; some EvoSuite tests use them."""
    code, out = run_mvn("test-compile -DskipTests", project_dir)
    return code == 0, out


def run_tests(test_names, project_dir, clean=False, timeout=1800):
    """Returns (passed, output, timed_out)."""
    goal = "clean test" if clean else "test"
    code, out = run_mvn(f"-Dtest={','.join(test_names)} -Dsurefire.failIfNoSpecifiedTests=false "
                        f"-DfailIfNoTests=false {goal}", project_dir, timeout=timeout)
    return code == 0, out, code == 124


def run_openrewrite(source_dir, out_dir, recipe):
    """Apply an OpenRewrite recipe to a fresh copy of the project. Binary files are excluded: it reads them as text."""
    shutil.rmtree(out_dir, ignore_errors=True)
    shutil.copytree(source_dir, out_dir, ignore=shutil.ignore_patterns("target", ".git"))
    code, out = run_mvn(f"{OPENREWRITE_PLUGIN}:run -Drewrite.recipeArtifactCoordinates={OPENREWRITE_RECIPES} "
                        f"-Drewrite.activeRecipes={recipe} '-Drewrite.exclusions={OPENREWRITE_EXCLUSIONS}'",
                        out_dir, env=dict(os.environ, MAVEN_OPTS="-Xmx8g"))
    return code == 0, out


def failing_test_classes(output):
    failed = set()
    for m in re.finditer(r"Tests run: \d+, Failures: (\d+), Errors: (\d+).*?-\s+in\s+([\w.$]+)", output):
        if int(m.group(1)) or int(m.group(2)):
            failed.add(m.group(3).split(".")[-1])
    return failed


def count_tests_run(output):
    totals = re.findall(r"^(?:\[\w+\]\s+)?Tests run: (\d+), Failures: \d+, Errors: \d+, Skipped: \d+\s*$", output, re.M)
    return sum(int(t) for t in totals)


# ---- Sources and dependency graph

class ProjectIndex:
    """Source files and jdeps dependency graph of a compiled project."""

    def __init__(self, project_dir):
        self.root = os.path.abspath(project_dir)
        self.sources = {}    # fully qualified name -> source path
        self.is_test = {}
        self.used_by = {}    # class -> classes that depend on it
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in ("target", ".git")]
            norm = dirpath.replace(os.sep, "/") + "/"
            in_test = "/src/test/java/" in norm
            if not (in_test or "/src/main/java/" in norm):
                continue
            for name in filenames:
                if name.endswith(".java") and name not in ("package-info.java", "module-info.java"):
                    path = os.path.join(dirpath, name)
                    package = re.search(r"^\s*package\s+([\w.]+)\s*;", read_text(path), re.M)
                    fqn = f"{package.group(1)}.{name[:-5]}" if package else name[:-5]
                    self.sources[fqn] = path
                    self.is_test[fqn] = in_test
        self._by_path = {p: f for f, p in self.sources.items()}

    def fqn_of(self, path):
        return self._by_path.get(os.path.abspath(path))

    def module_dir(self, path):
        d = os.path.dirname(os.path.abspath(path))
        while d.startswith(self.root) and not os.path.exists(os.path.join(d, "pom.xml")):
            d = os.path.dirname(d)
        return d if d.startswith(self.root) else self.root

    def class_dirs(self):
        dirs = []
        for sub in ("classes", "test-classes"):
            for d in glob.glob(os.path.join(self.root, "**", "target", sub), recursive=True):
                if next(glob.iglob(os.path.join(d, "**", "*.class"), recursive=True), None):
                    dirs.append(d)
        return sorted(dirs)

    def build_graph(self):
        """Class-level edges from jdeps; inner classes count as their outer class."""
        dirs = self.class_dirs()
        if not dirs:
            raise RuntimeError(f"No compiled classes under {self.root}")
        p = subprocess.run(["jdeps", "-verbose:class", "-filter:none"] + dirs,
                           capture_output=True, text=True, errors="replace")
        edges = 0
        for line in p.stdout.splitlines():
            m = re.match(r"^\s+(\S+)\s+->\s+(\S+)\s", line)
            if not m:
                continue
            a, b = m.group(1).split("$")[0], m.group(2).split("$")[0]
            if a != b and a in self.sources and b in self.sources:
                self.used_by.setdefault(b, set()).add(a)
                edges += 1
        if not edges:
            raise RuntimeError("jdeps found no dependencies:\n" + (p.stderr or p.stdout)[:500])
        return edges

    def dependents(self, fqn):
        return sorted(self.used_by.get(fqn, ()))

    def related_tests(self, fqn):
        return [d for d in self.dependents(fqn) if self.is_test[d] and "@Test" in read_text(self.sources[d])]

    def dependent_context(self, fqn, budget_tokens):
        """Source of the dependents that fits the budget: production code first, smallest first."""
        candidates = sorted((self.is_test[d], count_tokens(read_text(self.sources[d])), d) for d in self.dependents(fqn))
        blocks, included, omitted, used = [], [], [], 0
        for _, tokens, d in candidates:
            if used + tokens > budget_tokens:
                omitted.append(d)
                continue
            used += tokens
            included.append(d)
            blocks.append(f"// ===== Dependent class: {d} =====\n{read_text(self.sources[d])}")
        return "\n\n".join(blocks), included, omitted

    def classpath(self, path):
        entries = self.class_dirs()
        cp_file = os.path.join(self.module_dir(path), CLASSPATH_FILE)
        if os.path.exists(cp_file):
            entries += [e for e in read_text(cp_file).strip().split(os.pathsep) if e]
        return entries


# ---- EvoSuite

FAIL_ON_ORIGINAL = "generated tests fail on the original code"


class EvoSuiteTests:
    """Regression tests generated on the original class, compiled once, run with JUnit directly."""

    def __init__(self, index, fqn, source_path, cache_dir, search_budget=30, seed=42):
        self.index, self.fqn, self.source_path = index, fqn, source_path
        self.excluded = set()
        self.dir = os.path.join(os.path.abspath(cache_dir), fqn)
        self.search_budget, self.seed = search_budget, seed
        self.status_file = os.path.join(self.dir, "status.json")

    def _classpath(self, with_tests=False):
        entries = self.index.classpath(self.source_path) + [EVOSUITE_RUNTIME_JAR]
        if with_tests:
            entries.insert(0, os.path.join(self.dir, "out"))
        return os.pathsep.join(entries)

    def status(self):
        if os.path.exists(self.status_file):
            with open(self.status_file) as f:
                return json.load(f)
        return None

    def needs_prepare(self):
        """True if there are no tests yet, or they were discarded as a whole by an earlier version."""
        status = self.status()
        return status is None or (status.get("reason") == FAIL_ON_ORIGINAL and "excluded" not in status)

    def prepare(self):
        """Generate, compile and run the tests once. The project must be built from the original code.
        Tests that fail on the original code (EvoSuite's sandbox blocks some library calls) are excluded."""
        status = self.status()
        if self.needs_prepare():
            if status is None:
                shutil.rmtree(self.dir, ignore_errors=True)
                os.makedirs(os.path.join(self.dir, "out"))
                reason = self._generate()
            else:
                reason = ""
            status = {"available": False, "tests": 0, "excluded": [], "reason": reason}
            if not reason:
                failed, total = set(), 0
                for _ in range(3):   # the set of failing tests varies a little between runs
                    out = self._junit(300)
                    m = re.search(r"OK \((\d+) tests?\)|Tests run: (\d+)", out)
                    total = int(m.group(1) or m.group(2)) if m else 0
                    failed |= self._failed(out)
                failed = sorted(failed)
                status.update(tests=total - len(failed), excluded=failed, available=total > len(failed))
                if not status["available"]:
                    status["reason"] = FAIL_ON_ORIGINAL
            with open(self.status_file, "w") as f:
                json.dump(status, f, indent=2)
        self.excluded = set(status.get("excluded", []))
        return status

    @staticmethod
    def _failed(report):
        return set(re.findall(r"^\d+\) (\w+)\(", report, re.M))

    def _generate(self):
        """Returns an empty string on success, else the reason."""
        try:
            cp = self._classpath()
            gen = subprocess.run(   # the project classpath also goes to EvoSuite's own JVM, or classes using Hadoop fail
                ["java", "-cp", EVOSUITE_JAR + os.pathsep + cp, "org.evosuite.EvoSuite", "-class", self.fqn, "-projectCP", cp,
                 "-seed", str(self.seed), f"-Dsearch_budget={self.search_budget}", "-Dminimize=true",
                 "-Dshow_progress=false"],
                cwd=self.dir, capture_output=True, text=True, errors="replace",
                timeout=self.search_budget * 6 + 240)
        except subprocess.TimeoutExpired:
            return "EvoSuite timed out"
        write_text(os.path.join(self.dir, "generation.log"), gen.stdout + "\n" + gen.stderr)
        tests = glob.glob(os.path.join(self.dir, "evosuite-tests", "**", "*.java"), recursive=True)
        if not any(t.endswith("_ESTest.java") for t in tests):
            return "EvoSuite generated no test class"
        comp = subprocess.run(["javac", "-nowarn", "-cp", self._classpath(), "-d", os.path.join(self.dir, "out")] + tests,
                              capture_output=True, text=True, errors="replace")
        return "" if comp.returncode == 0 else "generated tests do not compile: " + comp.stderr[:300]

    def _junit(self, timeout):
        p = subprocess.run(["java", "-cp", self._classpath(with_tests=True), "org.junit.runner.JUnitCore",
                            self.fqn + "_ESTest"],
                           capture_output=True, text=True, errors="replace", timeout=timeout, cwd=self.dir)
        return p.stdout + ("" if re.search(r"OK \(\d+ tests?\)|Tests run: \d+", p.stdout) else "\n" + p.stderr[-2000:])

    def _new_failures(self, out):
        """Failure reports of tests that passed on the original code."""
        start = out.rfind("\nThere w")   # JUnit's failure list, without EvoSuite's log
        blocks = re.split(r"\n(?=\d+\) \w+\()", out[start:])[1:] if start >= 0 else []
        return {name: b for b in blocks for name in self._failed(b) - self.excluded}

    def run(self, timeout=300):
        """Run the tests against the classes currently compiled in the project. Returns (passed, report).
        A test counts as failing only if it fails twice."""
        try:
            out = self._junit(timeout)
            new = self._new_failures(out)
            if new:
                out = self._junit(timeout)
                new = {n: b for n, b in self._new_failures(out).items() if n in new}
        except subprocess.TimeoutExpired:
            return False, f"EvoSuite tests timed out after {timeout} seconds"
        if new:
            return False, f"There were {len(new)} failures:\n" + "\n".join(new.values())
        ran = re.search(r"OK \(\d+ tests?\)|Tests run: \d+", out)
        return bool(ran), ran.group(0) if ran else out[-3000:]
