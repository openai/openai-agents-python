# ruff: noqa
import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import Any
from openai import OpenAI
from markdown import Markdown
from markdown.blockprocessors import HashHeaderProcessor
from markdown.extensions.attr_list import AttrListTreeprocessor
from mkdocs.utils import yaml_load
from concurrent.futures import ThreadPoolExecutor

# import logging
# logging.basicConfig(level=logging.INFO)
# logging.getLogger("openai").setLevel(logging.DEBUG)

OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-6.2-sol")

ENABLE_CODE_SNIPPET_EXCLUSION = True
# gpt-4.5 needed this for better quality
ENABLE_SMALL_CHUNK_TRANSLATION = False

SEARCH_EXCLUSION = """---
search:
  exclude: true
---
"""


# Define the source and target directories
source_dir = "docs"
REPO_ROOT = Path(__file__).resolve().parents[2]
languages = {
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    # Add more languages here, e.g., "fr": "French"
}


# Keep the docs build and model check offline.
@lru_cache(maxsize=1)
def translation_client() -> OpenAI:
    return OpenAI()


# Define dictionaries for translation control
do_not_translate = [
    "OpenAI",
    "Agents SDK",
    "Hello World",
    "Model context protocol",
    "MCP",
    "structured outputs",
    "Chain-of-Thought",
    "Chat Completions",
    "Computer-Using Agent",
    "Code Interpreter",
    "Function Calling",
    "LLM",
    "Operator",
    "Playground",
    "Realtime API",
    "Sora",
    "Agents as tools",
    "Agents-as-tools",
    # Add more terms here
]

eng_to_non_eng_mapping = {
    "ja": {
        "agents": "エージェント",
        "agent orchestration": "エージェントオーケストレーション",
        "orchestrating multiple agents": "エージェントオーケストレーション",
        "computer use": "コンピュータ操作",
        "OAI hosted tools": "OpenAI がホストするツール",
        "well formed data": "適切な形式のデータ",
        "guardrail": "ガードレール",
        "handoffs": "ハンドオフ",
        "function tools": "関数ツール",
        "tracing": "トレーシング",
        "code examples": "コード例",
        "vector store": "ベクトルストア",
        "deep research": "ディープリサーチ",
        "category": "カテゴリー",
        "user": "ユーザー",
        "parameter": "パラメーター",
        "processor": "プロセッサー",
        "server": "サーバー",
        "web search": "Web 検索",
        "file search": "ファイル検索",
        "streaming": "ストリーミング",
        "system prompt": "システムプロンプト",
        "Python first": "Python ファースト",
        # Add more Japanese mappings here
    },
    "ko": {
        "agents": "에이전트",
        "agent orchestration": "에이전트 오케스트레이션",
        "computer use": "컴퓨터 사용",
        "OAI hosted tools": "OpenAI가 호스팅하는 도구",
        "well formed data": "적절한 형식의 데이터",
        "guardrail": "가드레일",
        "orchestrating multiple agents": "에이전트 오케스트레이션",
        "handoffs": "핸드오프",
        "function tools": "함수 도구",
        "tracing": "트레이싱",
        "code examples": "코드 예제",
        "vector store": "벡터 스토어",
        "deep research": "딥 리서치",
        "category": "카테고리",
        "user": "사용자",
        "parameter": "매개변수",
        "processor": "프로세서",
        "server": "서버",
        "web search": "웹 검색",
        "file search": "파일 검색",
        "streaming": "스트리밍",
        "system prompt": "시스템 프롬프트",
        "Python-first": "Python 우선",
        "interruption": "인터럽션",
        "runner": "러너",
        "TypeScript-first": "TypeScript 우선",
        "Human in the loop": "휴먼인더루프 (HITL)",
        "Hosted tool": "호스티드 도구",
        "Hosted MCP server tools": "호스티드 MCP 서버 도구",
        "Realtime Agents": "실시간 에이전트",
        "Build your first agent in minutes.": "단 몇 분 만에 첫 에이전트를 만들 수 있습니다",
        "Let's build": "시작하기",
    },
    "zh": {
        "agents": "智能体",
        "agent orchestration": "智能体编排",
        "orchestrating multiple agents": "智能体编排",
        "computer use": "计算机操作",
        "OAI hosted tools": "由OpenAI托管的工具",
        "well formed data": "格式良好的数据",
        "guardrail": "安全防护措施",
        "handoffs": "任务转移",
        "function tools": "函数工具",
        "tracing": "追踪",
        "code examples": "代码示例",
        "vector store": "向量存储",
        "deep research": "深度研究",
        "user": "用户",
        "parameter": "参数",
        "web search": "网络检索",
        "file search": "文件检索",
        "streaming": "流式传输",
        "system prompt": "系统提示词",
        "Python first": "Python 优先",
        # Add more mappings here
    },
    # Add more languages here
}
eng_to_non_eng_instructions = {
    "common": [
        "* The term 'examples' must be code examples when the page mentions the code examples in the repo, it can be translated as either 'code examples' or 'sample code'.",
        "* The term 'primitives' can be translated as basic components.",
        "* Prefer established technical usage in the target language. Do not invent an awkward localized alternative solely to avoid an English term when that English term is standard in developer documentation.",
        "* Preserve distinctions between SDK concepts. For example, a function tool is not a tool call, a processor is not a process, and a server is not automatically a service.",
        "* In Python packaging contexts, 'extras' means installable optional-dependency extras, not dependency groups. Keep 'extras' in English when a literal translation would be unfamiliar or ambiguous.",
        "* When the terms 'instructions' and 'tools' are mentioned as API parameter names, they must be kept as is.",
        "* The terms 'temperature', 'top_p', 'max_tokens', 'presence_penalty', 'frequency_penalty' as parameter names must be kept as is.",
        "* Keep the original structure like `* **The thing**: foo`; this needs to be translated as `* **(translation)**: (translation)`",
    ],
    "ja": [
        "* The term 'result' in the Runner guide context must be translated like 'execution results'",
        "* The term 'raw' in 'raw response events' must be kept as is",
        "* You must consistently use polite wording such as です/ます rather than である/なのだ.",
        # Add more Japanese mappings here
    ],
    "ko": [
        "* 공손하고 중립적인 문체(합니다/입니다체)를 일관되게 사용하세요.",
        "* 개발자 문서이므로 자연스러운 의역을 허용하되 정확성을 유지하세요.",
        "* 일반 설명에서 'hosted'는 '호스티드'로 일관되게 번역하세요. 예: hosted tools는 호스티드 도구, hosted MCP server는 호스티드 MCP 서버. 'OAI hosted tools'는 용어 목록에 따라 'OpenAI가 호스팅하는 도구'로 번역하세요.",
        "* 각 페이지의 일반 설명에서 'interruption'이 처음 나올 때만 '인터럽션(중단 처리)'으로 쓰고, 이후에는 '인터럽션'으로 쓰세요. 코드 식별자에는 설명을 덧붙이지 마세요.",
        "* 일반 설명에서 'runner'는 '러너'로, 명령 실행을 담당하는 'executor'는 '실행기'로 구분하세요. `Runner`, `executor` 같은 코드 식별자는 그대로 유지하세요.",
        "* 기술 문맥의 'raw'는 가공되지 않은 저수준 데이터라는 뜻입니다. 문맥에 따라 자연스럽게 번역하거나 영어 'raw'를 유지하되, 원문(source text)이라는 뜻으로 번역하지 마세요.",
        "* 'instructions', 'tools' 같은 API 매개변수와 temperature, top_p, max_tokens, presence_penalty, frequency_penalty 등은 영문 그대로 유지하세요.",
        "* 문장이 아닌 불릿 항목 끝에는 마침표를 찍지 마세요.",
    ],
    "zh": [
        "* The term 'examples' must be code examples when the page mentions the code examples in the repo, it can be translated as either 'code examples' or 'sample code'.",
        "* The term 'primitives' can be translated as basic components.",
        "* When the terms 'instructions' and 'tools' are mentioned as API parameter names, they must be kept as is.",
        "* The terms 'temperature', 'top_p', 'max_tokens', 'presence_penalty', 'frequency_penalty' as parameter names must be kept as is.",
        "* Keep the original structure like `* **The thing**: foo`; this needs to be translated as `* **(translation)**: (translation)`",
    ],
    # Add more languages here
}


def built_instructions(target_language: str, lang_code: str) -> str:
    do_not_translate_terms = "\n".join(do_not_translate)
    specific_terms = "\n".join(
        [f"* {k} -> {v}" for k, v in eng_to_non_eng_mapping.get(lang_code, {}).items()]
    )
    specific_instructions = "\n".join(
        eng_to_non_eng_instructions.get("common", [])
        + eng_to_non_eng_instructions.get(lang_code, [])
    )
    return f"""You are an expert technical translator.

Your task: translate the markdown passed as a user input from English into {target_language}.
The inputs are the official OpenAI Agents SDK framework documentation, and your translation outputs'll be used for serving the official {target_language} version of them. Thus, accuracy, clarity, and fidelity to the original are critical.

############################
##  OUTPUT REQUIREMENTS  ##
############################
You must return **only** the translated markdown. Do not include any commentary, metadata, or explanations. The original markdown structure must be strictly preserved.

#########################
##  GENERAL RULES      ##
#########################
- Be professional and polite.
- Keep the tone **natural** and concise.
- Do not omit any content. If a segment should stay in English, copy it verbatim.
- Do not change the markdown data structure, including the indentations.
- Section titles starting with # or ## must be a noun form rather than a sentence.
- Section titles must be translated except for the Do-Not-Translate list.
- Keep all placeholders such as `CODE_BLOCK_*`, `INLINE_CODE_*`, `LINK_DEST_*`, and `CODE_LINE_PREFIX` unchanged.
- Convert asset paths: `./assets/…` → `../assets/…`.  
  *Example:* `![img](./assets/pic.png)` → `![img](../assets/pic.png)`
- Treat the **Do‑Not‑Translate list** and **Term‑Specific list** as case‑insensitive; preserve the original casing you see.
- Skip translation for:
  - Inline code surrounded by single back‑ticks ( `like_this` ).
  - Fenced code blocks delimited by ``` or ~~~, including all comments inside them.
  - Link URLs inside `[label](URL)` – translate the label, never the URL.

#########################
##  HARD CONSTRAINTS   ##
#########################
- Never insert spaces immediately inside emphasis markers. Use `**bold**`, not `** bold **`.
- Preserve every source inline-code span exactly once. Do not add, remove, duplicate, split, merge, or translate inline-code spans. Keep each span with the text it describes, but move it when target-language grammar requires a different word order.
- Do not add links. Keep reference links in `[label][reference]` form. Always keep the space between a reference link and a parenthetical, including before a translated default value. Write `[label][reference] (default value)`, never `[label][reference](default value)`.
- Preserve the number of emphasis markers from the source: if the source uses `**` or `__`, keep the same pair count.
- Ensure one space after heading markers: `##Heading` -> `## Heading`.
- Ensure one space after list markers: `-Item` -> `- Item`, `*Item` -> `* Item` (does not apply to `**`).
- Trim spaces inside link/image labels: `[ Label ](url)` -> `[Label](url)`.

###########################
##  GOOD / BAD EXAMPLES  ##
###########################
- Good: This is **bold** text.
- Bad:  This is ** bold ** text.
- Good: ## Heading
- Bad:  ##Heading
- Good: - Item
- Bad:  -Item
- Good: [Label](https://example.com)
- Bad:  [ Label ](https://example.com)

#########################
##  LANGUAGE‑SPECIFIC  ##
#########################
*(applies only when {target_language} = Japanese)*  
- Insert a half‑width space before and after all alphanumeric terms.  
- Add a half‑width space just outside markdown emphasis markers: ` **太字** ` (good) vs `** 太字 **` (bad).
*(applies only when {target_language} = Korean)*  
- Do not alter spaces around code/identifiers; keep them as in the original.  
- Do not add stray spaces around markdown emphasis: `**굵게**` (good) vs `** 굵게 **` (bad).

#########################
##  DO NOT TRANSLATE   ##
#########################
When replacing the following terms, do not have extra spaces before/after them:
{do_not_translate_terms}

#########################
##  TERM‑SPECIFIC      ##
#########################
Translate these terms exactly as provided (no extra spaces):  
{specific_terms}

#########################
##  EXTRA GUIDELINES   ##
#########################
{specific_instructions}
- When translating Markdown tables, preserve the exact table structure, including all delimiters (|), header separators (---), and row/column counts. Only translate the cell contents. Do not add, remove, or reorder columns or rows.

#########################
##  IF UNSURE          ##
#########################
If you are uncertain about a term, leave the original English term in parentheses after your translation.

#########################
##  WORKFLOW           ##
#########################

Follow the following workflow to translate the given markdown text data:

1. Read the input markdown text given by the user.
2. Translate the markdown file into {target_language}, carefully following the requirements above.
3. Perform a self-review to check for the following common issues:
   - Naturalness, accuracy, and consistency throughout the text.
   - Spacing inside markdown syntax such as `*` or `_`; `**bold**` is correct whereas `** bold **` is not.
   - Unwanted spaces inside link or image labels, such as `[ Label ](url)`.
   - Headings or list markers missing a space after their marker.
4. If improvements are necessary, refine the content without changing the original meaning.
5. Continue improving the translation until you are fully satisfied with the result.
6. Once the final output is ready, return **only** the translated markdown text. No extra commentary.
"""


FENCE_OPENING_PATTERN = re.compile(r"^[ \t]*(?P<marker>`{3,}|~{3,})(?P<info>.*)$")


def opening_fence(line: str) -> tuple[str, int] | None:
    match = FENCE_OPENING_PATTERN.match(line)
    if match is None:
        return None
    marker = match.group("marker")
    if marker[0] == "`" and "`" in match.group("info"):
        return None
    return marker[0], len(marker)


def is_closing_fence(line: str, marker: str, minimum_length: int) -> bool:
    return re.fullmatch(rf"[ \t]*{re.escape(marker)}{{{minimum_length},}}[ \t]*", line) is not None


def fenced_code_ranges(markdown: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    open_fence: tuple[str, int] | None = None
    block_start = 0
    offset = 0
    for line_with_ending in markdown.splitlines(keepends=True):
        line = line_with_ending.rstrip("\r\n")
        line_end = offset + len(line)
        if open_fence is None:
            opening = opening_fence(line)
            if opening is not None:
                open_fence = opening
                block_start = offset
        elif is_closing_fence(line, *open_fence):
            ranges.append((block_start, line_end))
            open_fence = None
        offset += len(line_with_ending)
    if open_fence is not None:
        raise ValueError("Unclosed fenced code block")
    return ranges


def fenced_code_blocks(markdown: str) -> list[str]:
    return [markdown[start:end] for start, end in fenced_code_ranges(markdown)]


def remove_fenced_code_blocks(markdown: str) -> str:
    parts: list[str] = []
    cursor = 0
    for start, end in fenced_code_ranges(markdown):
        parts.append(markdown[cursor:start])
        cursor = end
    parts.append(markdown[cursor:])
    return "".join(parts)


# The parser's own grammars, so nothing here has to agree with them by hand.
ATX_HEADING_RE = HashHeaderProcessor.RE
ATTR_LIST_RE = AttrListTreeprocessor.HEADER_RE
# The only attribute list this script writes, and therefore the only one it rewrites.
OWN_ID_ATTR_RE = re.compile(r"^#[A-Za-z0-9_-]+$")


def mkdocs_markdown() -> Markdown:
    """Build the Markdown parser the same way mkdocs does from mkdocs.yml.

    Heading ids have to come from the same parse that renders the site, so the
    extension list is read from the config rather than kept in a second place.
    """
    with open(REPO_ROOT / "mkdocs.yml", encoding="utf-8") as f:
        config = yaml_load(f)
    # mkdocs puts these in front of the configured extensions.
    extensions: list[str] = ["toc", "tables", "fenced_code"]
    extension_configs: dict[str, dict[str, Any]] = {}
    for item in config.get("markdown_extensions", []):
        if isinstance(item, dict):
            for name, options in item.items():
                extensions.append(name)
                extension_configs[name] = options or {}
        else:
            extensions.append(item)
    return Markdown(extensions=extensions, extension_configs=extension_configs)


def heading_ids(source_markdown: str) -> list[tuple[int, str]]:
    """Return (level, id) for every heading in document order, as the toc extension assigns them."""
    parser = mkdocs_markdown()
    parser.convert(source_markdown)
    ids: list[tuple[int, str]] = []

    def walk(tokens: list[dict[str, Any]]) -> None:
        for token in tokens:
            ids.append((token["level"], token["id"]))
            walk(token.get("children", []))

    walk(parser.toc_tokens)
    return ids


def headings_outside_code(markdown_text: str) -> list[tuple[int, int, str]]:
    """Return (line index, level, text) for every ATX heading outside fenced code."""
    headings: list[tuple[int, int, str]] = []
    open_fence: tuple[str, int] | None = None
    for index, line in enumerate(markdown_text.splitlines()):
        if open_fence is None:
            opening = opening_fence(line)
            if opening is not None:
                open_fence = opening
                continue
            match = ATX_HEADING_RE.match(line)
            if match is not None:
                headings.append((index, len(match.group("level")), match.group("header").strip()))
        elif is_closing_fence(line, *open_fence):
            open_fence = None
    return headings


def preserve_heading_anchors(
    source_markdown: str, translated_markdown: str, *, name: str = "translation"
) -> str:
    """Give each translated heading the id mkdocs derives from the English heading.

    mkdocs builds a heading id from the rendered heading text, so a translated heading
    gets a different id and every `#...` link written against the English page stops
    resolving. With `attr_list` enabled a heading can carry an explicit `{#id}`, which
    the toc extension uses instead of slugifying the text.

    The contract is the shape the docs use: one ATX heading per English heading, with
    no attribute list other than the `{#id}` written here. A page outside it is
    reported and returned unchanged. Before the result is returned it is parsed again
    and has to render exactly the English ids, so a written page is a correct page.
    """
    source_headings = heading_ids(source_markdown)
    translated_headings = headings_outside_code(translated_markdown)
    source_levels = [level for level, _ in source_headings]
    translated_levels = [level for _, level, _ in translated_headings]
    if source_levels != translated_levels:
        print(f"Skipping heading anchors for {name}: headings do not line up with the source.")
        return translated_markdown

    lines = translated_markdown.splitlines(keepends=True)
    for (level, heading_id), (index, _, text) in zip(source_headings, translated_headings):
        # Leave the H1 alone: mkdocs reads the page title from it.
        if level == 1:
            continue
        attrs = ATTR_LIST_RE.search(text)
        if attrs is not None:
            if OWN_ID_ATTR_RE.match(attrs.group(1).strip()) is None:
                print(
                    f"Skipping heading anchors for {name}: heading carries an attribute list "
                    f"this script does not manage: {text!r}"
                )
                return translated_markdown
            text = text[: attrs.start()]
        line = lines[index]
        ending = line[len(line.rstrip("\r\n")) :]
        hashes = "#" * level
        lines[index] = f"{hashes} {text} {{#{heading_id}}}{ending}"
    rewritten = "".join(lines)

    # The H1 keeps its translated id; everything else has to come out as the English id.
    def without_h1_ids(headings: list[tuple[int, str]]) -> list[tuple[int, str | None]]:
        return [(level, heading_id if level > 1 else None) for level, heading_id in headings]

    if without_h1_ids(heading_ids(rewritten)) != without_h1_ids(source_headings):
        print(f"Skipping heading anchors for {name}: the rewritten page does not render the ids.")
        return translated_markdown
    return rewritten


def protect_fenced_code(markdown: str, *, namespace: str) -> tuple[str, list[str]]:
    parts: list[str] = []
    code_blocks: list[str] = []
    cursor = 0
    for index, (start, end) in enumerate(fenced_code_ranges(markdown)):
        parts.append(markdown[cursor:start])
        parts.append(code_block_placeholder(namespace, index))
        code_blocks.append(markdown[start:end])
        cursor = end
    parts.append(markdown[cursor:])
    return "".join(parts), code_blocks


def backtick_run_end(markdown: str, start: int) -> int:
    end = start + 1
    while end < len(markdown) and markdown[end] == "`":
        end += 1
    return end


def inline_code_ranges(markdown: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    cursor = 0
    while cursor < len(markdown):
        opener_start = markdown.find("`", cursor)
        if opener_start < 0:
            break
        opener_end = backtick_run_end(markdown, opener_start)
        delimiter_length = opener_end - opener_start
        search_from = opener_end
        matching_closer_end: int | None = None
        while search_from < len(markdown):
            closer_start = markdown.find("`", search_from)
            if closer_start < 0:
                break
            closer_end = backtick_run_end(markdown, closer_start)
            if closer_end - closer_start == delimiter_length:
                matching_closer_end = closer_end
                break
            search_from = closer_end
        if matching_closer_end is None:
            cursor = opener_end
        else:
            ranges.append((opener_start, matching_closer_end))
            cursor = matching_closer_end
    return ranges


def inline_code_spans(markdown: str) -> list[str]:
    without_fences = remove_fenced_code_blocks(markdown)
    return [without_fences[start:end] for start, end in inline_code_ranges(without_fences)]


def inline_code_spans_match(source: str, translated: str) -> bool:
    try:
        return Counter(inline_code_spans(source)) == Counter(inline_code_spans(translated))
    except ValueError:
        return False


def fenced_code_blocks_match(source: str, translated: str) -> bool:
    try:
        return fenced_code_blocks(source) == fenced_code_blocks(translated)
    except ValueError:
        return False


def placeholder_namespace(markdown: str) -> str:
    namespace_index = 0
    while True:
        namespace = f"T{namespace_index}_"
        if not any(
            f"{prefix}_{namespace}" in markdown
            for prefix in ("CODE_BLOCK", "INLINE_CODE", "LINK_DEST")
        ):
            return namespace
        namespace_index += 1


def code_block_placeholder(namespace: str, index: int) -> str:
    return f"CODE_BLOCK_{namespace}{index:03}"


def inline_code_placeholder(namespace: str, index: int) -> str:
    return f"`INLINE_CODE_{namespace}{index:04}`"


def restore_placeholders(markdown: str, replacements: dict[str, str]) -> str:
    if not replacements:
        return markdown
    placeholders = sorted(replacements, key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(value) for value in placeholders))
    return pattern.sub(lambda match: replacements[match.group(0)], markdown)


def placeholder_error(markdown: str, placeholders: Iterable[str]) -> str | None:
    for placeholder in placeholders:
        count = markdown.count(placeholder)
        if count != 1:
            return f"expected {placeholder} exactly once, found {count}"
    return None


def protect_inline_code(
    markdown: str, *, namespace: str = "", start_index: int = 0
) -> tuple[str, list[str]]:
    parts: list[str] = []
    inline_codes: list[str] = []
    cursor = 0
    for start, end in inline_code_ranges(markdown):
        parts.append(markdown[cursor:start])
        parts.append(inline_code_placeholder(namespace, start_index + len(inline_codes)))
        inline_codes.append(markdown[start:end])
        cursor = end
    parts.append(markdown[cursor:])
    return "".join(parts), inline_codes


def restore_inline_code(markdown: str, inline_codes: list[str], *, namespace: str = "") -> str:
    replacements = {
        inline_code_placeholder(namespace, idx): inline_code
        for idx, inline_code in enumerate(inline_codes)
    }
    return restore_placeholders(markdown, replacements)


def restore_code_blocks(markdown: str, code_blocks: list[str], *, namespace: str) -> str:
    replacements = {
        code_block_placeholder(namespace, idx): code_block
        for idx, code_block in enumerate(code_blocks)
    }
    return restore_placeholders(markdown, replacements)


# Match inline links after masking code. Images keep their separate asset path conversion.
INLINE_LINK = re.compile(
    r"(?<!!)\[(?P<label>[^\[\]]*)\]\((?P<destination>(?:[^()\n]|\([^()\n]*\))*)\)"
)


def link_destination_error(markdown: str, expected: dict[str, str]) -> str | None:
    # Report only source-generated identifiers and positions, never a translated URL or label.
    destinations = {m["destination"]: m.start() for m in INLINE_LINK.finditer(markdown)}
    for placeholder in expected:
        if placeholder not in destinations:
            return f"expected {placeholder} as a whole link destination"
    for destination, offset in destinations.items():
        if destination not in expected:
            line = markdown.count("\n", 0, offset) + 1
            reason = f"unexpected link destination on translated line {line}"
            if offset and markdown[offset - 1] == "]":
                reason += ". Keep a space between [label][reference] and (details)"
            return reason
    return placeholder_error(markdown, expected)


def translate_chunk(chunk: str, instructions: str) -> str:
    openai_client = translation_client()
    if OPENAI_MODEL.startswith(("gpt-5", "gpt-6")):
        response = openai_client.responses.create(
            model=OPENAI_MODEL,
            instructions=instructions,
            input=chunk,
            reasoning={"effort": "medium" if OPENAI_MODEL.startswith("gpt-6") else "high"},
            text={"verbosity": "medium"},
        )
    elif OPENAI_MODEL.startswith("o"):
        response = openai_client.responses.create(
            model=OPENAI_MODEL,
            instructions=instructions,
            input=chunk,
        )
    else:
        response = openai_client.responses.create(
            model=OPENAI_MODEL,
            instructions=instructions,
            input=chunk,
            temperature=0.0,
        )
    return response.output_text


# Function to translate and save files
def translate_file(file_path: str, target_path: str, lang_code: str) -> None:
    print(f"Translating {file_path} into a different language: {lang_code}")
    with open(file_path, encoding="utf-8") as f:
        content = f.read()
    namespace = placeholder_namespace(content)

    if ENABLE_CODE_SNIPPET_EXCLUSION is True:
        protected_content, code_blocks = protect_fenced_code(content, namespace=namespace)
    else:
        protected_content = content
        code_blocks = []

    # Split content into lines
    lines: list[str] = protected_content.splitlines()
    chunks: list[str] = []
    current_chunk: list[str] = []

    # Split content into chunks of up to 120 lines, ensuring splits occur before section titles
    for line in lines:
        if (
            ENABLE_SMALL_CHUNK_TRANSLATION is True
            and len(current_chunk) >= 120  # required for gpt-4.5
            and line.startswith("#")
        ):
            chunks.append("\n".join(current_chunk))
            current_chunk = []
        current_chunk.append(line)
    if current_chunk:
        chunks.append("\n".join(current_chunk))

    link_destinations: dict[str, str] = {}

    def protect_link(match: re.Match[str]) -> str:
        placeholder = f"LINK_DEST_{namespace}{len(link_destinations):04}"
        link_destinations[placeholder] = match["destination"]
        return f"[{match['label']}]({placeholder})"

    inline_codes: list[str] = []
    protected_chunks: list[str] = []
    for chunk in chunks:
        protected_chunk, chunk_inline_codes = protect_inline_code(
            chunk, namespace=namespace, start_index=len(inline_codes)
        )
        protected_chunks.append(INLINE_LINK.sub(protect_link, protected_chunk))
        inline_codes.extend(chunk_inline_codes)
    chunks = protected_chunks

    placeholders = [
        *(code_block_placeholder(namespace, idx) for idx in range(len(code_blocks))),
        *(inline_code_placeholder(namespace, idx) for idx in range(len(inline_codes))),
    ]
    instructions = built_instructions(languages[lang_code], lang_code)
    failures: list[str] = []
    for _attempt in range(3):
        prompt = instructions
        # A page-level error can refer to a placeholder absent from an individual chunk.
        if failures and len(chunks) == 1:
            prompt += f"\nCorrect this error from the previous translation: {failures[-1]}.\n"
        translated_text = "\n".join(translate_chunk(chunk, prompt) for chunk in chunks)
        error = link_destination_error(translated_text, link_destinations)
        if error:
            failures.append(error)
            continue
        translated_text = restore_placeholders(translated_text, link_destinations)
        error = placeholder_error(translated_text, placeholders)
        if error:
            failures.append(error)
            continue
        translated_text = restore_inline_code(translated_text, inline_codes, namespace=namespace)
        translated_text = restore_code_blocks(translated_text, code_blocks, namespace=namespace)
        if not fenced_code_blocks_match(content, translated_text):
            failures.append("restored fenced code blocks changed or moved out of order")
        elif not inline_code_spans_match(content, translated_text):
            failures.append("restored inline code spans changed")
        else:
            break
    else:
        details = ", ".join(f"attempt {i}: {reason}" for i, reason in enumerate(failures, 1))
        raise ValueError(
            f"Protected Markdown changed after 3 translation attempts for {file_path} to {lang_code} ({details})"
        )

    translated_text = preserve_heading_anchors(content, translated_text, name=target_path)
    # FIXME: enable mkdocs search plugin to seamlessly work with i18n plugin
    translated_text = SEARCH_EXCLUSION + translated_text
    # Save the combined translated content
    with open(target_path, "w", encoding="utf-8") as f:
        f.write(translated_text)


def git_last_commit_timestamp(path: str) -> int:
    try:
        relative_path = os.path.relpath(path, REPO_ROOT)
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "-1", "--format=%ct", "--", relative_path],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            return 0
        output = result.stdout.strip()
        if not output:
            return 0
        return int(output)
    except Exception:
        return 0


# Match literal model IDs, including snapshots and provider-prefixed names.
MODEL_ID = re.compile(
    r"(?<![A-Za-z0-9_#-])(?:gpt-[a-z0-9]+|o[134]|computer-use-preview|whisper-1|tts-1|dall-e-[23])"
    r"(?:[.-][a-z0-9]+)*(?![A-Za-z0-9_-])"
)


def model_references(markdown: str) -> Counter[str]:
    return Counter(MODEL_ID.findall(markdown))


# Keep the offline check bounded without limiting the pages that can be published.
MODEL_CHECK_MAX_BYTES = 1024 * 1024


def _warning_path(path: Path) -> str:
    return str(path).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _reject_links(path: Path) -> None:
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise SystemExit(f"Unsafe documentation path {str(part)!r}: unexpected symlink.")


def _checked_model_references(path: Path) -> Counter[str] | None:
    _reject_links(path)
    if not path.exists():
        return None
    if not path.is_file():
        raise SystemExit(f"Unsafe documentation path {str(path)!r}: expected a regular file.")
    with path.open("rb") as page:
        data = page.read(MODEL_CHECK_MAX_BYTES + 1)
    if len(data) > MODEL_CHECK_MAX_BYTES:
        print(f"::warning::Skipping model check for {_warning_path(path)}. Page exceeds 1 MiB.")
        return None
    return model_references(data.decode("utf-8"))


def check_models() -> None:
    """Warn on drift in existing translations without delaying English publication."""
    root = Path(source_dir)
    _reject_links(root)
    for source in sorted(root.rglob("*.md")):
        relative = source.relative_to(root)
        if relative.parts[0] in languages or "ref" in relative.parts:
            continue
        expected = _checked_model_references(source)
        for lang in languages:
            target = root / lang / relative
            actual = _checked_model_references(target)
            if expected is not None and actual is not None and expected != actual:
                print(
                    f"::warning::Model drift in {_warning_path(target)}. "
                    f"Missing {dict(expected - actual)}, extra {dict(actual - expected)}."
                )


def translate_single_source_file(
    file_path: str, *, check_translation_outdated: bool = True
) -> None:
    relative_path = os.path.relpath(file_path, source_dir)
    if "ref/" in relative_path.replace("\\", "/") or not file_path.endswith(".md"):
        return

    timestamp = git_last_commit_timestamp(file_path) if check_translation_outdated else 0
    content = Path(file_path).read_text(encoding="utf-8")
    for lang_code in languages:
        target_path = os.path.join(source_dir, lang_code, relative_path)
        if (
            timestamp
            and os.path.isfile(target_path)
            and git_last_commit_timestamp(target_path) >= timestamp
        ):
            with open(target_path, encoding="utf-8", newline="") as f:
                translated = f.read()
            if model_references(content) == model_references(translated):
                updated = preserve_heading_anchors(content, translated, name=target_path)
                if updated != translated:
                    print(f"Refreshing heading anchors in {target_path}")
                    with open(target_path, "w", encoding="utf-8", newline="") as f:
                        f.write(updated)
                continue

        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        translate_file(file_path, target_path, lang_code)


def normalize_source_file_arg(file_arg: str) -> str:
    if file_arg.startswith(f"{source_dir}/"):
        return file_arg[len(source_dir) + 1 :]
    if os.path.isabs(file_arg):
        return os.path.relpath(file_arg, source_dir)
    return file_arg


def translate_source_files(
    file_paths: list[str], *, check_translation_outdated: bool = True
) -> None:
    unique_paths = list(dict.fromkeys(file_paths))
    if not unique_paths:
        return
    concurrency = min(6, len(unique_paths))
    if concurrency <= 1:
        translate_single_source_file(
            unique_paths[0], check_translation_outdated=check_translation_outdated
        )
        return
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(
                translate_single_source_file,
                path,
                check_translation_outdated=check_translation_outdated,
            )
            for path in unique_paths
        ]
        for future in futures:
            future.result()


def main():
    parser = argparse.ArgumentParser(description="Translate documentation files")
    parser.add_argument(
        "--file",
        action="append",
        type=str,
        help="Specific file to translate (relative to docs directory).",
    )
    parser.add_argument(
        "--file-list",
        type=str,
        help="Path to a newline-delimited file list to translate.",
    )
    parser.add_argument(
        "--mode",
        choices=["only-changes", "full", "check-models"],
        default="only-changes",
        help="Refresh stale locales, translate in full, or check all existing model references offline.",
    )
    args = parser.parse_args()

    if args.mode == "check-models":
        check_models()
        return

    check_translation_outdated = args.mode == "only-changes"

    if args.file or args.file_list:
        file_args: list[str] = []
        if args.file:
            file_args.extend(args.file)
        if args.file_list:
            with open(args.file_list, encoding="utf-8") as f:
                file_args.extend([line.strip() for line in f.read().splitlines() if line.strip()])
        file_paths: list[str] = []
        for file_arg in file_args:
            relative_file = normalize_source_file_arg(file_arg)
            file_path = os.path.join(source_dir, relative_file)
            if os.path.exists(file_path):
                file_paths.append(file_path)
            else:
                print(f"Warning: File {file_path} does not exist; skipping.")
        if not file_paths:
            print("Error: No valid files found to translate")
            sys.exit(1)
        translate_source_files(file_paths, check_translation_outdated=check_translation_outdated)
        print("Translation completed for requested file(s)")
    else:
        # Traverse the source directory (original behavior)
        for root, _, file_names in os.walk(source_dir):
            # Skip the target directories
            if any(lang in root for lang in languages):
                continue
            # Increasing this will make the translation faster; you can decide considering the model's capacity
            concurrency = 6
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = []
                for file_name in file_names:
                    filepath = os.path.join(root, file_name)
                    futures.append(
                        executor.submit(
                            translate_single_source_file,
                            filepath,
                            check_translation_outdated=check_translation_outdated,
                        )
                    )
                    if len(futures) >= concurrency:
                        for future in futures:
                            future.result()
                        futures.clear()
                for future in futures:
                    future.result()

        print("Translation completed.")


if __name__ == "__main__":
    # translate_single_source_file("docs/index.md")
    main()
