"""Preserve plan link destinations across an eventual archive move."""

import importlib.util
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib/plan_links.py"
spec = importlib.util.spec_from_file_location("test_plan_links", MODULE)
links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(links)


class PlanLinkTests(unittest.TestCase):
    def test_rebases_inline_reference_image_query_and_nested_plan(self):
        text = ("[design](../design.md#api) ![flow](images/a.svg?raw=1#view)\n"
                "[ref]: <../other file.md#section> \"title\"\n"
                "[external](https://example.com/a) [local](#heading) [root](/docs/a)\n")
        actual = links.rebase(text, "/project/plans/team/task.md", "/project/plans/done/team/task.md")
        self.assertEqual("[design](../../design.md#api) ![flow](../../team/images/a.svg?raw=1#view)\n"
                         "[ref]: <../../other%20file.md#section> \"title\"\n"
                         "[external](https://example.com/a) [local](#heading) [root](/docs/a)\n", actual)

    def test_does_not_change_code_fences_or_inline_code(self):
        text = "`[sample](./a)` [real](./a)\n```md\n[x](./b)\n```\n"
        self.assertEqual("`[sample](./a)` [real](../../team/a)\n```md\n[x](./b)\n```\n",
                         links.rebase(text, "/p/plans/team/x.md", "/p/plans/done/team/x.md"))

    def test_title_text_is_not_interpreted_as_another_link(self):
        text = '[x](file.md "example ](fake.md)")\n'
        self.assertEqual('[x](../file.md "example ](fake.md)")\n',
                         links.rebase(text, "/p/plans/a.md", "/p/plans/done/a.md"))

    def test_explicit_self_links_follow_the_moved_document(self):
        text = "[same](./a.md#section) [fragment](#section)\n"
        self.assertEqual("[same](a.md#section) [fragment](#section)\n",
                         links.rebase(text, "/p/plans/a.md", "/p/plans/done/a.md"))

    def test_encoded_paths_and_spaces_preserve_the_same_target(self):
        text = "[doc](../notes%20file.md) [self](my%20plan.md#part)\n"
        self.assertEqual("[doc](../../notes%20file.md) [self](my%20plan.md#part)\n",
                         links.rebase(text, "/p/plans/my team/my plan.md", "/p/plans/done/my team/my plan.md"))

    def test_retargets_only_matching_index_links_and_preserves_fragments(self):
        text = ("[task](team/task.md#part) [other](team/other.md)\n"
                "[ref]: <team/task.md?mode=1#section>\n"
                "`[sample](team/task.md)` [external](https://example.com/team/task.md)\n")
        expected = ("[task](done/team/task.md#part) [other](team/other.md)\n"
                    "[ref]: <done/team/task.md?mode=1#section>\n"
                    "`[sample](team/task.md)` [external](https://example.com/team/task.md)\n")
        result, count = links.retarget(text, "/p/plans/index.md", "/p/plans/team/task.md",
                                       "/p/plans/done/team/task.md")
        self.assertEqual(expected, result)
        self.assertEqual(2, count)

    def test_index_retarget_handles_encoded_self_and_refuses_ambiguous_slashes(self):
        result, count = links.retarget("[task](team/my%20plan.md#ok)", "/p/plans/index.md",
                                       "/p/plans/team/my plan.md", "/p/plans/done/team/my plan.md")
        self.assertEqual("[task](done/team/my%20plan.md#ok)", result)
        self.assertEqual(1, count)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            links.retarget("[task](team%2Ftask.md)", "/p/plans/index.md", "/p/plans/team/task.md",
                           "/p/plans/done/team/task.md")

    def test_rebases_quoted_html_links_and_keeps_comments_unchanged(self):
        text = ('<a href="../guide.md?x=1&amp;y=2#part">guide</a>\n'
                '<img src=\'images/a%20b.svg\' alt="chart">\n'
                '<!-- <a href="ignored.md">ignore</a> -->\n')
        result = links.rebase(text, "/p/plans/team/task.md", "/p/plans/done/team/task.md")
        self.assertEqual('<a href="../../guide.md?x=1&amp;y=2#part">guide</a>\n'
                         '<img src=\'../../team/images/a%20b.svg\' alt="chart">\n'
                         '<!-- <a href="ignored.md">ignore</a> -->\n', result)
        index, count = links.retarget('<a href="team/task.md#x">task</a>', "/p/plans/index.md",
                                      "/p/plans/team/task.md", "/p/plans/done/team/task.md")
        self.assertEqual('<a href="done/team/task.md#x">task</a>', index)
        self.assertEqual(1, count)

    def test_streamed_retarget_matches_in_memory_transformation(self):
        text = ("<!--\n```\n[a](wrong.md)\n-->\n[plan](team/task.md#x)\n"
                "```\n[sample](team/task.md)\n```\n")
        expected, count = links.retarget(text, "/p/plans/index.md", "/p/plans/team/task.md",
                                         "/p/plans/done/team/task.md")
        transform, streamed_count = links.retarget_transform("/p/plans/index.md", "/p/plans/team/task.md",
                                                             "/p/plans/done/team/task.md")
        actual = "".join(links.rewrite_lines(iter(text.splitlines(keepends=True)), transform))
        self.assertEqual(expected, actual)
        self.assertEqual(count, streamed_count[0])

    def test_refuses_syntax_it_cannot_safely_rebase(self):
        for text in ("[x](file(foo).md)", "[x](escaped\\ path.md)", '<a href=next.md>next</a>',
                     "``unclosed", "```\nunfinished\n", "][\n](split.md)", "[x](file.md \"unfinished)",
                     "> [ref]: target.md", "    [nested](target.md)", "[x](a%2fb.md)", "[x](a&amp;b.md)",
                     '<img srcset="a.png 1x, b.png 2x">', '<a\nhref="target.md">'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                links.rebase(text, "/p/plans/a.md", "/p/plans/done/a.md")


if __name__ == "__main__":
    unittest.main()
