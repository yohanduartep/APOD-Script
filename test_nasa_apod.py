import unittest

import nasa_apod


class ParseCandidateTest(unittest.TestCase):
    def test_reads_dimensions_from_og_image_when_hdurl_has_no_query(self) -> None:
        item = {
            "hdurl": "https://assets.science.nasa.gov/content/dam/science/cds/apod/apod/2026/december/img.jpg",
            "basic_html": '<meta property="og:image" content="https://assets.science.nasa.gov/dynamicimage/img.jpg?w=1800&#038;h=1200&#038;fit=clip">',
        }
        self.assertEqual(
            nasa_apod.parse_candidate(item),
            nasa_apod.Candidate(item["hdurl"], 1800, 1200),
        )

    def test_reads_dimensions_from_hdurl_query(self) -> None:
        url = "https://assets.science.nasa.gov/dynamicimage/img.jpg?w=2000&h=1000"
        self.assertEqual(
            nasa_apod.parse_candidate({"hdurl": url}),
            nasa_apod.Candidate(url, 2000, 1000),
        )

    def test_rejects_missing_or_placeholder_og_image(self) -> None:
        base = "https://assets.science.nasa.gov/content/dam/science/cds/apod/img.jpg"
        self.assertIsNone(nasa_apod.parse_candidate({"hdurl": base, "basic_html": ""}))
        self.assertIsNone(
            nasa_apod.parse_candidate(
                {
                    "hdurl": base,
                    "basic_html": '<meta property="og:image" content="https://example.com/nasa-logo@2x.png?w=800&h=600">',
                }
            )
        )


class ToleranceTest(unittest.TestCase):
    def test_rejects_invalid_values(self) -> None:
        self.assertEqual(nasa_apod.tolerance({}), 10.0)
        for value in ("abc", "-1", "nan", "inf"):
            with self.assertRaises(RuntimeError):
                nasa_apod.tolerance({"ASPECT_TOLERANCE_PERCENT": value})


if __name__ == "__main__":
    unittest.main()
