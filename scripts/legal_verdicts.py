"""Read visible, attributed legal propositions without making a new judgment.

This is a deterministic vocabulary and grammar for patent review prose.  It
separates the author from quoted speakers, resolves claim scopes, and compares
the resulting propositions with an already registered Judge result.
"""
from __future__ import annotations

import html
from html.parser import HTMLParser
import re
from typing import Mapping


class _VisibleHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        style = re.sub(r"\s+", "", values.get("style") or "").lower()
        hidden = (bool(self.hidden) or tag in {"script", "style", "template"}
                  or "hidden" in values or (values.get("aria-hidden") or "").lower() == "true"
                  or "display:none" in style or "visibility:hidden" in style)
        if hidden:
            if tag not in {"br", "hr", "img", "input", "meta", "link", "wbr"}:
                self.hidden.append(tag)
        else:
            self.parts.append(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        if not self.hidden:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if self.hidden:
            if tag in self.hidden:
                index = len(self.hidden) - 1 - self.hidden[::-1].index(tag)
                del self.hidden[index:]
        else:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append("\n" * data.count("\n") if self.hidden else data)

    def handle_entityref(self, name):
        if not self.hidden:
            self.parts.append(f"&{name};")

    def handle_charref(self, name):
        if not self.hidden:
            self.parts.append(f"&#{name};")

    def handle_comment(self, data):
        self.parts.append("\n" * data.count("\n"))


def visible_markdown(text: str) -> str:
    """Remove rendered-invisible HTML, retaining visible Markdown structure."""
    # HTMLParser buffers an unterminated comment; masking it first also keeps
    # the rest of a malformed comment from becoming authoritative prose.
    text = re.sub(r"<!--.*?(?:-->|\Z)", lambda m: "\n" * m.group().count("\n"), text, flags=re.S)
    parser = _VisibleHTML()
    parser.feed(text)
    parser.close()
    return "".join(parser.parts)


_CURRENT = re.compile(r"(?:本次|当前|本报告|本答复|现经|经本次)\s*(?:审查|结论|判断|意见|认为)|审查员\s*(?:答复|结论|认为|认定)|对此[，,]?\s*(?:答复|审查)")
_APPLICANT = re.compile(r"申请人\s*(?:认为|主张|称|表示|陈述|指出|意见|答辩|请求|要求)|申请人(?:的)?(?:意见|陈述|答复)")
_HISTORICAL = re.compile(r"(?:先前|既往|历史|此前|上次|原|前次|第[一二三四五六七八九十\d]+次)\s*(?:OA|审查|通知书|意见)|(?:OA|通知书).{0,20}(?:曾|原先|此前|记载)|previous\s+(?:OA|office action)", re.I)
_QUOTED = re.compile(r"(?:文献|对比文件|参考文献).{0,20}(?:记载|指出|声称)|引用(?:的)?(?:观点|意见|原文)")
_ADOPTION_ACTION = r"(?:维持|坚持|支持|认可|采纳|沿用)"


def _attribution(text: str, inherited: str) -> str:
    if prior := _HISTORICAL.search(text):
        prefix = text[:prior.start()]
        action = re.search(_ADOPTION_ACTION + r"\s*(?:对)?\s*$", prefix)
        object_adoption = re.match(
            r"\s*(?:的|中(?:的)?|所述)?\s*(?:新颖性|创造性)?\s*"
            r"(?:审查意见|驳回(?:理由|意见|结论)|意见|结论)\s*(?:仍|继续)?\s*"
            r"(?:予以|应予|不予|不应)?\s*" + _ADOPTION_ACTION,
            text[prior.end():],
        )
        if (action or object_adoption) and _attribution(
                prefix[:action.start()] if action else prefix, inherited) == "current":
            # A prior opinion is the object of this author's present adoption,
            # not the speaker. Explicit source owners still govern quotations.
            return "current"
    sources = [match for pattern in (_HISTORICAL, _APPLICANT, _QUOTED) if (match := pattern.search(text))]
    for source in sources:
        prefix = text[:source.start()]
        if re.search(r"(?:本案|本申请|权利要求|案件结论|审查员结论).{0,50}(?:(?:不)?(?:具备|具有|符合|满足)|欠缺|缺乏|(?:应(?:当|予|该)?|予以|建议|可(?:以)?)[^，。]{0,6}(?:授权|驳回)|授予专利权)", prefix):
            # Citing a historical opinion after an author assertion does not
            # retroactively assign that assertion to the cited speaker.
            return "current"
    if _HISTORICAL.search(text) and re.search(r"(?:仅|只)\s*引用|以下.{0,20}引用", text):
        return "historical"
    if _CURRENT.search(text):
        return "current"
    if _APPLICANT.search(text):
        return "applicant"
    if _HISTORICAL.search(text):
        return "historical"
    if _QUOTED.search(text):
        return "quotation"
    return inherited


def _plain(text: str) -> str:
    text = re.sub(r"!?(?:\[([^\]]+)\])\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text).replace("**", "").replace("__", "").replace("`", "")


def _attributed_lines(text: str):
    sections = []
    speaker = "current"
    fence = None
    quoted_passage = False
    for number, raw in enumerate(visible_markdown(text).splitlines(), 1):
        stripped = raw.lstrip()
        fenced = re.match(r"(`{3,}|~{3,})", stripped)
        if fenced:
            token = fenced.group(1)[0]
            fence = None if fence == token else token if fence is None else fence
            yield number, raw, "example"
            continue
        if fence:
            yield number, raw, "example"
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", raw)
        if heading:
            level = len(heading.group(1))
            while sections and sections[-1][0] >= level:
                sections.pop()
            inherited = sections[-1][1] if sections else "current"
            speaker = _attribution(_plain(heading.group(2)), inherited)
            sections.append((level, speaker))
            quoted_passage = False
        elif quoted_passage and stripped and not stripped.startswith(">"):
            # A closed quoted block cannot lend its speaker to later author
            # prose. A source-owned heading still governs its own section.
            speaker = sections[-1][1] if sections else "current"
            quoted_passage = False
        plain = _plain(re.sub(r"^\s*>\s?", "", raw))
        attributed = _attribution(plain, speaker)
        # A standalone source introduction owns its following passage until
        # an explicit author response or a new heading.  A source mention
        # inside an ordinary sentence only attributes that sentence.
        if re.search(r"[：:]\s*$", plain) and attributed != "current":
            speaker = attributed
        elif attributed == "current" and _CURRENT.search(plain):
            speaker = "current"
        if stripped.startswith(">") and speaker != "current":
            quoted_passage = True
        # Ordinary inline source attribution is resolved per sentence; it
        # must not leak through the end of a quote or sentence on this line.
        yield number, raw, speaker


def _number(token: str) -> int:
    if token.isdigit():
        return int(token)
    digits = {char: index for index, char in enumerate("零一二三四五六七八九")}
    if "十" in token:
        left, right = token.split("十", 1)
        return (digits.get(left, 1) if left else 1) * 10 + digits.get(right, 0)
    return digits.get(token, 0)


_NUM = r"[0-9零一二三四五六七八九十]+"
_SCOPE = re.compile(r"(?:权利要求|claims?)\s*((?:" + _NUM + r"\s*(?:[-－—–~～至到、,，及和与或]\s*)?)+)|第(" + _NUM + r")(?:项)?权利要求", re.I)
_ALL_CLAIMS = re.compile(r"(?:全部|所有|各项|全体|全部的)\s*权利要求|权利要求\s*(?:均|全部|都)|(?:全部|所有)\s*(?:均)?\s*应.*驳回|all\s+claims", re.I)
_CASE_SUBJECT = re.compile(r"本案|本申请|本技术方案|\b(?:application|case)\b", re.I)
_LEGAL_LANGUAGE = re.compile(r"新颖性|创造性|授权条件|授权|专利权|驳回|显而易见|\b(?:novel(?:ty)?|inventive|patentable|rejected|granted|allowed|obvious)\b", re.I)


def _claim_scope(text: str):
    found = list(_SCOPE.finditer(text))
    if found:
        values = []
        # Repeated subjects before one shared predicate are a claim list too,
        # e.g. 权利要求1与权利要求2均不具备创造性. Distinct predicates have
        # already been separated by _clause_parts.
        for match in found:
            expression = match.group(1) or match.group(2)
            for part in re.split(r"[、,，及和与或]\s*", expression):
                span = re.split(r"[-－—–~～至到]", part.strip())
                numbers = [_number(item.strip()) for item in span if item.strip()]
                if len(numbers) == 2 and 0 < numbers[0] <= numbers[1] <= 999:
                    values.extend(range(numbers[0], numbers[1] + 1))
                else:
                    values.extend(number for number in numbers if number > 0)
        return list(dict.fromkeys(values)), False
    return None, bool(_ALL_CLAIMS.search(text))


def _clause_parts(text: str):
    """Split propositions, preserving commas that belong to claim lists.

    A closing source quote and an unquoted sentence end close attribution.
    Commas and semicolons inside a source's statement retain its speaker, but
    each resulting predicate will resolve its own explicit claim subject.
    """
    scope_separators = {index for match in _SCOPE.finditer(text) for index in range(*match.span())
                        if text[index] in "，,、"}
    subjects = sorted({match.span() for pattern in (_SCOPE, _ALL_CLAIMS, _CASE_SUBJECT) for match in pattern.finditer(text)})
    subject_breaks = set()
    for previous, following in zip(subjects, subjects[1:]):
        between = text[previous[1]:following[0]]
        # Only the last natural clause can require an additional subject
        # break. Crossing an earlier boundary could detach a current adoption
        # action from its prior-OA object in a later clause.
        clause_start = previous[1]
        for index, char in enumerate(between, previous[1]):
            if char in "，,、；;。！？!?" and index not in scope_separators:
                clause_start = index + 1
        between = text[clause_start:following[0]]
        predicates = list(_LEGAL_LANGUAGE.finditer(between))
        if not predicates:
            continue
        # The next subject's explicit speaker belongs to its predicate, not
        # retroactively to the first proposition before 而/且. A speaker may
        # introduce that subject without any punctuation.
        after_predicate = clause_start + predicates[0].end()
        introduction = text[after_predicate:following[0]]
        speakers = [match.start() for pattern in (_CURRENT, _HISTORICAL, _APPLICANT, _QUOTED)
                    for match in pattern.finditer(introduction)]
        subject_breaks.add(after_predicate + min(speakers) if speakers else following[0])
    quotes = []
    opening = {"“": "”", "「": "」", "『": "』"}
    start = 0
    for index, char in enumerate(text):
        if index in subject_breaks and start < index:
            yield text[start:index], "continuation"
            start = index
        if char in opening:
            quotes.append(opening[char])
        elif quotes and char == quotes[-1]:
            quotes.pop()
            if not quotes:
                yield text[start:index + 1], "quote_end"
                start = index + 1
        elif char == '"':
            if quotes and quotes[-1] == '"':
                quotes.pop()
                if not quotes:
                    yield text[start:index + 1], "quote_end"
                    start = index + 1
            else:
                quotes.append('"')
        elif char in "，,、；;。！？!?" and index not in scope_separators:
            boundary = "sentence_end" if char in "。！？!?" and not quotes else "continuation"
            yield text[start:index + 1], boundary
            start = index + 1
    if start < len(text):
        yield text[start:], "line_end"


def _proposition_parts(text: str, inherited: str):
    owner = inherited
    continuation = False
    conditional = False
    for part, boundary in _clause_parts(text):
        if not part.strip(" \t，,、；;。！？!?"):
            continue
        owner = _attribution(_plain(part), owner)
        conditional = conditional or bool(re.search(r"(?:假如|如果|若(?:该|本|权利|认定))|\bif\b", _plain(part), re.I))
        yield part, owner, continuation, conditional
        if boundary in {"sentence_end", "quote_end"}:
            owner, continuation, conditional = inherited, False, False
        else:
            continuation = True


def current_author_markdown(text: str) -> str:
    """Visible author text, excluding explicitly attributed source passages."""
    return "\n".join("".join(part for part, owner, _continued, _conditional in _proposition_parts(raw, inherited)
                             if owner == "current")
                     if inherited != "example" else "" for _line, raw, inherited in _attributed_lines(text))


_UNCERTAIN = re.compile(r"(?:可能|或许|假如|如果|若(?:该|本|权利|认定)|尚待|有待|风险)|\b(?:might|may lack|if|risk)\b", re.I)
_DENIED = re.compile(r"(?:不能|尚不能|不足以|未能|无法)(?:据此)?(?:认定|证明|确认)|没有证据(?:表明|证明)|(?:并非|并不|不是|不赞同|不同意|不采纳|不接受)")


def _predicate_value(sentence: str, match, value: bool):
    # Modal uncertainty belongs to this predicate. A later, unrelated actor's
    # possible action cannot undo a determinate legal assertion already made.
    if _UNCERTAIN.search(sentence[:match.start()]):
        return None
    tail = sentence[match.end():]
    if re.match(r"\s*(?:的)?(?:可能性|风险)|\s*(?:尚待|有待)(?:确认|认定|复核|判断)", tail):
        return None
    return value


def _dimension_value(sentence: str, term: str, english: str):
    # Predicates, their negation, and legal-effect predicates are separate
    # grammars; this is not a list of complete objection sentences.
    combined = r"(?:(?:新颖性|创造性)\s*(?:和|及|或|与|、)\s*)?"
    negative = re.search(r"(?:不(?:具备|具有|满足|符合)|未(?:具备|具有)|缺乏|欠缺|丧失|没有)\s*(?:所要求的|法定的)?\s*" + combined + term, sentence)
    if negative:
        return _predicate_value(sentence, negative, bool(_DENIED.search(sentence[:negative.start()])))
    positive = re.search(r"(?:具备|具有|满足|符合)\s*(?:所要求的|法定的)?\s*" + combined + term, sentence)
    if positive:
        return _predicate_value(sentence, positive, not bool(re.search(r"(?:不能|尚不能|不足以)(?:认定|证明|确认)", sentence[:positive.start()])))
    effect = re.search(r"(?:破坏|否定|排除)\s*(?:其|该|本案|本申请|权利要求(?:\s*\d+)?)?\s*(?:的)?\s*" + term, sentence)
    if effect:
        prefix = sentence[:effect.start()]
        return _predicate_value(sentence, effect, bool(re.search(r"(?:不能|未能|无法|不足以|不(?:能)?|未|没有|尚未)\s*(?:据此|足以)?\s*$", prefix)))
    opinion = re.search(term + r"(?:或(?:新颖性|创造性))?\s*(?:审查意见|驳回(?:理由|意见|结论))", sentence)
    if opinion:
        before, after = sentence[:opinion.start()], sentence[opinion.end():]
        if re.search(r"(?:不成立|不能成立|不予维持|不应维持|缺乏依据|证据不足|不获支持|未获支持)", after):
            return _predicate_value(sentence, opinion, True)
        if re.search(r"(?:不足以|不能|未能|不应|无法|不予)\s*(?:维持|支持|认定|证明|确认)\s*$", before):
            return _predicate_value(sentence, opinion, True)
        if re.search(r"(?:维持|坚持|支持|认可)\s*$", before) or re.search(r"(?:成立|应予维持|予以维持|有充分依据)", after):
            return _predicate_value(sentence, opinion, False)
    negative = re.search(term + r"\s*(?:均|都)?\s*(?:不成立|不具备|欠缺|缺乏|丧失|不存在)", sentence)
    if negative:
        return _predicate_value(sentence, negative, False)
    positive = re.search(term + r"\s*(?:成立|具备|存在|得到认可)", sentence)
    if positive:
        return _predicate_value(sentence, positive, True)
    negative = re.search(r"\b(?:not\s+" + english + r"|lacks?\s+" + ("novelty" if term == "新颖性" else "an inventive step") + r")\b", sentence, re.I)
    if negative:
        return _predicate_value(sentence, negative, False)
    positive = re.search(r"\b(?:is|are)\s+" + english + r"\b", sentence, re.I)
    if positive:
        return _predicate_value(sentence, positive, True)
    subject = re.search(r"(?:权利要求|本申请|本案|本技术方案|claims?|application).{0,25}(?:显而易见|\bobvious\b)", sentence, re.I)
    if term == "创造性" and subject:
        predicate = re.search(r"显而易见|\bobvious\b", sentence, re.I)
        return _predicate_value(sentence, predicate, bool(re.search(r"(?:并非|并不|不是|不属于|并非属于|not|non[- ]?)\s*(?:显而易见|obvious)", sentence, re.I)))
    return None


def _allowability(sentence: str):
    negative = re.search(r"(?:不(?:符合|具备|具有|满足)|未(?:符合|具备|具有|满足))\s*授权条件|(?:不予|不应(?:当|该)?|不能|不可|无法|不建议)\s*(?:予以|予)?\s*(?:授予(?:其)?专利权|授权|获得专利权)|拒绝授予专利权", sentence)
    if negative:
        return _predicate_value(sentence, negative, bool(_DENIED.search(sentence[:negative.start()])))
    positive = re.search(r"(?:符合|具备|满足)\s*授权条件|(?:可|可以|应当|应予|应|建议|同意|予以)\s*(?:予以|予)?\s*(?:授予(?:其)?专利权|授权)|可授权", sentence)
    if positive:
        return _predicate_value(sentence, positive, True)
    rejecting = re.search(r"(?:应当|应予|应该|应|建议|予以|决定|维持)\s*(?:全部|均|予以|作出)?\s*驳回|(?:全部|均)\s*应\s*驳回|应驳回", sentence)
    if rejecting and _DENIED.search(sentence[:rejecting.start()]):
        return None
    if rejecting and not re.search(r"(?:不能|不应|不建议|无须|无需|不予)\s*$", sentence[:rejecting.start()]):
        return _predicate_value(sentence, rejecting, False)
    negative = re.search(r"\b(?:should|must)\s+be\s+rejected\b|\bnot\s+patentable\b", sentence, re.I)
    if negative:
        return _predicate_value(sentence, negative, False)
    positive = re.search(r"\b(?:is|are)\s+patentable\b|\b(?:may|should)\s+be\s+(?:allowed|granted)\b", sentence, re.I)
    if positive:
        return _predicate_value(sentence, positive, True)
    return None


def classify_current_legal_verdicts(text: str) -> list[dict]:
    """Return visible legal propositions with claim scope and source owner.

    Attributed and historical propositions are returned too, so a caller can
    inspect why they are excluded.  Unattributed block quotes remain author
    assertions; formatting alone does not create a third-party speaker.
    """
    findings = []
    previous_scope = (None, False)
    for line, raw, inherited in _attributed_lines(text):
        if inherited == "example":
            continue
        plain = _plain(re.sub(r"^\s*(?:>\s*|[-*+]\s+|#{1,6}\s+)", "", raw))
        clause_scope = (None, False)
        for sentence, owner, continuation, conditional in _proposition_parts(plain, inherited):
            sentence = sentence.strip(" \t|，,、；;")
            if not sentence:
                continue
            scope = _claim_scope(sentence)
            if scope[0] is not None or scope[1]:
                previous_scope = scope
            elif re.search(r"(?:该项|上述|这些|其余)\s*权利要求", sentence):
                scope = previous_scope
            elif continuation and not _CASE_SUBJECT.search(sentence):
                scope = clause_scope
            clause_scope = scope
            if conditional:
                continue
            values = {"allowability": _allowability(sentence), "novelty": _dimension_value(sentence, "新颖性", "novel"),
                      "inventive_step": _dimension_value(sentence, "创造性", "inventive")}
            for dimension, value in values.items():
                if value is not None:
                    findings.append({"text": sentence, "line": line, "claim_numbers": scope[0], "all_claims": scope[1],
                                     "dimension": dimension, "value": value, "attribution": owner})
    return findings


def _expected(result: Mapping, dimension: str):
    allowable, rejection = result.get("claims_allowable"), result.get("rejection_type")
    if dimension == "allowability":
        return allowable
    if allowable is True:
        return True
    if rejection == "novelty":
        return False if dimension == "novelty" else None
    if rejection == "inventive_step":
        return dimension == "novelty"
    return None


def legal_verdict_conflicts(text: str, judge: Mapping) -> list[str]:
    """Compare every current author proposition with the frozen Judge scope."""
    claims = {item.get("claim_number"): item for item in judge.get("claim_results", []) if isinstance(item, Mapping)}
    conflicts = []
    for fact in classify_current_legal_verdicts(text):
        if fact["attribution"] != "current":
            continue
        numbers = fact["claim_numbers"]
        scoped = ([(number, claims.get(number)) for number in numbers] if numbers else
                  list(claims.items()) or [(None, judge)] if fact["all_claims"] else [(None, judge)])
        for number, result in scoped:
            expected = _expected(result, fact["dimension"]) if isinstance(result, Mapping) else None
            # No determinate Judge conclusion also forbids a determinate author
            # finding; Report/Reply cannot independently resolve that uncertainty.
            if expected is None or expected != fact["value"]:
                scope = f"claim {number}" if number is not None else "case"
                conflicts.append(f"current legal conclusion at line {fact['line']} for {scope} ({fact['dimension']}={fact['value']}) contradicts frozen Judge: {fact['text']}")
    return conflicts
