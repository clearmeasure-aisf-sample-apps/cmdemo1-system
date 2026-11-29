#!/usr/bin/env python3
"""Refactoring-research tests of the Pi item driver (L.research_ok, with_research, normalize_research,
research_head, research_section, new_followups, Driver.research_prompt), moved out of test_item_loop.py (#1027)
so the research rules have a test file of their own -- the same move #1021 made for the process-group kill tests
and #1022 for the scrub rule tests. Moved unchanged (every test name and assertion as it was): RefactoringResearch,
ResearchInnerH2, ResearchBodyInnerH2 and ResearchHeadingLine. Shared fakes (PLAN, fake_home, make_driver) and
the PromptMentions mixin come from item_loop_test_fakes.py; test_item_loop.py re-exports the TestCase classes
here so the CI command that names it still runs them. No network, no Pi.
Run: python3 -m unittest factory/pi/test_refactoring_research.py"""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import item_loop as L
from item_loop_test_fakes import PLAN, PromptMentions, fake_home, make_driver

RESEARCH_SUMMARY = "In scope: extract the specification. Follow-up: status value object."
RESEARCH_SUMMARY_OBJ = "In scope: extract the specification object. Follow-up: the status value object."
TOTAL_FINDING = ("- `src/A.cs` `Total()`: long conditional chain; one strategy per pricing rule keeps it "
                 "readable (in scope).")

def research_findings(mention, *, first_symbol="Save()", objectmother=True, extra_findings=()):
    """The shared findings bullets of a research doc: specification object / primitive obsession / ObjectMother."""
    bullets = [f"- `{mention}` `{first_symbol}`: 80-line method with duplicated validation; extract a "
               "specification object (in scope).",
               f"- `{mention}` `status` strings: primitive obsession; a value object would make the rules "
               "explicit (follow-up: filed)."]
    if objectmother:
        bullets.append("- Tests build data by hand; an ObjectMother would keep them short.")
    bullets.extend(extra_findings)
    return "\n".join(bullets)

def research_doc(mention, *, first_symbol="Save()", intro=None, subheadings=(), extra_findings=(),
                 objectmother=True, summary=RESEARCH_SUMMARY):
    """A full `## Refactoring research` fixture doc: the RESEARCH_HEAD line, the shared findings bullets
    (optionally under `## subheading` blocks) and the In scope:/Follow-up: summary line."""
    bullets = research_findings(mention, first_symbol=first_symbol, objectmother=objectmother,
                                extra_findings=extra_findings)
    parts = [L.RESEARCH_HEAD, ""]
    if intro:
        parts.extend([intro, ""])
    if subheadings:
        for i, heading in enumerate(subheadings):
            parts.extend(["## " + heading, ""])
            if i == 0:
                parts.append(bullets)
        parts.append("")
    else:
        parts.extend([bullets, ""])
    parts.append(summary)
    return "\n".join(parts)

GOOD_FLAT = research_doc("src/A.cs")
FINDINGS = research_findings("src/A.cs", objectmother=False, extra_findings=(TOTAL_FINDING,))
GOOD_INNER = research_doc("src/A.cs",
                          intro="Read `src/A.cs` and its close collaborators before touching anything.",
                          subheadings=("Findings",), objectmother=False, extra_findings=(TOTAL_FINDING,),
                          summary=RESEARCH_SUMMARY_OBJ)

class RefactoringResearch(PromptMentions, unittest.TestCase):
    GOOD = GOOD_FLAT

    def test_research_must_be_present_and_substantive(self):
        self.assertTrue(L.research_ok(self.GOOD, ["src/A.cs"]))
        self.assertFalse(L.research_ok("Closes #1", ["src/A.cs"]))
        self.assertFalse(L.research_ok("## Refactoring research\n\n- none", ["src/A.cs"]))
        self.assertFalse(L.research_ok(self.GOOD.replace("src/A.cs", "src/B.cs"), ["src/A.cs"]))   # names no touched file

    def test_research_ok_accepts_stem_only(self):   # cmdemo1-system#913: stem on a word boundary passes
        # names only the stem `ChurchTimeZone`, never the file `ChurchTimeZone.cs`
        stem_only = research_doc("ChurchTimeZone", first_symbol="CompletionWindow")
        self.assertTrue(L.research_ok(stem_only, ["src/ChurchTimeZone.cs"]))

    def test_research_ok_still_fails_when_no_touched_file_named(self):   # cmdemo1-system#913: no touched file → still fails
        # names `OtherType` which is NOT the stem of `ChurchTimeZone.cs`
        no_match = research_doc("OtherType", first_symbol="CompletionWindow")
        self.assertFalse(L.research_ok(no_match, ["src/ChurchTimeZone.cs"]))

    def test_pr_body_gets_exactly_one_section(self):
        b = L.with_research("Closes #1\n\n<!-- m -->\n", self.GOOD)
        self.assertEqual(b.count("## Refactoring research"), 1); self.assertTrue(b.startswith("Closes #1"))
        b2 = L.with_research(b + "\n## Refactoring plan\n\nshrink\n", self.GOOD + "\n- extra finding about src/A.cs")
        self.assertEqual(b2.count("## Refactoring research"), 1); self.assertIn("extra finding", b2); self.assertIn("## Refactoring plan", b2)
        self.assertTrue(L.research_ok(b2, ["src/A.cs"]))

    def test_followups_are_deduped_and_capped(self):
        items = [{"title": "Refactor: status value object", "body": "b"}, {"title": "Refactor: dup", "body": "b"},
                 {"title": "refactor: STATUS value object", "body": "b"}, {"title": "", "body": "b"}, {"title": "no body"}]
        self.assertEqual([x["title"] for x in L.new_followups(items, ["Refactor: dup"])], ["Refactor: status value object"])
        many = [{"title": f"Refactor {i}", "body": "b"} for i in range(9)]
        self.assertEqual(len(L.new_followups(many, [])), L.FOLLOWUP_MAX)

    def test_research_prompt_names_patterns_and_outputs(self):
        with fake_home() as h:
            d = make_driver(issue=9); d.s["plan"] = PLAN
            out, fu, prompt = d.research_prompt()
            self.assert_mentions(prompt, "duplication", "long methods", "primitive obsession", "missing abstractions",
                                  "strategy", "specification", "ObjectMother", "query / command", "## Refactoring research",
                                  "follow-up", out, fu, "src/A.cs")
            self.assertTrue(out.startswith(d.run_dir) and fu.startswith(d.run_dir))   # outside the worktree

class ResearchInnerH2(unittest.TestCase):   # the research section ends at the driver's next H2, never at an inner H2
    FINDINGS = FINDINGS
    GOOD = GOOD_INNER

    def test_inner_h2_heading_passes_research_ok(self):
        self.assertTrue(L.research_ok(self.GOOD, ["src/A.cs"]))

    def test_several_inner_h2_headings_pass_research_ok(self):
        text = ("## Refactoring research\n\nRead `src/A.cs` and its close collaborators before touching anything.\n\n"
                "## Findings\n\n- `src/A.cs` `Save()`: 80-line method with duplicated validation; extract a specification "
                "object (in scope).\n- `src/A.cs` `status` strings: primitive obsession; a value object would make the "
                "rules explicit (follow-up: filed).\n\n"
                "## Notes\n\n- `src/A.cs` `Total()`: long conditional chain; one strategy per pricing rule keeps it "
                "readable (in scope).\n\nIn scope: extract the specification object. Follow-up: the status value object.")
        self.assertTrue(L.research_ok(text, ["src/A.cs"]))

    def test_inner_h2_still_rejects_thin_research(self):
        self.assertFalse(L.research_ok("## Refactoring research\n\nintro about src/A.cs.\n\n## Findings\n\n- none\n", ["src/A.cs"]))

    def test_inner_h2_stops_at_the_next_driver_section(self):
        plan = ("- `src/A.cs` `Save()` becomes a thin coordinator over the specification object; every rule moves out of it.\n"
                "- `src/A.cs` status strings move to the value object, with the parsing helper deleted and its callers updated.")
        self.assertFalse(L.research_ok("## Refactoring research\n\nintro about src/A.cs.\n\n## Refactoring plan\n\n" + plan, ["src/A.cs"]))

class ResearchBodyInnerH2(PromptMentions, unittest.TestCase):   # the inner-H2 research lands in the PR body as ONE top-level section
    RESEARCH = GOOD_INNER                                             # research text that carries an inner `## Findings`
    BULLETS = [l for l in FINDINGS.splitlines() if l.strip()]
    PLAN = "\n## Refactoring plan\n\nshrink\n"                       # the driver's own section after the research

    @staticmethod
    def h2_lines(text):   # the body's top-level H2 lines; an H2 written inside the research must never become one
        return [l for l in text.splitlines() if l.startswith("## ")]

    def test_inner_h2_research_gives_one_pr_section(self):
        b = L.with_research("Closes #9\n\nsummary\n\n", self.RESEARCH)
        self.assertEqual(b.count("## Refactoring research"), 1)
        self.assertIn("### Findings", b)                             # the inner H2 is demoted under the research
        self.assertNotIn("## Findings", self.h2_lines(b))            # ...and is not re-emitted as a second top-level section
        self.assertTrue(b.startswith("Closes #9"))                   # the body's own head is kept
        for line in self.BULLETS:                                    # every finding still reaches the PR body
            self.assertIn(line, b)

    def test_inner_h2_findings_appear_once(self):
        b = L.with_research("Closes #9\n\nsummary\n\n", self.RESEARCH)
        self.assertEqual(self.h2_lines(b), ["## Refactoring research"])          # nothing duplicated as a top-level section
        self.assertEqual(b.count("primitive obsession"), 1)                      # no repeated heading or bullet text
        for line in self.BULLETS:
            self.assertEqual([l for l in b.splitlines() if l == line], [line])   # each finding bullet exactly once

    def test_inner_h2_body_keeps_the_following_plan_section(self):
        b2 = L.with_research("Closes #9\n\n" + self.RESEARCH + self.PLAN, self.RESEARCH)
        self.assertIn("## Refactoring plan", b2)
        self.assertGreater(b2.index("Refactoring plan"), b2.index("Refactoring research"))
        self.assertEqual(b2.count("## Refactoring research"), 1)
        self.assertIn("### Findings", b2)
        self.assertTrue(L.research_ok(b2, ["src/A.cs"]))

    def test_replacing_a_body_research_section_leaves_no_leftovers(self):
        b = L.with_research("Closes #9\n\n" + self.RESEARCH + self.PLAN, self.RESEARCH)   # legacy body with an inner H2
        self.assertEqual(b.count("## Refactoring research"), 1)
        self.assertEqual(b.count("## Refactoring plan"), 1)
        self.assertNotIn("## Findings", self.h2_lines(b))
        self.assertEqual(self.h2_lines(b), ["## Refactoring research", "## Refactoring plan"])
        for line in self.BULLETS:                                                        # no leftovers of the old section
            self.assertEqual([l for l in b.splitlines() if l == line], [line])

    def test_research_prompt_uses_only_h3_subheadings(self):   # cmdemo1-dashboard#651: tell Pi, not just the body writer
        with fake_home() as h:
            d = make_driver(issue=9); d.s["plan"] = PLAN
            out, fu, prompt = d.research_prompt()
            self.assert_mentions(prompt, L.RESEARCH_HEAD, "###", "never `## `")   # starts at the heading, uses H3 subheadings, never an H2 inside

class ResearchHeadingLine(unittest.TestCase):   # the section starts at the heading LINE, never at an inline mention
    RESEARCH = GOOD_INNER
    BODY = ("Closes #9\n\nThe driver now reads the `## Refactoring research` section to its own next H2.\n\n"
            "Code by Pi (run `r1`).\n\n<!-- factory-pi-driver -->\n")

    def test_inline_mention_is_not_the_heading(self):
        self.assertEqual(L.research_head("see the `## Refactoring research` section"), -1)
        self.assertEqual(L.research_section("see the `## Refactoring research` section"), "")
        self.assertFalse(L.research_ok("prose about `## Refactoring research` in src/A.cs\n- a bullet line here\n- another bullet line", ["src/A.cs"]))

    def test_heading_at_start_and_after_inline_mention(self):
        self.assertEqual(L.research_head(self.RESEARCH), 0)
        text = "Mentions `## Refactoring research` inline.\n\n" + self.RESEARCH
        self.assertEqual(L.research_head(text), text.index("\n## Refactoring research") + 1)
        self.assertTrue(L.research_ok(text, ["src/A.cs"]))

    def test_summary_mentioning_the_heading_is_kept_in_the_pr_body(self):   # cmdemo1-system#890's own body was cut here
        b = L.with_research(self.BODY, self.RESEARCH)
        self.assertIn("The driver now reads the `## Refactoring research` section to its own next H2.", b)
        self.assertIn("Code by Pi (run `r1`).", b)
        self.assertIn("<!-- factory-pi-driver -->", b)                       # factory-wake recognises driver PRs by it
        self.assertEqual([l for l in b.splitlines() if l.startswith("## ")], ["## Refactoring research"])
        self.assertEqual(L.with_research(b, self.RESEARCH), b)               # syncing again changes nothing

    def test_crlf_heading_line(self):
        text = self.RESEARCH.replace("\n", "\r\n")
        self.assertEqual(L.research_head(text), 0)
        self.assertTrue(L.research_ok(text, ["src/A.cs"]))

    def test_blank_line_kept_before_the_driver_plan_and_stable(self):
        b = L.with_research("Closes #9\n\n" + self.RESEARCH + "\n\n## Refactoring plan\n\nshrink\n", self.RESEARCH)
        self.assertIn("\n\n## Refactoring plan", b)
        self.assertEqual(L.with_research(b, self.RESEARCH), b)

    def test_normalize_research_idempotent_and_leaves_deeper_headings(self):
        t = self.RESEARCH + "\n\n#### Deep\n"
        n = L.normalize_research(t)
        self.assertIn("### Findings", n); self.assertIn("\n#### Deep", n)
        self.assertEqual(L.normalize_research(n), n)
        self.assertEqual(L.normalize_research("no heading\n## Other\n"), "no heading\n## Other\n")

    def test_suffixed_driver_plan_heading_ends_the_section_and_survives(self):
        b = L.with_research("Closes #1\n\n" + self.RESEARCH + "\n\n## Refactoring plan (size baseline)\n\nx\n", self.RESEARCH)
        self.assertIn("## Refactoring plan (size baseline)\n\nx", b)
        self.assertEqual(L.with_research(b, self.RESEARCH), b)

    def test_research_preamble_before_the_heading_is_dropped(self):
        b = L.with_research("Closes #1\n", "Note: see `## Refactoring research`.\n\n" + self.RESEARCH)
        self.assertEqual([l for l in b.splitlines() if l.startswith("## ")], ["## Refactoring research"])
        self.assertNotIn("Note: see", b)

    def test_col_before_uses_board_order(self):
        self.assertEqual(L.Driver._col_before(None, ["TDD", "UAT"]), "Merged")
        self.assertEqual(L.Driver._col_before(None, ["Done"]), "UAT")
