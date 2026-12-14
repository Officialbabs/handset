"""Handset tests for the look: the accent roles and the surface tint made from a wallpaper colour,
checked against values the design language's build script makes (and against the script itself
where it's on this computer), the stylesheet made from them, and when text goes on whole pixels."""

import importlib.util
import os
import unittest

from handset import look

# (seed, {theme: roles}, {theme: tinted canvas, base, raised}), as the build script makes them.
GOLDEN = (
    ("#F2A04A",
     {"dark": ("#F2A04A", "#F2A04A", "#341B00", "#F2A04A", "#F2A04A", "#341B00"),
      "light": ("#C35300", "#A74500", "#FFFFFF", "#C35300", "#C35300", "#FFFFFF")},
     {"dark": ("#130F0D", "#1B1715", "#2C2825"), "light": ("#F5EFED", "#FDF7F5", "#F7F1EF")}),
    ("#67a8f4",
     {"dark": ("#7DB9FF", "#7DB9FF", "#032242", "#7DB9FF", "#7DB9FF", "#032242"),
      "light": ("#2263AA", "#2263AA", "#FFFFFF", "#4D8DD8", "#2263AA", "#FFFFFF")},
     {"dark": ("#0D1015", "#15181E", "#25292F"), "light": ("#ECF1F7", "#F4F9FF", "#EFF3F9")}),
    ("#3fae6a",
     {"dark": ("#63CF89", "#63CF89", "#002A12", "#63CF89", "#63CF89", "#002A12"),
      "light": ("#00723B", "#00723B", "#FFFFFF", "#2B9E5C", "#00723B", "#FFFFFF")},
     {"dark": ("#0B120F", "#121A18", "#232B29"), "light": ("#EBF3EF", "#F3FAF6", "#EDF4F0")}),
)
BUILD_SCRIPT = os.path.join(os.environ.get("HANDSET_LANGUAGE_DIR") or os.path.expanduser("~/Design/ada-design-language"),
                            "tools", "build.py")


class AccentTest(unittest.TestCase):
    def test_roles_and_tint_match_the_script_s_values(self):
        for seed, roles, surfaces in GOLDEN:
            made = look.accent_set(seed)[1]
            for theme in ("dark", "light"):
                self.assertEqual(tuple(made[theme][role] for role in look.ROLES), roles[theme], (seed, theme))
                tinted = tuple(look.surface_tint(look.THEMES[theme][s], made[theme]["accent"], theme)
                               for s in ("canvas", "base", "raised"))
                self.assertEqual(tinted, surfaces[theme], (seed, theme))

    def test_no_colour_and_amber_keep_the_default(self):
        self.assertEqual(look.accent_set("#888888")[0], "amber-grey")
        self.assertEqual(look.accent_set("#F4A24C")[0], "amber-near")

    @unittest.skipUnless(os.path.exists(BUILD_SCRIPT), "the design language's build script isn't here")
    def test_same_as_the_script_itself(self):
        spec = importlib.util.spec_from_file_location("language_build", BUILD_SCRIPT)
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        for seed in ("#F2A04A", "#67a8f4", "#3fae6a", "#E6D23A", "#C43C8F", "#888888"):
            kind, theirs = build.accent_set(seed)
            ours = look.accent_set(seed)[1]
            for theme in ("dark", "light"):
                for role in look.ROLES:
                    self.assertEqual(ours[theme][role], theirs[theme][role], (seed, theme, role))
                for surface in look.SURFACES:
                    self.assertEqual(look.surface_tint(look.THEMES[theme][surface], ours[theme]["accent"], theme),
                                     build.surface_tint(build.T["color"][theme][surface], theirs[theme]["accent"], theme))


class SeedTest(unittest.TestCase):
    def test_the_accent_file_s_first_line(self):
        self.assertEqual(look.parse_seed("#67a8f4\n/some/wallpaper.jpg\n"), "#67a8f4")
        self.assertIsNone(look.parse_seed("amber\n"))
        self.assertIsNone(look.parse_seed("#12345\n"))
        self.assertIsNone(look.parse_seed("#zzzzzz\n"))
        self.assertIsNone(look.parse_seed(""))


class StyleTest(unittest.TestCase):
    def test_the_tile_is_always_the_brighter_surface(self):
        for seed in ("#F2A04A", "#67a8f4"):
            dark, light = look.palette("dark", seed), look.palette("light", seed)
            self.assertGreater(look.lum(dark["tile"]), look.lum(dark["ground"]))
            self.assertGreater(look.lum(light["tile"]), look.lum(light["ground"]))

    def test_words_on_the_accent_fill_are_readable(self):
        for seed in ("#F2A04A", "#67a8f4", "#3fae6a"):
            for theme in ("dark", "light"):
                p = look.palette(theme, seed)
                self.assertGreaterEqual(look.ratio(p["on-accent"], p["accent"]), 4.5)

    def test_the_stylesheet_has_its_variables_and_no_template_left(self):
        for theme in ("dark", "light"):
            css = look.stylesheet(theme, "#67a8f4")
            self.assertIn("--ada-accent:", css)
            self.assertIn("--accent-bg-color:", css)
            self.assertNotIn("%STRONG%", css)


class TextTest(unittest.TestCase):
    """Text on whole pixels on a screen of one pixel per point, GTK's own choice elsewhere."""

    def test_one_pixel_per_point_puts_text_on_whole_pixels(self):
        self.assertTrue(look.whole_pixel_text(True, [1.0]))
        self.assertTrue(look.whole_pixel_text(True, [1.0, 1.0]))

    def test_a_denser_screen_keeps_gtks_choice(self):
        self.assertFalse(look.whole_pixel_text(True, [2.0]))
        self.assertFalse(look.whole_pixel_text(True, [1.25]))
        self.assertFalse(look.whole_pixel_text(True, [1.0, 2.0]))

    def test_a_desktop_that_chose_its_own_text_keeps_it(self):
        self.assertFalse(look.whole_pixel_text(False, [1.0]))

    def test_no_screen_known_changes_nothing(self):
        self.assertFalse(look.whole_pixel_text(True, []))


if __name__ == "__main__":
    unittest.main()
