import contextlib
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

CONFIG_PREFIX = "mongo-transfer-"
TOOLS = ("mongodump", "mongorestore", "mongoexport", "mongoimport")
FORMATS = {".json": "json", ".csv": "csv", ".bson": "bson"}
EXTERNAL_AUTH = {"MONGODB-X509", "MONGODB-AWS", "MONGODB-OIDC", "GSSAPI", "PLAIN"}


def find_tools_dir(preferred=None):
    which = shutil.which("mongodump")
    app_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    dirs = [preferred, app_dir, which and os.path.dirname(which), r"C:\tools\mongodb-tools\bin",
            *sorted(glob.glob(r"C:\Program Files\MongoDB\Tools\*\bin"), reverse=True)]
    for d in dirs:
        if d and all(os.path.isfile(os.path.join(d, t + ".exe")) for t in TOOLS):
            return d
    return None


def strip_db(uri):
    """URI 帶資料庫會跟 --db 衝突，移到 authSource 以保留原本的驗證來源；
    沒寫 authSource 時 mongo tools 會拿 --db 當驗證來源，所以補上 driver 預設的 admin
    （SRV 交給 TXT 紀錄；外部驗證機制要用 $external，交給 driver）"""
    scheme, sep, rest = uri.partition("://")
    rest, _, query = rest.partition("?")
    hosts, _, db = rest.partition("/")
    params = [p for p in query.split("&") if p]
    opts = {k.lower(): v for k, _, v in (p.partition("=") for p in params)}
    use_admin = ("@" in hosts and not scheme.endswith("+srv")
                 and opts.get("authmechanism", "").upper() not in EXTERNAL_AUTH)
    source = db or ("admin" if use_admin else "")
    if source and "authsource" not in opts:
        params.append(f"authSource={source}")
    return f"{scheme}{sep}{hosts}/" + ("?" + "&".join(params) if params else "")


def mask_credentials(text):
    """mongo tools 連線失敗時會印出含帳密的完整 URI"""
    return re.sub(r"(mongodb(?:\+srv)?://)[^/\s]*@", r"\1***@", text)


def write_config(uri):
    """URI 寫進暫存 --config 檔，避免密碼出現在命令列（工作管理員看得到）"""
    fd, path = tempfile.mkstemp(prefix=CONFIG_PREFIX, suffix=".yaml")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"uri: {json.dumps(strip_db(uri))}\n")
    return path


def cleanup_configs(min_age=60):
    """程式被強制結束時會留下含明文 URI 的 --config 檔；剛建立的可能屬於另一個執行中的視窗，先略過"""
    for p in Path(tempfile.gettempdir()).glob(CONFIG_PREFIX + "*.yaml"):
        with contextlib.suppress(OSError):
            if time.time() - p.stat().st_mtime > min_age:
                p.unlink()


def safe_filename(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)


def _base_name(path):
    name = Path(path).name
    return name[:-3] if name.lower().endswith(".gz") else name


def file_format(path):
    """只有 BSON 接受 .gz：mongoimport 不能讀壓縮檔"""
    fmt = FORMATS.get(Path(_base_name(path)).suffix.lower())
    return fmt if fmt == "bson" or not path.lower().endswith(".gz") else None


def coll_from_file(path):
    name = _base_name(path)
    return name.rsplit(".", 1)[0] if file_format(path) else name


def is_json_array(path):
    with open(path, "rb") as f:
        return f.read(4096).lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"[")


def flatten_keys(docs):
    keys = {}

    def walk(doc, prefix):
        for k, v in doc.items():
            if isinstance(v, dict) and v:
                walk(v, f"{prefix}{k}.")
            else:
                keys[prefix + k] = None

    for d in docs:
        walk(d, "")
    return list(keys)


def export_args(db, coll, fmt, out_dir, query="", fields="", json_array=False, pretty=False, gzip=False):
    args = ["--db", db, "--collection", coll] + (["--query", query] if query else [])
    if fmt == "bson":
        return "mongodump", args + ["--out", out_dir] + ["--gzip"] * gzip
    args += ["--out", str(Path(out_dir) / f"{safe_filename(coll)}.{fmt}")]
    if fmt == "csv":
        return "mongoexport", args + ["--type=csv", "--fields", fields]
    return "mongoexport", args + ["--jsonArray"] * json_array + ["--pretty"] * pretty


def import_args(db, coll, path, drop=False, mode="insert"):
    fmt = file_format(path)
    args = ["--db", db, "--collection", coll] + ["--drop"] * drop
    if fmt == "bson":
        return "mongorestore", args + ["--gzip"] * path.lower().endswith(".gz") + [path]
    args += ["--file", path, "--mode", mode]
    if fmt == "csv":
        return "mongoimport", args + ["--type=csv", "--headerline"]
    return "mongoimport", args + ["--jsonArray"] * is_json_array(path)
