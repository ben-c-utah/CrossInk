# Feed the Bookworm

The [Bookworm style guide](BOOKWORM-STYLE.md) defines the ink treatment shared by character sheets, props, places and sleep scenes. Use its [transparent-area prompts and compositing steps](BOOKWORM-STYLE.md#transparent-areas-in-sleep-scenes) for every new sleep scene.

## Obsidian wiki scene cards and reference sheets

For a model-selected moment, the artwork worker classifies each proposed cast member before assigning figure numbers. Groups can appear in the background. Only visible individuals need identity sheets. The local job inspection records the classification and preparation outcome for each candidate it tries.

The [editable character reference flowchart](bookworm-character-reference-flow.html) shows the artwork worker’s reference and recovery workflow. Open it in a browser and choose **Edit workflow** to preview and download changes, or edit the embedded `workflow-data` JSON in the HTML. Update the flowchart alongside changes to character evidence, reference selection, review, or prompt assembly.

The paid artwork worker requires an image reference for each character in the selected cast. It first looks for an eligible approved sheet or a previously generated sheet. For missing sheets, it gathers saved pages and cited cast notes and attempts to align and scan the registered EPUB once through the scene’s last cited page. It uses that evidence to complete the 16-question [personality questionnaire](character-personality-questions.md). Unknown answers stay unknown. A separate appearance pass looks for visible traits of the named character and checks that each supporting phrase occurs in its cited excerpt. Only the name-free drawing labels and filtered design notes go into the brief sent to the image service. Bookworm reviews the new sheet with OpenAI vision and saves passing sheets for automatic reuse.

Register the exact reader EPUB with `bookworm_owner.py --db <db> source <epub>` to enable this rescan without a full model index. The `import` command also registers the EPUB. A verified wiki manifest can include `cast_index`, the vault-relative path to the book’s cast index. Reimport the manifest after updating its cited cast notes. Before enabling paid artwork, set the existing lifetime `allowance` for reference requests once. Automatic sheets draw from that same allowance and can make up to two attempts for a character’s evidence. A request with an uncertain outcome remains reserved.

When a character’s reference remains unavailable, the worker tries another ranked scene. If none works, it records the hold. An evidence hold with no scene request or draft reopens when the applicable saved pages, registered sources, or usable references change.

The Windows owner tool can index cited scene cards from a local vault. Each card names the source EPUB and its fingerprint, a wiki note, at least two distinctive linked source paragraphs, and a short visual direction written in the owner's words. The planner checks those paragraphs within a single contiguous run of newly fed pages. Verified wiki cards rank ahead of model-only candidates. The shortlist records both, and wiki-based image directions use the card's wording and approved references. Source records live on the PC. Text planning sends the relevant excerpts to OpenAI.

Use `bookworm_owner.py --db <isolated-db> wiki-import <vault> <cards.json>` to load cards for the vault EPUB fingerprint. Pass `--reader-edition <fingerprint>` when explicitly binding an equivalent reader edition. The text still has to align to a fed meal. The local Sorcerer's Stone starter card set and appearance catalog are under `artifacts/reading-pet/harry-potter-1`.

The manifest can also name a relationship note and the visible names for each relationship heading. A chronological `###` stage can supply a cited `**For illustration.**` cue for enduring body language or a `**For this scene.**` cue for a specific event. Bookworm checks that all participants are in the selected cast and that the citations match the same edition's fed text through the selected ranges. Scene-only cues require evidence within the selected ranges themselves. The drawing brief gets the latest eligible cue for each relationship, and the inspect record includes its chapter stage, links and matching ranges. The inspect record stays on the PC.

Use `bookworm_owner.py --db <db> sheet <reader-edition> <entity> --wiki-scene <card-id> --png <draft.png> --choices <original-design-notes>` to register a completed local sheet for a named subject in the card. Inspect the draft for recognizable performer likeness and screen designs, then use `approve <reader-edition> <entity> <revision> --book-only-reviewed` after it passes. Leave rejected drafts unapproved. Earlier approvals need this sign-off before reuse. The reviewed sheet becomes eligible once the cited scene is confirmed in text fed through the chosen moment. Use a separate card and sheet for a later visual state.

The project’s [Bookworm art skill](../../.claude/skills/bookworm-art/SKILL.md) defines the book-only artwork rule for scenes and for character, prop and location sheets. Keep research lookup output out of Bookworm image briefs.

Reading earns food for the Bookworm. Home opens his dedicated screen. When the
current book has eligible reading, the screen offers **Feed N pages**. A feed
queues an adventure. After the reader receives and validates the finished
illustration, the next sleep shows it over the reading page. The pet can rest
indefinitely between feeds.

The X4 Pro passed the offline hardware check. Three pages earned one meal that
survived a reboot. The reader now has the paired Wi-Fi transfer and artwork
install flow. The PC can return the approved chariot image for a hardware
round-trip test or generate a new illustration for each meal.

## Reader and storage

- Start with EPUB. Record a page after the normal forward-turn path confirms a
  successfully displayed page was kept open long enough to count toward reading
  pace. Exclude automatic page turns, footnote previews, jumps, skipped pages,
  and layout-only redraws. There is no reliable way to reconstruct previously
  read pages from a saved position alone.
- Store read spans independently per exact EPUB edition. Identify a span by its
  spine entry and source text offsets. Use pagination for the display count
  only. Keep disjoint ranges so jumping ahead cannot fill the gap. Compare
  coverage when the book is repaginated.
- Use the reader's visible page text for prompt excerpts. The PC receives the
  ranges as provenance. It never opens an unread part of the EPUB to recover
  extra context. Context comes from earlier eligible excerpts for that edition.
- The capture journal writes atomic `.read` batches to
  `/.bookworm/<first 16 bytes of EPUB SHA-256 in hex>/`. Each batch begins with
  `BWR1`, followed by a sequence of little-endian 32-bit spine, start, end, and
  text byte count values, then exactly that many UTF-8 bytes. A chapter's
  final displayed page uses `0xffffffff` as its exclusive end marker. This is
  evidence storage. Feed selection only adds ranges outside previous feeds and
  other pages selected for the same meal.
- On Feed the reader writes `pending.feed` in the edition's directory with an
  atomic rename. This file starts with `BWF1` and a 16-byte job ID, followed by
  the same record format with sorted non-overlapping spans. The complete
  excerpt from the displayed page may accompany a smaller unfed span when
  repagination caused the page to overlap old reading. A second Feed for that
  EPUB finds the saved request. Once its illustration is installed, the
  client will archive that request as `<job-id>.fed` for coverage on later meals.

## PC bridge and artwork

- Reuse the paired reader credential and HTTPS connection. One feed attempt
  submits or checks the queued job, then disconnects Wi-Fi. If the bridge is
  offline or still rendering, the Bookworm screen offers an explicit retry.
- The PC persists jobs by ID before acknowledging them. Concurrent or repeated
  requests with identical input resolve to the same job. A matching ID with
  different input is rejected, as is a fresh job overlapping already queued
  ranges. Job state survives a bridge restart. The paired bridge takes
  `POST /reader/bookworm?book=<edition>` accepts the saved request unchanged
  with content type `application/vnd.crossink.bookworm-feed`. The JSON
  version of the endpoint remains available for testing. A
  `GET /reader/bookworm?id=…` returns a pending status or the validated PNG
  and its SHA-256 checksum.
- Scene candidates come from newly fed excerpts. Bounded earlier excerpts can
  break a tie between candidates. Use the approved portrait in the style guide
  for Bookworm's face, gray irises, fur, segmented body and scarf. Preserve
  broad identifying markings and keep surface marks sparse.
- The Windows bridge accepts `--bookworm-renderer PATH`. The executable
  receives a scene JSON path, the approved puppet PNG path, and the destination
  PNG path. The scene JSON includes the book-only art directions. A custom
  renderer is responsible for following them and reviewing its result.
- Use the existing 480 × 800 Page Overlay path. Keep the last valid artwork
  selected while the replacement downloads. Verify size, format, and integrity
  before committing it, then mark the job complete. Keep artwork outside the
  incoming-job file so a failed transfer cannot overwrite the current image.

## Generate new adventures

Run the bridge with the existing pairing and `OPENAI_API_KEY` in the PC's environment. The OpenAI Responses API handles scene selection, character briefs and visual review using `gpt-5.4-mini`. Text requests include fed passages and relevant cited evidence. Visual review sends the candidate and applicable reference images. These API calls use the account’s API billing. Capture-only mode queues feeds without making model calls.

```powershell
python companion/windows/bridge.py --bookworm-openai
```

OpenAI ranks grounded moments for delight, recognition,
and e-ink readability. OpenAI receives a paraphrased direction for one scene and
the approved Bookworm reference and draws the complete still, including
Bookworm. Appearance citations are retained in the local plan. When the brief
copies a phrase from the meal, the bridge asks the text model to rewrite it before
requesting the illustration. For the chosen moment, Bookworm records a short list of
visual requirements with their supporting sentences or verified wiki passages.
Explicit prop shapes and instructions to keep a prop closed survive rewriting.
For a verified scene card, its authored visual action also survives rewriting.
The image service receives the paraphrased requirements after staging, and the
image-generation prompts omit the source quotations. The chariot animation uses the registered puppet and chariot layers
on the PC, where they are composited into the frames the reader plays. The
drawing brief for newly fed scenes specifies part counts,
connections, natural occlusion, and how Bookworm's two-ended scarf is draped.
Before running the vision model, the bridge checks the drawing for the
raised segmented limb shape found in the rejected observatory draft.

The bridge records the image request before sending it and caches the result
before converting it to the reader's PNG format. A separate OpenAI vision
review checks for recognizable adaptation likeness, a readable action, plausible
parts and attachments, and obvious anatomy or scarf defects. It also checks each
visual requirement at reader size and records whether it was met, missing, or
unclear. For explicitly elongated props, it first observes the full scene
without seeing the expected proportions. The confirmation uses a close-up when
there is one clear detached shape. The vision reviewer verifies the named prop
is fully visible, and the bridge measures its silhouette along the object's own
axes. Without a unique crop, both full-scene observations must agree that the
prop meets the required proportions. The owner’s `inspect` command pairs those verdicts with the saved
requirements and local citations. A flagged defect
gets a focused confirmation check. A confirmed policy block or artwork defect
can advance to a different grounded scene from the same meal. The bridge records
the attempt before it sends it, uses one paid request per scene, and caps the
meal at three paid attempts and ten vision checks across restarts. An
uncertain network outcome stops the meal with its request still reserved.
Check artwork on the reader to see the current attempt or the final stop
reason. The reader keeps the previous sleep screen and archives the fed pages
if none of the scenes succeeds. A held draft can be accepted with
`accept <job-id> --book-only-reviewed` after inspection. Paid image requests
require the explicit `--bookworm-openai` option.

## Layered worker and offline replay

Start the PC bridge with `--bookworm-layered-renderer <local-executable>` to accept new meals into the layered worker. It chooses and checks a scene using the local Ollama planner, requires applicable approved figure sheets, and sends the executable the visual plan and approved references. The executable receives the request JSON path, the approved Bookworm portrait path, and an output manifest path. The visual request contains no page excerpts. The executable is responsible for the configured image backend and its spend limit. A provider request is reserved before it starts and a successful composite can be reused after restart.

The output manifest includes the request's `feed_sha256`, a background PNG filename, and two arrays. All layer files live beside the manifest.

- `clear_areas` copies each planned `name` and `keep_opaque` description. It gives a reader-coordinate `box` as `[left, top, right, bottom]` with exclusive right and bottom edges, a `seed` pixel inside the opening, and a `key` of `green`. An already-saved background may use `white` when the opening was drawn as clean paper.
- `foreground` lists each cutout's `file`, `key` (`green` or `alpha`), `width`, and `position` as its upper-left reader coordinates. The compositor crops each cutout to visible bounds before scaling and placement.
- `protected_points` can name reader coordinates that must stay opaque, such as a mirror surface or a foreground highlight.

The bridge checks the plan's opening names and generates the reader-sized PNG from the layers. The X4 Pro follows the bridge's retry interval and uses the normal verified download and installation path while Bookworm is open. Leaving Bookworm cancels the reader wait. A meal that fails planning or compositing is held so the next pages can be fed.

Use `--bookworm-replay <layers.json>` to exercise the same compositor and delivery path with saved layers. This starts a fresh database and pairing beside the manifest, on loopback by default. Submit the matching saved feed through that pairing. The manifest is bound to the edition and page payload, so it cannot stand in for unrelated artwork. Replay uses the saved scene plan and makes no planner or image model calls.

The FLUX adapter is `companion/windows/bookworm_flux.py`. Pass it to `--bookworm-layered-renderer` with a temporary authenticated Runpod ComfyUI origin and set `BOOKWORM_COMFY_URL`, `BOOKWORM_COMFY_PASSWORD`, and `BOOKWORM_COMFY_DEADLINE` (Unix seconds) in the bridge process environment. It submits one FLUX.2 background and one foreground per feed. The current FLUX layout preserves one broad opening connected to the top of the image. Before compositing, local `qwen2.5vl:3b` checks that the foreground contains one Bookworm and the planned number of other figures. The adapter expects the three FLUX.2 weights used in the Bookworm render check and rejects an endpoint that accepts unauthenticated requests. Provisioning, enforcing the account budget, and terminating the temporary GPU allocation are handled separately from this adapter.

## First Wi-Fi round trip

Start the paired Windows bridge from the CrossInk project folder with the
approved chariot image as its test output. This mode serves the Bookworm
endpoint with the existing reader pairing and completes one new meal using
the approved test image.

```powershell
python companion/windows/bridge.py --bookworm-test-artwork artifacts/reading-pet/flaming-chariot/centered/sleep.png
```

With the reader on the same private network and `codex-reader.cfg` installed
on the SD card, open Bookworm and select **Sync saved meal**. A previously saved
meal is eligible. A fresh feed saves its request before opening Wi-Fi. An
offline or unfinished job can be checked again from Bookworm. The reader
switches Wi-Fi off after each attempt. Sleep from an open book to check the
new overlay.

## Device acceptance

Read a few pages, skip ahead, and return. Only the pages read before an explicit
forward turn should count. Feed with the PC offline, restart the reader, and
retry with the PC available. The queue should keep one event, and reopening and
resending the request should return the same illustration. Change the font size
and reread a fed range. The same text should earn no new food. Interrupt the
download, then sleep on an actual page. The previous art should still display.
After retrying successfully, read and sleep again to verify the new overlay.
