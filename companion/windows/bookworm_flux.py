"""Render one Bookworm backdrop and one foreground with an authenticated FLUX.2 ComfyUI worker."""

import argparse
import base64
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
from time import sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from PIL import Image, ImageDraw, ImageOps

from bookworm_artwork import BOOKWORM_DESIGN, INK_STYLE
from bookworm_layered import SIZE, green_key


RENDER_SIZE = (768, 1280)
FLOOR_START = 652
FOOTLINE = 730
MODELS = {
    "CLIPLoader": ("clip_name", "mistral_3_small_flux2_fp8.safetensors"),
    "VAELoader": ("vae_name", "flux2-vae.safetensors"),
    "UNETLoader": ("unet_name", "flux2_dev_fp8mixed.safetensors"),
}
MAX_IMAGE_BYTES = 12 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ComfyFlux:
    def __init__(self, origin, password, deadline):
        if not re.fullmatch(r"https://[a-z0-9]+-8188\.proxy\.runpod\.net", origin):
            raise ValueError("Expected a private Runpod ComfyUI HTTPS origin")
        if len(password) < 12 or not time() < deadline < time() + 31 * 60:
            raise ValueError("FLUX requires a password and a live allocation deadline of at most 30 minutes")
        self.origin, self.password, self.deadline = origin, password, deadline
        self.client = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, route, data=None, *, mime="application/json", auth=True, limit=MAX_IMAGE_BYTES):
        timeout = min(30, self.deadline - time())
        if timeout <= 0:
            raise TimeoutError("Bookworm FLUX allocation expired")
        headers = {"User-Agent": "CrossInk-Bookworm/1.0", "Content-Type": mime}
        if auth:
            headers["Authorization"] = "Bearer " + self.password
        with self.client.open(Request(self.origin + route, data, headers), timeout=timeout) as reply:
            body = reply.read(limit + 1)
        if len(body) > limit:
            raise ValueError("ComfyUI response exceeds the limit")
        return body

    def ready(self):
        try:
            self.request("/system_stats", auth=False)
        except HTTPError as error:
            if error.code not in (401, 403):
                raise
        else:
            raise ValueError("The ComfyUI endpoint accepts unauthenticated requests")
        for kind, (field, filename) in MODELS.items():
            options = json.loads(self.request("/object_info/" + kind))[kind]["input"]["required"][field][0]
            if filename not in options:
                raise ValueError(f"ComfyUI is missing {filename}")

    def upload(self, path):
        with Image.open(path) as source:
            if source.format != "PNG":
                raise ValueError("FLUX references must be approved PNGs")
            image = source.convert("RGB")
            image.thumbnail((900, 900), Image.Resampling.LANCZOS)
        buf = BytesIO()
        image.save(buf, format="PNG")
        boundary = uuid4().hex
        head = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{boundary}.png"\r\n'
                "Content-Type: image/png\r\n\r\n").encode()
        uploaded = self.request("/upload/image", head + buf.getvalue() + f"\r\n--{boundary}--\r\n".encode(),
                                mime=f"multipart/form-data; boundary={boundary}")
        return json.loads(uploaded)["name"]

    def render(self, prompt, references, seed, prefix):
        graph, save = graph_for(prompt, [self.upload(path) for path in references], seed, prefix)
        submitted = json.loads(self.request("/prompt", json.dumps({"prompt": graph}).encode()))
        job = submitted["prompt_id"]
        if not re.fullmatch(r"[0-9a-f-]{36}", job):
            raise ValueError("Invalid ComfyUI prompt ID")
        print(f"Bookworm FLUX {prefix} submitted as {job}", flush=True)
        while True:
            history = json.loads(self.request("/history/" + job))
            if job in history:
                images = history[job].get("outputs", {}).get(save, {}).get("images", [])
                if len(images) != 1:
                    raise ValueError("ComfyUI did not produce one FLUX layer")
                image = images[0]
                if image["type"] != "output" or not re.fullmatch(r"[A-Za-z0-9_.-]+\.png", image["filename"]):
                    raise ValueError("Unexpected ComfyUI output path")
                png = self.request("/view?" + urlencode(image))
                with Image.open(BytesIO(png)) as opened:
                    if opened.format != "PNG" or opened.size != RENDER_SIZE:
                        raise ValueError("Unexpected FLUX output dimensions")
                    opened.verify()
                return png
            sleep(min(5, max(0, self.deadline - time())))


def graph_for(prompt, references, seed, prefix):
    graph = {}

    def node(kind, **inputs):
        key = str(len(graph) + 1)
        graph[key] = {"class_type": kind, "inputs": inputs}
        return [key, 0]

    clip = node("CLIPLoader", clip_name=MODELS["CLIPLoader"][1], type="flux2")
    vae = node("VAELoader", vae_name=MODELS["VAELoader"][1])
    model = node("UNETLoader", unet_name=MODELS["UNETLoader"][1], weight_dtype="default")
    conditioning = node("CLIPTextEncode", clip=clip, text=prompt)
    for reference in references:
        image = node("LoadImage", image=reference)
        resized = node("ImageScaleToTotalPixels", image=image, upscale_method="lanczos",
                       megapixels=0.5, resolution_steps=1)
        latent = node("VAEEncode", pixels=resized, vae=vae)
        conditioning = node("ReferenceLatent", conditioning=conditioning, latent=latent)

    width, height = RENDER_SIZE
    conditioning = node("FluxGuidance", conditioning=conditioning, guidance=4)
    guide = node("BasicGuider", model=model, conditioning=conditioning)
    noise = node("RandomNoise", noise_seed=seed)
    sampler = node("KSamplerSelect", sampler_name="euler")
    schedule = node("Flux2Scheduler", steps=20, width=width, height=height)
    canvas = node("EmptyFlux2LatentImage", width=width, height=height, batch_size=1)
    sample = node("SamplerCustomAdvanced", noise=noise, guider=guide, sampler=sampler,
                  sigmas=schedule, latent_image=canvas)
    decoded = node("VAEDecode", samples=sample, vae=vae)
    save, _ = node("SaveImage", images=decoded, filename_prefix=prefix)
    return graph, save


def layer_manifest(request, background, foreground):
    # Initial FLUX layout reserves one broad top-connected opening. The
    # compositor still accepts independently authored multi-opening manifests.
    area, = request["layer_plan"]["clear_areas"]
    background = background.resize(SIZE, Image.Resampling.LANCZOS)
    key = green_key(background)
    seed = (240, 30)
    if key.getpixel(seed) != 255:
        raise ValueError("FLUX missed the planned upper opening")
    ImageDraw.floodfill(key, seed, 128)
    region = key.point(lambda value: 255 if value == 128 else 0)
    if region.getbbox()[3] > 530 or key.histogram()[255] > 800:
        raise ValueError("FLUX green leaves the planned backdrop opening")
    if any(key.getpixel((x, y)) != 0 for x in (120, 240, 360) for y in (FLOOR_START, FOOTLINE)):
        raise ValueError("FLUX left holes in the planned ground surface")

    subject = ImageOps.invert(green_key(foreground))
    bounds = subject.getbbox()
    if bounds is None or subject.getextrema() != (0, 255):
        raise ValueError("FLUX did not isolate the foreground")
    if any(subject.getpixel(point) for point in ((0, 0), (767, 0), (0, 1279), (767, 1279))):
        raise ValueError("FLUX foreground reaches the key-color border")
    bounds_width, bounds_height = bounds[2] - bounds[0], bounds[3] - bounds[1]
    width = min(320, round(385 * bounds_width / bounds_height))
    height = round(bounds_height * width / bounds_width)
    if width < 80 or height < 80:
        raise ValueError("FLUX foreground is too narrow or short at reader size")
    return {
        "feed_sha256": request["feed_sha256"],
        "background": "flux-background.png",
        "clear_areas": [{**area, "box": [0, 0, *SIZE], "seed": list(seed), "key": "green"}],
        "foreground": [{"file": "flux-foreground.png", "key": "green", "width": width,
                        "position": [(SIZE[0] - width) // 2, FOOTLINE - height],
                        "ground_contact": FLOOR_START}],
    }


def backdrop_prompt(plan):
    area, = plan["clear_areas"]
    return (
        "Portrait storybook background plate, 3:5. " + plan["background"] +
        f" Reserve {area['name']} ({area['bounds']}) as a wide, uninterrupted patch of flat pure lime green "
        "(#00FF00), connected to the top and covering the entire top third. Keep all other pixels strictly "
        f"grayscale. Keep {area['keep_opaque']} solid. Show a continuous visible floor or terrain plane "
        "in perspective across the entire bottom fifth. Furniture and landmarks sit on this surface, "
        "with visible feet or bases fully above the foreground standing line. Leave open ground in front "
        "of the setting from about 82 percent of image height down to the bottom edge. "
        "Show sparse boards, paving joints or natural surface marks that read clearly as ground. "
        "Do not use a white strip, border, vignette or platform under the artwork. "
        "No people, creatures, writing or frames. Original monochrome engraved ink, broad grayscale shapes."
    )


def inspect_render(png, model, prompt, fields):
    with Image.open(BytesIO(png)) as image:
        image.thumbnail((480, 480), Image.Resampling.LANCZOS)
        preview = BytesIO()
        image.convert("RGB").save(preview, format="PNG")
    request = {
        "model": model,
        "stream": False,
        "format": {"type": "object", "properties": fields, "required": list(fields),
                   "additionalProperties": False},
        "messages": [{
            "role": "user",
            "content": prompt,
            "images": [base64.b64encode(preview.getvalue()).decode("ascii")],
        }],
        "options": {"temperature": 0, "num_predict": 90},
    }
    local = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with local.open(Request("http://127.0.0.1:11434/api/chat", json.dumps(request).encode(),
                                {"Content-Type": "application/json"}), timeout=90) as reply:
            return json.loads(json.loads(reply.read(16384))["message"]["content"])
    except (URLError, TimeoutError, KeyError, ValueError) as error:
        raise ValueError("Local vision did not return a render review") from error


def review_floor(png):
    strip = BytesIO()
    with Image.open(BytesIO(png)) as image:
        reader_plate = image.resize(SIZE, Image.Resampling.LANCZOS)
        edge = reader_plate.crop((96, SIZE[1] - 20, SIZE[0] - 96, SIZE[1])).convert("L")
        if sum(edge.histogram()[:240]) < edge.width * edge.height * 0.02:
            raise ValueError("FLUX backdrop has no visible ground at the bottom edge")
        reader_plate.crop((0, FLOOR_START, SIZE[0], SIZE[1])).save(strip, format="PNG")
    result = inspect_render(
        strip.getvalue(), "qwen3-vl:2b-instruct",
        "Classify what fills this crop of the placement area. Choose walkable_ground for visible horizontal "
        "floor or terrain extending toward the viewer, furniture_or_wall for a vertical surface such as "
        "a shelf, trim, baseboard or cabinet front, or blank_or_border for blank paper or a border. "
        "A small hint of floor at an edge does not make the crop walkable_ground. Return only surface.",
        {"surface": {"type": "string", "enum": ["walkable_ground", "furniture_or_wall", "blank_or_border"]}},
    )
    if not isinstance(result, dict) or result.get("surface") != "walkable_ground":
        raise ValueError("FLUX backdrop has no visible ground in front of the setting")


def review_foreground(png, others):
    counts = inspect_render(
        png, "qwen2.5vl:3b",
        "Count the visible living figures. Count caterpillar figures separately as bookworms. "
        "Count every other living figure, including partial bodies and faces, as other_figures. "
        "An object or a decorative surface is never a living figure. Return only the two counts.",
        {"bookworms": {"type": "integer"}, "other_figures": {"type": "integer"}},
    )
    if (not isinstance(counts, dict) or type(counts.get("bookworms")) is not int
            or type(counts.get("other_figures")) is not int
            or counts["bookworms"] != 1 or counts["other_figures"] != others):
        raise ValueError("The foreground cast does not match the approved scene")


def render_layers(client, request_path, puppet, output):
    request = json.loads(request_path.read_text(encoding="utf-8"))
    plan = request["layer_plan"]
    if len(plan["clear_areas"]) != 1:
        raise ValueError("FLUX needs one named upper opening")
    references = [puppet]
    for name in request["figure_reference_files"]:
        path = (request_path.parent / name).resolve(strict=True)
        if path.parent != request_path.parent.resolve():
            raise ValueError("Unexpected approved reference path")
        references.append(path)
    if len(references) > 4:
        raise ValueError("FLUX supports Bookworm and up to three approved figures in one scene")
    style = ("Use only the supplied original designs. Exclude screen designs, performer likenesses and "
             "external visual references. " + BOOKWORM_DESIGN + " " + INK_STYLE)
    seed = int.from_bytes(sha256(request["job_id"].encode()).digest()[:4], "big")
    count = len(references) - 1
    cast = ("The only living figure is one scarf-wearing caterpillar. The first reference shows this "
            "caterpillar. No humans, no other faces, no other animals, no human hands. " if count == 0 else
            f"Draw exactly {count + 1} living figures: one scarf-wearing caterpillar and {count} additional "
            "figures. Reference 1 shows the caterpillar. Each subsequent reference supplies one numbered "
            "figure. Do not draw extra figures or copy the reference turnaround poses. ")
    foreground_prompt = (
        "One portrait ink cutout, 3:5. " + cast + plan["foreground"] + " " +
        "Leave a broad, uninterrupted flat pure lime green (#00FF00) surround on all four edges. "
        "Align every grounded figure's feet or underside on the same horizontal ground line. "
        "Keep the full silhouette inside the frame. Keep the drawing grayscale and the white highlights solid. "
        "Draw the subjects and their immediate props on the uniform green. No scenery, border or writing. " + style
    )
    client.ready()
    background = client.render(backdrop_prompt(plan), [], seed, "bookworm-background")
    (output.parent / "flux-background.png").write_bytes(background)
    review_floor(background)
    foreground = client.render(foreground_prompt, references, seed + 1, "bookworm-foreground")
    (output.parent / "flux-foreground.png").write_bytes(foreground)
    review_foreground(foreground, count)
    with Image.open(BytesIO(background)) as plate, Image.open(BytesIO(foreground)) as figures:
        manifest = layer_manifest(request, plate, figures)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scene", type=Path)
    parser.add_argument("puppet", type=Path)
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    client = ComfyFlux(os.environ["BOOKWORM_COMFY_URL"], os.environ["BOOKWORM_COMFY_PASSWORD"],
                       float(os.environ["BOOKWORM_COMFY_DEADLINE"]))
    render_layers(client, args.scene, args.puppet, args.manifest)


if __name__ == "__main__":
    main()
