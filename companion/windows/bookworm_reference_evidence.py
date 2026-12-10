"""Recover character evidence from local sources through the scene's last cited page."""

from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import re
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from bookworm_library import VERSION, epub_spine, read_xml, visible_text
from bookworm_planner import reassemble, sentence_ranges
from bookworm_wiki import source_anchors, vault_file, words


APPEARANCE = re.compile(
    r"\b(?:hair|eyes|spectacles|glasses|scar|freckles|face|nose|tall|short|thin|skin|beard|"
    r"wore|wearing|robes?|coat|shoes|pupil|boy|girl|child|teacher|professor|hands|feet)\b", re.I
)
WIKI_LINK = re.compile(r"\[\[([^\[\]|#]+#\^[\w-]+)(?:\|[^\[\]]+)?\]\]")


def position(page):
    return page["spine"], page["end"]


def history(db, book, stop):
    return sorted(
        (page for (body,) in db.execute("SELECT payload FROM feeds WHERE book=?", (book,))
         for page in json.loads(body)["pages"] if position(page) <= stop and page["text"].strip()),
        key=lambda page: (page["spine"], page["start"]),
    )


def source_stamp(db, book, stop):
    """Change only when relevant local inputs are different."""
    pages = history(db, book, stop)
    source = db.execute("SELECT epub FROM book_sources WHERE book=?", (book,)).fetchone()
    wiki = db.execute("SELECT revision FROM wiki_cast_sources WHERE book=?", (book,)).fetchone()
    chapters = db.execute(
        "SELECT spine, facts FROM chapters WHERE book=? AND version=? AND spine<=? ORDER BY spine",
        (book, VERSION, stop[0]),
    ).fetchall()
    corrections = db.execute(
        "SELECT spine, start, quote, revision, replacement FROM fact_edits WHERE book=? AND spine<=? "
        "ORDER BY spine, start, quote, revision", (book, stop[0]),
    ).fetchall()
    approved = db.execute(
        "SELECT entity, revision FROM designs WHERE book=? AND approved=1 AND book_only_reviewed=1 ORDER BY entity,revision",
        (book,),
    ).fetchall()
    automatic = db.execute(
        "SELECT entity,evidence_key,attempt FROM bookworm_reference_attempts WHERE book=? AND state='ready' "
        "AND (spine,end)<=(?,?) ORDER BY entity,evidence_key,attempt", (book, *stop),
    ).fetchall()
    return sha256(json.dumps([pages, source, wiki, chapters, corrections, approved, automatic],
                             ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def aligned_prefix(text, excerpt):
    """Use the actual reader page to find an unambiguous cutoff in the EPUB."""
    cleaned = re.sub(r"(?<=\w)[\u00ad-](?=\w)", "", text)
    tokens = list(re.finditer(r"\w+", cleaned))
    indexed = " " + " ".join(token[0].casefold() for token in tokens) + " "
    normalized = words(excerpt)
    if not normalized:
        return None
    needle = f" {normalized} "
    first = indexed.find(needle)
    if first < 0:
        return None
    if indexed.find(needle, first + 1) >= 0:
        raise ValueError("Reader page matches more than once")
    last = indexed[:first + len(needle)].count(" ") - 2
    end = tokens[last].end()
    return cleaned[:end] + re.match(r"""[.!?'"’”]*""", cleaned[end:])[0]


def scan_book(path, fingerprint, last_page, *, equivalent=False):
    """Read only the verified edition and put no later text into the evidence pool."""
    try:
        with Path(path).open("rb") as stream:
            if not file_digest(stream, "sha256").hexdigest().startswith(fingerprint):
                print("Bookworm reference rescan skipped: edition changed", flush=True)
                return []
            with ZipFile(stream) as archive:
                spine = epub_spine(archive)
                stop, prefix = find_cutoff(archive, spine, last_page, equivalent)
                if stop is None:
                    print("Bookworm reference rescan skipped: reader page did not align uniquely", flush=True)
                    return []
                sections = [visible_text(read_xml(archive, name, 4_000_000), separate_blocks=True)
                            for name in spine[:stop]]
                return [*sections, prefix]
    except (OSError, BadZipFile, ParseError, AttributeError, IndexError, KeyError, ValueError) as error:
        print(f"Bookworm reference rescan unavailable: {type(error).__name__}", flush=True)
        return []


def find_cutoff(archive, spine, page, equivalent):
    # An explicitly bound wiki edition may use different spine positions. A
    # complete reader page must match uniquely before using its earlier text.
    choices = range(len(spine)) if equivalent else (page["spine"],)
    matching = []
    for i in choices:
        if not 0 <= i < len(spine):
            continue
        text = visible_text(read_xml(archive, spine[i], 4_000_000), separate_blocks=True)
        prefix = aligned_prefix(text, page["text"])
        if prefix is not None:
            matching.append((i, prefix))
            if len(matching) > 1:
                break
    return matching[0] if len(matching) == 1 else (None, None)


class CharacterEvidence:
    def __init__(self, jobs, feed, stop):
        self.book = feed["book"]
        with closing(jobs.connect()) as db:
            self.pages = history(db, self.book, stop)
            self.source = db.execute("SELECT epub FROM book_sources WHERE book=?", (self.book,)).fetchone()
            wiki = db.execute("SELECT vault,cast_index,epub,epub_sha256 FROM wiki_cast_sources WHERE book=?",
                              (self.book,)).fetchone()
        self.page_text = [run["text"] for run in reassemble(self.pages)]
        self.rescanned = None
        self.equivalent = (wiki[2], wiki[3]) if wiki and wiki[3][:32] != self.book else None
        self.vault = Path(wiki[0]) if wiki else None
        self.cast_notes = {}
        if wiki:
            try:
                index = vault_file(self.vault, wiki[1])
                for path, label in re.findall(r"\[\[([^|\]#]+)\|([^\]]+)\]\]", index.read_text(encoding="utf-8")):
                    if Path(path).parent == Path(wiki[1]).parent / "Cast":
                        self.cast_notes[label] = path
            except (OSError, UnicodeError, ValueError) as error:
                print(f"Bookworm cast wiki unavailable: {type(error).__name__}", flush=True)

    def resolve(self, name):
        spelling = words(name)
        exact = [label for label in self.cast_notes if words(label) == spelling]
        aliases = [label for label in self.cast_notes if spelling in words(label).split()]
        canonical = exact[0] if exact else aliases[0] if len(aliases) == 1 else name
        names = [canonical, name]
        # Only use token aliases that resolve to a single wiki character.
        for token in words(canonical).split():
            if sum(token in words(label).split() for label in self.cast_notes) == 1:
                names.append(token)
        if not self.cast_notes and len(spelling.split()) > 1:
            names.append(spelling.split()[0])
        return canonical, list(dict.fromkeys(names))

    def rescan(self):
        if self.rescanned is None:
            self.rescanned = scan_book(self.source[0], self.book, self.pages[-1]) if self.source and self.pages else []
            if not self.rescanned and self.equivalent and self.pages:
                self.rescanned = scan_book(*self.equivalent, self.pages[-1], equivalent=True)

    def excerpts(self, entity, names, facts):
        texts = self.page_text + (self.rescanned or [])
        aliases = {words(name) for name in names} - {""}
        if not aliases:
            return [], set()
        matches = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(aliases)) + r")\b")
        citations = []
        appearance_citations = set()
        if entity in self.cast_notes:
            try:
                note = vault_file(self.vault, self.cast_notes[entity] + ".md").read_text(encoding="utf-8")
                sections = re.split(r"(?m)^## (.+)$", note)
                relevant = dict(zip(sections[1::2], sections[2::2]))
                appearance_locators = WIKI_LINK.findall(relevant.get("Appearance", ""))
                locators = [*appearance_locators, *WIKI_LINK.findall(relevant.get("Who they are", ""))]
                searchable = [" " + words(text) + " " for text in texts]
                cache = {}
                for locator in dict.fromkeys(locators):
                    try:
                        anchor = source_anchors(self.vault, [locator], cache)[locator]
                    except ValueError:
                        continue
                    if any(f" {anchor} " in text for text in searchable):
                        citations.append(anchor)
                        if locator in appearance_locators:
                            appearance_citations.add(anchor)
            except (OSError, UnicodeError, ValueError) as error:
                print(f"Bookworm cast citation unavailable: {type(error).__name__}", flush=True)
        appearances = [fact["quote"] for fact in facts if words(fact["entity"]) in aliases
                       and fact["kind"] in {"person", "appearance"}]
        direct, actions = [], []
        for text in texts:
            clean = " ".join(text.split())
            ranges = sentence_ranges(clean)
            for i, (start, end) in enumerate(ranges):
                excerpt = clean[start:end].strip()
                if not matches.search(words(excerpt)):
                    continue
                if APPEARANCE.search(excerpt):
                    direct.append(excerpt)
                else:
                    actions.append(excerpt)
                if i + 1 < len(ranges):
                    next_line = clean[end:ranges[i + 1][1]].strip()
                    if APPEARANCE.search(next_line) and len(excerpt) + len(next_line) < 420:
                        direct.append(f"{excerpt} {next_line}")
        bounded = (value for value in [*appearances[:5], *citations[:5], *direct[:10], *actions[:8], *actions[-8:]]
                   if 3 <= len(value.split()) and len(value) <= 900)
        excerpts = list(dict.fromkeys(bounded))[:22]
        appearance_citations.update(appearances)
        return excerpts, {index for index, excerpt in enumerate(excerpts, 1) if excerpt in appearance_citations}
