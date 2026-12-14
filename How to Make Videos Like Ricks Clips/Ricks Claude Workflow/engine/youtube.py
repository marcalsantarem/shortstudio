"""Upload rendered Shorts directly to YouTube via YouTube Data API v3 (resumable upload).

Uses only Python's standard library (no extra pip dependencies).
Requires OAuth 2.0 credentials in environment variables:
    YOUTUBE_CLIENT_ID
    YOUTUBE_CLIENT_SECRET
    YOUTUBE_REFRESH_TOKEN

Usage:
    python3 -m engine.youtube stories/misterio_11_setembro_sneha.json [--privacy private|unlisted|public] [--dry-run]
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB chunks (must be multiple of 256 KB)


def parse_upload_txt(txt_path: Path):
    """Extract first suggested title, description, sources, and hashtags from out/<name>_upload.txt."""
    if not txt_path.exists():
        return None, "", []
    text = txt_path.read_text(encoding="utf-8")
    lines = [l.rstrip() for l in text.splitlines()]

    title = None
    desc_lines = []
    tags = []
    section = None
    for line in lines:
        up = line.strip().upper()
        if up.startswith("TÍTULOS") or up.startswith("TITULOS") or up.startswith("TITLE"):
            section = "title"
            continue
        if up.startswith("DESCRIÇÃO") or up.startswith("DESCRICAO") or up.startswith("DESCRIPTION"):
            section = "desc"
            continue
        if up.startswith("FONTES") or up.startswith("SOURCES"):
            section = "sources"
            desc_lines.append("")
            desc_lines.append("Fontes:")
            continue
        if up.startswith("HASHTAGS") or up.startswith("TAGS"):
            section = "tags"
            continue

        s = line.strip()
        if not s:
            continue
        if section == "title" and title is None:
            title = re.sub(r"^\d+[\.\)\-]\s*", "", s)
        elif section in ("desc", "sources"):
            desc_lines.append(s)
        elif section == "tags":
            for tok in s.split():
                if tok.startswith("#"):
                    tags.append(tok.lstrip("#"))
                else:
                    tags.append(tok)

    description = "\n".join(desc_lines).strip()
    if tags:
        hashtag_line = " ".join(f"#{t}" for t in tags)
        if hashtag_line not in description:
            description = (description + "\n\n" + hashtag_line).strip()
    return title, description, tags


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OAuth token refresh failed ({e.code}): {body}") from e
    token = payload.get("access_token")
    if not token:
        raise RuntimeError(f"OAuth response missing access_token: {payload}")
    return token


def upload_video(
    mp4_path: Path,
    title: str,
    description: str,
    tags: list,
    privacy: str = "private",
    category_id: str = "27",  # 27 = Education
    language: str = "pt-BR",
) -> dict:
    client_id = os.environ.get("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_REFRESH_TOKEN", "").strip()
    missing = [k for k, v in (
        ("YOUTUBE_CLIENT_ID", client_id),
        ("YOUTUBE_CLIENT_SECRET", client_secret),
        ("YOUTUBE_REFRESH_TOKEN", refresh_token),
    ) if not v]
    if missing:
        raise RuntimeError(f"Missing environment variable(s): {', '.join(missing)}")

    if not mp4_path.exists():
        raise FileNotFoundError(f"Video file not found: {mp4_path}")

    print("• Refreshing YouTube OAuth access token...", flush=True)
    access_token = refresh_access_token(client_id, client_secret, refresh_token)

    file_size = mp4_path.stat().st_size
    metadata = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags[:30],
            "categoryId": category_id,
            "defaultLanguage": language,
            "defaultAudioLanguage": language,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    meta_bytes = json.dumps(metadata, ensure_ascii=False).encode("utf-8")

    print(f"• Starting resumable upload ({file_size / 1e6:.2f} MB, privacy={privacy})...", flush=True)
    init_req = urllib.request.Request(UPLOAD_URL, data=meta_bytes, method="POST")
    init_req.add_header("Authorization", f"Bearer {access_token}")
    init_req.add_header("Content-Type", "application/json; charset=UTF-8")
    init_req.add_header("X-Upload-Content-Length", str(file_size))
    init_req.add_header("X-Upload-Content-Type", "video/mp4")
    try:
        with urllib.request.urlopen(init_req, timeout=30) as resp:
            upload_uri = resp.headers.get("Location")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Failed to initiate YouTube upload ({e.code}): {body}") from e

    if not upload_uri:
        raise RuntimeError("YouTube did not return a resumable upload Location header.")

    result = None
    with mp4_path.open("rb") as f:
        offset = 0
        while offset < file_size:
            chunk = f.read(CHUNK_SIZE)
            end = offset + len(chunk) - 1
            put_req = urllib.request.Request(upload_uri, data=chunk, method="PUT")
            put_req.add_header("Content-Length", str(len(chunk)))
            put_req.add_header("Content-Type", "video/mp4")
            put_req.add_header("Content-Range", f"bytes {offset}-{end}/{file_size}")
            try:
                with urllib.request.urlopen(put_req, timeout=180) as resp:
                    if resp.status in (200, 201):
                        result = json.loads(resp.read().decode("utf-8"))
                        break
            except urllib.error.HTTPError as e:
                if e.code == 308:
                    # Resume Incomplete — expected for intermediate chunks
                    pass
                else:
                    body = e.read().decode("utf-8", errors="replace")
                    raise RuntimeError(f"Chunk upload failed ({e.code}): {body}") from e
            offset += len(chunk)
            pct = min(100, int(offset * 100 / file_size))
            print(f"  uploaded {pct}% ({offset / 1e6:.1f}/{file_size / 1e6:.1f} MB)", flush=True)

    if not result or "id" not in result:
        raise RuntimeError(f"Upload finished without a video ID: {result}")
    return result


def resolve_story_assets(target: str):
    p = Path(target)
    if not p.is_absolute():
        p = ROOT / p
    if p.suffix.lower() == ".mp4":
        stem = p.stem
        mp4_path = p
        txt_path = p.with_name(f"{stem}_upload.txt")
        story_title = stem.replace("_", " ").title()
    else:
        stem = p.stem
        mp4_path = ROOT / "out" / f"{stem}.mp4"
        txt_path = ROOT / "out" / f"{stem}_upload.txt"
        story_title = stem.replace("_", " ").title()
        if p.exists():
            try:
                story_title = json.loads(p.read_text(encoding="utf-8")).get("title", story_title)
            except Exception:
                pass
    return mp4_path, txt_path, story_title


def main(argv=None):
    ap = argparse.ArgumentParser(description="Upload a rendered Short to YouTube via YouTube Data API v3.")
    ap.add_argument("target", help="Path to stories/<name>.json or out/<name>.mp4")
    ap.add_argument("--privacy", choices=("private", "unlisted", "public"), default="private",
                    help="Video visibility on YouTube (default: private)")
    ap.add_argument("--title", help="Override video title")
    ap.add_argument("--description", help="Override video description")
    ap.add_argument("--category", default="27", help="YouTube category ID (default: 27 Education)")
    ap.add_argument("--dry-run", action="store_true", help="Print resolved metadata without uploading")
    args = ap.parse_args(argv)

    mp4_path, txt_path, story_title = resolve_story_assets(args.target)
    txt_title, txt_desc, tags = parse_upload_txt(txt_path)
    title = args.title or txt_title or story_title
    description = args.description if args.description is not None else txt_desc

    if args.dry_run:
        print(f"MP4:         {mp4_path} ({'OK' if mp4_path.exists() else 'MISSING'})")
        print(f"Privacy:     {args.privacy}")
        print(f"Title:       {title}")
        print(f"Tags:        {', '.join(tags)}")
        print(f"Description:\n{description}")
        return 0

    try:
        res = upload_video(
            mp4_path=mp4_path,
            title=title,
            description=description,
            tags=tags,
            privacy=args.privacy,
            category_id=args.category,
        )
    except Exception as e:
        print(f"❌ {e}", file=sys.stderr)
        return 1

    vid = res["id"]
    print(f"✓ Uploaded! Short: https://youtube.com/shorts/{vid}")
    print(f"✓ Studio:          https://studio.youtube.com/video/{vid}/edit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
