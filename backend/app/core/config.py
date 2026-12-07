"""Application configuration (12-factor, env-driven)."""
import ipaddress
from functools import lru_cache
from typing import Dict, List, Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.origins import require_public_origin

# Published values that must never be accepted in production. They are intentionally
# case-insensitive; a "Dev-Secret-Change-Me" is no safer than the original.
#: Values that name a *shared bypass* rather than a secret. INTERNAL_API_TOKEN is sent by the
#: Next.js proxy to skip rate limiting during a build; the published default is not a secret.
INSECURE_INTERNAL_TOKENS = frozenset({"dev-internal-render-token"})

INSECURE_SECRETS = frozenset({
    "dev-secret-change-me",
    "test-secret-key-not-for-production",
    "changeme",
    "change-me",
    "secret",
    "password",
})

#: Substrings that identify a *template* or *demonstration* secret by its posture rather than by
#: its exact value. The repository shipped several spellings of the same placeholder over its
#: history (``change-me``, ``please-use-openssl-rand-hex``, ``not-for-production``); an exact-match
#: deny-list can only ever catch the spellings someone remembered to list, which is exactly how a
#: published placeholder reached production while a length check alone was satisfied. Matching the
#: *shape* closes every spelling at once and cannot reject a genuine random secret, because none of
#: these markers occur by accident in 32+ random characters.
PLACEHOLDER_SECRET_MARKERS = (
    "change-me", "change_me", "changeme",
    "replace-me", "replace_me", "replaceme",
    "please-use", "openssl-rand-hex",
    "your-secret", "your_secret", "yoursecret",
    "not-for-production", "not_for_production", "notforproduction",
    "placeholder", "insecure", "example-secret", "sample-secret",
)


def secret_problem(value: str) -> Optional[str]:
    """Why ``value`` cannot be a production signing secret, or ``None`` when it can.

    Returns a *reason*, never the value, so an exception message or a log line can name the
    problem without disclosing the secret. A value must be non-empty, at least 32 characters,
    not a published development value, and not shaped like a template/placeholder. The checkout
    is intentionally posture-based: a signed-off deployment secrets value can be rotated without
    a code change, so the only stable contract is what a real secret looks like.
    """
    text = (value or "").strip()
    if not text:
        return "is empty"
    if len(text) < 32:
        return "is shorter than 32 characters"
    low = text.lower()
    if low in INSECURE_SECRETS:
        return "is a published development value"
    for marker in PLACEHOLDER_SECRET_MARKERS:
        if marker in low:
            return "looks like a placeholder, not a generated secret"
    return None


#: The transports ``EMAIL_PROVIDER`` may select. Exactly these two, lower-case, nothing else:
#: the dispatcher must never guess a provider from which credentials happen to be present.
VALID_EMAIL_PROVIDERS = frozenset({"smtp", "gmail_api"})


def normalize_origin(raw: str) -> str:
    """Turn a CORS entry into ``scheme://host[:port]`` form, or "" when it is unusable.

    Dashboards and copied connection snippets routinely yield bare hostnames. A browser's
    ``Origin`` header always carries a scheme, so a bare hostname can never match; it is
    upgraded to https instead of being silently ignored.
    """
    entry = (raw or "").strip().strip('"').strip("'").rstrip("/").strip()
    if not entry:
        return ""
    if entry == "*":
        return "*"
    if entry.startswith(("http://", "https://")):
        return entry
    if "://" in entry:                      # e.g. ws:// - not a browser origin
        return ""
    return f"https://{entry}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Scholara"
    environment: str = "development"
    api_v1_prefix: str = "/api/v1"
    secret_key: str = "dev-secret-change-me"
    access_token_expire_minutes: int = 720
    algorithm: str = "HS256"

    database_url: str = "sqlite:///./data/scholara.db"
    # Supabase Session Pooler is the production target. These values keep a single
    # Render web instance, its Celery worker and one-off migration jobs comfortably
    # inside a small Supabase pool. Override per service if concurrency is raised.
    db_connect_timeout: int = 10
    db_pool_size: int = 3
    db_max_overflow: int = 2
    db_pool_timeout: int = 30
    db_pool_recycle: int = 180
    db_sslmode: str = ""                     # empty => Supabase URLs get "require"
    cors_origins: str = "*"
    # Deployment documents historically used APP_ENV and ALLOWED_ORIGINS. They are read so a
    # mismatch is detected and reported at startup instead of being silently ignored.
    app_env: str = ""
    allowed_origins: str = ""
    # A regex for extra allowed origins (sandbox previews). Empty by default: a pattern
    # like https://.*\.e2b\.app lets *any* sandbox on the internet call the API, so it
    # must be an explicit, per-environment decision rather than a built-in.
    cors_origin_regex: str = ""
    public_site_url: str = "http://localhost:3000"
    #: Comma-separated CIDRs of reverse proxies whose X-Forwarded-For chain may be trusted.
    #: Empty (the safe default) means the direct ASGI peer is the only client identity and
    #: every caller behind a proxy shares one rate-limit bucket.
    trusted_proxies: str = ""

    # --- infrastructure ---------------------------------------------------
    redis_url: str = ""                      # empty => in-process fallback (dev only)
    redis_socket_connect_timeout: float = 3.0
    redis_socket_timeout: float = 3.0
    redis_health_check_interval: int = 30
    cache_key_prefix: str = "scholara:"
    rate_limit_enabled: bool = True
    # Shared secret the Next.js server sends on server-side rendering calls so a build is
    # not rate-limited by its own backend. Never exposed to the browser.
    internal_api_token: str = "dev-internal-render-token"
    scheduler_enabled: bool = True           # in-process jobs when Celery is absent
    allow_in_process_scheduler_in_production: bool = False
    celery_broker_url: str = ""              # set => run workers instead
    celery_result_backend: str = ""          # optional; unset => Celery ignores results

    # --- private document storage ----------------------------------------
    storage_backend: str = "local"           # "local" | "s3"
    storage_dir: str = "./data/private"
    signed_url_ttl_seconds: int = 300
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_region: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""

    # --- auth hardening ---------------------------------------------------
    #: DATA_MANAGER decides whether a claim becomes verified fact, so it carries the same
    #: second-factor requirement as the roles above it (Campaign 26). The approval endpoints add a
    #: further check (``require_reviewer``) that does not depend on this setting at all.
    mfa_required_roles: str = "ADMIN,DATA_MANAGER,SENIOR_COUNSELOR"
    mfa_issuer: str = "Scholara"
    # How long a half-authenticated login may be finished with a second factor. Short by
    # design: the challenge token proves only "this password was correct".
    mfa_challenge_ttl_seconds: int = 300
    mfa_recovery_code_count: int = 8
    # Demo/staff seed data creates well-known accounts with a published password and a TOTP
    # secret that is checked into this repository. Production must never do that, so seeding
    # users is opt-in and additionally refused when ENVIRONMENT=production.
    dev_seed_enabled: bool = True

    # --- retrieval / embeddings -------------------------------------------
    embedding_model: str = "text-embedding-3-small"

    admin_email: str = "admin@scholara.com.bd"
    admin_password: str = "Admin@12345"
    # Passwords that appear verbatim in this repository (seed data, README, the old login
    # screen). They are refused at the production login endpoint: a credential that ships with
    # the source is public, and treating it as a password is how a back office gets owned.
    # This must list *every* password the demo seed writes (app/seed.py) - one omission is a
    # usable production credential for the account that still holds it.
    published_passwords: str = "Admin@12345,Senior@12345,Counselor@123,Data@12345"

    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_verify_token: str = "scholara-verify-token"
    whatsapp_app_secret: str = ""

    # --- outbound email (Gmail SMTP or any STARTTLS relay) ------------------
    # Left empty on purpose: no host means "not configured", and the email service then
    # reports that honestly instead of pretending a message was delivered. The sender
    # address defaults to the authenticated account, because Gmail rejects a From that
    # does not match (or is not an alias of) the account that logged in.
    smtp_host: str = ""
    smtp_port: int = 587
    # SMTP_USER is the name used in this project's docs; SMTP_USERNAME is accepted too, since
    # hosting dashboards and other frameworks use it. `smtp_login` picks whichever is set.
    smtp_user: str = ""
    smtp_username: str = ""
    smtp_password: str = ""
    # true => STARTTLS on the plaintext port (587, the Gmail recommendation).
    # false with smtp_ssl_port below => implicit TLS (465). One of the two must be on;
    # certificate verification is never disabled.
    smtp_use_tls: bool = True
    smtp_ssl: bool = False
    smtp_from_email: str = ""            # defaults to the authenticated account
    smtp_from_name: str = ""             # defaults to APP_NAME ("Scholara")
    smtp_timeout_seconds: float = 10.0   # connect + per-command socket timeout
    smtp_max_retries: int = 2            # additional attempts for transient failures only
    smtp_enabled: bool = True            # kill switch, separate from credentials

    # --- provider selection + Gmail API (HTTPS) -----------------------------
    # Render's Free plan blocks all outbound SMTP ports (smtp.gmail.com:587 fails with
    # "Network is unreachable"). The Gmail API sends over HTTPS (443), which is allowed.
    # EMAIL_PROVIDER chooses the transport explicitly; it defaults to "smtp" so nothing
    # changes for an existing deployment. There is deliberately no gmail->smtp auto-fallback:
    # that would silently recreate the Render failure and hide the real delivery status.
    email_provider: str = "smtp"        # "smtp" | "gmail_api"

    # A malformed dashboard value in either numeric Gmail setting must degrade *email*, not stop
    # the whole API from importing: a Render typo ("GMAIL_TIMEOUT_SECONDS=15s") previously raised
    # a pydantic ValidationError during Settings construction, which is a boot failure, whereas
    # the SMTP knobs tolerate the same mistake. Malformed values therefore fall back to the
    # documented default and the selected provider stays usable; nothing secret is involved.
    @field_validator("gmail_timeout_seconds", "gmail_max_retries", mode="before")
    @classmethod
    def _tolerant_gmail_number(cls, value: object, info) -> object:  # noqa: ANN001 - pydantic hook
        defaults = {"gmail_timeout_seconds": 15.0, "gmail_max_retries": 2}
        if isinstance(value, bool) or value is None:
            return defaults[info.field_name]
        if isinstance(value, (int, float)):
            return value
        text = str(value).strip()
        try:
            return float(text) if info.field_name == "gmail_timeout_seconds" else int(text)
        except (TypeError, ValueError):
            return defaults[info.field_name]

    gmail_client_id: str = ""
    gmail_client_secret: str = ""
    gmail_refresh_token: str = ""       # from the owner's one-time OAuth consent
    gmail_sender_email: str = ""         # the Gmail mailbox that granted consent
    gmail_from_name: str = ""            # defaults to APP_NAME ("Scholara")
    gmail_token_uri: str = "https://oauth2.googleapis.com/token"
    gmail_api_base: str = "https://gmail.googleapis.com/gmail/v1"
    gmail_timeout_seconds: float = 15.0
    gmail_max_retries: int = 2

    facebook_page_id: str = ""
    facebook_page_access_token: str = ""
    meta_pixel_id: str = ""
    meta_capi_access_token: str = ""

    ga4_measurement_id: str = ""
    google_ads_conversion_id: str = ""
    google_site_verification: str = ""

    # ---- LLM providers for the grounded assistant (no OpenAI dependency) ----
    # All three speak the OpenAI-compatible /chat/completions wire format, so they are
    # interchangeable. Tried in `llm_provider_order`; the first configured one wins.
    llm_enabled: bool = True
    llm_provider_order: str = "grok,mistral,gemini"
    llm_timeout_seconds: float = 20.0
    llm_max_tokens: int = 700
    llm_temperature: float = 0.2

    xai_api_key: str = ""
    xai_model: str = "grok-4-fast-non-reasoning"
    # Meta deprecates Graph API versions on a rolling basis, so the version must not be
    # buried in five call sites. Overridable in the environment, which also lets the
    # conformance harness point the real client code at a local server.
    meta_graph_base_url: str = "https://graph.facebook.com/v21.0"
    xai_base_url: str = "https://api.x.ai/v1"

    mistral_api_key: str = ""
    mistral_model: str = "mistral-large-latest"
    mistral_base_url: str = "https://api.mistral.ai/v1"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"

    # ---- Embeddings for pgvector retrieval ----
    # Falls back to a deterministic local hashing vectoriser when no key is set, so the
    # vector path works everywhere. Width must match the column the migration created.
    embeddings_enabled: bool = True
    embedding_dim: int = 1024
    retrieval_dense_weight: float = 0.65   # dense vs lexical in the hybrid fusion
    retrieval_min_score: float = 0.10      # dense floor for a match with no shared vocabulary

    # ---- verification policy (core/verification_policy.py) ------------------
    # Applied at read time to every assistant retrieval path and public serializer. A record
    # older than this window is reported as not current, even if its own review date is in the
    # future; a record without a review date is allowed to rely on the age check alone unless
    # policy_require_review_date is switched on.
    policy_max_age_days: int = 365
    policy_require_review_date: bool = False
    # There is deliberately no switch that lets a secondary source (including the owner's own
    # website) make a record VERIFIED. That is a product rule, not a deployment preference.

    # ---- assistant domain gate (services/domain_gate.py) --------------------
    # Deterministic-first classification runs before retrieval and before any answer-generating
    # LLM call. The optional semantic tie-breaker exists only for the ambiguous band and can
    # never override an explicit refusal; it is off by default.
    domain_gate_enabled: bool = True
    domain_semantic_enabled: bool = False
    domain_allow_score: float = 0.80       # at or above: clearly in scope
    domain_refuse_score: float = 0.30      # below: clearly out of scope, between: clarify

    # ---- secure assistant sessions (core/assistant_sessions.py, W4) ---------
    # A raw credential is 384 random bits and is only ever sent in an HttpOnly cookie.
    # The database stores a keyed hash. Idle expiry is checked on every request; the
    # absolute deadline never slides. Set ASSISTANT_SESSION_SECRET to separate this key
    # from SECRET_KEY; production refuses the published development default.
    assistant_session_secret: str = ""
    assistant_session_idle_minutes: int = 60
    assistant_session_absolute_hours: int = 720
    # Which embedding vendor to try first. Admin-editable at runtime.
    embedding_provider_order: str = "mistral,gemini"
    mistral_embed_model: str = "mistral-embed"
    gemini_embed_model: str = "gemini-embedding-001"

    @property
    def cors_origin_list(self) -> List[str]:
        """Allowed browser origins, normalised to scheme://host form.

        A browser sends ``Origin: https://scholara.example``; a CORS_ORIGINS entry of
        ``scholara.example`` therefore matches nothing and silently blocks every call
        from the site - which is exactly what a bare hostname in a dashboard produced.
        Bare entries are upgraded to https:// rather than ignored, because a value the
        operator clearly meant as an origin should work. The normalised list is logged
        at startup so the correction is visible.
        """
        if self.cors_origins.strip() == "*" and self.allowed_origins.strip():
            # A deployment that only set the legacy name should still work; validation
            # reports the mismatch rather than silently leaving CORS open.
            raw_origins = self.allowed_origins
        else:
            raw_origins = self.cors_origins
        if raw_origins.strip() == "*":
            return ["*"]
        origins: List[str] = []
        for raw in raw_origins.split(","):
            entry = normalize_origin(raw)
            if entry and entry not in origins:
                origins.append(entry)
        # The site's own origin is always allowed: it is already published in
        # PUBLIC_SITE_URL, and leaving it out of CORS_ORIGINS breaks every browser call
        # from the deployed frontend - which is exactly the failure this fixes.
        site = normalize_origin(self.public_site_url)
        if site and site not in origins:
            origins.append(site)
        return origins

    @property
    def cors_allows_any_origin(self) -> bool:
        return self.cors_origin_list == ["*"]

    @property
    def cors_allow_credentials(self) -> bool:
        """Never pair a wildcard origin with credentials.

        Starlette echoes the caller's Origin and sets Allow-Credentials when the list is
        ``["*"]``, which lets *any* website drive an authenticated session. This API
        authenticates with a bearer header, not cookies, so credentialed CORS is not
        needed and is disabled whenever every origin is allowed.
        """
        return not self.cors_allows_any_origin

    @property
    def trusted_proxy_networks(self):
        """Parsed TRUSTED_PROXIES. Invalid entries raise; startup validates them."""
        networks = []
        for raw in (self.trusted_proxies or "").split(","):
            entry = raw.strip()
            if not entry:
                continue
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError as exc:
                raise ValueError(f"TRUSTED_PROXIES contains an invalid CIDR: {entry!r}") from exc
        return networks

    def validate_deployment(self) -> None:
        """Fail closed on production configuration that would weaken W4.

        Called once at startup. ``APP_ENV``/``ALLOWED_ORIGINS`` are legacy spellings that
        the application never used; accepting them silently meant an operator could believe
        production mode was on while cookies were issued without ``Secure``.
        """
        try:
            _ = self.trusted_proxy_networks
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        env = (self.environment or "").strip().lower()
        app_env = (self.app_env or "").strip().lower()
        if app_env and app_env != env:
            raise RuntimeError(
                f"APP_ENV={self.app_env!r} contradicts ENVIRONMENT={self.environment!r}. "
                "Set ENVIRONMENT to the actual mode; APP_ENV is not read by the app."
            )

        legacy = (self.allowed_origins or "").strip()
        current = (self.cors_origins or "").strip()
        if legacy and current and current != "*" and legacy != current:
            raise RuntimeError(
                "ALLOWED_ORIGINS and CORS_ORIGINS are both set and disagree. "
                "Use CORS_ORIGINS only."
            )

        if env not in {"production", "prod"}:
            return

        # PUBLIC_SITE_URL is the origin used for absolute links in transactional email and as the
        # site's own CORS origin, so a wrong value is user-visible and, in the credentials case,
        # discloses a secret in every outbound message. It is checked FIRST and by name: the
        # https-loop below reports a CORS problem when the real fault is this variable, which
        # sends an operator to edit CORS_ORIGINS and leaves the actual defect in place.
        try:
            require_public_origin(
                self.public_site_url, environment=env, field="PUBLIC_SITE_URL"
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc

        if self.cors_allows_any_origin:
            raise RuntimeError(
                "CORS_ORIGINS is '*' in production. Set the deployed HTTPS origin(s); "
                "a wildcard would let any website call credentialed endpoints."
            )
        for origin in self.cors_origin_list:
            if not origin.startswith("https://"):
                raise RuntimeError(
                    f"Production CORS origin {origin!r} must use https://."
                )

        session_secret = (self.assistant_session_secret or "").strip()
        if not session_secret:
            raise RuntimeError(
                "ASSISTANT_SESSION_SECRET is required in production. Set a 32+ character "
                "random value; it is separate from SECRET_KEY."
            )
        for name, value in (("SECRET_KEY", (self.secret_key or "").strip()),
                            ("ASSISTANT_SESSION_SECRET", session_secret)):
            # Posture-based, not exact-match: the published placeholder family (including the
            # value this repository actually shipped in backend/.env.example) must be refused
            # however it is spelled. The reason never carries the value.
            problem = secret_problem(value)
            if problem is not None:
                raise RuntimeError(
                    f"{name} {problem}. Generate at least 32 random characters before "
                    "running in production, e.g. `python -c ''import secrets;"
                    "print(secrets.token_hex(32))''`."
                )

        # JWT verification is pinned to HS256. A configured algorithm other than HS256 is a
        # silent deviation from that contract (and an alg=none / RS256 confusion surface), so it
        # is refused at startup rather than negotiated at request time.
        algo = (self.algorithm or "").strip().upper()
        if algo and algo != "HS256":
            raise RuntimeError(
                "ALGORITHM must be HS256. JWT verification is pinned to HS256; any other value "
                "is refused rather than negotiated."
            )

        # The internal token exempts a request from *every* rate limit, including the strict
        # login rule. Its default value is in the repository, so leaving it unset in production
        # means anyone can send the header and skip the throttle that protects sign-in.
        internal = (self.internal_api_token or "").strip()
        if internal and internal in INSECURE_INTERNAL_TOKENS:
            raise RuntimeError(
                "INTERNAL_API_TOKEN is still the published development default. It exempts a "
                "request from every rate limit by header, so set a random value shared only "
                "with the frontend build."
            )

    @property
    def mfa_required_role_list(self) -> List[str]:
        return [r.strip().upper() for r in self.mfa_required_roles.split(",") if r.strip()]

    @property
    def published_password_list(self) -> List[str]:
        return [p for p in (x.strip() for x in self.published_passwords.split(",")) if p]

    # ---- outbound email ---------------------------------------------------
    def _effective(self, name: str):
        """A field value with the database overlay in front of it.

        The admin screen stores overrides in the database and `settings` applies them by
        intercepting attribute access on the dynamic wrapper. These SMTP helpers are
        *properties*, and a property runs on the base `Settings` object, so `self.smtp_host`
        always returns the environment value: a mailbox saved in Admin -> Configuration was
        silently ignored and email stayed "not configured" no matter what was entered. Every
        derived check therefore reads its inputs through here.
        """
        try:
            from app.core import runtime
            value = runtime.override(name)
            if value is not None:
                return value
        except Exception:
            pass                      # overlay unavailable: fall back to the environment
        return getattr(self, name)

    @property
    def smtp_login(self) -> str:
        """The authenticated mailbox: SMTP_USERNAME wins when both are present."""
        username = self._effective("smtp_username") or self._effective("smtp_user")
        return str(username or "").strip()

    @property
    def smtp_sender_email(self) -> str:
        """From address. Gmail requires it to be the account that authenticated."""
        return str(self._effective("smtp_from_email") or self.smtp_login or "").strip()

    @property
    def smtp_sender_name(self) -> str:
        return str(self._effective("smtp_from_name") or self.app_name or "Scholara").strip()

    @property
    def smtp_port_is_valid(self) -> bool:
        """A port outside 1-65535 means the configuration is wrong, so nothing is attempted.

        Deliberately not a pydantic validator: a typo in a hosting dashboard should degrade
        email (reported clearly) rather than take the whole API down at import time.
        """
        try:
            return 1 <= int(self._effective("smtp_port") or 0) <= 65535
        except (TypeError, ValueError):
            return False

    @property
    def smtp_missing(self) -> List[str]:
        """The keys that still need a value. Names only - never values."""
        missing: List[str] = []
        if not str(self._effective("smtp_host") or "").strip():
            missing.append("SMTP_HOST")
        if not self.smtp_login:
            missing.append("SMTP_USER")
        if not self._effective("smtp_password"):
            missing.append("SMTP_PASSWORD")
        if not self.smtp_port_is_valid:
            missing.append("SMTP_PORT")
        if not (self._effective("smtp_use_tls") or self._effective("smtp_ssl")):
            missing.append("SMTP_USE_TLS")
        return missing

    @property
    def smtp_configured(self) -> bool:
        return bool(self._effective("smtp_enabled")) and not self.smtp_missing

    # ---- Gmail API (HTTPS) transport --------------------------------------
    @property
    def email_provider_raw(self) -> str:
        """The configured value, normalised but *not* validated."""
        return str(self._effective("email_provider") or "").strip().lower()

    @property
    def email_provider_active(self) -> str:
        """The selected transport. Unknown values fall back to the safe default (smtp)."""
        value = self.email_provider_raw
        return value if value in VALID_EMAIL_PROVIDERS else "smtp"

    @property
    def email_provider_warning(self) -> str:
        """A secret-free complaint when EMAIL_PROVIDER holds an unrecognised value.

        The transport still degrades to "smtp" (never to a silent gmail->smtp swap, and never to
        an exception at request time), but a typo like ``EMAIL_PROVIDER=gmail`` used to be purely
        silent: on Render Free that means mail is routed to a port the platform firewalls, so the
        only symptom is a failed verification email much later. The value itself is deliberately
        not echoed back - an operator who pasted the wrong string into the wrong variable should
        not have it copied into a log.
        """
        raw = self.email_provider_raw
        if raw and raw not in VALID_EMAIL_PROVIDERS:
            return ("EMAIL_PROVIDER holds an unrecognised value; using the smtp transport instead. "
                    "Set it to exactly 'gmail_api' or 'smtp'.")
        return ""

    @property
    def gmail_credentials(self) -> Dict[str, str]:
        """The three OAuth values, with dashboard-pasted whitespace removed.

        A refresh token copied out of a browser or a terminal nearly always arrives with a trailing
        newline, and a Render "Edit variable" field will happily keep one. Pydantic stores it
        verbatim, so the presence check passed (the value was not empty) while the token request
        sent ``" <secret>\\n"`` and Google answered ``invalid_grant`` - reported as "the refresh
        token was revoked, expired, or the client id/secret is wrong", which sends the owner off to
        rotate healthy credentials. Stripping here makes what is *sent* match what was *meant*; the
        raw value stays untouched on ``Settings`` so nothing is lost.
        """
        return {
            "client_id": str(self._effective("gmail_client_id") or "").strip(),
            "client_secret": str(self._effective("gmail_client_secret") or "").strip(),
            "refresh_token": str(self._effective("gmail_refresh_token") or "").strip(),
        }

    @property
    def gmail_sender_address(self) -> str:
        return str(self._effective("gmail_sender_email") or "").strip()

    @property
    def gmail_sender_name(self) -> str:
        return str(self._effective("gmail_from_name") or self.app_name or "Scholara").strip()

    @property
    def gmail_missing(self) -> List[str]:
        """Keys still needed for the Gmail API transport (names only, never values)."""
        missing: List[str] = []
        if not str(self._effective("gmail_client_id") or "").strip():
            missing.append("GMAIL_CLIENT_ID")
        if not str(self._effective("gmail_client_secret") or "").strip():
            missing.append("GMAIL_CLIENT_SECRET")
        if not str(self._effective("gmail_refresh_token") or "").strip():
            missing.append("GMAIL_REFRESH_TOKEN")
        if not str(self._effective("gmail_sender_email") or "").strip():
            missing.append("GMAIL_SENDER_EMAIL")
        return missing

    @property
    def gmail_configured(self) -> bool:
        return not self.gmail_missing

    @property
    def email_configured(self) -> bool:
        """Whether the *selected* provider has everything it needs."""
        if self.email_provider_active == "gmail_api":
            return self.gmail_configured
        return self.smtp_configured

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith("postgres")

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() in {"production", "prod"}


@lru_cache
def get_settings() -> Settings:
    """The pure environment/.env view. Use this when you deliberately want to bypass the
    database overlay (the admin screen does, to show what each key would fall back to)."""
    return Settings()


class _DynamicSettings:
    """`Settings` with a database overlay in front of it.

    Credentials, the embedding provider and the retrieval weights are editable at runtime
    from the admin UI. Rather than rewrite every `settings.x` read - there are dozens, and
    missing one would silently keep using a stale value - attribute access is intercepted
    here. Keys on the `runtime.OVERRIDABLE` allowlist come from the database when set;
    everything else, including properties like `is_postgres`, falls straight through.
    """
    __slots__ = ()

    def __getattr__(self, name: str):
        if not name.startswith("_"):
            try:
                from app.core import runtime
                value = runtime.override(name)
                if value is not None:
                    return value
            except Exception:
                pass          # overlay unavailable (fresh install, migration running, ...)
        return getattr(get_settings(), name)

    def __setattr__(self, name: str, value) -> None:
        # Tests monkeypatch settings directly; keep that working by writing to the base.
        setattr(get_settings(), name, value)

    def __repr__(self) -> str:
        return f"<DynamicSettings {get_settings().app_name!r}>"


settings = _DynamicSettings()
