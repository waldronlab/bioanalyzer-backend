"""Default Gemini model names: the one place to change them.

Google retires models a year or so after release, and a retired default fails
on every call (or is silently routed to another model), so check
https://ai.google.dev/gemini-api/docs/deprecations before changing these.

scripts/cli.py repeats the two "gemini/..." names, because the CLI also runs
where the app's dependencies are not installed;
tests/test_default_gemini_models.py keeps them in step.
"""

# Google's own model ID, as the google.generativeai SDK expects it.
#
# Google's deprecations page (read 2026-12-28) says requests for
# gemini-2.5-flash are answered by gemini-3.5-flash-lite, at that model's price,
# since 2026-12-01. The name still works, but the 2.5 model no longer answers;
# LLMProviderManager.chat() returns the model that did as "model_version".
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

# The same model as LiteLLM and Paper-QA expect it.
DEFAULT_GEMINI_LITELLM_MODEL = f"gemini/{DEFAULT_GEMINI_MODEL}"


def gemini_model_id(name: str) -> str:
    """Google's model ID from any form used here ("gemini/x", "models/x", "x")."""
    return name.removeprefix("gemini/").removeprefix("models/")


# Vectors from different embedding models are not comparable. This is safe to
# change only because the vector store is in memory and rebuilt for each job,
# and Paper-QA names its on-disk index after the embedding model.
DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini/gemini-embedding-2"
