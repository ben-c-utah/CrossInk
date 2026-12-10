from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from bookworm_flux import FLOOR_START, FOOTLINE, RENDER_SIZE, graph_for, layer_manifest, review_floor, review_foreground
from bookworm_layered import SIZE, shade_ground


class BookwormFluxTest(unittest.TestCase):
    def test_local_cast_check_rejects_extra_characters(self):
        png = BytesIO()
        Image.new("RGB", (64, 64), "green").save(png, format="PNG")
        result = json.dumps({"message": {"content": '{"bookworms":1,"other_figures":6}'}}).encode()
        def reply(request, **_):
            self.assertEqual(request.full_url, "http://127.0.0.1:11434/api/chat")
            return BytesIO(result)

        with patch("bookworm_flux.build_opener", return_value=Mock(open=reply)):
            with self.assertRaisesRegex(ValueError, "cast does not match"):
                review_foreground(png.getvalue(), 0)

    def test_graph_uses_the_approved_reference_and_one_save_node(self):
        graph, output = graph_for("Original scene", ["approved.png"], 10, "bookworm-foreground")
        self.assertEqual(graph[output]["class_type"], "SaveImage")
        self.assertEqual(sum(node["class_type"] == "SaveImage" for node in graph.values()), 1)
        self.assertEqual([node["inputs"]["image"] for node in graph.values()
                          if node["class_type"] == "LoadImage"], ["approved.png"])

    def test_floor_review_rejects_a_blank_footer(self):
        png = BytesIO()
        Image.new("RGB", (64, 64), "white").save(png, format="PNG")
        with self.assertRaisesRegex(ValueError, "no visible ground"):
            review_floor(png.getvalue())
        png = BytesIO()
        Image.new("RGB", (64, 64), "gray").save(png, format="PNG")
        with patch("bookworm_flux.inspect_render", return_value={"surface": "blank_or_border"}):
            with self.assertRaisesRegex(ValueError, "no visible ground"):
                review_floor(png.getvalue())

    def test_shadows_stay_on_the_opaque_ground_under_each_contact(self):
        canvas = Image.new("RGBA", SIZE, "white")
        canvas.putpixel((115, 730), (0, 0, 0, 0))
        retained = canvas.getchannel("A")
        alpha = Image.new("L", (100, 120))
        draw = ImageDraw.Draw(alpha)
        draw.rectangle((10, 0, 30, 119), fill=255)
        draw.rectangle((70, 80, 95, 107), fill=255)
        shade_ground(canvas, alpha, (100, 610), FLOOR_START, retained)
        self.assertLess(canvas.getpixel((120, 731))[0], 255)
        self.assertLess(canvas.getpixel((180, 720))[0], 255)
        self.assertEqual(canvas.getpixel((150, 730)), (255, 255, 255, 255))
        self.assertEqual(canvas.getpixel((115, 730))[3], 0)

    def test_manifest_maps_one_keyed_opening_and_places_the_cutout(self):
        plan = {"feed_sha256": "a" * 64, "layer_plan": {
            "clear_areas": [{"name": "Upper wall", "bounds": "Along the top", "keep_opaque": "bench"}],
        }}
        background = Image.new("RGB", RENDER_SIZE, "gray")
        ImageDraw.Draw(background).rectangle((0, 0, 767, 550), fill="#00ff00")
        foreground = Image.new("RGB", RENDER_SIZE, "#00ff00")
        ImageDraw.Draw(foreground).rectangle((190, 400, 570, 900), fill="white")
        manifest = layer_manifest(plan, background, foreground)
        self.assertEqual(manifest["clear_areas"][0]["name"], "Upper wall")
        self.assertEqual(manifest["clear_areas"][0]["seed"], [240, 30])
        self.assertEqual(manifest["foreground"][0]["key"], "green")
        self.assertGreater(manifest["foreground"][0]["position"][1], 300)
        self.assertEqual(manifest["foreground"][0]["ground_contact"], FLOOR_START)
        width = manifest["foreground"][0]["width"]
        self.assertEqual(manifest["foreground"][0]["position"][1] + round(501 * width / 381), FOOTLINE)
        background.putpixel((384, 48), (0, 0, 0))
        ImageDraw.Draw(background).rectangle((365, 25, 405, 75), fill="black")
        with self.assertRaisesRegex(ValueError, "missed the planned"):
            layer_manifest(plan, background, foreground)
