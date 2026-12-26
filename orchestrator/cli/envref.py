"""Single source of truth for environment variables (rendered into docs and .env.example checks)."""

VARIABLES = [
    ("ACR_HOME", "<install dir>", "Root containing skills/, models/, profiles/, policies/, wrappers/."),
    ("ACR_PROFILE", "balanced", "Default profile for `review`, `serve` and `health`."),
    ("ACR_POLICY", "(from profile)", "Override the review policy."),
    ("ACR_MODEL_HOST", "(from profile)", "Model runtime base URL, e.g. http://llm-runtime:11434."),
    ("ACR_SMALL_MODEL", "(from profile)", "Small-tier model (registry id or runtime ref)."),
    ("ACR_LARGE_MODEL", "(from profile)", "Large-tier model."),
    (
        "ACR_CLASSIFIER_MODEL",
        "(from profile)",
        "Classifier model for `acr classify` (default: the profile's `[classifier] model`, else its small model).",
    ),
    (
        "ACR_CLASSIFIERS_DIRS",
        "(none)",
        "Extra classifier directories (os.pathsep list), searched after the built-ins and the image's, before "
        "/etc/acr/classifiers.d; a later manifest with the same id wins.",
    ),
    ("ACR_MEMORY_BUDGET_MB", "(from profile)", "Override the profile's model memory budget (router refuses models that need more)."),
    ("ACR_WRAPPER", "(from profile)", "Wrapper id: ollama, llama-cpp, cli, example-echo."),
    (
        "ACR_MIN_CONFIDENCE",
        "(from policy; low)",
        "Report and gate only findings at or above this confidence (low, medium, high). "
        "`--min-confidence` overrides it; it overrides the policy's `[gate] min_confidence`.",
    ),
    ("ACR_SKILLS", "(from profile)", "Comma list of skill ids or globs to run instead of the profile's, e.g. `security.*`."),
    (
        "ACR_SKILLS_DIRS",
        "",
        "Extra skill directories (os.pathsep list), added to the built-in skills, the image's `/usr/local/share/acr/skills.d` "
        "and the mounted `/etc/acr/skills.d`.",
    ),
    ("ACR_AGENT", "", "Review agent for `acr review` when `--agent` is not given (see `acr agents`)."),
    ("ACR_AGENTS_DIRS", "", "Extra agent directories (os.pathsep list), added like `ACR_SKILLS_DIRS`."),
    (
        "ACR_MCP_DIRS",
        "",
        "Extra MCP tool directories (os.pathsep list), added like `ACR_SKILLS_DIRS`. Tools are code: use folders you trust.",
    ),
    (
        "ACR_INSTRUCTIONS_DIR",
        "/etc/acr/instructions.d",
        "Mounted team review instructions: every `*.md` / `*.txt` file here is added to the model prompt, after the image's "
        "`/usr/local/share/acr/instructions.d` (README files ignored).",
    ),
    ("ACR_INSTRUCTIONS", "", "Inline team review instructions, added after the directory and `--instructions` files."),
    ("ACR_ALLOWED_HOSTS", "", "Extra hosts wrappers may contact (comma list). Loopback and compose names are always allowed."),
    ("ACR_ALLOW_PROXY", "0", "Set to 1 to let wrapper traffic use HTTP(S)_PROXY. Off by default."),
    ("ACR_CACHE_DIR", ".acr-cache", "Completion cache directory."),
    ("ACR_RUN_URL", "", "CI run URL recorded in results and linked from review comments (the GitHub action sets it)."),
    ("ACR_DOCS_BASE", "<project>/blob/v<version>/docs/generated", "Where rule documentation links point (e.g. an internal mirror)."),
    ("ACR_REVISION", "", "Source revision recorded in results (traceability)."),
    ("ACR_REPOSITORY", "", "Repository URI recorded in results."),
    ("ACR_BIND", "127.0.0.1", "`serve` bind address (compose sets 0.0.0.0 inside the container)."),
    ("ACR_PORT", "8088", "`serve` port."),
    ("ACR_MAX_BODY_BYTES", "2097152", "`serve` maximum request size."),
    (
        "ACR_MAX_DRAIN_BYTES",
        "33554432",
        "`serve` reads and discards oversized bodies up to this size so clients get HTTP 413; larger ones are cut off.",
    ),
    ("ACR_MAX_CONCURRENT_REVIEWS", "2", "`serve` concurrent review limit (excess gets HTTP 429)."),
    ("ACR_ALLOWED_PROFILES", "fast,balanced,deep,offline", "Profiles `serve` accepts per request."),
    ("ACR_CLI_COMMAND", "", "argv for the `cli` wrapper when not set in the profile."),
    ("ACR_LLAMA_API_KEY", "", "Bearer token for the llama-cpp wrapper, only if the server requires one."),
    ("LLM_HOST", "", "Legacy alias of ACR_MODEL_HOST (Firefly ReviewGate compatibility)."),
    ("LLM_MODEL", "", "Legacy alias of ACR_SMALL_MODEL (Firefly ReviewGate compatibility)."),
]
