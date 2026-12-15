"""Save public X article blocks with their original photos. Requires Pillow."""
import argparse
import io
import json
import re
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from PIL import Image


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read(url, host, limit):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != host:
        raise ValueError("unsupported source host")
    with build_opener(NoRedirect).open(url, timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("response exceeds size limit")
    return data


def save_image(url, stem):
    data = read(url, "pbs.twimg.com", 32 * 1024 * 1024)
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as im:
            ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}.get(im.format)
            if not ext or im.width * im.height > 40_000_000:
                raise ValueError("unsupported image format or dimensions")
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            animated = getattr(im, "is_animated", False)
    file = stem.with_suffix("." + ext)
    file.write_bytes(data)
    return file.name, animated


def capture(tweet, source, out):
    article = tweet.get("article") or {}
    content = article.get("content") or {}
    blocks = content.get("blocks") or []
    entities = content.get("entityMap") or []
    if isinstance(entities, list):
        entities = {str(e["key"]): e["value"] for e in entities}
    media = {str(m["media_id"]): m for m in article.get("media_entities", [])}
    title = article.get("title") or "X post"
    author = (tweet.get("author") or {}).get("screen_name", "")
    date = article.get("created_at") or tweet.get("created_at", "")
    lines = ["# " + title, f"@{author} · {date} · {source}"]
    gaps, placements, files, used = [], [], {}, set()

    def issue(reason):
        gaps.append(reason)
        lines.append(f"[{reason}]")

    def photo(m, location, caption=""):
        info = m.get("media_info") or m
        mid = str(m.get("media_id", ""))
        used.add(mid)
        url = info.get("original_img_url") or info.get("url") or info.get("media_url_https")
        record = dict(location=location, media_id=mid, url=url, caption=caption)
        placements.append(record)
        if not url or info.get("__typename", "ApiImage") != "ApiImage" or info.get("type") in ("video", "gif"):
            issue(f"{location}: unresolved media {mid} or video")
            return
        try:
            if url not in files:
                files[url] = save_image(url, out / f"image-{len(files)+1:03d}")
            name, animated = files[url]
            record["file"] = name
            lines.append(f"![{location}]({name})")
            if animated:
                gaps.append(f"{location}: animated image requires separate playback")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError,
                Image.DecompressionBombWarning) as exc:
            issue(f"{location}: missing image {mid} ({exc})")
        if caption:
            lines.append(caption)

    if article.get("cover_media"):
        photo(article["cover_media"], "cover")
    prefix = {"header-one": "# ", "header-two": "## ", "header-three": "### ",
              "blockquote": "> ", "unordered-list-item": "- ", "ordered-list-item": "1. "}
    if not blocks:
        lines.append(tweet.get("text") or "")
        issue("Article body unverified. Only post text available")
        for m in (tweet.get("media") or {}).get("all", []):
            photo(m, "post attachment")
    for i, block in enumerate(blocks, 1):
        where = f"block {i}"
        text = block.get("text") or ""
        kind = block.get("type")
        if text.strip():
            lines.append(prefix.get(kind, "") + text)
        ranges = sorted(block.get("entityRanges", []), key=lambda r: r.get("offset", 0))
        if kind == "atomic" and not ranges:
            issue(where + ": empty embed")
        for ref in ranges:
            entity = entities.get(str(ref["key"])) or {}
            data = entity.get("data") or {}
            typ = entity.get("type")
            if typ == "MEDIA":
                items = data.get("mediaItems") or []
                if not items:
                    issue(where + ": missing media reference")
                for item in items:
                    mid = str(item.get("mediaId", ""))
                    photo(media.get(mid, {"media_id": mid}), where, data.get("caption", ""))
            elif typ == "LINK":
                lines.append("Link: " + str(data.get("url", "")))
            elif typ == "MARKDOWN" and data.get("markdown"):
                lines.append(data["markdown"])
            elif typ == "DIVIDER":
                lines.append("---")
            elif typ == "TWEET":
                issue(where + ": embedded post unreviewed " + str(data.get("tweetId", "")))
            else:
                issue(f"{where}: unresolved entity {typ}")
    for mid in media.keys() - used:
        issue(f"Unplaced media {mid}")
        photo(media[mid], "unplaced")
    if not any((b.get("text") or "").strip() for b in blocks):
        gaps.append("No article paragraphs detected")
    if not placements:
        gaps.append("No image references detected. Confirm against source")
    report = dict(source=source, title=title, author=author, date=date, blocks=len(blocks),
                  placements=placements, unique_files=len(files), gaps=gaps,
                  review="Pending visual inspection and source comparison")
    for name, obj in [("capture.json", report), ("source.json", article)]:
        (out / name).write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf8")
    (out / "article.md").write_text("\n\n".join(lines) + "\n", encoding="utf8")
    print(f"{out}: {len(blocks)} blocks, {len(files)} image files, {len(gaps)} warnings")
    return 2 if gaps else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("output", type=Path)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    url = urlsplit(args.url)
    match = re.fullmatch(r"/([A-Za-z0-9_]{1,15})/status/([0-9]{1,25})/?", url.path)
    if url.scheme != "https" or url.hostname not in {"x.com", "www.x.com", "twitter.com",
                                                      "www.twitter.com", "mobile.twitter.com"} or not match:
        parser.error("expected a public X status URL")
    handle, status = match.groups()
    path = f"/{handle}/status/{status}"
    data = args.json.read_bytes() if args.json else read(
        "https://api.fxtwitter.com" + path, "api.fxtwitter.com", 12 * 1024 * 1024)
    tweet = json.loads(data).get("tweet") or {}
    if str(tweet.get("id")) != status:
        parser.error("no matching post in response")
    args.output.mkdir(parents=True, exist_ok=False)
    return capture(tweet, "https://x.com" + path, args.output)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        sys.exit(f"Capture unavailable or incomplete: {exc}")
