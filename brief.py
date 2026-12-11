"""
EDITOR'S BRIEF: a short note from you telling the writer what a meme / post / update should concentrate on.
The picture or caption still supplies the facts; the brief decides the angle (what the headline, pointers or meme
lines lean on, what to leave out). Formats:

    update <Instagram link> | focus on the title teaser launch and the Prem-Sudeep reunion
    meme forest <Instagram link> | tease how funny the Dada rulebook is
    post <Instagram link> | lead with the release date, skip the cast list
    update brief: the sequel announcement, not the poster design      (+ a screenshot)
    meme brief: make it about the box office comeback                 (+ a screenshot)
    post brief: lead with the trailer launch time                     (+ a screenshot)

The marker is  brief:  (or  focus: ). With a link, anything you type after the link (after |, : or a new line) is the brief.
"""

import re

BRIEF_RE = re.compile(r"(?is)\b(?:brief|focus)\s*[:\-]\s*(.+)$")


def split(text: str):
    """(text without the brief, brief) for a  ... brief: <words>  marker; brief is '' when there is none."""
    m = BRIEF_RE.search(text or "")
    if not m:
        return (text or "").strip(), ""
    return (text[:m.start()]).strip(), " ".join(m.group(1).split())


def block(brief: str) -> str:
    """The lines added to a writing prompt / story text."""
    brief = " ".join((brief or "").split())[:400]
    if not brief:
        return ""
    return ("\nEDITOR'S BRIEF (what this post must concentrate on): " + brief +
            "\nFollow the brief for the angle: what the headline, the pointers and the description lean on, and what to leave out. "
            "Facts, names, dates and numbers must still come ONLY from the source above; if the brief asks for something the "
            "source does not support, ignore that part.\n")
