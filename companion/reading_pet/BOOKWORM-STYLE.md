# Bookworm style

Bookworm illustrations use black ink, clean paper-white reserves, and flat grays for middle values. Start with the shapes that tell the story. Finish with a few short groups of engraved strokes where the form turns.

## Visual references and prompt

Attach the [approved Bookworm portrait](../../artifacts/reading-pet/bookworm-wise-portrait-v10.png) as the rendering reference for character sheets, props, locations, and scenes. If Bookworm appears, use it for his likeness and anatomy. Use his [approved Near–Mid–Far sheet](../../artifacts/reading-pet/bookworm-near-mid-far-v1.png) to show how his ink detail and hair value carry across sizes. Attach the [observatory illustration](../../artifacts/reading-pet/observatory/bookworm-observatory.png) when a scene needs room between figures and landmarks. For human artwork, use the [Harry](../../artifacts/reading-pet/harry-potter-1/harry-bookworm-style-turnaround.png) and [Hermione](../../artifacts/reading-pet/harry-potter-1/hermione-bookworm-style-turnaround.png) drawings for how the faces and figures are constructed. Use each subject's own book-backed features, proportions and age when applying that drawing language. The prompt should say what each attachment supplies.

Bookworm has chubby cheeks, a tiny low nose, and relaxed lids over mid-gray irises with small black pupils. Keep a sliver of gray between each pupil and the upper lid when the gaze allows. His three gray head tufts, matching neck fuzz, and four rooted tufts along the visible flank belong to one curled, segmented body. Keep the scarf soft with two hanging ends. The [original puppet rig](bookworm-puppet/README.md) supplies the existing chariot animation.

Start image prompts with this rendering direction:

> Render in the ink style of the attached Bookworm reference. Use true black ink, open paper-white highlights, and flat gray shapes for midtones. Draw firm contours with lighter lines inside the form. Group hair into broad locks and keep its established value. Use small dark overlaps and a few tapered strokes that follow the direction of the hair. Keep most mid-gray fabric open and add a few short groups of spaced, parallel strokes where it folds. Use black for the deepest fold shadows. Keep lit skin and important gestures legible against open white. Use broad planes for coats and backgrounds. Preserve large, distinctive markings as clear shapes and suggest surface texture with a few local strokes at edges or turns in the form. Avoid all-over microtexture, sepia, paper grain, smooth graphite-like shading, and all-over hatching. Make the face, silhouette, and action readable on a 480 × 800 grayscale reader canvas.

Use the same style images and rendering direction across all conditions of an appearance or personality experiment. If the experiment specifically varies the visual reference or calls for text-only generation, record that choice and keep those outputs experimental until they pass the reader-size style check.

## Transparent areas in sleep scenes

Use this in the scene-planning prompt for every new Bookworm sleep illustration:

> Plan a background faithful to the setting and the drawn moment. Include a **Clear areas** list in the scene brief. For each area, name the opening, describe where it sits in the frame and what bounds it, and name the nearby shapes that stay opaque. Choose openings that suit this particular scene, such as sky between towers, gaps beyond a treeline, or a quiet stretch of wall. Compose at least one broad, continuous opening where several lines of EPUB text can show through at 480 × 800. Keep the main action, props, and the silhouettes that identify the setting readable around those openings.

Carry the planner's named openings into the background-generation prompt:

> Follow the scene brief's **Clear areas**. Leave those areas flat and unmarked, free of clouds, shading, texture, or hatching. Give each opening a clean edge where it meets a retained landmark. Keep the surrounding landmarks recognizable and render the background separately from Bookworm, the cast, and important foreground props.

At compositing, make a mask at 480 × 800 using those same boundaries. Set the named parts of the background to alpha 0 and keep the retained background at alpha 255. Composite the isolated foreground above that mask so a figure or prop can cross an opening with its paper-white highlights still opaque. Export a grayscale PNG with binary alpha. Preview it over a sample reading page and check that several lines show through the intended openings and that landmark and foreground edges stay intact.

Meal 13's approved overlay clears the sky above the forest and between the castle towers. The towers, treeline, and stands stay opaque, and the rider and broom remain visible where they cross the sky.

## What carries across scenes

- **Silhouette.** Give each character, object, and landmark a memorable outline. Preserve the features that distinguish them across angles and lighting. For humans, use posture, body proportions, nose, hair and clothing shapes supported by the design. Save Bookworm's oversized eyes and body segmentation for Bookworm himself.
- **Faces and figures.** Build the brow, nose, cheek, jaw and mouth from a few clear shapes across both children and adults. Allow modest caricature in the subject's distinguishing features. Keep adult proportions and show age with posture and a few selected creases. Group hair and clothing folds into broad shapes. Apply the ink after the drawing reads at that level.
- **Value.** Assign large light, middle and dark shapes before drawing fine marks. Fill each middle-value plane with a flat gray that reads on its own at thumbnail size. Put the clearest light-to-dark boundary around the main gesture or relationship. Keep unlit forms quiet and use highlights only where the light reaches them.
- **Line.** Use firm outside edges, lighter interior lines and short strokes that wrap around the form. Keep one major texture per material. Break or drop interior edges where shapes merge in shadow so the focus stays clear.
- **Material.** Group hair into large locks with a few carved pale strands. For matte fabric in a middle value, keep most of the flat gray open. Place a few short groups of spaced, single-direction hatching where the fabric bends, such as an elbow or a trouser fold. Follow the fold with the marks and leave the broad panels quiet. See [Vernon's light-hatched suit](../../artifacts/reading-pet/harry-potter-1/vernon-bookworm-style-turnaround-light-hatch.png). Give leather a few local bright edges and broader dark planes. Use crisp reflection bands for metal and leave stone planes broad, with texture concentrated at joints and broken edges.
- **Surface detail.** Keep markings that identify the subject as distinct, flat shapes. Suggest repeated texture with a few spaced marks that stay distinct at reader size. Leave the rest of the surface open. Use this level of detail in the full-size art as well as the reader preview.
- **Story.** Choose a single readable instant. Keep faces, hands, props and bodies in plausible contact. Give Bookworm a supporting role and a believable scale relative to the subject.

## Keep distinctive features in proportion

1. **Start with a believable person.** Use a neutral front and side view to establish proportions for the character's age and build. Name the feature to emphasize, the nearby landmark to compare it with, and the point at which it goes too far. Put that limit directly in the image prompt. Treat figurative descriptions and comic comparisons as cues for what the reader notices. Use gaze, posture, or framing when the moment calls for more emphasis.
2. **Petunia's neck.** On the neutral front view, measure vertically from the underside of the chin to the hollow between the collarbones. Keep that distance at or below half the chin-to-hairline height. Start near the upper end so the neck still reads as long beside other adults. Check the side view for a believable connection to the shoulders. When she spies on the neighbors, show the crane through the head reaching forward and the gaze lifting.
3. **Hermione's front teeth.** In a speaking or smiling view, make the upper central incisors a little more prominent than their neighbors and keep them in one continuous curve across the teeth. The lips should close naturally in a neutral view. Redraw if the pair hang below the rest of the visible teeth like separate tabs or dominate the expression at reader size.
4. **Make proportion a review gate.** Check the landmark in the neutral views at full size, then look at the 480 × 800 grayscale preview and thumbnail. Verify that the feature is recognizable and that the intended expression still reads. Correct a failed check before presenting the draft or using it as a reference. If the feature gets lost at reader size, adjust the pose, framing, or contrast while keeping the proportion limit.

## Adapt the drawing to the scene

| Situation | Keep the Bookworm look by |
| --- | --- |
| Turnaround or portrait | Use simple upper-left sheet light. Match silhouette landmarks, garment seams, accessories and major value groups across views. For a turnaround, align heads, shoulders and feet at one scale. |
| Quiet encounter | Let one gesture, object or exchanged look carry the moment. Place the strongest contrast at that point and leave breathing room around it. |
| Action or arrival | Make the active silhouette and points of contact readable before adding motion marks. Separate the figures and moving parts where their contours would blur together. |
| Night or enclosed interior | Preserve broad shadow shapes. Use a few motivated edges or pools of light to separate important overlapping figures from each other and the setting. |
| Wide setting or large cast | Give the place one distinctive landmark. Use depth and scale to group supporting figures. Spend the sharpest edges and smallest accents near the main action. |

## Redraw characters at their scene size

1. Set the pose, viewpoint, and approximate visible figure height on the final 480 × 800 canvas. Use the visible face or other identifying feature to judge how much detail fits. A full-body figure and a cropped portrait at the same overall height can need different levels of detail.
2. Take three to five identity cues from the approved reference and book evidence. Prioritize silhouette and proportions, then characteristic value shapes and accessories, then the marks that carry the expression. Keep the same proportions and local values under comparable lighting. Preserve established features as the character gets bigger and restore only details supported by the reference or the book.
3. Redraw at the target size. Keep the same pen weight for comparable strokes at every distance on the final canvas. As the figure gets smaller, use fewer lines and leave more space between them. Group hair, cloth folds, and shadows into broad shapes, then keep the few inner marks that convey identity, expression, or action.
4. Check the resulting grayscale image at 100% on the 480 × 800 canvas. Compare a visible contour and an interior stroke with figures drawn at other sizes on that canvas. If an essential mark washes out or two marks merge, aim for about one clear output pixel in the mark and a visible gap beside it. Merge or drop secondary marks first. If illumination is comparable, spot-check the flat hair, skin, clothing, and other identifying grays away from outlines and highlights. The pixel check is a starting point for review.

For distant Harry, start with his small, slender silhouette, dark unruly hair, and round glasses where the angle shows them. Use a few jagged locks and two clear lens shapes at the scene's pen weight. Keep one readable gaze or gesture. Give the scar its established place if the forehead is visible and there is room for a clean mark. At close range, restore the book-backed scar, hair structure, and eyelid detail as the shot allows.

### Approved Bookworm scale reference

Ben approved the exact [Near–Mid–Far sheet](../../artifacts/reading-pet/bookworm-near-mid-far-v1.png) on 2026-12-07. It sets Bookworm's charcoal hair and neck fuzz, tapered tuft tips, recognizable expression, and retained pen weight across sizes. Use the v10 portrait for close-up likeness and this sheet for scaling and scene hair value. At a 480-pixel display width, the three figures on this sheet are approximately 275, 199, and 117 pixels tall. Those are examples for this pose and layout.

| View | Details that carry the likeness |
| --- | --- |
| Close-up | Keep the full expression, separate gray irises and dark pupils, individual tuft shapes, body seams, and the soft folds and two ends of the scarf. |
| Supporting figure | Group fur into a few clear masses and keep the relaxed eye shape, round cheeks, curled body, and scarf silhouette. Keep a few tapered fur strokes where the tufts turn, one or two marks for the expression, a few body seams, and one scarf fold. |
| Distant figure | Keep the tapered tuft shapes, pale face, curled body, and dark scarf with two readable ends where visible. Keep the eyelids and a few expression creases. Use a few clear hair strokes and omit fine strands, inner scarf folds, and body seams that merge at reader size. |

In scenes, use a deeper gray for the crown tufts and neck fuzz. Keep them visibly darker than the body and reserve black for the deepest ink accents. Use a few pale edges and tapered strokes to give the grouped tufts shape at supporting-figure size.

## Review at reader size

Check the composition on a **480 × 800** grayscale canvas and again as a small thumbnail. First, check the silhouettes. Then check the gesture, the relative scale, and whether a key prop still reads. Rebalance the broad values if the image depends on hairlines or hatching to be legible. In sleep overlays, keep the surrounding canvas transparent and keep white highlights inside the figures opaque.

Check the full-size art for repeated fine marks that fill a surface. At reader size and thumbnail size, the broad markings should still read as distinct shapes without merging into gray noise. Simplify the surface if texture competes with the subject or gesture.

Compare each new candidate with the approved Bookworm portrait at reader size. When Bookworm is already in the scene, compare the treatment within the scene. Compare human portraits on the same reader page with the existing cast. Check face contours, surface detail, fold shapes, and the balance of black, white, and gray. If an adult face looks like a rendered likeness beside the drawn children, simplify the construction before adjusting the hatching. Check that the gray base reads at thumbnail size, the hatching stays local to the fabric folds, and the eyes and mouth stay clear at reader size.

The Privet Drive landing can test grouped shapes in a night scene. The Hogwarts lake can test multiple characters against architecture and dark water.
