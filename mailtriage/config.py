import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
OUT_OF_SCOPE = "other"
ROOT = PACKAGE.parent


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _flag(name: str, default: str = "0") -> bool:
    return _env(name, default).lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    db_path: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    mail_user: str
    mail_password: str
    mail_address: str
    mail_tls: str
    poll_seconds: int
    require_auth: bool
    max_replies_per_hour: int
    sender_cooldown_hours: int
    retention_days: int
    model_name: str
    llm_url: str
    llm_model: str
    llm_timeout: float
    session_secret: str
    https_only: bool
    minutes_per_email: float


def load_settings() -> Settings:
    mail_tls = _env("MAIL_TLS", "ssl")
    if mail_tls not in {"ssl", "starttls", "none"}:
        raise SystemExit("MAIL_TLS must be ssl, starttls or none")
    if mail_tls == "none" and not _flag("INSECURE_LOCAL"):
        raise SystemExit("MAIL_TLS=none sends passwords in clear text; set INSECURE_LOCAL=1 for a local test server")
    address = _env("MAIL_ADDRESS", "support@demo.bank").lower()
    return Settings(
        db_path=_env("DB_PATH", str(ROOT / "mailtriage.db")),
        imap_host=_env("IMAP_HOST", "localhost"),
        imap_port=int(_env("IMAP_PORT", "993")),
        smtp_host=_env("SMTP_HOST", "localhost"),
        smtp_port=int(_env("SMTP_PORT", "465")),
        mail_user=_env("MAIL_USER", address),
        mail_password=_env("MAIL_PASSWORD"),
        mail_address=address,
        mail_tls=mail_tls,
        poll_seconds=int(_env("POLL_SECONDS", "30")),
        require_auth=_flag("REQUIRE_AUTH", "1"),
        max_replies_per_hour=int(_env("MAX_REPLIES_PER_HOUR", "120")),
        sender_cooldown_hours=int(_env("SENDER_COOLDOWN_HOURS", "24")),
        retention_days=int(_env("RETENTION_DAYS", "90")),
        model_name=_env("MODEL_NAME", "sentence-transformers/all-mpnet-base-v2"),
        llm_url=_env("LLM_URL").rstrip("/"),
        llm_model=_env("LLM_MODEL", "qwen2.5:1.5b"),
        llm_timeout=float(_env("LLM_TIMEOUT", "60")),
        session_secret=_env("SESSION_SECRET"),
        https_only=_flag("HTTPS_ONLY"),
        minutes_per_email=float(_env("MINUTES_PER_EMAIL", "4")),
    )


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    description: str
    action: str
    keywords: tuple[str, ...]
    examples: tuple[str, ...]
    template: str
    document: str | None

    @property
    def human(self) -> bool:
        return self.action == "human"


@dataclass(frozen=True)
class Org:
    name: str
    timezone: str
    business_days: tuple[str, ...]
    opens: str
    closes: str
    holidays: tuple[str, ...]


@dataclass(frozen=True)
class Rules:
    org: Org
    categories: dict[str, Category]
    out_of_scope: tuple[str, ...]

    @property
    def human_keys(self) -> set[str]:
        return {c.key for c in self.categories.values() if c.human}

    def keywords(self) -> dict[str, list[str]]:
        return {c.key: list(c.keywords) for c in self.categories.values()}

    @property
    def example_keys(self) -> set[str]:
        return {*self.categories, OUT_OF_SCOPE}

    def seed_examples(self) -> list[tuple[str, str]]:
        seeds = [(c.key, text) for c in self.categories.values() for text in c.examples]
        return seeds + [(OUT_OF_SCOPE, text) for text in self.out_of_scope]


def load_rules(path: Path = PACKAGE / "rules.toml") -> Rules:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    org = raw["org"]
    categories = {}
    for key, c in raw["categories"].items():
        if key == OUT_OF_SCOPE:
            raise ValueError(f"{OUT_OF_SCOPE} is reserved for out-of-scope examples")
        if c["action"] not in {"reply", "human"}:
            raise ValueError(f"{key}: action must be reply or human")
        document = c.get("document")
        if document and not (ROOT / "documents" / document).is_file():
            raise ValueError(f"{key}: document {document} not found")
        categories[key] = Category(
            key=key,
            label=c["label"],
            description=c["description"],
            action=c["action"],
            keywords=tuple(k.lower() for k in c["keywords"]),
            examples=tuple(c["examples"]),
            template=c["template"].strip() + "\n",
            document=document,
        )
    return Rules(
        org=Org(
            name=org["name"],
            timezone=org["timezone"],
            business_days=tuple(org["business_days"]),
            opens=org["opens"],
            closes=org["closes"],
            holidays=tuple(org["holidays"]),
        ),
        categories=categories,
        out_of_scope=tuple(raw["out_of_scope"]["examples"]),
    )


@dataclass(frozen=True)
class Thresholds:
    t: float = 0.45
    t_low: float = 0.35
    t_strict: float = 0.55
    margin: float = 0.04
    human_gap: float = 0.05
    kw_min_hits: int = 2


THRESHOLDS_FILE = PACKAGE / "thresholds.json"


def load_thresholds() -> Thresholds:
    if THRESHOLDS_FILE.is_file():
        return Thresholds(**json.loads(THRESHOLDS_FILE.read_text()))
    return Thresholds()
