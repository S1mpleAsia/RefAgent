from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    API_KEY: str
    MODEL_NAME: str
    REASONING_EFFORT: str = ""   # "low" | "medium" | "high" for reasoning models; empty = server default

    PLANNER_MAX_TOKENS: int = 32000
    REFRACTORING_GENERATOR_MAX_TOKENS: int = 32000
    COMPILER_MAX_TOKENS: int = 32000
    TEST_MAX_TOKENS: int = 32000
