#!/usr/bin/env python3
"""
make_images.py - creates the generic theme images used at the top of each draft.

Reads the `images:` section of config.yaml. For every theme whose file is not in
assets/ yet (or every theme, with OVERWRITE=true), it asks the OpenAI image API for
a picture from the theme's `prompt`, then saves a web-sized JPG (1200x800).

Run it from GitHub: Actions > "Make theme images" > Run workflow.
"""
import base64
import io
import os
import sys

import openai
import requests
import yaml
from PIL import Image

ROOT = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(ROOT, "assets")
WIDTH, HEIGHT = 1200, 800


def env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def to_jpg(raw, path):
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    # Crop to 3:2, then scale down, so every theme image has the same shape.
    w, h = img.size
    target = WIDTH / HEIGHT
    if w / h > target:
        new_w = int(h * target)
        img = img.crop(((w - new_w) // 2, 0, (w - new_w) // 2 + new_w, h))
    else:
        new_h = int(w / target)
        img = img.crop((0, (h - new_h) // 2, w, (h - new_h) // 2 + new_h))
    img = img.resize((WIDTH, HEIGHT), Image.LANCZOS)
    img.save(path, "JPEG", quality=82, optimize=True, progressive=True)
    return os.path.getsize(path)


def main():
    with open(os.path.join(ROOT, "config.yaml"), encoding="utf-8") as f:
        images = (yaml.safe_load(f) or {}).get("images") or {}
    themes = images.get("themes") or {}
    style = str(images.get("style", "")).strip()
    only = {t.strip().lower() for t in os.environ.get("ONLY", "").split(",") if t.strip()}
    overwrite = env_flag("OVERWRITE")
    model = os.environ.get("IMAGE_MODEL") or images.get("model", "gpt-image-2.6-sunburst")
    size = os.environ.get("IMAGE_SIZE") or images.get("size", "1536x1024")

    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        sys.exit("ERROR: the OPENAI_API_KEY secret is missing.")
    client = openai.OpenAI(api_key=api_key, max_retries=2, timeout=300)

    os.makedirs(ASSETS, exist_ok=True)
    made, failed = [], []
    for name, theme in themes.items():
        if only and name.lower() not in only:
            continue
        file, prompt = (theme or {}).get("file"), (theme or {}).get("prompt")
        if not file or not prompt:
            continue
        if not file.lower().endswith((".jpg", ".jpeg")):
            print(f"- {name}: skipped ({file} is not a .jpg name; this script only writes JPGs)")
            continue
        path = os.path.join(ASSETS, file)
        if os.path.exists(path) and not overwrite:
            print(f"- {name}: {file} already exists, kept")
            continue
        print(f"- {name}: creating {file} ...", flush=True)
        try:
            resp = client.images.generate(model=model, prompt=f"{prompt} {style}".strip(),
                                          size=size, n=1)
            item = resp.data[0]
            if getattr(item, "b64_json", None):
                raw = base64.b64decode(item.b64_json)
            else:
                raw = requests.get(item.url, timeout=120).content
            kb = to_jpg(raw, path) // 1024
            print(f"  saved assets/{file} ({kb} KB)")
            made.append(file)
        except (openai.APIError, requests.RequestException, OSError) as exc:
            print(f"  FAILED: {str(exc).splitlines()[0][:300]}")
            failed.append(name)

    print(f"\nDone: {len(made)} created, {len(failed)} failed.")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Theme images\n\nModel `{model}`. Created: {', '.join(made) or 'none'}."
                    f"{' Failed: ' + ', '.join(failed) + '.' if failed else ''}\n")
    if failed and not made:
        sys.exit(1)


if __name__ == "__main__":
    main()
