"""One-time upload of the helper's data folder (songs, stems, analysis, renders) to R2.

Files already in the bucket at the same size are skipped, so it can be run again. Renders
are left out: they're remade on demand, and the bucket rule would expire them anyway.
Run:  .venv/bin/python upload_library.py
"""
import storage

assert storage.ON, "R2 keys are missing (helper/r2.env)"
sent = mb = 0
for song in sorted(p for p in storage.DATA.iterdir() if p.is_dir()):
    files = [f for f in song.rglob("*") if f.is_file() and f.suffix not in (".tmp", ".part")
             and not f.name.startswith(".") and "stretched" not in f.relative_to(song).parts]
    up = [f for f in files if storage.sync(f)]
    size = sum(f.stat().st_size for f in up) / 1e6
    print(f"{song.name}: uploaded {len(up)} of {len(files)} files ({size:.0f} MB)", flush=True)
    sent, mb = sent + len(up), mb + size
print(f"Done: uploaded {sent} files ({mb:.0f} MB)")
