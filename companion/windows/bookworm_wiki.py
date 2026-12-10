"""Import curated Obsidian scene notes and verify their source in reader meals."""
from contextlib import closing
import hashlib
import json
import re

from bookworm_feed import valid_id
from bookworm_planner import SCORES


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wiki_scenes (
        book TEXT, key TEXT, record TEXT, PRIMARY KEY(book,key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS wiki_relationships (
        book TEXT, heading TEXT, record TEXT, PRIMARY KEY(book,heading))""")
    db.execute("""CREATE TABLE IF NOT EXISTS wiki_cast_sources (
        book TEXT PRIMARY KEY, vault TEXT NOT NULL, cast_index TEXT NOT NULL, revision TEXT NOT NULL,
        epub TEXT NOT NULL, epub_sha256 TEXT NOT NULL)""")


def words(text):
    text = re.sub(r"(?<=\w)[\u00ad-](?=\w)", "", text.casefold())
    return " ".join(re.findall(r"\w+", text))


def vault_file(vault, name):
    path = (vault / name).resolve()
    if not path.is_relative_to(vault) or not path.is_file():
        raise ValueError("Expected an existing file in the Obsidian vault")
    return path


def source_anchors(vault, locators, chapter_cache):
    anchors = {}
    for locator in locators:
        chapter, block = locator.split("#^", 1)
        if chapter not in chapter_cache:
            content = vault_file(vault, chapter + ".md").read_text(encoding="utf-8")
            chapter_cache[chapter] = {value: words(text) for text, value in
                                      re.findall(r"(?m)^(.+?)[ \t]+\^([\w-]+)$", content)}
        anchor = chapter_cache[chapter].get(block, "")
        if not 8 <= len(anchor.split()) <= 256:
            raise ValueError(f"Wiki citation needs a distinctive source paragraph: {locator}")
        anchors[locator] = anchor
    return anchors


def read_relationships(vault, config, chapter_cache):
    if config is None:
        return {}
    note = config["note"]
    text = vault_file(vault, note).read_text(encoding="utf-8")
    sections = re.split(r"(?m)^## (.+)$", text)
    sections = dict(zip(sections[1::2], sections[2::2]))
    groups = {}
    for group in config["groups"]:
        heading, cast = group["heading"], group["cast"]
        if heading not in sections or heading in groups:
            raise ValueError(f"Expected a unique wiki relationship heading: {heading}")
        if not (isinstance(cast, list) and 2 <= len(cast) <= 4 and all(
                isinstance(aliases, list) and aliases and all(isinstance(n, str) and words(n) for n in aliases)
                for aliases in cast)):
            raise ValueError(f"Expected separate sets of names for the participants in {heading}")
        names = [{words(n) for n in aliases} for aliases in cast]
        if len(set.union(*names)) != sum(len(participant) for participant in names):
            raise ValueError(f"Relationship participants share a name in {heading}")
        stages = []
        parts = re.split(r"(?m)^### (.+)$", sections[heading])
        for label, body in zip(parts[1::2], parts[2::2]):
            cues = re.findall(r"(?m)^\*\*For (illustration|this scene)\.\*\*[ \t]+(.+)$", body)
            if not cues:
                continue
            locators = re.findall(r"\[\[([^\[\]|#]+#\^[\w-]+)(?:\|[^\[\]]+)?\]\]", body)
            if len(cues) != 1 or not locators:
                raise ValueError(f"Expected one illustration cue with source citations in {heading} / {label}")
            scope, cue = cues[0]
            stages.append(dict(stage=label, cue=cue.strip(), scene_only=scope == "this scene",
                               anchors=source_anchors(vault, locators, chapter_cache)))
        if not stages:
            raise ValueError(f"No cited illustration stages in {heading}")
        groups[heading] = dict(note=note, cast=[sorted(participant) for participant in names], stages=stages)
    return groups


def import_wiki(jobs, vault, manifest, reader_edition=None):
    vault = vault.resolve()
    card_set = json.loads(manifest.read_text(encoding="utf-8"))
    epub = vault_file(vault, card_set["epub"])
    with epub.open("rb") as source:
        fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
    if fingerprint != card_set["epub_sha256"]:
        raise ValueError("Wiki source EPUB fingerprint does not match the manifest")
    book = reader_edition if reader_edition is not None else fingerprint[:32]
    if not valid_id(book):
        raise ValueError("Expected a reader edition fingerprint")

    chapter_cache = {}
    records = {}
    for card in card_set["scenes"]:
        key = card["id"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", key) or key in records:
            raise ValueError("Expected unique scene IDs made of lowercase words")
        note = vault_file(vault, card["note"]).read_text(encoding="utf-8")
        for locator in card["required"]:
            if f"[[{locator}|" not in note and f"[[{locator}]]" not in note:
                raise ValueError(f"Scene citation is missing from its wiki note: {locator}")
        anchors = source_anchors(vault, card["required"], chapter_cache)
        if len(set(anchors.values())) < 2:
            raise ValueError("A wiki scene needs two distinct source paragraphs")

        cast, props, place = (card[field] for field in ("cast", "props", "place"))
        if (not isinstance(cast, list) or not cast or not isinstance(props, list)
                or not all(isinstance(value, str) and value.strip() for value in [*cast, *props, place])):
            raise ValueError("A wiki scene needs visible cast and a setting")
        if not all(isinstance(card[field], str) and card[field].strip() for field in ("action", "role")):
            raise ValueError("A wiki scene needs a visual action and a Bookworm role")
        scores = card["scores"]
        if set(scores) != set(SCORES) or not all(type(value) is int and 1 <= value <= 5 for value in scores.values()):
            raise ValueError("Expected a score from 1 to 5 for each scene dimension")
        record = dict(card, anchors=anchors, score=sum(scores.values()), **scores)
        record["revision"] = hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
        records[key] = record

    relationships = read_relationships(vault, card_set.get("relationships"), chapter_cache)
    cast_index = card_set.get("cast_index")
    if cast_index:
        index_path = vault_file(vault, cast_index)
        cast_files = [index_path, *sorted((index_path.parent / "Cast").glob("*.md"))]
        digest = hashlib.sha256(fingerprint.encode())
        citations = set()
        for path in cast_files:
            note = vault_file(vault, path.relative_to(vault)).read_bytes()
            digest.update(note)
            citations.update(re.findall(r"\[\[([^\[\]|#]+)#\^[\w-]+(?:\|[^\[\]]+)?\]\]",
                                        note.decode("utf-8")))
        for chapter in sorted(citations):
            try:
                digest.update(vault_file(vault, chapter + ".md").read_bytes())
            except ValueError:
                continue
        revision = digest.hexdigest()
    with closing(jobs.connect()) as db, db:
        if book == fingerprint[:32]:
            db.execute("INSERT OR REPLACE INTO book_sources VALUES(?,?)", (book, str(epub)))
        db.execute("DELETE FROM wiki_cast_sources WHERE book=?", (book,))
        if cast_index:
            db.execute("INSERT INTO wiki_cast_sources VALUES(?,?,?,?,?,?)",
                       (book, str(vault), cast_index, revision, str(epub), fingerprint))
        db.execute("DELETE FROM wiki_scenes WHERE book=?", (book,))
        db.executemany("INSERT INTO wiki_scenes VALUES(?,?,?)",
                       ((book, key, json.dumps(record)) for key, record in records.items()))
        db.execute("DELETE FROM wiki_relationships WHERE book=?", (book,))
        db.executemany("INSERT INTO wiki_relationships VALUES(?,?,?)",
                       ((book, key, json.dumps(record)) for key, record in relationships.items()))
    return {"book": book, "scenes": len(records), "relationships": len(relationships)}


def sheet_evidence(db, book, key, entity):
    row = db.execute("SELECT record FROM wiki_scenes WHERE book=? AND key=?", (book, key)).fetchone()
    if not row:
        raise ValueError("Import the cited wiki scene before registering a reference")
    card = json.loads(row[0])
    if entity.casefold() not in {name.casefold() for name in [*card["cast"], *card["props"], card["place"]]}:
        raise ValueError("The scene does not show this character, place, or object")
    return {"wiki_scene": key, "wiki_revision": card["revision"]}


def source_runs(pages):
    groups = []
    for page in pages:
        if not page["text"].strip():
            continue
        previous = groups[-1][-1] if groups else None
        if previous is None or (previous["spine"], previous["end"]) != (page["spine"], page["start"]):
            groups.append([])
        groups[-1].append(dict(page, normalized=words(page["text"])))

    runs = []
    for group in groups:
        text = " "
        offsets = []
        for p in group:
            lo = len(text)
            text += p["normalized"] + " "
            offsets.append((lo, len(text) - 1, dict(spine=p["spine"], start=p["start"], end=p["end"])))
        runs.append((text, offsets))
    return runs


def match_anchors(anchors, runs):
    for text, offsets in runs:
        evidence = {}
        for locator, anchor in anchors.items():
            first = text.find(f" {anchor} ")
            if first != -1:
                lo, hi = first + 1, first + 1 + len(anchor)
                evidence[locator] = [p for start, end, p in offsets if start < hi and end > lo]
        if len(evidence) == len(anchors):
            yield evidence


def pages_through(db, feed, spans):
    previous = db.execute("""SELECT payload FROM feeds WHERE book=? AND rowid <
        (SELECT rowid FROM feeds WHERE id=?)""", (feed["book"], feed["id"]))
    pages = [p for row in previous for p in json.loads(row[0])["pages"]] + feed["pages"]
    stop = max((s["spine"], s["end"]) for s in spans)
    return sorted((p for p in pages if (p["spine"], p["end"]) <= stop),
                  key=lambda p: (p["spine"], p["start"]))


def relationship_cues(jobs, feed, choice):
    cast = {words(name) for name in choice["cast"]}
    if len(cast) < 2:
        return []
    with closing(jobs.connect()) as db:
        groups = [(heading, json.loads(record)) for heading, record in db.execute(
            "SELECT heading, record FROM wiki_relationships WHERE book=? ORDER BY heading", (feed["book"],))]
        visible = [(heading, group) for heading, group in groups
                   if all(cast.intersection(names) for names in group["cast"])]
        if not visible:
            return []
        runs = source_runs(pages_through(db, feed, choice["spans"]))

    scene_ranges = {(s["spine"], s["start"], s["end"]) for s in choice["spans"]}
    scene_runs = source_runs(p for p in feed["pages"] if (p["spine"], p["start"], p["end"]) in scene_ranges)
    cues = []
    for heading, group in visible:
        # Later stages in a note supersede earlier guidance once the reader has witnessed them.
        for stage in reversed(group["stages"]):
            evidence = next(match_anchors(stage["anchors"], scene_runs if stage.get("scene_only") else runs), None)
            if evidence:
                cues.append(dict(heading=heading, note=group["note"], stage=stage["stage"],
                                 cue=stage["cue"], evidence=evidence))
                break
    return cues


def wiki_candidates(jobs, feed):
    with closing(jobs.connect()) as db:
        cards = [json.loads(row[0]) for row in db.execute(
            "SELECT record FROM wiki_scenes WHERE book=? ORDER BY key", (feed["book"],))]
    if not cards:
        return []

    runs = source_runs(feed["pages"])
    events = []
    for card in cards:
        evidence = next(match_anchors(card["anchors"], runs), None)
        if evidence:
            spans = sorted({(p["spine"], p["start"], p["end"]) for pages in evidence.values() for p in pages})
            event = {field: card[field] for field in (*SCORES, "score", "cast", "action", "props", "place", "role")}
            events.append(dict(event, wiki_scene=card["id"], wiki_revision=card["revision"],
                               wiki_note=card["note"], evidence=evidence,
                               spans=[dict(spine=s, start=b, end=e) for s, b, e in spans]))
    return events


def wiki_visual_sources(jobs, feed, choice):
    with closing(jobs.connect()) as db:
        row = db.execute("SELECT record FROM wiki_scenes WHERE book=? AND key=?",
                         (feed["book"], choice["wiki_scene"])).fetchone()
    if not row:
        return []
    card = json.loads(row[0])
    if (card["revision"] != choice.get("wiki_revision") or card["action"] != choice.get("action")
            or choice.get("evidence") not in match_anchors(card["anchors"], source_runs(feed["pages"]))):
        return []
    return [{"locator": locator, "text": text} for locator, text in card["anchors"].items()]
