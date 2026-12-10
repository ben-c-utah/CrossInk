"""Local Bookworm library, visual design and cached draft controls."""
import argparse
import base64
from contextlib import closing
from datetime import date
from io import BytesIO
import json
import os
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from PIL import Image

from bookworm_artwork import (BOOK_ONLY_ART_DIRECTION, IMAGE_URL, REFERENCE, REVIEW_MODEL, TEXT_MODEL,
                              describe_without_names, image_request, post_json, review_image)
from bookworm_feed import FeedJobs
from bookworm_library import STYLE, VERSION, chapter_facts, extract_facts, import_book, register_source
from bookworm_references import reference_count
from bookworm_wiki import import_wiki, sheet_evidence

# Only explicit, non-narrative topics can leave the local library.
TOPICS = {"motorcycle": "Motorcycle", "teacup": "Teacup", "coat fastening": "Toggle button",
          "horse harness": "Horse harness", "pocket watch": "Pocket watch"}


def setup(db):
    db.execute("CREATE TABLE IF NOT EXISTS preferences(key TEXT PRIMARY KEY,value TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS research(topic TEXT PRIMARY KEY, url TEXT,
        day TEXT, purpose TEXT, note TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS sheet_attempts(
        book TEXT, entity TEXT, revision INTEGER, PRIMARY KEY(book,entity,revision))""")


def preference(db, key, default):
    row = db.execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def facts_for(db, book, entity):
    return [fact for row in db.execute("SELECT spine,facts FROM chapters WHERE book=? AND version=? ORDER BY spine",
                                       (book, VERSION)) for fact in chapter_facts(db,book,row[0],row[1])
            if fact["entity"].casefold() == entity.casefold()]


def sheet(db, args):
    if args.wiki_scene:
        if not args.png or args.spine is not None or args.end is not None:
            raise ValueError("Register a wiki reference with --png and --wiki-scene")
        records = [sheet_evidence(db, args.book, args.wiki_scene, args.entity)]
    else:
        if args.spine is None or args.end is None:
            raise ValueError("Pass both --spine and --end for an EPUB reference")
        records = [f for f in facts_for(db, args.book, args.entity) if (f["spine"], f["end"]) <= (args.spine, args.end)]
    if not records:
        raise ValueError("No indexed evidence for this design at that point")
    # Keep future true names out of the external brief. Use the source passages
    # for this design state only. The internal catalog key stays on the PC.
    with db:
        db.execute("BEGIN IMMEDIATE")
        rev = db.execute("""SELECT 1+coalesce(max(revision),0) FROM (
            SELECT revision FROM designs WHERE book=? AND entity=? UNION ALL
            SELECT revision FROM sheet_attempts WHERE book=? AND entity=?)""",
                         (args.book,args.entity,args.book,args.entity)).fetchone()[0]
        if not args.png:
            used = reference_count(db)
            if used >= int(preference(db, "reference_allowance", "0")):
                raise ValueError("Reference request allowance exhausted")
            token = os.environ["OPENAI_API_KEY"]
            db.execute("INSERT INTO sheet_attempts VALUES(?,?,?)", (args.book,args.entity,rev))
    if args.png:
        data = args.png.read_bytes()
    else:
        request = image_request("Reference study", REFERENCE)
        views = ("compact location study with a plan and eye-level landmark silhouettes" if args.location else
                 "four separate full-body views at one scale: front, back, left profile, right profile. "
                 "Keep age, posture and anatomical left/right accessories consistent.")
        descriptions = [f["quote"] for f in records if f["kind"] in {"person", "appearance", "location", "prop"}][:12]
        direction = describe_without_names(
            f"Eligible book descriptions: {json.dumps(descriptions, ensure_ascii=False)}. "
            f"Owner's original design choices: {args.choices}", [args.entity])
        request["prompt"] = ("Original monochrome ink storybook design, " + views +
            " Match the engraving style of the supplied puppet. Draw only the subject of this design. "
            "Use confident contours, sparse hatching, upper-left light, clear silhouette. "
            "Use a neutral reference view. Make the defining features read first at small size. Keep supporting "
            "features proportionate. Use a cited relationship cue for expression in the face study. "
            + BOOK_ONLY_ART_DIRECTION + " " + direction)
        request["size"] = "1280x768"
        result = post_json(IMAGE_URL, request, maximum=20*1024*1024, timeout=300, token=token)
        data = base64.b64decode(result["data"][0]["b64_json"], validate=True)
    if len(data)>16*1024*1024:
        raise ValueError("Sheet too large")
    with Image.open(BytesIO(data)) as image:
        if image.format != "PNG" or image.width*image.height>4_000_000:
            raise ValueError("Expected a PNG reference sheet")
        image.verify()
    with db:
        db.execute("""INSERT INTO designs(book, entity, revision, style, evidence, choices, png)
                   VALUES(?,?,?,?,?,?,?)""",
                   (args.book, args.entity, rev, STYLE, json.dumps(records), json.dumps(args.choices), data))
    return {"revision":rev,"approved":False}


def research(db, topic):
    if preference(db,"lookup","off") != "on":
        raise ValueError("Enable lookup on this PC first")
    title = TOPICS[topic]
    url = "https://en.wikipedia.org/wiki/" + quote(title.replace(" ","_"))
    query = urlencode({"action":"query","format":"json","prop":"extracts","exintro":1,
                       "explaintext":1,"exsentences":2,"titles":title})
    with urlopen(Request("https://en.wikipedia.org/w/api.php?"+query,
                         headers={"User-Agent":"CrossInk-Bookworm/1.0 (owner reference lookup)"}),timeout=12) as response:
        pages = json.loads(response.read(64000))["query"]["pages"]
    note = next(iter(pages.values())).get("extract","")[:600]
    if not note:
        raise ValueError("No factual note returned")
    with db:
        db.execute("INSERT OR REPLACE INTO research VALUES(?,?,?,?,?)",
                   (topic,url,date.today().isoformat(),"Physical object reference",note))
    return {"source":url,"provisional":note}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True,type=Path,help="existing paired or isolated bookworm-feeds.sqlite3")
    parser.add_argument("--model",default=TEXT_MODEL)
    commands=parser.add_subparsers(dest="command",required=True)
    imp=commands.add_parser("import"); imp.add_argument("epub",type=Path); imp.add_argument("--edition")
    source = commands.add_parser("source", help="register an EPUB for character evidence recovery without indexing it")
    source.add_argument("epub", type=Path)
    source.add_argument("--edition")
    wiki=commands.add_parser("wiki-import", help="index curated, cited scene cards from Obsidian")
    wiki.add_argument("vault", type=Path); wiki.add_argument("manifest", type=Path)
    wiki.add_argument("--reader-edition", help="explicitly bind a different reader edition; text must still align")
    cmds={name:commands.add_parser(name) for name in ("jobs","inspect","draft","accept","review","facts","sheet",
                                                      "approve","preview","library","correct","lookup","research","allowance")}
    for name in ("inspect","draft","accept","review"):
        cmds[name].add_argument("job")
    for name in ("facts","sheet","approve","preview","library","correct"):
        cmds[name].add_argument("book")
    for name in ("facts","sheet","approve","preview"):
        cmds[name].add_argument("entity")
    for name in ("approve","preview"):
        cmds[name].add_argument("revision",type=int)
    for name in ("approve", "accept"):
        cmds[name].add_argument("--book-only-reviewed", action="store_true", required=True,
                                help="confirm the draft uses book descriptions and passes visual review for adaptation likeness")
    for name in ("preview","draft"):
        cmds[name].add_argument("output",type=Path)
    corr = cmds["correct"]
    corr.add_argument("spine",type=int)
    corr.add_argument("start",type=int)
    corr.add_argument("quote")
    corr.add_argument("--entity", help="correct entity name; omit to withdraw this assertion")
    ref=cmds["sheet"]; ref.add_argument("spine",type=int,nargs="?"); ref.add_argument("end",type=int,nargs="?")
    ref.add_argument("--wiki-scene")
    ref.add_argument("--choices", required=True,
                     help="original choices, defining and supporting features, and any cited expression cue")
    ref.add_argument("--png",type=Path); ref.add_argument("--location",action="store_true")
    cmds["lookup"].add_argument("value",choices=["on","off"])
    cmds["research"].add_argument("topic",choices=TOPICS)
    cmds["allowance"].add_argument("value",type=int)
    a=parser.parse_args()
    jobs=FeedJobs(a.db)
    with closing(jobs.connect()) as db:
        with db: setup(db)
        cmd=a.command
        if cmd=="import":
            result=import_book(jobs,a.epub,a.edition,lambda t:extract_facts(t,a.model))
        elif cmd=="source":
            result=register_source(jobs, a.epub, a.edition)
        elif cmd=="wiki-import":
            result=import_wiki(jobs,a.vault,a.manifest,a.reader_edition)
        elif cmd=="jobs":
            result=db.execute("""SELECT id,book,CASE WHEN artwork IS NOT NULL THEN 'approved'
                    WHEN rejection IS NOT NULL THEN 'held' WHEN image_attempts.job IS NOT NULL THEN 'processing'
                    ELSE 'queued' END FROM feeds LEFT JOIN image_attempts ON id=job ORDER BY feeds.rowid DESC""").fetchall()
        elif cmd=="inspect":
            attempt = db.execute("SELECT rejection,review_checks,grounded_scene FROM image_attempts WHERE job=?",
                                 (a.job,)).fetchone()
            grounded = json.loads(attempt[2]) if attempt and attempt[2] else {}
            result={"plan":jobs.scene_plan(a.job),"review":db.execute(
                "SELECT action,detail,at FROM review_history WHERE job=?",(a.job,)).fetchall(),
                "attempt":attempt[:2] if attempt else None,
                "visual_requirements":grounded.get("visual_requirements", [])}
        elif cmd in ("accept","review"):
            jobs.recover(a.job, cmd, lambda png, scene, grounded: review_image(
                png, scene, REVIEW_MODEL, grounded_scene=grounded),
                         book_only_reviewed=cmd == "accept" and a.book_only_reviewed)
            result="Approved. Recheck the archived meal on the reader."
        elif cmd in ("draft","preview"):
            row=(db.execute("SELECT output FROM image_attempts WHERE job=?",(a.job,)) if cmd=="draft" else
                 db.execute("SELECT png FROM designs WHERE book=? AND entity=? AND revision=?",(a.book,a.entity,a.revision))).fetchone()
            if not row or not row[0]: raise ValueError("No cached image")
            with a.output.open("xb") as output: output.write(row[0])
            result=str(a.output)
        elif cmd=="correct":
            key=(a.book,a.spine,a.start,a.quote)
            with db:
                db.execute("BEGIN IMMEDIATE")
                chapter=db.execute("SELECT facts FROM chapters WHERE book=? AND spine=? AND version=?",
                                   (a.book,a.spine,VERSION)).fetchone()
                if not chapter or not any(f["start"]==a.start and f["quote"]==a.quote for f in json.loads(chapter[0])):
                    raise ValueError("Unknown source assertion")
                rev=db.execute("SELECT coalesce(max(revision),0)+1 FROM fact_edits WHERE book=? AND spine=? AND start=? AND quote=?",key).fetchone()[0]
                db.execute("INSERT INTO fact_edits VALUES(?,?,?,?,?,?)", (*key,rev,json.dumps({"entity":a.entity}) if a.entity else None))
            result={"revision":rev}
        elif cmd=="facts": result=facts_for(db,a.book,a.entity)
        elif cmd=="sheet": result=sheet(db,a)
        elif cmd=="library":
            result = db.execute("""SELECT entity, revision, choices, approved AND book_only_reviewed
                                   FROM designs WHERE book=?""", (a.book,)).fetchall()
        elif cmd=="approve":
            with db:
                approved = db.execute("""UPDATE designs SET approved=1, book_only_reviewed=1
                                         WHERE book=? AND entity=? AND revision=?""", (a.book, a.entity, a.revision))
                if not approved.rowcount:
                    raise ValueError("Unknown revision")
            result="Design approved"
        elif cmd=="research": result=research(db,a.topic)
        else:
            if cmd=="allowance" and a.value<0: raise ValueError("Expected a nonnegative lifetime allowance")
            with db:
                db.execute("INSERT OR REPLACE INTO preferences VALUES(?,?)",
                           ("reference_allowance" if cmd=="allowance" else "lookup",str(a.value)))
            result=a.value
        print(json.dumps(result,ensure_ascii=False))


if __name__=="__main__":
    main()
