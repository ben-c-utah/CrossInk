"""Compose Bookworm overlays from registered scene layers and named clear areas."""

from hashlib import sha256
from io import BytesIO
import json
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps


SIZE = (480, 800)
LOCAL_MODEL = "qwen2.5:3b"


class InvalidLayeredOverlay(ValueError):
    pass


def feed_digest(feed):
    # Exclude the transport ID so a replay can use an isolated job.
    payload = json.dumps([feed["book"], feed["pages"]], sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False)
    return sha256(payload.encode()).hexdigest()


def local_plan(jobs, feed, model=LOCAL_MODEL):
    from bookworm_artwork import add_scene_context, describe_without_names, strict_schema, word_runs
    from bookworm_planner import PlannerResponseError, plan, scene_brief, sentence_ranges
    from bookworm_reference_evidence import CharacterEvidence, position
    from bookworm_references import CharacterReferences
    from bookworm_wiki import wiki_candidates

    client = build_opener(ProxyHandler({}))

    def ask(spec):
        fmt = spec["format"]
        body = {
            "model": model, "stream": False,
            "format": strict_schema(fmt) if isinstance(fmt, dict) else "json",
            "messages": [
                {"role": "system", "content": spec.get("system", "") + " Respond in JSON."},
                {"role": "user", "content": spec["prompt"]},
            ],
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 2048},
        }
        try:
            request = Request("http://127.0.0.1:11434/api/chat", json.dumps(body).encode(),
                              {"Content-Type": "application/json"})
            with client.open(request, timeout=120) as reply:
                response = json.loads(reply.read(256 * 1024))
            return json.loads(response["message"]["content"])
        except (URLError, TimeoutError, KeyError, ValueError) as error:
            raise PlannerResponseError("Local Bookworm planner did not return a valid response") from error

    ranked = plan(feed, model, ask, wiki_events=wiki_candidates(jobs, feed))
    region_fields = {key: {"type": "string"} for key in ("name", "bounds", "keep_opaque")}
    layout_format = {"type": "object", "properties": {
        "background": {"type": "string"},
        "foreground": {"type": "string"},
        "clear_areas": {"type": "array", "minItems": 1, "maxItems": 1,
                        "items": {"type": "object", "properties": region_fields}},
    }}
    source_runs = word_runs(" ".join(page["text"] for page in feed["pages"]), 5)
    references = CharacterReferences(jobs, model, model, None)
    for choice in ranked["shortlist"]:
        cast = choice["cast"]
        if len(cast) > 3:
            continue
        stop = max(map(position, choice["spans"]))
        evidence_reader = CharacterEvidence(jobs, feed, stop)
        entities = [evidence_reader.resolve(name)[0] for name in cast]
        record = {"choice": dict(choice, cast=entities), "brief": scene_brief(choice)}
        add_scene_context(record, feed, jobs)
        sheets = jobs.scene_sheets(feed["id"], feed["book"], record)
        sheets_by_name = {ref["entity"].casefold(): png for ref, png in sheets}
        figure_sheets = []
        for entity in entities:
            sheet = sheets_by_name.get(entity.casefold())
            if sheet is None:
                cached = references.cached(feed["book"], entity, stop, allow_first_name=True)
                sheet = cached[0] if cached else None
            figure_sheets.append(sheet)
        if any(sheet is None for sheet in figure_sheets):
            continue
        evidence = choice.get("evidence") or record["brief"]
        sentences = [evidence[start:end].strip() for start, end in sentence_ranges(evidence)]
        moment = ask({
            "format": {"type": "object", "properties": {
                "source_sentence": {"type": "integer"}, "action": {"type": "string"},
                "setting": {"type": "string"},
            }},
            "system": "Find one observable action by the listed cast. Include actions told with a pronoun "
                      "when the passage identifies who it refers to. An object moving or being held counts. "
                      "Ignore dialogue and thoughts. Return 'source_sentence' with the number of the sentence "
                      "explicitly describing the same action. Use at most four words for each of the fields "
                      "'action' (verb and object only, no character names) and 'setting' (visible location only). "
                      "Leave setting empty if unspecified. If there is no physical action, leave action empty and "
                      "use 0 for source_sentence.",
            "prompt": json.dumps({"visible_cast": cast, "sentences": dict(enumerate(sentences, 1))},
                                 ensure_ascii=False),
        })
        if not isinstance(moment, dict):
            continue
        source_number, action = (moment.get(key) for key in ("source_sentence", "action"))
        setting = moment.get("setting", "")
        if (type(source_number) is not int or not 1 <= source_number <= len(sentences)
                or not isinstance(action, str) or not action.strip() or not isinstance(setting, str)):
            continue
        if (word_runs(action, 5) | word_runs(setting, 5)) & source_runs:
            continue
        visual_brief = {"figures": len(cast), "action": describe_without_names(action, cast),
                        "setting": describe_without_names(setting, cast)}
        cited_context = sentences[max(0, source_number - 2):source_number + 1]
        layout_request = {
            "format": layout_format,
            "system": "Describe a faithful single still on a 480 by 800 portrait canvas. Use one short sentence "
                      "per layer. Put only the visible setting needed for the action in the background. "
                      "Use blank space for any unspecified surroundings. Depict only the listed cast. "
                      "Put the numbered figures and their "
                      "visible action in the lower half. Name one broad, empty opening that touches the top "
                      "edge and leaves several full lines of the underlying page readable. Give the opening "
                      "a short name, describe its position in words and list the solid shapes to preserve. Keep objects, figures "
                      "and their reflections outside the opening. Use the action and setting in the visual "
                      "brief. Omit dialogue, lettering, book titles and character names.",
            "prompt": json.dumps({"visual_brief": visual_brief}, ensure_ascii=False),
        }
        layout = ask(layout_request)
        original_layout = layout
        accepted = False
        for attempt in range(2):
            if not isinstance(layout, dict):
                break
            clear = layout.get("clear_areas")
            if not isinstance(clear, list) or len(clear) != 1 or not all(
                isinstance(item, dict) and all(isinstance(item.get(key), str) and item[key].strip()
                                              for key in region_fields) for item in clear
            ) or not all(isinstance(layout.get(key), str) and layout[key].strip()
                         for key in ("background", "foreground")):
                break
            action = visual_brief["action"]
            foreground = describe_without_names(layout["foreground"], cast)
            if action.casefold() not in foreground.casefold():
                subject = "figure 1" if len(cast) == 1 else "the numbered figures"
                layout["foreground"] = f"Show {subject} performing this action: {action.rstrip('.')}."
            area = clear[0]
            if area["name"].strip().casefold() == area["keep_opaque"].strip().casefold():
                area.update(name="Open space above the scene", bounds="The full width of the upper third",
                            keep_opaque=visual_brief["setting"] or "the lower scene")
            if attempt and layout == original_layout:
                jobs.log_review(feed["id"], "layered_layout_review", {
                    "cast": entities, "attempt": attempt + 1, "layout": layout,
                    "review": {"valid": False, "reason": "The revision repeated the original layout."},
                })
                break
            layout_text = [layout["background"], layout["foreground"], *(clear[0][key] for key in region_fields)]
            sendable_text = [describe_without_names(field, cast) for field in layout_text]
            copied_phrases = set().union(*(word_runs(field, 5) for field in (*layout_text, *sendable_text)))
            copied_phrases &= source_runs
            if copied_phrases:
                review = {"valid": False, "reason": "Describe only the visible action in your own words."}
            else:
                review = ask({
                    "format": "json",
                    "system": "Check that the cited passage supports the action in the visual brief. Check "
                              "that the two scene layers depict the action and setting in the visual brief "
                              "and use only the listed cast. Blank space reserved for page text is always allowed "
                              "and need not appear in the story. On rejection, copy "
                              "the shortest exact phrase in the layout showing the problem. Return JSON "
                              "with 'valid' (boolean), 'layout_quote' (string) and a short 'reason' (string).",
                    "prompt": json.dumps({"visual_brief": visual_brief, "cited_passage": cited_context,
                                          "background": layout["background"], "foreground": layout["foreground"]},
                                         ensure_ascii=False),
                })
            jobs.log_review(feed["id"], "layered_layout_review", {
                "cast": entities, "attempt": attempt + 1, "visual_brief": visual_brief, "source_sentence": source_number,
                "layout": layout, "review": review,
            })
            if isinstance(review, dict) and review.get("valid") is True:
                accepted = True
                break
            if attempt:
                break
            reason = review.get("reason") if isinstance(review, dict) else None
            quote = review.get("layout_quote") if isinstance(review, dict) else None
            feedback = {}
            if (isinstance(reason, str) and reason.strip() and isinstance(quote, str)
                    and quote.strip() and any(quote in field for field in layout_text)):
                feedback = {"disputed_phrase": quote, "review_reason": reason}
            elif copied_phrases:
                feedback = {"review_reason": reason, "avoid_phrases": [" ".join(words) for words in sorted(copied_phrases)]}
            print("Bookworm layout review rejected a candidate; requesting one revision.", flush=True)
            layout = ask({
                **layout_request,
                "system": layout_request["system"] + " Build a new layout from the visual brief. If a disputed "
                          "phrase is supplied, resolve the issue it identifies. Leave optional details out "
                          "and reserve the top opening as blank space.",
                "prompt": json.dumps({"visual_brief": visual_brief, **feedback}, ensure_ascii=False),
            })
        if not accepted:
            continue
        for key in ("background", "foreground"):
            layout[key] = describe_without_names(layout[key], cast)
        for area in clear:
            for key in region_fields:
                area[key] = describe_without_names(area[key], cast)
        return layout, figure_sheets
    raise PlannerResponseError("No ranked Bookworm scene passed the reference and layout checks")


def green_key(image):
    red, green, blue = image.convert("RGB").split()
    excess = ImageChops.subtract(green, ImageChops.lighter(red, blue))
    return excess.point(lambda value: 255 if value >= 55 else 0)


def read_layer(directory, filename):
    path = directory / filename
    if path.resolve().parent != directory.resolve():
        raise ValueError("Bookworm layers must be alongside their manifest")
    with Image.open(path) as image:
        if image.format != "PNG" or max(image.size) > 4096:
            raise ValueError("Expected a Bookworm PNG layer")
        return image.copy()


def shade_ground(canvas, alpha, position, floor_start, retained):
    x, y = position
    first_row = max(0, floor_start - y, alpha.height - 40)
    contact = alpha.crop((0, first_row, alpha.width, alpha.height))
    covered = contact.getprojection()[0]
    if not any(covered):
        raise ValueError("Bookworm foreground has no contact with the ground")
    shadow = Image.new("L", SIZE)
    draw = ImageDraw.Draw(shadow)
    left = 0
    while left < len(covered):
        if not covered[left]:
            left += 1
            continue
        right = left + 1
        while right < len(covered) and covered[right]:
            right += 1
        footprint = contact.crop((left, 0, right, contact.height)).getbbox()
        bottom = y + first_row + footprint[3] - 1
        if right - left >= 5:
            draw.ellipse((x + left - 4, bottom - 3, x + right + 4, bottom + 5), fill=103)
        left = right
    shadow = ImageChops.multiply(shadow.filter(ImageFilter.GaussianBlur(2)), retained)
    canvas.paste((24, 24, 24, 255), (0, 0), shadow)


def compose_manifest(manifest_path, feed, *, clear_names=None):
    try:
        return _compose_manifest(manifest_path, feed, clear_names=clear_names)
    except (OSError, ValueError) as error:
        raise InvalidLayeredOverlay(str(error)) from error
    except (AttributeError, KeyError, TypeError) as error:
        raise InvalidLayeredOverlay("Invalid Bookworm layer manifest") from error


def _compose_manifest(manifest_path, feed, *, clear_names):
    directory = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest["feed_sha256"] != feed_digest(feed):
        raise ValueError("Bookworm layers do not match the saved feed")
    background = read_layer(directory, manifest["background"]).resize(SIZE, Image.Resampling.LANCZOS)
    retained = Image.new("L", SIZE, 255)
    if not manifest["clear_areas"]:
        raise ValueError("Bookworm plan needs a named clear area")
    if clear_names is not None and [item["name"] for item in manifest["clear_areas"]] != clear_names:
        raise ValueError("Renderer changed the planned Bookworm clear areas")
    for region in manifest["clear_areas"]:
        left, top, right, bottom = region["box"]
        x, y = region["seed"]
        if not region["name"].strip() or not region["keep_opaque"].strip() or not (
            0 <= left <= x < right <= SIZE[0] and 0 <= top <= y < bottom <= SIZE[1]
        ):
            raise ValueError("Invalid Bookworm clear-area bounds")
        crop = background.crop((left, top, right, bottom))
        if region["key"] == "white":
            keyed = crop.convert("L").point(lambda value: 255 if value > 237 else 0)
        elif region["key"] == "green":
            keyed = green_key(crop)
        else:
            raise ValueError("Unrecognized Bookworm clear-area key")
        seed = (x - left, y - top)
        if keyed.getpixel(seed) != 255:
            raise ValueError("A planned clear area missed its background key")
        ImageDraw.floodfill(keyed, seed, 128)
        selected = keyed.point(lambda value: 255 if value == 128 else 0)
        retained.paste(0, (left, top, right, bottom), selected)

    canvas = Image.merge("LA", (background.convert("L"), retained)).convert("RGBA")
    for entry in manifest["foreground"]:
        subject = read_layer(directory, entry["file"])
        if entry["key"] == "green":
            subject = Image.merge("LA", (subject.convert("L"), ImageOps.invert(green_key(subject))))
        elif entry["key"] != "alpha" or "A" not in subject.getbands():
            raise ValueError("Bookworm foreground needs a transparency key")
        subject = subject.convert("RGBA")
        bounds = subject.getchannel("A").getbbox()
        if not bounds:
            raise ValueError("Empty Bookworm foreground layer")
        subject = subject.crop(bounds)
        width = entry["width"]
        height = round(subject.height * width / subject.width)
        x, y = entry["position"]
        if width < 1 or height < 1 or not (0 <= x <= SIZE[0] - width and 0 <= y <= SIZE[1] - height):
            raise ValueError("Bookworm foreground placement leaves the canvas")
        subject = subject.resize((width, height), Image.Resampling.LANCZOS)
        alpha = subject.getchannel("A").point(lambda value: 255 if value >= 128 else 0)
        subject.putalpha(alpha)
        if "ground_contact" in entry:
            floor_start = entry["ground_contact"]
            if type(floor_start) is not int or not 0 <= floor_start < y + height:
                raise ValueError("Bookworm foreground placement has no ground plane")
            shade_ground(canvas, alpha, (x, y), floor_start, retained)
        canvas.alpha_composite(subject, (x, y))

    overlay = canvas.convert("LA")
    ink, alpha = overlay.split()
    for x, y in manifest.get("protected_points", []):
        if not (0 <= x < SIZE[0] and 0 <= y < SIZE[1]) or alpha.getpixel((x, y)) != 255:
            raise ValueError("A planned opaque feature became transparent")
    # Six dozen consecutive open rows leave space for multiple lines at reader size.
    open_rows = 0
    pixels = alpha.tobytes()
    for y in range(SIZE[1]):
        row = pixels[y * SIZE[0]:(y + 1) * SIZE[0]]
        open_rows = open_rows + 1 if b"\0" * 200 in row else 0
        if open_rows >= 72:
            break
    else:
        raise ValueError("Bookworm overlay needs a broad opening for page text")
    if ImageChops.multiply(ImageOps.invert(ink), alpha).getbbox() is None:
        raise ValueError("Bookworm overlay has no visible ink")
    output = BytesIO()
    overlay.save(output, format="PNG", optimize=True)
    return output.getvalue()
