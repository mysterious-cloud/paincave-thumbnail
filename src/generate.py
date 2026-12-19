#!/usr/bin/env python3
"""Pain Cave Thumbnail Generator — cached prompts, and artwork from an image provider (Cloudflare Workers AI, Together)."""

import argparse
import base64
import binascii
import fcntl
import hashlib
import json
import os
import random
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

from PIL import Image, features
from together import Together, TogetherError

TRACKS_DIR = Path(
    os.environ.get(
        "PAINCAVE_TRACKS_DIR", Path(__file__).parent.parent / ".." / "paincave-tracks" / "library"
    )
)
OUTPUTS = {
    "thumb.avif": 512,
    "thumb_256.avif": 256,
    "thumb_128.avif": 128,
    "thumb_64.avif": 64,
}
# Every LLM call goes through mysterious-llm (mysterious-process docs/llm/README.md); the app's profile picks the model
LLM_URL = os.environ.get(
    "THUMBNAIL_LLM_URL", "http://127.0.0.1:5140/v1/paincave-thumbnail/run"
)
SIZE = 512
AVIF_QUALITY = 60
AVIF_SPEED = 8

# One is drawn per new prompt, so a catalogue's covers differ in medium; Claude given the choice picked 3D chrome most times
DIRECTIONS = {
    "print": "risograph or screen print, two or three flat ink colours on off-white paper, halftone grain, slight misregistration",
    "spray": "airbrushed or sprayed pigment, soft-edged shapes, speckle and overspray, on paper or on black",
    "studio 3D": "one glossy chrome, glass or soft-matte object floating on a smooth colour gradient, soft studio light",
    "analog photo": "35mm film, close crop, motion blur, heavy grain, light leaks or direct flash",
    "collage": "cut paper and photo fragments, torn edges, bold blocks of flat colour",
    "macro": "liquid, fabric, smoke or refracted light filling the frame, abstract",
}

SYSTEM_PROMPT = """\
You are the art director of a contemporary record label. Given track metadata and a direction, \
you write a single image generation prompt for FLUX (a text-to-image AI model): the track's square cover.

Concept — one idea drawn from the title:
- A single object, gesture or material that suggests the title, never its literal words.
- Make it specific to this title: not a plain sphere, orb or cube.
- No scenes: no cityscapes, skylines, landscapes, or a lone figure seen from behind.

Direction — the metadata's "direction" is the medium. Use it, and describe the image in its terms.

Rules:
- One bold subject, centered, with generous empty space around it — it must read at 128x128 pixels.
- Name a palette of two to four specific colours. BPM sets the energy: slow = soft, muted, spacious; \
fast = saturated, high-contrast, kinetic.
- Two or three sentences, ending with "contemporary album cover design".
- Describe only what is seen: no BPM, tempo, genre or track title in the prompt.
- CRITICAL: Never mention text, typography, letters, or writing. Just describe the visual.
- Output ONLY the prompt, nothing else.\
"""


def require_key(name: str):
    if not os.environ.get(name, "").strip():
        raise ValueError(f"{name} is required for this operation")


def build_prompt(meta: dict) -> tuple[str, str]:
    """Claude writes the image prompt through mysterious-llm (the owner's subscription, no API key): (prompt, model)."""
    name = random.choice(list(DIRECTIONS))
    message = {key: meta.get(key) for key in ("title", "genres", "bpm", "key")} | {
        "direction": f"{name}: {DIRECTIONS[name]}"
    }
    request = urllib.request.Request(
        LLM_URL,
        data=json.dumps(
            {"system": SYSTEM_PROMPT, "prompt": json.dumps(message)}
        ).encode(),
        headers={"content-type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:200]
        raise ValueError(f"mysterious-llm refused the prompt ({exc.code}): {detail}") from exc
    except OSError as exc:
        raise ValueError(
            f"mysterious-llm is unreachable at {LLM_URL} (mysterious start mysterious-dashboard): {exc}"
        ) from exc
    return validate_prompt(answer.get("text")), answer.get("model") or "mysterious-llm"


def validate_prompt(prompt) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Image prompt must be nonempty text")
    return prompt.strip()


def decode_image(encoded, provider: str) -> Image.Image:
    if not isinstance(encoded, str) or not encoded:
        raise ValueError(f"{provider} returned no base64 image")
    try:
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(raw)) as img:
            img.load()
            return img.convert("RGB")
    except (OSError, binascii.Error) as exc:
        raise ValueError(f"{provider} returned an invalid image") from exc


class ImageProvider:
    """One image service. A new one subclasses this and joins PROVIDERS; IMAGE_PROVIDER picks it.

    render() makes exactly one request for the recipe (prompt, image_model, seed, steps) and never resubmits:
    after an ambiguous timeout the image may already be billed. It returns a square image of SIZE or larger.
    """

    name: str
    label: str
    default_model: str
    keys: tuple[str, ...]
    default_steps: dict[str, int] = {}
    retired: dict[str, str] = {}

    def render(self, recipe: dict) -> Image.Image:
        raise NotImplementedError


class Cloudflare(ImageProvider):
    """Workers AI over its REST API: https://developers.cloudflare.com/workers-ai/models/"""

    name = "cloudflare"
    label = "Cloudflare"
    default_model = "@cf/black-forest-labs/flux-2-klein-4b"
    keys = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")
    # These take JSON and choose their own size (1024px); every other model takes a form with seed, width and height.
    # FLUX.1 schnell takes only prompt and steps (8 at most): a seed is refused (400, tried 2026-12-19), so its
    # images can't be repeated.
    json_models = {"@cf/black-forest-labs/flux-1-schnell"}

    def render(self, recipe: dict) -> Image.Image:
        model = recipe["image_model"]
        fields = {"prompt": recipe["prompt"]}
        if recipe["steps"] is not None:
            fields["steps"] = recipe["steps"]
        if model in self.json_models:
            body, content_type = json.dumps(fields).encode(), "application/json"
        else:
            boundary = uuid.uuid4().hex
            fields |= {"seed": recipe["seed"], "width": SIZE, "height": SIZE}
            body = "".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                for key, value in fields.items()
            ).encode() + f"--{boundary}--\r\n".encode()
            content_type = f"multipart/form-data; boundary={boundary}"
        request = urllib.request.Request(
            f"https://api.cloudflare.com/client/v4/accounts/{os.environ['CLOUDFLARE_ACCOUNT_ID']}/ai/run/{model}",
            data=body,
            headers={
                "authorization": f"Bearer {os.environ['CLOUDFLARE_API_TOKEN']}",
                "content-type": content_type,
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ValueError(
                f"Cloudflare refused the image ({exc.code}): {self.errors(exc.read())}"
            ) from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cloudflare image request failed: {exc}") from exc
        if not isinstance(answer, dict) or not answer.get("success"):
            raise ValueError(f"Cloudflare refused the image: {self.errors(json.dumps(answer).encode())}")
        result = answer.get("result")
        return decode_image(result.get("image") if isinstance(result, dict) else None, self.label)

    @staticmethod
    def errors(body: bytes) -> str:
        """Cloudflare's own messages from its envelope, else the start of the body."""
        text = body.decode(errors="replace")
        try:
            listed = json.loads(text).get("errors")
            return "; ".join(str(e.get("message", e)) for e in listed) or text[:200]
        except (ValueError, AttributeError, TypeError):
            return text[:200]


class TogetherAI(ImageProvider):
    """Together's image API: https://docs.together.ai/reference/post-images-generations"""

    name = "together"
    label = "Together"
    default_model = "Rundiffusion/Juggernaut-Lightning-Flux"
    keys = ("TOGETHER_API_KEY",)
    default_steps = {default_model: 28}
    retired = dict.fromkeys(
        ("black-forest-labs/FLUX.1-schnell", "black-forest-labs/FLUX.1-schnell-Free"),
        "Together FLUX Schnell is unavailable on serverless; set IMAGE_MODEL to a supported model",
    )

    def render(self, recipe: dict) -> Image.Image:
        with Together(timeout=60, max_retries=0) as client:
            response = client.images.generate(
                prompt=recipe["prompt"],
                model=recipe["image_model"],
                width=SIZE,
                height=SIZE,
                seed=recipe["seed"],
                n=1,
                response_format="base64",
                output_format="png",
                **({"steps": recipe["steps"]} if recipe["steps"] is not None else {}),
            )
        data = getattr(response, "data", None)
        return decode_image(
            getattr(data[0], "b64_json", None) if isinstance(data, list) and data else None,
            self.label,
        )


PROVIDERS = {provider.name: provider for provider in (Cloudflare(), TogetherAI())}
DEFAULT_PROVIDER = Cloudflare.name


def image_provider(name) -> ImageProvider:
    if name not in PROVIDERS:
        raise ValueError(f"IMAGE_PROVIDER must be one of: {', '.join(PROVIDERS)}")
    return PROVIDERS[name]


def generate_image(recipe: dict) -> Image.Image:
    # A recipe saved before providers existed is Together's
    provider = image_provider(recipe.get("image_provider", TogetherAI.name))
    img = provider.render(recipe)
    if img.width != img.height or img.width < SIZE:
        raise ValueError(
            f"Expected a square image of {SIZE}px or more from {provider.label}, received {img.size}"
        )
    return img if img.width == SIZE else img.resize((SIZE, SIZE), Image.Resampling.LANCZOS)


def resolve_track_dir(track_ref: str) -> Path:
    path = Path(track_ref)
    if not path.is_dir() and "/" not in track_ref and not track_ref.startswith("."):
        path = TRACKS_DIR / track_ref
    if not path.is_dir():
        raise ValueError(f"Track directory not found: {track_ref}")
    return path.resolve()


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def atomic_write(path: Path, data: bytes):
    # Same-directory rename keeps each destination complete even on interruption.
    fd, name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


@contextmanager
def track_lock(track_dir: Path):
    # Keep the inode: unlinking a flock file would let two processes hold locks.
    with (track_dir / ".thumbnail.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                "Thumbnail generation is already running for this track"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def valid_image(path: Path, size: int) -> bool:
    try:
        with Image.open(path) as img:
            img.load()
            return img.format == path.suffix[1:].upper() and img.size == (size, size)
    except (OSError, ValueError):
        return False


def require_image_codecs():
    if not features.check("avif"):
        raise ValueError(
            "Pillow lacks AVIF support; install Pillow >=11.3 with AVIF support"
        )


def stage_outputs(
    track_dir: Path, img: Image.Image, names: list[str], recipe: dict | None
):
    """Finish encoding before any active file changes; retain a recoverable batch."""
    with tempfile.TemporaryDirectory(prefix=".thumbnail-encode-", dir=track_dir) as tmp:
        stage = Path(tmp)
        hashes = {}
        resized_images = {img.width: img} if img.width == img.height else {}
        for name in names:
            size = OUTPUTS[name]
            if size not in resized_images:
                resized_images[size] = img.resize(
                    (size, size), Image.Resampling.LANCZOS
                )
            resized = resized_images[size]
            path = stage / name
            resized.save(path, "AVIF", quality=AVIF_QUALITY, speed=AVIF_SPEED)
            hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        (stage / "batch.json").write_bytes(
            json_bytes({"outputs": hashes, "recipe": recipe})
        )
        stage.rename(track_dir / ".thumbnail-stage")
    publish_staged(track_dir)


def publish_staged(track_dir: Path) -> bool:
    stage = track_dir / ".thumbnail-stage"
    if not stage.exists():
        return False
    batch = read_json(stage / "batch.json")
    outputs = batch.get("outputs")
    if (
        not isinstance(outputs, dict)
        or not outputs
        or not outputs.keys() <= OUTPUTS.keys()
        or "recipe" not in batch
        or (batch["recipe"] is not None and not isinstance(batch["recipe"], dict))
    ):
        raise ValueError(
            "Invalid staged thumbnail batch; active artwork was not changed"
        )
    for name, digest in outputs.items():
        data = (stage / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest or not valid_image(
            stage / name, OUTPUTS[name]
        ):
            raise ValueError(
                f"Invalid staged thumbnail: {name}; active artwork was not changed"
            )
    for name in outputs:
        atomic_write(track_dir / name, (stage / name).read_bytes())
    if batch["recipe"] is not None:
        atomic_write(track_dir / "thumbnail.json", json_bytes(batch["recipe"]))
    # Retire the recovery batch before cleanup, so interrupted cleanup is harmless.
    with tempfile.TemporaryDirectory(
        prefix=".thumbnail-cleanup-", dir=track_dir
    ) as tmp:
        stage.rename(Path(tmp) / "published")
    print("Saved thumbnails.", file=sys.stderr)
    return True


def prepare_recipe(
    track_dir: Path,
    *,
    seed=None,
    steps=None,
    prompt_file=None,
    new_prompt=False,
    render=False,
) -> dict:
    cached_path = track_dir / "thumbnail-prompt.json"
    source_path = Path(prompt_file) if prompt_file else cached_path
    cached = None
    if prompt_file or (source_path.exists() and not new_prompt):
        cached = (
            read_json(source_path)
            if source_path.suffix.lower() == ".json"
            else {"prompt": source_path.read_text()}
        )
        validate_prompt(cached.get("prompt"))
        if cached.get("version", 1) != 1:
            raise ValueError("Unsupported saved prompt version")
    saved = cached or {}
    # A saved recipe names its provider; one from before providers existed moves to today's default
    provider = image_provider(
        os.environ.get("IMAGE_PROVIDER") or saved.get("image_provider", DEFAULT_PROVIDER)
    )
    # The model and steps belong to the provider that saved them; the seed and prompt carry over
    settings = saved if saved.get("image_provider") == provider.name else {}
    model = os.environ.get(
        "IMAGE_MODEL", settings.get("image_model", provider.default_model)
    )
    if not isinstance(model, str) or not model.strip():
        raise ValueError("IMAGE_MODEL must be nonempty")
    effective_steps = (
        steps
        if steps is not None
        else (
            settings.get("steps", provider.default_steps.get(model))
            if settings.get("image_model", model) == model
            else provider.default_steps.get(model)
        )
    )
    actual_seed = (
        seed if seed is not None else saved.get("seed", random.randint(0, 2**32 - 1))
    )
    if type(actual_seed) is not int or not 0 <= actual_seed < 2**32:
        raise ValueError("Seed must be an integer between 0 and 4294967295")
    if effective_steps is not None and (
        type(effective_steps) is not int or effective_steps < 1
    ):
        raise ValueError("Steps must be a positive integer")
    if render:
        for key in provider.keys:
            require_key(key)
        if model in provider.retired:
            raise ValueError(provider.retired[model])
    if cached is not None:
        prompt = validate_prompt(cached["prompt"])
        source = cached.get("prompt_model", "supplied")
    else:
        meta = read_json(track_dir / "metadata.json")
        if not isinstance(meta.get("genres", []), list) or any(
            not isinstance(g, str) for g in meta.get("genres", [])
        ):
            raise ValueError("metadata.json genres must be a list of strings")
        prompt, source = build_prompt(meta)
    recipe = {
        "version": 1,
        "prompt": prompt,
        "prompt_model": source,
        "image_provider": provider.name,
        "image_model": model,
        "seed": actual_seed,
        "steps": effective_steps,
        "width": SIZE,
        "height": SIZE,
    }
    atomic_write(cached_path, json_bytes(recipe))
    return recipe


def generate(
    track_ref: str,
    seed: int | None = None,
    *,
    regenerate=False,
    prompt_only=False,
    prompt_file=None,
    new_prompt=False,
    steps=None,
):
    track_dir = resolve_track_dir(track_ref)
    with track_lock(track_dir):
        if not prompt_only:
            require_image_codecs()
            # A prior completed render can be published without paying again.
            if publish_staged(track_dir):
                print(
                    "Recovered staged artwork; completing any missing sizes locally.",
                    file=sys.stderr,
                )
                regenerate = False
            if not regenerate:
                invalid = [
                    name
                    for name, size in OUTPUTS.items()
                    if not valid_image(track_dir / name, size)
                ]
                if not invalid:
                    print(
                        "Thumbnails already exist; use --regenerate to replace artwork.",
                        file=sys.stderr,
                    )
                    return
                if "thumb.avif" not in invalid:
                    with Image.open(track_dir / "thumb.avif") as master:
                        stage_outputs(track_dir, master, invalid, None)
                    print("Repaired sizes locally; no API calls.", file=sys.stderr)
                    return
                if any((track_dir / name).exists() for name in OUTPUTS):
                    raise ValueError(
                        "Missing or invalid 512px master; use --regenerate to replace existing artwork"
                    )
        recipe = prepare_recipe(
            track_dir,
            seed=seed,
            steps=steps,
            prompt_file=prompt_file,
            new_prompt=new_prompt,
            render=not prompt_only,
        )
        if prompt_only:
            print(recipe["prompt"])
            return
        print(
            f"Generating with {recipe['image_model']} on {recipe['image_provider']}, seed {recipe['seed']}...",
            file=sys.stderr,
        )
        img = generate_image(recipe)
        stage_outputs(track_dir, img, list(OUTPUTS), recipe)


def main():
    parser = argparse.ArgumentParser(
        description="Generate or repair Pain Cave thumbnails"
    )
    parser.add_argument("track", help="Track hash or path to track directory")
    parser.add_argument(
        "--seed", type=int, help="Image seed (default: saved seed, otherwise random)"
    )
    parser.add_argument(
        "--steps", type=int, help="Inference steps (default: saved/model settings)"
    )
    parser.add_argument(
        "--regenerate",
        action="store_true",
        help="Pay for a render and replace existing artwork",
    )
    parser.add_argument(
        "--prompt-only",
        action="store_true",
        help="Save/reuse the prompt and print it without rendering",
    )
    prompts = parser.add_mutually_exclusive_group()
    prompts.add_argument(
        "--prompt-file",
        type=Path,
        help="Use a UTF-8 prompt or saved JSON recipe without Claude",
    )
    prompts.add_argument(
        "--new-prompt",
        action="store_true",
        help="Ask Claude for a fresh prompt instead of reusing the saved one",
    )
    args = parser.parse_args()
    if args.seed is not None and not 0 <= args.seed < 2**32:
        parser.error("--seed must be between 0 and 4294967295")
    if args.steps is not None and args.steps < 1:
        parser.error("--steps must be positive")
    try:
        generate(
            str(args.track),
            args.seed,
            regenerate=args.regenerate,
            prompt_only=args.prompt_only,
            prompt_file=args.prompt_file,
            new_prompt=args.new_prompt,
            steps=args.steps,
        )
    except (OSError, ValueError, TogetherError) as exc:
        print(f"Thumbnail error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
