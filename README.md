# RefAgent

Multi-agent LLM refactoring of Java classes, following
[RefAgent: A Multi-agent LLM-based Framework for Automatic Software Refactoring](https://arxiv.org/abs/2511.03153).

For each class: a planner picks the methods to refactor, a generator rewrites the class, the project is
compiled and tested (related developer tests and EvoSuite regression tests), and failures are summarized
and fed back for up to 20 rounds. A refactoring is accepted only if it compiles and all tests pass.

## Requirements

- Python 3.9+, Maven, Git
- A JDK that builds the target project (`java`, `javac` and `jdeps` on `PATH`; JDK 8–11 for EvoSuite 1.2.0)
- An OpenAI-compatible chat endpoint

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

`.env`:

```env
API_KEY="..."
MODEL_NAME="gpt-4o"
# REASONING_EFFORT="high"        # optional, reasoning models only
```

For a non-OpenAI endpoint: `export OPENAI_API_BASE="http://host:port/v1"`.

## Run

```bash
# clone the tag into projects/before/, copy to projects/after/, run on 30 sampled classes
./run_refAgent.sh apache/apex-core v3.7.0 --max-classes 30

# baselines on the same sample: one LLM call (class only, or with dependent classes), and a rule-based tool
python -m refAgent.main apex-core --mode single --max-classes 30
python -m refAgent.main apex-core --mode single --single-context --max-classes 30
python -m refAgent.main apex-core --mode openrewrite --max-classes 30

# variant (not in the paper): the agents also get the class's DesigniteJava smells; results in results/<project>__smells
python -m refAgent.main apex-core --planner-smells --max-classes 30

# harder sample: only classes with at least 3 smells; results in results/<project>__min3[-<run>]
python -m refAgent.main apex-core --min-smells 3 --max-classes 30

# compilation rate, test pass rate, smell reduction
python -m evaluation.measure apex-core
python -m evaluation.measure apex-core --run-name single          # also: single-context, openrewrite
```

`python -m refAgent.main --help` lists all options (`--classes`, `--max-iterations`, `--evosuite`, `--resume`, ...).
Runs share `projects/after/<project>`, so run one at a time.

## Output

`results/<project>[__<run-name>]/<class>/`

| File | Content |
|---|---|
| `original_java_code.java` | the class before |
| `improved_java_code.java` | the last generated version |
| `accepted_java_code.java` | the version that compiles and passes all tests, if any |
| `metrics` | JSON: plan, tests used, outcome and feedback of every round, token usage |

`summary.json` in the run folder is written by `evaluation.measure`.

## Layout

| Path | Role |
|---|---|
| `refAgent/main.py` | pipeline and command line |
| `refAgent/agents.py`, `refAgent/prompt.py` | the four agents and their prompts |
| `refAgent/LLM.py` | chat client |
| `refAgent/project_tools.py` | Maven, jdeps dependency graph, EvoSuite |
| `refAgent/java_metrics_calculator.py` | per-class metrics from DesigniteJava |
| `evaluation/measure.py` | rates and smell counts of a finished run |

## License

MIT
