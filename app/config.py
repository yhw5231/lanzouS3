import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("DATA_DIR", "data")))
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", "").strip())
    admin_password: str = field(default_factory=lambda: os.getenv("ADMIN_PASSWORD", ""))
    public_url: str = field(default_factory=lambda: os.getenv("PUBLIC_URL", "").rstrip("/"))
    secure_cookie: bool = field(default_factory=lambda: os.getenv("SECURE_COOKIE", "false").lower() == "true")
    session_hours: int = 12
    multipart_hours: int = 24
    maintenance_interval: float = 300
    remote_sync_interval: int = field(default_factory=lambda: max(0, int(os.getenv("REMOTE_SYNC_INTERVAL", "0"))))
    account_keepalive_interval: int = field(default_factory=lambda: max(0, int(os.getenv("ACCOUNT_KEEPALIVE_INTERVAL", "1800"))))
    direct_upload_enabled: bool = field(default_factory=lambda: os.getenv("DIRECT_UPLOAD_ENABLED", "false").lower() == "true")
