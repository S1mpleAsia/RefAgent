import re
from typing import Optional

from refAgent.LLM import OpenAILLM
from refAgent.prompt import REFACTORING_GENERATOR_PROMPT, PLANNER_PROMPT, COMPILER_PROMPT, TEST_SUMMARY_PROMPT
from settings import Settings

_config = Settings()


def extract_java(reply: str) -> str:
    """The largest fenced code block of a reply, or the reply itself."""
    blocks = re.findall(r"```(?:java)?[ \t]*\n(.*?)```", reply, re.S)
    if blocks:
        return max(blocks, key=len).strip() + "\n"
    return reply.replace("```java", "").replace("```", "").strip() + "\n"


class BaseAgent:
    def __init__(self, api_key: str, model: str, max_tokens: int):
        self.llm = OpenAILLM(api_key)
        self.model = model
        self.max_tokens = max_tokens

    def send(self, system_prompt: Optional[str], user_query: str) -> str:
        return self.llm.query_llm(system_prompt, user_query, model=self.model, max_tokens=self.max_tokens)


class PlannerAgent(BaseAgent):
    def __init__(self, api_key: str, model: str):
        super().__init__(api_key, model, _config.PLANNER_MAX_TOKENS)

    def analyze_methods(self, java_code: str, cko_metrics: str, dependents: str = "") -> str:
        dependents_block = (f"\n                Source code of the dependent classes (classes that use this class) :\n{dependents}\n"
                            if dependents else "")
        query = f"""
                For each method in the provided Java class :
                {java_code}

                Class CKO metrics :
                {cko_metrics}
                {dependents_block}
                Provide your response in a json format as follow :
                {{
                Method1: (yes, improvement instruction),
                Method2: No,
                Method3: (yes, improvement instruction)
                }}

                Avoid using natural lanquage explanation
                """
        return self.send(PLANNER_PROMPT, query)


class RefactoringGeneratorAgent(BaseAgent):
    def __init__(self, api_key: str, model: str):
        super().__init__(api_key, model, _config.REFRACTORING_GENERATOR_MAX_TOKENS)

    def run(self, user_query: str) -> str:
        return extract_java(self.send(REFACTORING_GENERATOR_PROMPT, user_query))


class CompilerAgent(BaseAgent):
    def __init__(self, api_key: str, model: str):
        super().__init__(api_key, model, _config.COMPILER_MAX_TOKENS)

    def summarize(self, build_errors: str, original_code: str, refactored_code: str) -> str:
        return self.send(COMPILER_PROMPT,
                         f"Compilation stderr:\n{build_errors}\n\nOriginal Java code :\n{original_code}.\n\n"
                         f"Refactored Relevant Java code:\n{refactored_code}")


class TestAgent(BaseAgent):
    def __init__(self, api_key: str, model: str):
        super().__init__(api_key, model, _config.TEST_MAX_TOKENS)

    def summarize(self, test_output: str, original_code: str, refactored_code: str) -> str:
        return self.send(TEST_SUMMARY_PROMPT,
                         f"Test stderr:\n{test_output}\n\nOriginal Java code:\n{original_code}\n\n"
                         f"Refactored Java code:\n{refactored_code}\n\nRespond in JSON as described.")
