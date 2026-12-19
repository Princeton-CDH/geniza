"""Utilities for named entity tags on document descriptions and annotations."""

import re
from difflib import SequenceMatcher

#: words, runs of whitespace, and individual punctuation characters
TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]")
#: minimum similarity to treat a replaced word as a correction of the old one
MIN_WORD_SIMILARITY = 0.5
#: minimum share of an entity's letters and digits that must still be present
MIN_ENTITY_OVERLAP = 0.4


def _tokenize(text):
    """list of (token, start, end) for text"""
    return [(m.group(), m.start(), m.end()) for m in TOKEN_RE.finditer(text)]


def _is_correction(old, new):
    """check if a new word is similar enough to be a revision of the old one"""
    return (
        old[0].isalnum()
        and new[0].isalnum()
        and SequenceMatcher(None, old.lower(), new.lower(), autojunk=False).ratio()
        >= MIN_WORD_SIMILARITY
    )


def _align(old, new):
    """Align two lists of token strings; returns a dictionary of old token
    index to new token index. Includes unchanged tokens and corrected words."""
    # skip unchanged text at the beginning and end; most edits are small
    prefix = 0
    limit = min(len(old), len(new))
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and old[-1 - suffix] == new[-1 - suffix]:
        suffix += 1
    mapping = {i: i for i in range(prefix)}
    for i in range(1, suffix + 1):
        mapping[len(old) - i] = len(new) - i

    old_middle = old[prefix : len(old) - suffix]
    new_middle = new[prefix : len(new) - suffix]
    # don't anchor the alignment on whitespace
    matcher = SequenceMatcher(str.isspace, old_middle, new_middle, autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                mapping[prefix + i] = prefix + j
        elif op == "replace":
            # pair words in order when the same number of words was replaced
            old_words = [i for i in range(i1, i2) if old_middle[i][0].isalnum()]
            new_words = [j for j in range(j1, j2) if new_middle[j][0].isalnum()]
            if len(old_words) == len(new_words):
                for i, j in zip(old_words, new_words):
                    if _is_correction(old_middle[i], new_middle[j]):
                        mapping[prefix + i] = prefix + j
    return mapping


def realign_tags(old_text, new_text, tags):
    """Update offsets of named entity tags when the text they refer to changes.

    Tags move with their text. When the text of an entity is edited, the tag
    covers what remains of it, including corrected words and any text inserted
    within it; tags are removed if too little of the entity's text is left.

    :param old_text: text that the tags currently refer to
    :param new_text: revised text
    :param tags: list of dictionaries with start and end offsets (end exclusive)
    :returns: new list of tags; original tags are not modified
    """
    if old_text == new_text:
        return tags
    old_tokens, new_tokens = _tokenize(old_text), _tokenize(new_text)
    mapping = _align([t[0] for t in old_tokens], [t[0] for t in new_tokens])

    # tags are not required to be in order
    tags = sorted(tags, key=lambda tag: tag["start"])
    updated = []
    for tag in tags:
        start, end = tag["start"], tag["end"]
        size = kept = 0  # letters and digits in the entity, and still present
        new_start = new_end = None
        for i, (token, token_start, token_end) in enumerate(old_tokens):
            if token_end <= start:
                continue
            if token_start >= end:
                break
            # portion of this token that is included in the entity
            first = max(start, token_start) - token_start
            last = min(end, token_end) - token_start
            chars = sum(char.isalnum() for char in token[first:last])
            size += chars
            if i not in mapping:
                continue
            kept += chars
            new_token, new_token_start, _ = new_tokens[mapping[i]]
            if new_token != token:
                # corrected word; include all of it
                first, last = 0, len(new_token)
            if new_start is None:
                new_start = new_token_start + first
            new_end = new_token_start + last

        # find again below, if possible (size may be 0 for punctuation only)
        if new_start is None or kept < size * MIN_ENTITY_OVERLAP:
            updated.append({**tag, "start": None, "end": None})
            continue
        # don't include surrounding whitespace if words at the edge were removed
        if new_end - new_start != end - start:
            entity = new_text[new_start:new_end]
            new_start += len(entity) - len(entity.lstrip())
            new_end -= len(entity) - len(entity.rstrip())
            # large insertion in the middle: no longer a single entity
            if new_end - new_start > 2 * (end - start) + 20:
                updated.append({**tag, "start": None, "end": None})
                continue
        updated.append({**tag, "start": new_start, "end": new_end})
    return _recover_tags(old_text, new_text, tags, updated)


def _recover_tags(old_text, new_text, tags, updated):
    """Alignment may miss an entity when nearby text has been revised; look for
    the same text between the preceding and following entities. Tags with
    text that isn't found there exactly once are removed."""
    found = []
    for tag, new_tag in zip(tags, updated):
        if new_tag["start"] is None:
            lower = max((t["end"] for t in found), default=0)
            upper = min(
                (
                    t["start"]
                    for old, t in zip(tags, updated)
                    if t["start"] is not None and old["start"] >= tag["end"]
                ),
                default=len(new_text),
            )
            entity = re.escape(old_text[tag["start"] : tag["end"]])
            matches = list(
                re.compile(rf"(?<!\w){entity}(?!\w)").finditer(new_text, lower, upper)
            )
            if len(matches) != 1:
                continue
            new_tag = {**tag, "start": matches[0].start(), "end": matches[0].end()}
        found.append(new_tag)
    return found


#: a JSON string, including quotes
JSON_STRING_RE = re.compile(r'"(?:[^"\\]|\\.)*"', re.DOTALL)


def _find_in_string(text, start, end, new_text):
    """Find text[start:end] in new_text by the JSON string that contains it,
    for strings that have moved (e.g. keys in a different order); returns
    new offsets, or None if the string (allowing for differences in
    whitespace characters) is not found exactly once"""
    for match in JSON_STRING_RE.finditer(text):
        if match.start() < start and end < match.end():
            # allow differences in whitespace, e.g. non-breaking spaces,
            # as long as the length is the same
            key = re.sub(r"\s", " ", match[0])
            found = [
                m.start()
                for m in JSON_STRING_RE.finditer(new_text)
                if re.sub(r"\s", " ", m[0]) == key
            ]
            if len(found) != 1:
                return None
            shift = found[0] - match.start()
            return start + shift, end + shift
        if match.start() >= end:
            break
    return None


def convert_offsets(text, tags, new_text, name="annotation content"):
    """Convert tag offsets in text to offsets in new_text, a version of the
    same text that may differ in formatting or have been edited, by aligning
    the two texts character by character. Each tag must cover the same text
    in new_text, apart from whitespace. Raises :class:`ValueError` if a tag
    cannot be found in new_text, or covers different text; ``name`` describes
    new_text in error messages."""
    positions = {}
    matcher = SequenceMatcher(None, text, new_text, autojunk=False)
    for op, i1, i2, j1, _ in matcher.get_opcodes():
        if op == "equal":
            for k in range(i2 - i1):
                positions[i1 + k] = j1 + k
    converted = []
    for tag in tags:
        start, end = tag["start"], tag["end"]
        matched = [positions[k] for k in range(start, end) if k in positions]
        if matched:
            new_start, new_end = matched[0], matched[-1] + 1
        else:
            found = _find_in_string(text, start, end, new_text)
            if not found:
                raise ValueError(
                    f"tag not found in {name}: {tag} ({text[start:end]!r})"
                )
            new_start, new_end = found
        # allow differences in whitespace only
        if re.sub(r"\s", "", new_text[new_start:new_end]) != re.sub(
            r"\s", "", text[start:end]
        ):
            raise ValueError(f"tag text differs in {name}: {tag} ({text[start:end]!r})")
        converted.append({**tag, "start": new_start, "end": new_end})
    return converted
