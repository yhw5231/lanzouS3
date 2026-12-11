"""Transactional SQL access shared by SQLite, MySQL and PostgreSQL."""
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet
from sqlalchemy import (BigInteger, Column, Float, Index, Integer, MetaData, String,
                        Table, Text, create_engine, event, inspect, text)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.engine import URL, make_url


def schema(dialect):
    metadata = MetaData()
    long_text = Text().with_variant(LONGTEXT(), "mysql")

    def col(name, kind, primary=False, default=None):
        return Column(name, kind, primary_key=primary, nullable=False, server_default=default)

    def table(name, *columns):
        return Table(name, metadata, *columns, mysql_engine="InnoDB", mysql_charset="utf8mb4",
                     mysql_collate="utf8mb4_0900_bin")

    table("settings", col("key", String(191), True), col("value", long_text))
    table("sessions", col("token", String(128), True), col("csrf", String(128)), col("expires", Float(53)))
    table("buckets", col("name", String(63), True), Column("folder_id", String(191), unique=True, nullable=False),
          col("created", String(40)), col("parent_id", BigInteger, default="-1"))
    key_primary = dialect != "mysql"
    key_type = String(1024, collation="C" if dialect == "postgresql" else None)
    table("objects", col("bucket", String(63), True), col("key", key_type, key_primary),
          col("file_id", String(255)), col("remote_name", Text), col("size", BigInteger),
          col("etag", String(128)), col("content_type", Text), col("metadata", long_text),
          col("modified", String(40)), col("status", String(16), default="available"),
          col("missing_scans", Integer, default="0"), col("checked_at", String(40), default=""),
          col("key_hash", String(64), dialect == "mysql", default=""))
    table("uploads", col("id", String(64), True), col("bucket", String(63)), col("key", key_type),
          col("content_type", Text), col("metadata", long_text), col("created", Float(53)))
    table("parts", col("upload_id", String(64), True), col("number", Integer, True),
          col("path", Text), col("size", BigInteger), col("etag", String(128)))
    table("garbage", col("file_id", String(255), True), col("bucket", String(63), default=""),
          col("folder_id", String(191), default=""), col("missing_scans", Integer, default="0"))
    table("bucket_folders", col("bucket", String(63)), col("folder_id", String(191), True),
          col("parent_id", BigInteger), col("created", String(40)))
    table("object_segments", col("bucket", String(63), True), col("key", key_type, key_primary),
          col("number", Integer, True), col("file_id", String(255)), col("remote_name", Text),
          col("folder_id", String(191)), col("size", BigInteger), col("md5", String(32)),
          col("present", Integer, default="1"), col("checked_at", String(40), default=""),
          col("key_hash", String(64), dialect == "mysql", default=""))
    table("remote_files", col("file_id", String(255), True), col("bucket", String(63), True),
          col("folder_id", String(191)), col("remote_name", Text), col("payload", long_text), col("seen_at", String(40)))
    table("remote_syncs", col("bucket", String(63), True), col("checked_at", String(40), default=""),
          col("attempted_at", String(40), default=""), col("folder_count", Integer, default="0"),
          col("file_count", Integer, default="0"), col("error", String(500), default=""))
    table("direct_clients", col("id", String(64), True), col("token_hash", String(64)),
          col("name", String(128)), col("bucket", String(63)), col("created", Float(53)), col("expires", Float(53)))
    table("direct_uploads", col("id", String(64), True), col("client_id", String(64)),
          col("request_id", String(64)), col("bucket", String(63)), col("key", key_type),
          col("size", BigInteger), col("etag", String(32)), col("content_type", Text), col("metadata", long_text),
          col("created", Float(53)), col("expires", Float(53)), col("state", String(16)),
          col("cleanup_after", Float(53), default="0"), col("result", long_text))
    table("direct_parts", col("upload_id", String(64), True), col("number", Integer, True),
          col("folder_id", String(191)), col("remote_name", String(191)), col("size", BigInteger),
          col("byte_offset", BigInteger), col("md5", String(32)), col("file_id", String(255), default=""))
    Index("direct_client_request", metadata.tables["direct_uploads"].c.client_id,
          metadata.tables["direct_uploads"].c.request_id, unique=True)
    for name, tab, columns in (
        ("segments_folder", "object_segments", ["folder_id"]),
        ("remote_files_bucket_folder", "remote_files", ["bucket", "folder_id"]),
        ("garbage_folder", "garbage", ["folder_id"]),
        ("folders_bucket", "bucket_folders", ["bucket", "created"]),
        ("segments_bucket_file", "object_segments", ["bucket", "file_id"]),
        ("remote_files_folder", "remote_files", ["folder_id"]),
        ("remote_files_id", "remote_files", ["file_id"]),
        ("direct_parts_folder", "direct_parts", ["folder_id"]),
        ("direct_uploads_state", "direct_uploads", ["state", "expires"]),
    ):
        Index(name, *(metadata.tables[tab].c[column] for column in columns))
    return metadata


class Row:
    def __init__(self, row):
        self.row, self.mapping = row, row._mapping

    def __getitem__(self, key):
        return self.row[key] if isinstance(key, int) else self.mapping[key]

    def keys(self):
        return self.mapping.keys()


class Result:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        row = self.result.fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        return [Row(row) for row in self.result.fetchall()]

    def __iter__(self):
        return (Row(row) for row in self.result)


class Connection:
    def __init__(self, connection, metadata):
        self.connection, self.metadata = connection, metadata
        self.dialect = connection.dialect.name

    def sql(self, query):
        query = query.strip()
        replace = re.match(r"INSERT OR REPLACE INTO\s+(\w+)\s*\(([^)]*)\)(.*)", query, re.I | re.S)
        ignore = re.match(r"INSERT OR IGNORE INTO\b", query, re.I)
        if replace:
            table, raw_columns, tail = replace.groups()
            columns = [column.strip() for column in raw_columns.split(",")]
            conflict = [column.name for column in self.metadata.tables[table].primary_key]
            updates = [column for column in columns if column not in conflict]
            query = f"INSERT INTO {table} ({raw_columns}){tail}"
            if self.dialect == "mysql":
                query += " ON DUPLICATE KEY UPDATE " + ",".join(f"{column}=VALUES({column})" for column in updates)
            else:
                query += f" ON CONFLICT ({','.join(conflict)}) DO UPDATE SET "
                query += ",".join(f"{column}=excluded.{column}" for column in updates)
        elif ignore:
            query = re.sub(r"^INSERT OR IGNORE INTO", "INSERT INTO", query, flags=re.I)
            if self.dialect == "mysql":
                # Only duplicate keys are ignored; truncation and other errors remain errors.
                table = re.match(r"INSERT INTO\s+(\w+)", query, re.I)[1]
                column = next(iter(self.metadata.tables[table].primary_key)).name
                query += f" ON DUPLICATE KEY UPDATE {table}.{column}={table}.{column}"
            else:
                # SQLite's INSERT SELECT parser needs WHERE before ON CONFLICT.
                if re.search(r"\bSELECT\b", query, re.I) and not re.search(r"\bWHERE\b", query, re.I):
                    query += " WHERE 1=1"
                query += " ON CONFLICT DO NOTHING"
        if self.dialect == "mysql":
            query = re.sub(r"ON CONFLICT\s*\([^)]*\)\s*DO UPDATE SET", "ON DUPLICATE KEY UPDATE", query, flags=re.I)
            query = re.sub(r"excluded\.([A-Za-z_]\w*)", r"VALUES(\1)", query)
        # key is reserved by MySQL. Quoting everywhere also keeps PostgreSQL portable.
        quote = chr(96) if self.dialect == "mysql" else chr(34)
        # Leave literals, existing quotes, :key binds and the KEY keyword intact.
        tokens = r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|(?<![:\w])key\b"
        query = re.sub(tokens, lambda match: quote + "key" + quote if match[0] == "key" else match[0], query)
        return query

    @staticmethod
    def parameters(query, parameters):
        if isinstance(parameters, dict):
            return query, parameters
        values = tuple(parameters or ())
        names, output, quoted = [], [], None
        for char in query:
            if quoted:
                output.append(char)
                if char == quoted:
                    quoted = None
            elif char in (chr(39), chr(34), chr(96)):
                quoted = char
                output.append(char)
            elif char == "?":
                name = f"p{len(names)}"
                names.append(name)
                output.append(":" + name)
            else:
                output.append(char)
        if len(names) != len(values):
            raise ValueError("SQL parameter count mismatch")
        return "".join(output), dict(zip(names, values))

    def execute(self, query, parameters=()):
        query, values = self.parameters(self.sql(query), parameters)
        return Result(self.connection.execute(text(query), values))

    def executemany(self, query, rows):
        rows = list(rows)
        if not rows:
            return None
        query = self.sql(query)
        if not isinstance(rows[0], dict):
            original = query
            query, _ = self.parameters(original, rows[0])
            rows = [self.parameters(original, row)[1] for row in rows]
        return Result(self.connection.execute(text(query), rows))


class Database:
    def __init__(self, directory: Path, url=""):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "gateway.sqlite3"
        key_path = self.directory / "master.key"
        try:
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(Fernet.generate_key())
        self.cipher = Fernet(key_path.read_bytes())
        parsed = make_url(url) if url else URL.create("sqlite", database=str(self.path))
        drivers = {"postgres": "postgresql+psycopg", "postgresql": "postgresql+psycopg", "mysql": "mysql+pymysql"}
        parsed = parsed.set(drivername=drivers.get(parsed.drivername, parsed.drivername))
        if parsed.drivername not in {"sqlite", "sqlite+pysqlite", "postgresql+psycopg", "mysql+pymysql"}:
            raise ValueError("DATABASE_URL supports SQLite, MySQL (pymysql), or PostgreSQL (psycopg)")
        self.engine = create_engine(parsed, pool_pre_ping=True, pool_recycle=1800, hide_parameters=True)
        self.dialect = self.engine.dialect.name
        if self.dialect == "sqlite":
            self.path = Path(parsed.database) if parsed.database and parsed.database != ":memory:" else None

            @event.listens_for(self.engine, "connect")
            def setup_sqlite(connection, _):
                cursor = connection.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()
        else:
            self.path = None
        self.metadata = schema(self.dialect)
        self.initialize()

    @contextmanager
    def connect(self):
        with self.engine.begin() as connection:
            yield Connection(connection, self.metadata)

    def close(self):
        self.engine.dispose()

    def initialize(self):
        self.metadata.create_all(self.engine)
        # Existing SQLite databases upgrade in place. External backends use the same schema.
        inspector = inspect(self.engine)
        with self.connect() as db:
            for name in ("buckets", "objects", "object_segments", "garbage"):
                existing = {column["name"] for column in inspector.get_columns(name)}
                for column in self.metadata.tables[name].columns:
                    if column.name not in existing:
                        definition = str(column.type.compile(dialect=self.engine.dialect))
                        default = column.server_default.arg if column.server_default else ""
                        default = str(default).replace("'", "''")
                        db.execute(f"ALTER TABLE {name} ADD COLUMN {column.name} {definition} NOT NULL DEFAULT '{default}'")
            for name in ("objects", "object_segments"):
                for row in db.execute(f"SELECT bucket,key FROM {name} WHERE key_hash='' ").fetchall():
                    digest = hashlib.sha256(row["key"].encode()).hexdigest()
                    db.execute(f"UPDATE {name} SET key_hash=? WHERE bucket=? AND key=?", (digest, row["bucket"], row["key"]))
            db.execute("INSERT OR IGNORE INTO bucket_folders (bucket,folder_id,parent_id,created) SELECT name,folder_id,parent_id,created FROM buckets")
            db.execute("""INSERT OR IGNORE INTO object_segments(bucket,key,number,file_id,remote_name,folder_id,size,md5,key_hash)
                          SELECT o.bucket,o.key,1,o.file_id,o.remote_name,b.folder_id,o.size,
                                 CASE WHEN length(o.etag)=32 THEN o.etag ELSE '' END,o.key_hash
                          FROM objects o JOIN buckets b ON b.name=o.bucket""")
        for table in self.metadata.tables.values():
            for index in table.indexes:
                index.create(self.engine, checkfirst=True)

    def get(self, key, default=None, secret=False):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return default
        value = self.cipher.decrypt(row["value"].encode()).decode() if secret else row["value"]
        return json.loads(value)

    def set(self, key, value, secret=False):
        encoded = json.dumps(value, ensure_ascii=False)
        if secret:
            encoded = self.cipher.encrypt(encoded.encode()).decode()
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings (key,value) VALUES (?,?)", (key, encoded))

    def one(self, sql, args=()):
        with self.connect() as db:
            row = db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def all(self, sql, args=()):
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, args).fetchall()]
