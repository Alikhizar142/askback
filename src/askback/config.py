"""Settings live in ~/.askback/config.json; ASKBACK_<NAME> env vars override them."""
import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("ASKBACK_HOME", Path.home() / ".askback"))


@dataclass
class Config:
    access_token: str = ""
    app_secret: str = ""
    phone_number_id: str = ""
    owner: str = ""  # your own WhatsApp number, digits only, with country code
    verify_token: str = ""
    api_version: str = "v25.0"
    api_base: str = "https://graph.facebook.com"
    template_name: str = "hello_world"  # sent when WhatsApp's 24-hour window is closed
    template_lang: str = "en_US"

    @classmethod
    def load(cls) -> "Config":
        path = home() / "config.json"
        data = json.loads(path.read_text("utf-8")) if path.exists() else {}
        for f in fields(cls):
            data[f.name] = os.environ.get(f"ASKBACK_{f.name.upper()}", data.get(f.name, f.default))
        cfg = cls(**{f.name: data[f.name] for f in fields(cls)})
        cfg.owner = "".join(c for c in cfg.owner if c.isdigit())
        required = ("access_token", "app_secret", "phone_number_id", "owner", "verify_token")
        missing = [n for n in required if not getattr(cfg, n)]
        if missing:
            raise SystemExit(f"askback: missing settings: {', '.join(missing)}. Run: askback init")
        return cfg

    def save(self) -> Path:
        home().mkdir(parents=True, exist_ok=True)
        path = home() / "config.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2)
        os.chmod(path, 0o600)
        return path
