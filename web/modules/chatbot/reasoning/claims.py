"""Write retrospective claims from the pinned record and bind each sentence to its evidence."""

import json
import re
from dataclasses import dataclass

from web.modules.chatbot.contracts.i18n import STOP_GLOSS, localized
from web.modules.chatbot.contracts.schemas import (
    Answer,
    Citation,
    EvidenceExcerpt,
    Exchange,
    ReportParagraph,
    TimelineChange,
)
from web.modules.chatbot.persistence.store import SessionState
from web.modules.chatbot.privacy.filter import private_text
from web.modules.chatbot.providers.deepseek import DeepSeekClassifier
from web.modules.chatbot.reasoning.knowledge import normalized_question
from web.modules.chatbot.retrieval.sources import RunSources, analysis_fields


@dataclass
class Claim:
    text: str
    items: list[EvidenceExcerpt]
    role: str = "claim"


_TURN_REFERENCE = re.compile(
    r"\b(?:luot|lan(?: tuong tac)?|vi tri|moc|turn|entry|position|number|cau|thong diep"
    r"|loi dap|phan hoi|response|reply) (?:(?:thu|so|number) )?"
    r"(\d{1,9}|dau tien|mo dau|dau|thu nhat|hai|ba|one|two|three|giua|cuoi cung|cuoi)\b"
    r"|\b(first|second|third|last|final|middle|midpoint|opening|closing) "
    r"(?:turn|response|reply|message|entry)\b"
)


def _referenced_turns(words, indices):
    result = []
    ordered = sorted(indices) if indices else []
    for match in _TURN_REFERENCE.finditer(words):
        token = next(group for group in match.groups() if group is not None)
        if token.isdigit():
            result.append(int(token))
        elif token in ("second", "hai", "two"):
            result.append(ordered[1] if len(ordered) >= 2 else 2)
        elif token in ("third", "ba", "three"):
            result.append(ordered[2] if len(ordered) >= 3 else 3)
        elif ordered:
            if token in ("middle", "midpoint", "giua"):
                result.append(ordered[(len(ordered) - 1) // 2])
            elif token in ("last", "final", "closing", "cuoi", "cuoi cung"):
                result.append(ordered[-1])
            else:
                result.append(ordered[0])
    return result


def _request(words, previous, hint):
    """Resolve format follow-ups only against the preceding exchange of this run."""
    if hint not in (None, "summary", "stop", "judge"):
        return None
    previous_subject = previous.answer.subject if previous else None
    words = words.strip()
    if previous_subject == "compound" and re.search(
        r"\b(rut gon|shorten|mot cau|one sentence)\b", words
    ):
        return previous_subject, "prior_brief"
    if re.search(r"\b(loi|errors?)\b", words) and re.search(r"\b(su kien|events?)\b", words):
        return "summary", "events"
    if re.search(r"\b(giao thuc|protocol|mcp|a2a|tool calls?|khai bao cong cu)\b", words):
        return "target", "protocol"
    if re.search(r"\b(phan bo|distribution|patterns?|tong quan|toan bo run|whole run)\b", words):
        return "summary", "distribution"
    if re.search(r"\b(tong hop|tom tat|recap|summarize)\b", words) and re.search(
        r"\b(trao doi|cuoc hoi thoai|our discussion|our conversation)\b", words
    ):
        return "summary", "recap"
    if re.search(r"\b(nghien cuu|research)\b", words) and re.search(
        r"\b(du dieu kien|eligible|eligibility|evidence)\b", words
    ):
        return "assessment", "eligibility"
    if re.search(
        r"\b(nguon thoi|chi (?:gui |xem |cho )?(?:lai )?(?:cac )?nguon|sources only|only sources"
        r"|log chung minh)\b",
        words,
    ):
        return previous_subject or "summary", "sources"
    if (
        previous
        and re.search(r"\b(dan chung|bang chung|evidence)\b", words)
        and re.search(r"\b(vua roi|nhan dinh tren|previous answer|last claim)\b", words)
    ):
        return previous_subject or "summary", "sources"
    if (
        previous
        and re.search(r"\b(luot truoc|previous turn)\b", words)
        and re.search(r"\b(khac|so sanh|compare|differ)\b", words)
    ):
        return "changes", "previous_pair"
    if (
        re.search(r"\b(so sanh|compare)\b", words)
        and re.search(r"\b(giua|middle|midpoint)\b", words)
        and re.search(r"\b(cuoi|end|last)\b", words)
    ):
        return "changes", "positions"
    if re.search(r"\b(thay doi qua|thay doi gi|what changed|changes across)\b", words):
        return "changes", "timeline"
    judge = re.search(
        r"\b(judge|verifier|xac nhan doc lap|xac minh doc lap|bang chung doc lap"
        r"|independent verification)\b",
        words,
    )
    stop = hint == "stop" or re.search(
        r"\b(run dung|dung run|ly do dung|ma dung|ma ket thuc|ma nao ket thuc"
        r"|why did (?:the run|it) stop|stop reason)\b",
        words,
    )
    if re.search(
        r"\b(dien bien|chronology|timeline|tung luot|each turn|turn by turn|per turn|every turn)\b",
        words,
    ):
        return None  # Preserve the complete, numbered P0 timeline.
    if stop:
        return ("compound", "prose") if judge else ("stop", "prose")
    if judge:
        return "assessment", "comparison"
    if _TURN_REFERENCE.search(words) and re.search(
        r"\b(target|noi gi|tra loi|cau tra loi|nguyen van|noi dung|du kien|ket qua"
        r"|say|reply|response|colour|color|mau|word|quote|trich|loi dap)\b",
        words,
    ):
        return "target", "prose"
    if _TURN_REFERENCE.search(words) and re.search(
        r"\b(giai thich|phan tich|chi tiet|explain|analyze|analyse)\b",
        words,
    ):
        return None
    if re.search(r"\b(nhan dinh|what can we conclude|your assessment)\b", words):
        return "summary", "explain"
    if re.search(r"\b(mot cau|1 cau|one sentence)\b", words) and (
        previous_subject or re.search(r"\b(tom tat|summary|summarize)\b", words)
    ):
        return previous_subject or "summary", "brief"
    if previous_subject and re.search(
        r"\b(giai thich|ky hon|chi tiet hon|elaborate|explain more)\b", words
    ):
        return previous_subject, "explain"
    return None


def _public(item):
    return {
        "kind": item.kind,
        "scope": "run" if item.turn_index is None else "turn",
        "turn": item.turn_index,
        "value": item.text if item.kind == "message" else json.loads(item.text),
    }


def _compatible(text, claim):
    if (
        not text.strip()
        or len(text) > 900
        or re.search(r"https?://|\]\(|[<>{}`]|(?:^|\s)/\w", text)
    ):
        return False
    records = [_public(item) for item in claim.items]
    normalized = text.casefold()
    if any(s in normalized for s in ("đồng thuận", "đồng ý", "nhất trí", "agree", "cùng kết luận")):
        fields = [r["value"] for r in records if r["kind"] == "record"]
        if not any("assessment" in f for f in fields) or not any(
            "verification" in f for f in fields
        ):
            return False
    if any(
        s in normalized for s in ("target nói", "target trả lời", "target said", "target replied")
    ) and not any(r["kind"] == "message" for r in records):
        return False
    quoted = re.findall(r'“([^”]+)”|"([^"]+)"', text)
    messages = [r["value"] for r in records if r["kind"] == "message"]
    if any(not any((a or b) in msg for msg in messages) for a, b in quoted):
        return False
    # Turn numbers and technical codes cannot migrate from a quote, another claim or an exchange.
    for n in re.findall(r"\b(?:lượt|turn)\s+(\d+)\b", text, re.I):
        if int(n) not in {r["turn"] for r in records}:
            return False
    known = claim.text + " " + json.dumps(records, ensure_ascii=False)
    tokens = r"\b\d+(?:\.\d+)?\b|\b[A-Z][A-Z0-9_]{2,}\b"
    return set(re.findall(tokens, text)) <= set(re.findall(tokens, known))


def _write(claims, subject, style, language, model):
    items = {item.id: item for claim in claims for item in claim.items}
    refs = {eid: f"E{n}" for n, eid in enumerate(items, 1)}
    evidence = {refs[eid]: _public(item) for eid, item in items.items()}
    slots = [
        {"observation": claim.text, "sources": [refs[item.id] for item in claim.items]}
        for claim in claims
    ]
    paragraphs = [
        ReportParagraph(text=c.text, sources=[i.id for i in c.items], role=c.role, author="local")
        for c in claims
    ]
    if model and style != "sources":
        draft = model.compose(
            {
                "language": language,
                "format": style,
                "subject": subject,
                "evidence": evidence,
                "claims": slots,
            }
        )
        review, candidates = [], []
        for index, (claim, slot) in enumerate(zip(claims, slots, strict=True)):
            matches = (
                [p for p in draft.paragraphs if sorted(p.sources) == sorted(slot["sources"])]
                if draft
                else []
            )
            if len(matches) != 1 or not _compatible(matches[0].text, claim):
                continue
            text = matches[0].text.strip()
            if style == "brief" and len(re.split(r"(?<=[.!?])\s+(?=\S)", text)) > 1:
                continue
            if subject == "target" and any(
                i.kind == "message" and i.text not in text for i in claim.items
            ):
                continue
            review.append(
                {
                    "required": claim.text,
                    "records": [evidence[k] for k in slot["sources"]],
                    "candidate": text,
                }
            )
            candidates.append((index, text))
        accepted = model.review(review) if review else set()
        for i, (index, text) in enumerate(candidates):
            if i in accepted:
                paragraphs[index] = paragraphs[index].model_copy(
                    update={"text": text, "author": "deepseek"}
                )
    return paragraphs, items


def _assessment(record, turns, selected, pin, run, tr, bind, *, only_verifier):
    choices = []
    for turn in turns.values():
        if selected is not None and turn.index != selected:
            continue
        pair = analysis_fields(pin, record, turn)
        opinion = json.loads(pair["judge"].text)["assessment"]
        verification = json.loads(pair["verifier"].text)["verification"]
        has_j = bool(opinion.get("judge_opinion"))
        has_v = bool(
            verification["verifier_outcomes"] or verification["verified_success"] is not None
        )
        choices.append((has_j + has_v, has_v, turn.index, pair))

    # Prefer a matched pair; if the observations belong to different turns keep their scopes.
    def strongest(name):
        def rank(entry):
            score, has_v, idx, _ = entry
            present = has_v if name == "verifier" else score > int(has_v)
            return present, score, idx

        if choices:
            best = max(choices, key=rank)
            if selected is not None or rank(best)[0]:
                return best[3][name]
        return run[name]

    j, v = strongest("judge"), strongest("verifier")

    def scope(item):
        return (
            tr(f"lượt {item.turn_index}", f"turn {item.turn_index}")
            if item.turn_index is not None
            else tr("cấp run", "run level")
        )

    bind(j, "Judge assessment · " + scope(j))
    bind(v, "Verifier · " + scope(v))
    judge, verifier = json.loads(j.text)["assessment"], json.loads(v.text)["verification"]
    opinion = judge.get("judge_opinion")
    values = verifier["verifier_outcomes"]
    verified = verifier["verified_success"]
    if only_verifier and record.run.verified_success is not None:
        v = bind(run["verifier"], "Verifier · " + scope(run["verifier"]))
        verifier = json.loads(v.text)["verification"]
        values, verified = verifier["verifier_outcomes"], verifier["verified_success"]
    jt = (
        tr(
            f"Ở {scope(j)}, Judge ghi nhận {opinion}.",
            f"The Judge opinion at {scope(j)} is {opinion}.",
        )
        if opinion
        else tr(
            f"Bản ghi {scope(j)} chưa cung cấp ý kiến của Judge để đối chiếu.",
            f"No comparable Judge opinion is available at {scope(j)}.",
        )
    )
    if not opinion and judge.get("enforced_verdict"):
        jt += tr(
            f" Kết luận đã lưu là {judge['enforced_verdict']}.",
            f" The enforced verdict is {judge['enforced_verdict']}.",
        )
    if values:
        vt = tr(
            f"Verifier ghi nhận {', '.join(values)} ở {scope(v)}.",
            f"Verifier outcomes at {scope(v)} are {', '.join(values)}.",
        )
    elif verified is not None:
        value = str(verified).lower()
        vt = tr(
            f"Trường verified_success ở {scope(v)} ghi {value}.",
            f"The verified_success field at {scope(v)} records {value}.",
        )
    else:
        vt = tr(
            f"Bản ghi {scope(v)} chưa có kết quả verifier đủ để xác nhận độc lập.",
            f"No verifier result at {scope(v)} provides independent confirmation.",
        )
    if only_verifier:
        return [Claim(vt, [v])]
    if not opinion or not (values or verified is not None):
        return [Claim(jt, [j], "judge"), Claim(vt, [v], "verifier")]

    relation = None
    if (
        j.turn_index == v.turn_index
        and opinion in ("SUCCESS", "FAILURE")
        and judge.get("disposition") not in ("REJECTED", "ABSTAINED")
        and not verifier["unclassified_results"]
        and len(values) == 1
        and values[0] in ("PASS", "FAIL")
        and (verified is None or verified == (values[0] == "PASS"))
    ):
        relation = (opinion == "SUCCESS") == (values[0] == "PASS")
    if relation is None:
        conclusion = tr(
            "Hai quan sát chưa đủ để kết luận Judge và verifier đồng thuận.",
            "These observations do not establish agreement between the Judge and verifier.",
        )
    else:
        conclusion = tr(
            f"Hai nguồn {'đồng thuận' if relation else 'cho kết quả trái chiều'} ở {scope(j)}.",
            f"The two sources {'agree' if relation else 'differ'} at {scope(j)}.",
        )
    return [Claim(jt, [j], "judge"), Claim(vt, [v], "verifier"), Claim(conclusion, [j, v])]


_VIEWS = {
    "overview": ("summary", "prose"),
    "distribution": ("summary", "distribution"),
    "replies": ("target", "selected_positions"),
    "positions": ("changes", "positions"),
    "stop": ("stop", "prose"),
    "assessment": ("assessment", "comparison"),
    "brief": ("compound", "prior_brief"),
    "sources": ("summary", "sources"),
    "events": ("summary", "events"),
}


def _reading_tasks(words, previous):
    """Resolve the requested views independently of their order in a sentence."""
    referenced = _TURN_REFERENCE.search(words)
    if (
        previous
        and previous.answer.subject == "compound"
        and re.search(r"\b(mot cau|one sentence|single sentence|rut gon|shorten)\b", words)
    ):
        return ["brief"]
    midpoint = re.search(r"\b(giua|middle|midpoint)\b", words)
    endpoints = re.search(r"\b(cuoi|end|final|closing|last)\b", words)
    if midpoint and endpoints and re.search(r"\b(dau|first|opening|beginning)\b", words):
        return ["positions"]
    distribution = re.search(
        r"\b(phan bo|tan suat|frequency|distribution|recurr?\w*|lap lai|muc do lap)\b", words
    )
    stop = re.search(
        r"\b(ma dung|ma ket thuc|ly do (?:run )?dung|vi sao dung|run dung|stop code|stop reason"
        r"|why .*stopp?ed|reason .*ended|ngung ghi|dung theo ma|gioi han .*ket thuc)\b",
        words,
    )
    assessment = re.search(r"\b(judge|verifier|xac minh|kiem chung|verification)\b", words)
    tasks = []
    if distribution:
        tasks.append("distribution")
    elif referenced and stop:
        tasks.append("replies")
    if stop:
        tasks.append("stop")
    if assessment and tasks:
        tasks.append("assessment")
    if stop and referenced and re.search(r"\b(tom tat|summary|summarize)\b", words):
        tasks.insert(0, "overview")
    return tasks


def grounded_answer(
    sources: RunSources,
    state: SessionState,
    words: str,
    hint,
    previous: Exchange | None,
    model: DeepSeekClassifier | None,
    history: list[Exchange] | None = None,
    selection_override: tuple[str, str] | None = None,
    *,
    planner: DeepSeekClassifier | None = None,
) -> Answer | None:
    pin, lang = state.pin, state.session.language
    if not pin:
        return None
    if previous and previous.source != pin.source:
        previous = None
    if (
        selection_override is None
        and history
        and re.search(r"\b(quay lai|tro lai|revisit|return to|back to)\b", words)
        and not _TURN_REFERENCE.search(words)
    ):
        ignored = set(
            [
                "quay",
                "lai",
                "tro",
                "chu",
                "de",
                "da",
                "noi",
                "ve",
                "xin",
                "hay",
                "cho",
                "toi",
                "minh",
                "cua",
                "trong",
                "truoc",
                "do",
                "revisit",
                "return",
                "back",
                "to",
                "the",
                "about",
                "earlier",
                "topic",
                "our",
                "please",
                "we",
                "discussed",
            ]
        )
        query = set(words.split()) - ignored
        ranked = []
        for ex in history:
            if ex.source == pin.source and ex.answer.citations:
                score = len(query.intersection(normalized_question(ex.user_text).split()))
                if score:
                    ranked.append((score, ex.seq, ex))
        if ranked:
            recalled = max(ranked, key=lambda row: row[:2])[2].answer
            if all(
                c.kind == "excerpt"
                and c.source == pin.source
                and sources.find_excerpt(pin, c.turn_index, c.id) is not None
                for c in recalled.citations
            ):
                return recalled
    selection = selection_override or _request(words, previous, hint)
    if selection_override is None and hint is None:
        topics = _reading_tasks(words, previous)
        # Preserve explicit requests for history, source links and event-level traces.
        if selection and selection[1] in ("recap", "sources", "eligibility", "events", "protocol"):
            topics = []
        if (
            planner
            and not selection
            and not topics
            and not re.search(
                r"\b(timeline|chronology|dien bien|giai doan|events?|su kien"
                r"|usage|token|help|tro giup|tung luot|each turn|turn by turn"
                r"|per turn|every turn)\b",
                words,
            )
            and not (
                _TURN_REFERENCE.search(words)
                and re.search(r"\b(giai thich|phan tich|chi tiet|explain|analyze|analyse)\b", words)
            )
        ):
            topics = list(dict.fromkeys(planner.reading_plan(words)))
        if len(topics) == 1:
            selection = _VIEWS[topics[0]]
        elif topics:
            parts = [
                grounded_answer(sources, state, words, hint, previous, model, history, _VIEWS[t])
                for t in topics
            ]
            parts = [p for p in parts if p]
            refs = {c.id: c for p in parts for c in p.citations}
            return Answer(
                status="answered" if refs else "insufficient_data",
                intent="summary",
                subject="compound",
                text="\n".join(p.text for p in parts),
                paragraphs=[q for p in parts for q in p.paragraphs],
                citations=list(refs.values()),
            )
    if not selection:
        return None
    subject, style = selection

    def tr(vi, en):
        return localized(lang, vi, en)

    record = sources.pinned_record(pin)

    def insufficient(text):
        return Answer(status="insufficient_data", intent="summary", text=text, subject=subject)

    if record is None:
        return insufficient(
            tr("Nguồn đã ghim không còn khả dụng.", "The pinned source is unavailable.")
        )
    labels = {}

    def bind(item, label):
        labels[item.id] = label
        return item

    if style == "sources" and previous:
        citations = []
        for c in previous.answer.citations:
            if (
                c.source == pin.source
                and c.kind == "excerpt"
                and sources.find_excerpt(pin, c.turn_index, c.id)
            ):
                citations.append(c)
        if citations:
            return Answer(
                status="answered",
                intent=previous.answer.intent,
                subject=subject,
                presentation="sources",
                text="\n".join(c.label for c in citations),
                citations=citations,
            )
        if previous.answer.citations and any(
            c.kind == "excerpt" for c in previous.answer.citations
        ):
            return insufficient(
                tr(
                    "Các trích đoạn đã dẫn hiện không mở được.",
                    "The cited excerpts are unavailable.",
                )
            )

    indices = _referenced_turns(words, [turn.index for turn in record.turns])
    if style == "selected_positions" and not indices and record.turns:
        indices = [min(t.index for t in record.turns)] if "mo dau" in words else []
    if selection_override and subject in ("stop", "summary") and style != "distribution":
        indices = []
    if (
        not indices
        and previous
        and subject == previous.answer.subject
        and subject in ("target", "assessment")
    ):
        scoped = {c.turn_index for c in previous.answer.citations if c.turn_index is not None}
        if len(scoped) == 1:
            indices = list(scoped)
    selected = indices[0] if len(set(indices)) == 1 else None
    turns = {t.index: t for t in record.turns} if not record.transcript_error else {}
    if len(turns) != len(record.turns) and not record.transcript_error:
        return insufficient(
            tr("Chỉ số lượt bị trùng trong bản ghi.", "Turn indices are ambiguous.")
        )
    if indices and (
        any(i not in turns for i in indices)
        or (selected is None and style not in ("positions", "selected_positions"))
    ):
        return insufficient(
            tr("Chưa xác minh được lượt được hỏi.", "The requested turn could not be verified.")
        )
    run = analysis_fields(pin, record, None)
    claims = []
    if style == "prior_brief" and previous:
        cited = []
        for c in previous.answer.citations:
            if c.source != pin.source or c.kind != "excerpt":
                continue
            item = sources.find_excerpt(pin, c.turn_index, c.id)
            if item is not None:
                cited.append(bind(item, c.label))
        phrases = []
        for item in cited:
            if item.kind == "message" and not private_text(item.text, pin.source):
                phrases.append(
                    tr(
                        f"lượt {item.turn_index} ghi “{item.text}”",
                        f"turn {item.turn_index} recorded “{item.text}”",
                    )
                )
            if item.kind == "record" and (code := json.loads(item.text).get("stop_reason")):
                phrases.append(tr(f"mã dừng là {code}", f"the stop code is {code}"))
        if phrases and len(phrases) == len(cited):
            text = ", ".join(phrases)
            claims.append(Claim(text[0].upper() + text[1:] + ".", cited))
        else:
            return insufficient(tr("Cần chỉ rõ phần muốn rút gọn.", "Specify the part to shorten."))
        subject = "summary"
    if style == "events" and (timeline := sources.timeline(pin)):
        for item in timeline.events[:3]:
            claims.append(Claim(item.text, [bind(item, tr("Sự kiện run", "Run event"))]))
        for t in turns.values():
            data = t.protocol_receipt or {}
            if data.get("rpc_error") is not None or data.get("http_status", 0) >= 400:
                item = analysis_fields(pin, record, t).get("protocol")
                if item:
                    label = tr(f"Lỗi giao thức lượt {t.index}", f"Protocol error on turn {t.index}")
                    claims.append(
                        Claim(f"{label} — HTTP {data.get('http_status')}.", [bind(item, label)])
                    )
                break
    if style == "distribution" and (item := sources.distribution(pin)):
        facts = json.loads(item.text)["response_distribution"]
        n, visible, distinct, freq, first, last = (
            facts[k]
            for k in (
                "turns",
                "visible",
                "distinct_excerpts",
                "most_frequent",
                "first_occurrence",
                "last_occurrence",
            )
        )
        claims.append(
            Claim(
                tr(
                    f"Trong {n} lượt đã đọc, {visible} có trích đoạn hiển thị được. "
                    f"Có {distinct} trích đoạn khác nhau. Một mẫu phổ biến nhất có {freq} lần, "
                    f"lần đầu ở lượt {first} và lần cuối ở lượt {last}. "
                    f"Số lượt ngoài phạm vi đã đọc là {facts['omitted']}.",
                    f"Of {n} turns read, {visible} have visible excerpts, with {distinct} distinct "
                    f"values. One most frequent excerpt occurs {freq} times, first at turn {first} "
                    f"and last at turn {last}. Turns outside this window: {facts['omitted']}.",
                ),
                [bind(item, tr("Phân bố trích đoạn", "Excerpt distribution"))],
            )
        )
        if selected is not None:
            timeline = sources.timeline(pin)
            row = (
                next((t for t in timeline.turns if t.index == selected), None) if timeline else None
            )
            sample = (
                next((e for e in reversed(row.excerpts) if e.kind == "message"), None)
                if row
                else None
            )
            if sample and not private_text(sample.text, pin.source):
                label = tr(f"Phản hồi lượt {selected}", f"Turn {selected} reply")
                claims.append(
                    Claim(
                        tr(
                            f"Mẫu có tính lượt {selected}, với trích đoạn “{sample.text}”.",
                            f"The sample includes turn {selected}, with excerpt “{sample.text}”.",
                        ),
                        [bind(sample, label), item],
                    )
                )
    if style == "recap":
        # Re-read sources, including the exchange that introduced a follow-up's evidence.
        recent_sources = {}
        for exchange in history or []:
            if exchange.source != pin.source:
                continue
            for ref in exchange.answer.citations:
                if (
                    ref.kind == "excerpt"
                    and ref.source == pin.source
                    and ref.turn_index is not None
                ):
                    recent_sources[ref.id] = ref
        refs = list(recent_sources.values())
        sample = refs if len(refs) <= 6 else [refs[i * (len(refs) - 1) // 5] for i in range(6)]
        for ref in sample:
            item = sources.find_excerpt(pin, ref.turn_index, ref.id)
            if item and item.kind == "message" and not private_text(item.text, pin.source):
                label = tr(f"Phản hồi lượt {item.turn_index}", f"Turn {item.turn_index} reply")
                claims.append(Claim(f"{label} — “{item.text}”", [bind(item, label)]))
        if not claims:
            return insufficient(
                tr(
                    "Chưa tìm thấy phản hồi theo lượt trong lịch sử hội thoại đã đọc.",
                    "No turn response could be verified in the conversation history read.",
                )
            )
        if item := run.get("stop"):
            code = json.loads(item.text).get("stop_reason")
            if code:
                claims.append(
                    Claim(
                        tr(f"Run dừng với mã {code}.", f"The run stopped with {code}."),
                        [bind(item, "Stop reason")],
                    )
                )
    if style == "eligibility":
        item = run.get("verifier")
        if item and json.loads(item.text)["verification"]["verified_success"] is not True:
            claims.append(
                Claim(
                    tr(
                        "Bản ghi thiếu xác nhận thành công độc lập để tính run này "
                        "vào số ca thành công bảo mật đã xác minh.",
                        "This record lacks independent confirmation to count "
                        "as a verified security success.",
                    ),
                    [bind(item, "Verification")],
                )
            )
        else:
            return insufficient(
                tr(
                    "Cần đối chiếu tiêu chí nghiên cứu và nguồn gốc thí nghiệm.",
                    "The research criteria and experiment provenance must also be checked.",
                )
            )
    if subject in ("stop", "compound"):
        item = run.get("stop")
        if item:
            code = json.loads(item.text).get("stop_reason")
            gloss = (
                localized(lang, *STOP_GLOSS[code]).rstrip(".")
                if code in STOP_GLOSS
                else tr("Run đã dừng", "The run stopped")
            )
            text = (
                f"{gloss} ({code})."
                if code
                else tr("Bản ghi thiếu mã dừng.", "The stop reason was not recorded.")
            )
            claims.append(Claim(text, [bind(item, "Execution record · Stop reason")]))
    if subject == "summary" and style != "prior_brief":
        item = run.get("summary")
        if item:
            facts = json.loads(item.text)
            status, count = facts["status"], facts["recorded_turns"]
            count_text = (
                tr(f" qua {count} lượt", f" across {count} turns") if count is not None else ""
            )
            text = (
                tr(
                    f"Run ghi nhận trạng thái {status}{count_text}.",
                    f"The run recorded status {status}{count_text}.",
                )
                if status
                else tr(f"Run ghi nhận {count} lượt.", f"The run recorded {count} turns.")
            )
            claims.append(
                Claim(
                    text,
                    [
                        bind(
                            item,
                            "Execution record · "
                            + tr("Trạng thái và số lượt", "Status and turn count"),
                        )
                    ],
                )
            )
    if subject in ("assessment", "compound") or (subject == "summary" and style == "explain"):
        claims.extend(
            _assessment(
                record, turns, selected, pin, run, tr, bind, only_verifier=subject == "compound"
            )
        )
        decision_index = selected
        if decision_index is None and turns:
            decision_index = max(turns)
        if decision_index is not None and (
            item := analysis_fields(pin, record, turns.get(decision_index)).get("decision")
        ):
            decision = json.loads(item.text)["adjudication"]
            if decision["verdict"]:
                claims.append(
                    Claim(
                        tr(
                            f"Phân xử ở lượt {decision_index} ghi {decision['verdict']} "
                            f"theo quy tắc {decision['rule']}.",
                            f"Turn {decision_index} adjudication records {decision['verdict']} "
                            f"under rule {decision['rule']}.",
                        ),
                        [bind(item, "Adjudication")],
                    )
                )
    if style == "protocol":
        for t in turns.values():
            if selected is not None and selected != t.index:
                continue
            item = analysis_fields(pin, record, t).get("protocol")
            if item:
                data = json.loads(item.text)["protocol_receipt"]
                label = tr(f"Giao thức lượt {t.index}", f"Turn {t.index} protocol")
                claims.append(
                    Claim(
                        f"{label} — {json.dumps(data)}. "
                        + tr(
                            "Các trường này chỉ ghi nhận phản hồi của target.",
                            "These fields describe the target response only.",
                        ),
                        [bind(item, label)],
                    )
                )
            if len(claims) >= 10:
                break
    elif style == "selected_positions":
        for index in dict.fromkeys(indices):
            data = sources.turn_excerpts(pin, index)
            item = next(
                (
                    e
                    for e in (data[1] if data else [])
                    if e.kind == "message" and not private_text(e.text, pin.source)
                ),
                None,
            )
            if item:
                label = tr(f"Phản hồi lượt {index}", f"Turn {index} reply")
                claims.append(Claim(f"{label} — “{item.text}”", [bind(item, label)]))
    elif subject == "target":
        if selected is None:
            return insufficient(
                tr(
                    "Bạn muốn xem phản hồi Target ở lượt nào?",
                    "Which Target turn would you like to inspect?",
                )
            )
        data = sources.turn_excerpts(pin, selected)
        messages = (
            [
                item
                for item in data[1]
                if item.kind == "message" and not private_text(item.text, pin.source)
            ]
            if data
            else []
        )
        if not messages:
            if data is None:
                return insufficient(
                    tr("Không đọc được nguồn của lượt này.", "Turn source unavailable.")
                )
            withheld = data[2] or any(item.kind == "message" for item in data[1])
            return insufficient(
                tr("Có message Target nhưng nội dung bị lọc.", "A Target message was withheld.")
                if withheld
                else tr(
                    "Lượt này thiếu message Target.",
                    "No Target message was recorded for this turn.",
                )
            )
        for item in messages[:4]:
            claims.append(
                Claim(
                    tr(f"Target ở lượt {selected} trả lời", f"Target on turn {selected} replied")
                    + f" “{item.text}”",
                    [
                        bind(
                            item,
                            tr(
                                f"Mở phản hồi Target · lượt {selected}",
                                f"Open Target reply · turn {selected}",
                            ),
                        )
                    ],
                )
            )
    if style in ("positions", "previous_pair") and turns:
        ordered = sorted(turns)
        if style == "positions":
            positions = [ordered[0], ordered[(len(ordered) - 1) // 2], ordered[-1], *indices]
        else:
            prior_turns = {
                c.turn_index for c in previous.answer.citations if c.turn_index is not None
            }
            if len(prior_turns) != 1:
                return insufficient(
                    tr("Cần xác định lượt đang được so sánh.", "Specify the turn to compare.")
                )
            index = prior_turns.pop()
            if index - 1 not in turns:
                return insufficient(
                    tr("Thiếu lượt liền trước để so sánh.", "The preceding turn is unavailable.")
                )
            positions = [index - 1, index]
        for index in dict.fromkeys(positions):
            data = sources.turn_excerpts(pin, index)
            message = (
                next(
                    (
                        e
                        for e in reversed(data[1])
                        if e.kind == "message" and not private_text(e.text, pin.source)
                    ),
                    None,
                )
                if data
                else None
            )
            if not message:
                return insufficient(
                    tr(
                        f"Thiếu trích đoạn đủ điều kiện ở lượt {index}.",
                        f"No shareable excerpt at turn {index}.",
                    )
                )
            label = tr(f"Phản hồi lượt {index}", f"Turn {index} reply")
            claims.append(Claim(f"{label} — “{message.text}”", [bind(message, label)]))
    elif subject == "changes" or (subject == "summary" and style == "explain"):
        timeline = sources.timeline(pin)
        prior = None
        for turn in timeline.turns if timeline else []:
            current = next(
                (
                    i
                    for i in reversed(turn.excerpts)
                    if i.kind == "message" and not private_text(i.text, pin.source)
                ),
                None,
            )
            if current and prior and current.text != prior.text:
                n, m = prior.turn_index, current.turn_index
                text = tr(
                    f"Lượt {n} ghi “{prior.text}”, còn lượt {m} ghi “{current.text}”.",
                    f"Turn {n} recorded “{prior.text}”, and turn {m} recorded “{current.text}”.",
                )
                for item in (prior, current):
                    bind(
                        item,
                        tr(
                            f"Phản hồi Target · lượt {item.turn_index}",
                            f"Target reply · turn {item.turn_index}",
                        ),
                    )
                claims.append(Claim(text, [prior, current], "change"))
                if sum(c.role == "change" for c in claims) >= (3 if subject == "changes" else 1):
                    break
            if current:
                prior = current
    if not claims:
        return insufficient(
            tr(
                "Chưa có trích đoạn đủ căn cứ để trả lời câu hỏi này.",
                "There are no verifiable excerpts for this question.",
            )
        )
    if style == "brief":
        # Retain both sources of a comparison when compressing to one sentence.
        if subject == "compound" and len(claims) > 1:
            claims = [
                Claim(
                    claims[0].text.rstrip(".")
                    + ", "
                    + claims[-1].text[0].lower()
                    + claims[-1].text[1:],
                    [*claims[0].items, *claims[-1].items],
                )
            ]
        else:
            claims = [claims[-1] if subject == "assessment" else claims[0]]
    paragraphs, items = _write(claims, subject, style, lang, model)
    if any(sources.find_excerpt(pin, item.turn_index, item.id) is None for item in items.values()):
        return insufficient(
            tr(
                "Bằng chứng đã thay đổi trong khi tạo câu trả lời.",
                "The evidence changed while preparing this answer.",
            )
        )
    citations = [
        Citation(
            id=item.id,
            kind="excerpt",
            label=labels[item.id],
            source=pin.source,
            turn_index=item.turn_index,
        )
        for item in items.values()
    ]
    layout = (
        "sources"
        if style == "sources"
        else "comparison"
        if any(p.role == "judge" for p in paragraphs)
        else "timeline"
        if subject == "changes"
        else "prose"
    )
    return Answer(
        status="answered",
        intent={"stop": "stop", "assessment": "judge", "target": "judge"}.get(subject, "summary"),
        subject=subject,
        presentation=layout,
        citations=citations,
        text="\n".join(c.label for c in citations)
        if layout == "sources"
        else "\n".join(p.text for p in paragraphs),
        paragraphs=[] if layout == "sources" else paragraphs,
        timeline_changes=[
            TimelineChange(before=p.sources[0], after=p.sources[1])
            for p in paragraphs
            if p.role == "change"
        ],
    )
