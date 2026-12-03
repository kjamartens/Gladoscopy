"""Save the screenshots a user pasted into a Claude Code chat.

A pasted image exists only inside the chat's transcript (base64 in a ``.jsonl``);
Claude cannot otherwise write it to disk, and Claude Code deletes transcripts after
30 days. Run this when writing a ``claude_notes/`` note so the user's own screenshots
can be embedded next to it.

    python scripts/extract_chat_images.py <transcript.jsonl> <out_dir> [prefix]

Transcripts: ``~/.claude/projects/<project-folder>/<session-id>.jsonl`` (the current
session's file is the newest one). Files are named
``<prefix>_<n>_<timestamp>.<ext>`` in the order they were pasted; duplicates (the
transcript also stores each request blob) are skipped. Look at each one before
embedding it, then copy it into ``claude_notes/img/`` under a descriptive, dated name.
"""
import base64
import hashlib
import json
import os
import sys


def extract(transcript, out_dir, prefix=None):
    prefix = prefix or os.path.basename(transcript)[:8]
    os.makedirs(out_dir, exist_ok=True)
    seen, saved = set(), []

    def walk(node, stamp):
        if isinstance(node, dict):
            src = node.get("source")
            if node.get("type") == "image" and isinstance(src, dict) and src.get("type") == "base64":
                raw = base64.b64decode(src["data"])
                digest = hashlib.md5(raw).hexdigest()
                if digest not in seen:
                    seen.add(digest)
                    ext = src.get("media_type", "image/png").split("/")[-1]
                    path = os.path.join(out_dir, f"{prefix}_{len(saved) + 1}_{stamp}.{ext}")
                    with open(path, "wb") as fh:
                        fh.write(raw)
                    saved.append(path)
            for value in node.values():
                walk(value, stamp)
        elif isinstance(node, list):
            for value in node:
                walk(value, stamp)

    with open(transcript, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("type") == "user":
                stamp = entry.get("timestamp", "")[:16].replace(":", "")
                walk(entry.get("message"), stamp)
    return saved


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    for p in extract(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None):
        print(p)
