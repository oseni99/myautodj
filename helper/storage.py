"""Every file the helper makes is kept in a Cloudflare R2 bucket; the data folder is a cache of it.

Keys mirror the cache: DATA/<id>/drums.flac is tracks/<id>/drums.flac. Key-locked renders
(DATA/<id>/stretched/...) go under renders/ instead, so one bucket rule can expire them.
A file at the top of DATA (users.json) sits at the top of the bucket.
Without R2 keys (helper/r2.env) everything stays local, as before.
"""
import mimetypes
import os
import shutil
import threading
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).parent
DATA = Path(os.environ.get("MYDJ_DATA", ROOT / "data")).expanduser()
load_dotenv(ROOT / "r2.env")  # never overrides variables already set, so R2_BUCKET= turns R2 off
BUCKET = os.environ.get("R2_BUCKET")
ON = all(os.environ.get(k) for k in ("R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"))

if ON:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
    _s3 = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"], region_name="auto",
                       aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                       aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
                       config=Config(signature_version="s3v4"))
    print("R2 on: songs, stems and renders are kept in the bucket", flush=True)
else:
    print("R2 off (no keys in helper/r2.env): files stay on this Mac only", flush=True)


def key(path: Path) -> str:
    rel = path.relative_to(DATA)
    if len(rel.parts) == 1:
        return rel.as_posix()
    return ("renders/" if rel.parts[1:2] == ("stretched",) else "tracks/") + rel.as_posix()


def _size(path: Path) -> int | None:
    try:
        return _s3.head_object(Bucket=BUCKET, Key=key(path))["ContentLength"]
    except ClientError as e:
        if e.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return None
        raise


def put(path: Path) -> None:
    if ON:
        with _sending:
            with _pending_cv:
                check = _pending.pop(path, None)  # this upload covers a queued one; a later write queues it again
            try:
                ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                if path.suffix == ".json":  # read once: it's replaced often, so a size taken before reading can go stale
                    _s3.put_object(Bucket=BUCKET, Key=key(path), Body=path.read_bytes(), ContentType=ctype)
                else:
                    _s3.upload_file(str(path), BUCKET, key(path), ExtraArgs={"ContentType": ctype})
            except Exception:
                if check is not None:
                    put_later(path, check)
                raise


def sync(path: Path) -> bool:
    """Upload unless the bucket already has this file at the same size. True if uploaded."""
    if ON and _size(path) != path.stat().st_size:
        put(path)
        return True
    return False


def exists(path: Path) -> bool:
    return _size(path) is not None if ON else path.exists()


def ensure(path: Path) -> Path:
    """Download the file into the cache if it isn't there yet. A file the bucket lacks stays missing."""
    if ON and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f"{path.name}.{threading.get_ident()}.part")  # two threads may fetch the same file
        try:
            _s3.download_file(BUCKET, key(path), str(part))
            part.replace(path)
        except ClientError as e:
            part.unlink(missing_ok=True)
            if e.response["Error"]["Code"] not in ("404", "NoSuchKey"):
                raise
    return path


def url(k: str, expires: int = 3600) -> str:
    return _s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": k}, ExpiresIn=expires)


# meta.json is rewritten many times a minute; only its latest version needs to reach the bucket.
_pending: dict[Path, bool] = {}  # path -> skip it if the bucket already has it at the same size
_pending_cv = threading.Condition()
_sending = threading.RLock()  # uploader and delete call put while already holding this lock
_in_flight: Path | None = None


def put_later(path: Path, check: bool = False) -> None:
    if ON:
        with _pending_cv:
            _pending[path] = _pending.get(path, True) and check
            _pending_cv.notify()


def uploading(path: Path) -> bool:
    with _pending_cv:
        return path in _pending or path == _in_flight


def _uploader() -> None:
    global _in_flight
    while True:
        with _pending_cv:
            _pending_cv.wait_for(lambda: _pending)
            path, check = _pending.popitem()
            _in_flight = path
        try:
            with _sending:
                if path.exists():
                    (sync if check else put)(path)
        except Exception as e:  # tried again shortly; the next write would send it anyway
            print(f"R2 upload of {key(path)} failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(5)
            put_later(path, check)
        finally:
            _in_flight = None


if ON:
    threading.Thread(target=_uploader, daemon=True).start()


def delete(tid: str, original: Path) -> None:
    """Remove a song's files and renders from the bucket and cache. Its original moves to trash/<id>/ first,
    so a deleted song can be put back (a bucket rule empties trash/ after 30 days)."""
    if not ON:
        return
    with _pending_cv:
        for p in [p for p in _pending if DATA / tid in p.parents]:
            del _pending[p]
    with _sending:
        if original.exists():  # its queued upload was just dropped
            sync(original)
        if _size(original) is not None:  # an original that never reached the bucket has no copy to keep
            _s3.copy_object(Bucket=BUCKET, Key=f"trash/{tid}/{original.name}", CopySource={"Bucket": BUCKET, "Key": key(original)})
        for prefix in (f"tracks/{tid}/", f"renders/{tid}/"):
            for page in _s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
                if page.get("Contents"):
                    result = _s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": o["Key"]} for o in page["Contents"]]})
                    if result.get("Errors"):
                        raise OSError(f"R2 deletion failed: {result['Errors']}")
        folder = DATA / tid
        if folder.exists():
            shutil.rmtree(folder)  # selected uploads must find no source once _sending is released


def pull_metas() -> None:
    """Bring every song's meta.json into the cache, so an empty disk lists the whole library."""
    if not ON:
        return
    for page in _s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix="tracks/"):
        for o in page.get("Contents", []):
            parts = o["Key"].split("/")
            if len(parts) != 3 or parts[2] != "meta.json":
                continue
            path, t = DATA / parts[1] / "meta.json", o["LastModified"].timestamp()
            if not path.exists() or path.stat().st_mtime < t - 1:
                path.unlink(missing_ok=True)
                os.utime(ensure(path), (t, t))
            elif path.stat().st_mtime > t + 1:  # written after its last upload (helper stopped first)
                put_later(path)


def sync_missing(paths: list[Path]) -> None:
    """In the background, queue each file the bucket lacks or holds at another size, using
    one listing of the bucket instead of a request per file."""
    def run():
        sizes = {o["Key"]: o["Size"] for prefix in ("tracks/", "renders/")
                 for page in _s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix)
                 for o in page.get("Contents", [])}
        for path in paths:
            if path.exists() and sizes.get(key(path)) != path.stat().st_size:
                put_later(path)
    if ON:
        threading.Thread(target=run, daemon=True).start()
