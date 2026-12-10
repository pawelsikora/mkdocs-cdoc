"""
Source code parser for C/C++ doc comments.

Handles two parsing backends:
  - libclang (accurate types, signatures, member info)
  - regex fallback (works without clang installed, less precise)

Also includes the IGT GPU Tools test metadata parser, reST-to-Markdown
conversion, and gtk-doc markup translation.
"""

from __future__ import annotations

import os
import re
import textwrap
from dataclasses import dataclass, field
from enum import Enum, auto

try:
    from clang.cindex import (
        CursorKind,
        Index,
        TranslationUnit,
        TranslationUnitLoadError,
    )

    CLANG_AVAILABLE = True
except ImportError:
    CLANG_AVAILABLE = False


class SymbolKind(Enum):
    """Supported kinds of C/C++ symbols and IGT documentation entries."""
    FUNCTION = auto()
    VARIABLE = auto()
    TYPEDEF = auto()
    MACRO = auto()
    MACRO_FUNCTION = auto()
    STRUCT = auto()
    UNION = auto()
    ENUM = auto()
    ENUM_CONSTANT = auto()
    CLASS = auto()
    FIELD = auto()
    GENERIC = auto()
    TEST = auto()
    SUBTEST = auto()
    FILE = auto()


@dataclass
class DocComment:
    """A documented symbol with declaration details and optional child symbols."""
    name: str
    kind: SymbolKind
    comment: str
    signature: str = ""
    filename: str = ""
    line: int = 0
    members: list[DocComment] = field(default_factory=list)
    return_type: str = ""
    params: list[tuple[str, str]] = field(default_factory=list)


_COMMENT_LINE_RE = re.compile(r"^\s*///\s?", re.MULTILINE)


_COMMENT_DECORATIONS = {"", "*/", "**/", "/**", "*", "/", "="}


def _is_comment_decoration(line: str) -> bool:
    """Recognize empty lines and comment border decorations."""
    stripped = line.strip()
    return stripped in _COMMENT_DECORATIONS or (
        stripped.startswith("==") and set(stripped) <= {"="}
    )


def _clean_block_comment(raw):
    text = raw
    if text.startswith("/**"):
        text = text[3:]
    elif text.startswith("/*"):
        text = text[2:]
    if text.endswith("*/"):
        text = text[:-2]

    lines = text.split("\n")
    cleaned = []
    for line in lines:
        stripped_line = line.lstrip()
        if stripped_line.startswith("* "):
            cleaned.append(stripped_line[2:])
        elif stripped_line.startswith("*"):
            cleaned.append(stripped_line[1:])
        else:
            cleaned.append(line)

    # Remove decorative lines at both boundaries, but keep interior content.
    while cleaned and _is_comment_decoration(cleaned[-1]):
        cleaned.pop()
    while cleaned and _is_comment_decoration(cleaned[0]):
        cleaned.pop(0)

    # Drop interior lines that are just leftover comment decorations
    cleaned = [cleaned_line for cleaned_line in cleaned if cleaned_line.strip() not in ("/**", "**/")]

    return textwrap.dedent("\n".join(cleaned)).strip()


def clean_comment(raw):
    """Remove C/C++ comment delimiters and normalize indentation."""
    if raw.lstrip().startswith("///"):
        return _COMMENT_LINE_RE.sub("", raw).strip()
    return _clean_block_comment(raw)


# ── gtk-doc → reST conversion ──

_GTKDOC_FUNC_RE = re.compile(r"(?<![`\\#@%\w])(\w+)\(\)(?!`)")
_GTKDOC_TYPE_RE = re.compile(r"(?<!\\)#(\w+)\.(\w+)|(?<!\\)#(\w+)")
_GTKDOC_CONST_RE = re.compile(r"%(\w+)")
_GTKDOC_PARAM_TEXT_RE = re.compile(r"@(\w+)")
_GTKDOC_PARAM_DOC_RE = re.compile(r"^@(\w+):\s*(.+)$", re.MULTILINE)
_GTKDOC_RETURNS_RE = re.compile(r"^(?:Returns?|Return value):\s*(.+)$", re.MULTILINE)
_GTKDOC_SINCE_RE = re.compile(r"^Since:\s*(.+)$", re.MULTILINE)
_GTKDOC_DEPRECATED_RE = re.compile(r"^Deprecated:\s*(.+)$", re.MULTILINE)
_GTKDOC_CODEBLOCK_RE = re.compile(
    r'\|\[(?:\s*<!--\s*language="(\w+)"\s*-->)?\s*\n?(.*?)\]\|', re.DOTALL
)
_GTKDOC_LITERAL_RE = re.compile(r"<literal>(.+?)</literal>")
_GTKDOC_EMPHASIS_RE = re.compile(r"<emphasis>(.+?)</emphasis>")


def gtkdoc_to_rst(text):
    """Translate gtk-doc markup while preserving examples and fenced code."""
    protected = {}
    counter = [0]

    def _protect(m):
        key = f"\x00PROT{counter[0]}\x00"
        protected[key] = m.group(0)
        counter[0] += 1
        return key

    # 1. Protect Example:, HowTo:, Notes/Note sections (including any |[...]| blocks)
    #    before any gtk-doc conversion runs
    _example_section_re = re.compile(
        r"(^(?:Example(?:s| usage)?|HowTo|How\s*To|Notes?):?\s*$)"
        r"(.*?)"
        r"(?=^(?:@\w+\s*:|Returns?:|Since:|Deprecated:"
        r"|Example(?:s| usage)?:|HowTo:|How\s*To:|Notes?:)|\Z)",
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )

    def _protect_example(m):
        header = m.group(1)
        body = m.group(2)
        # Convert |[...]| inside the example body to fenced blocks
        body = _GTKDOC_CODEBLOCK_RE.sub(_replace_codeblock, body)
        key = f"\x00PROT{counter[0]}\x00"
        protected[key] = header + body
        counter[0] += 1
        return key

    text = _example_section_re.sub(_protect_example, text)

    # 2. Convert remaining |[...]| blocks to fenced code blocks
    text = _GTKDOC_CODEBLOCK_RE.sub(_replace_codeblock, text)

    # 3. Protect remaining fenced code blocks
    _fence_re = re.compile(r"```\w*\n.*?```", re.DOTALL)
    text = _fence_re.sub(_protect, text)

    # 4. Run all gtk-doc conversions on unprotected text
    text = _GTKDOC_LITERAL_RE.sub(r"``\1``", text)
    text = _GTKDOC_EMPHASIS_RE.sub(r"*\1*", text)

    text = _GTKDOC_PARAM_DOC_RE.sub(r":param \1: \2", text)
    text = _GTKDOC_RETURNS_RE.sub(r":returns: \1", text)
    text = _GTKDOC_SINCE_RE.sub(r"Since: \1", text)
    text = _GTKDOC_DEPRECATED_RE.sub(r"Deprecated: \1", text)

    text = _GTKDOC_TYPE_RE.sub(_replace_type_ref, text)
    text = _GTKDOC_CONST_RE.sub(r":const:`\1`", text)
    text = _GTKDOC_FUNC_RE.sub(r":func:`\1`", text)
    text = _GTKDOC_PARAM_TEXT_RE.sub(r"``\1``", text)

    # 5. Restore all protected blocks
    for key, protected_text in protected.items():
        text = text.replace(key, protected_text)

    return text


def _replace_codeblock(m):
    language = m.group(1) or "c"
    code = m.group(2).rstrip()
    return f"\n```{language.lower()}\n{code}\n```\n"


def _replace_type_ref(m):
    if m.group(1) and m.group(2):
        return f":member:`{m.group(1)}.{m.group(2)}`"
    return f":type:`{m.group(3)}`"


# ── reST → Markdown conversion ──

_RST_PARAM_RE = re.compile(r":param\s+(\w+):\s*(.+)")
_RST_TYPE_RE = re.compile(r":type\s+(\w+):\s*(.+)")
_RST_RETURN_RE = re.compile(r":returns?:\s*(.+)")
_RST_RTYPE_RE = re.compile(r":rtype:\s*(.+)")
_RST_REF_RE = re.compile(
    r":(?:c(?:pp)?:)?(?:func|macro|type|const|var|struct|union|enum|member|data|class):`([^`]+)`"
)
_RST_LITERAL_RE = re.compile(r"``([^`]+)``")
_NAME_COLON_RE = re.compile(r"^\w[\w_]*\s*:\s*$")


_EXAMPLE_HEADER_RE = re.compile(
    r"^(?:example|examples|example usage|usage example|sample|sample usage)s?\s*:?\s*$",
    re.IGNORECASE,
)
_EXAMPLE_INLINE_RE = re.compile(
    r"(?:Example|EXAMPLE|Examples|EXAMPLES|Sample|SAMPLE)s?\s*:\s*$", re.IGNORECASE
)
_HOWTO_RE = re.compile(r"^(?:howto|how\s*to)\s*:\s*$", re.IGNORECASE)
_HOWTO_INLINE_RE = re.compile(r"(?:HowTo|HOWTO|How\s*To|how\s*to)\s*:\s*$", re.IGNORECASE)
_NOTES_RE = re.compile(r"^(?:notes?)\s*:\s*$", re.IGNORECASE)
_NOTES_INLINE_RE = re.compile(r"(?:Notes?|NOTES?)\s*:\s*$", re.IGNORECASE)


def _detect_code_lang(lines):
    """Detect language from code content. $ suggests bash."""
    for line in lines:
        stripped_line = line.strip()
        if stripped_line.startswith("$") or stripped_line.startswith("# $"):
            return "bash"
    return "c"


def _infer_return_description(returns, doc):
    """Use the declared return type only when documentation omits it."""
    # Build return info from signature if not in doc comment
    # Skip for macros (#define) — they don't have a meaningful return type
    if (
        not returns
        and doc
        and doc.return_type
        and doc.kind not in (SymbolKind.MACRO, SymbolKind.MACRO_FUNCTION)
    ):
        return_type = doc.return_type.strip()
        if return_type and return_type != "void":
            if "*" in return_type:
                # "char *" -> "Pointer to char"
                base = return_type.replace("*", "").strip()
                stars = return_type.count("*")
                ptr = "Pointer to pointer to" if stars > 1 else "Pointer to"
                returns = f"{ptr} `{base}`" if base else f"{ptr} void"
            else:
                returns = f"`{return_type}`"

    return returns


def _append_parameter_table(result_lines, params, param_types, returns):
    """Append parameter and return information to the Markdown body."""
    # Build parameter table with Type column
    if params:
        has_types = any(parameter_name in param_types for parameter_name in params)
        result_lines += ["", "**Parameters:**", ""]
        if has_types:
            result_lines.append("| Name | Type | Description |")
            result_lines.append("|------|------|-------------|")
        else:
            result_lines.append("| Name | Description |")
            result_lines.append("|------|-------------|")
        for parameter_name, parameter_description in params.items():
            parameter_type = param_types.get(parameter_name, "")
            if parameter_type:
                type_display = f"`{parameter_type}`"
                result_lines.append(f"| `{parameter_name}` | {type_display} | {parameter_description} |")
            else:
                if has_types:
                    result_lines.append(f"| `{parameter_name}` | | {parameter_description} |")
                else:
                    result_lines.append(f"| `{parameter_name}` | {parameter_description} |")

    if returns:
        result_lines += ["", f"**Returns:** {returns}"]


def _insert_example_blocks(result_lines, example_blocks):
    """Insert examples at their original paragraph positions."""
    # Insert example blocks at their associated paragraph positions
    # Process in reverse order so insertions don't shift later indices
    for label, example_lines, paragraph_index in reversed(example_blocks):
        # Strip leading/trailing blank lines
        while example_lines and not example_lines[0].strip():
            example_lines.pop(0)
        while example_lines and not example_lines[-1].strip():
            example_lines.pop()
        if not example_lines:
            continue
        has_fence = any(example_line.strip().startswith("```") for example_line in example_lines)
        marker_lines = [f"<!-- EXAMPLE_START:{label} -->"]
        if has_fence:
            marker_lines.extend(example_lines)
        else:
            joined = "\n".join(example_lines)
            language = _detect_code_lang(example_lines)
            marker_lines.append(f"```{language}")
            marker_lines.extend(textwrap.dedent(joined).split("\n"))
            marker_lines.append("```")
        marker_lines.append("<!-- EXAMPLE_END -->")

        # Insert at the paragraph start so the card floats beside the paragraph
        insertion_index = min(paragraph_index, len(result_lines))
        for marker_index, marker_line in enumerate(marker_lines):
            result_lines.insert(insertion_index + marker_index, marker_line)


def _append_prose_sections(result_lines, howto_lines, notes_lines):
    """Encode HowTo and Notes for the renderer using its marker protocol."""
    # Emit HowTo and Notes as markers for the renderer
    _howto_text = "\n".join(howto_lines).strip()
    _notes_text = "\n".join(notes_lines).strip()
    if _howto_text or _notes_text:
        result_lines += ["", "<!-- APPENDIX_START -->"]
        if _howto_text:
            result_lines += ["<!-- HOWTO_START -->", _howto_text, "<!-- HOWTO_END -->"]
        if _notes_text:
            result_lines += ["<!-- NOTES_START -->", _notes_text, "<!-- NOTES_END -->"]
        result_lines.append("<!-- APPENDIX_END -->")


def _is_rst_field(line: str) -> bool:
    """Return whether the line begins a recognized reST documentation field."""
    return any(pattern.match(line) for pattern in (
        _RST_PARAM_RE, _RST_RETURN_RE, _RST_TYPE_RE, _RST_RTYPE_RE
    ))


def _convert_inline_rst(text: str) -> str:
    """Convert inline reST references and literals to Markdown code spans."""
    text = _RST_REF_RE.sub(r"`\1`", text)
    return _RST_LITERAL_RE.sub(r"`\1`", text)


def rst_to_markdown(text, *, doc=None):
    """Parse reST fields, examples, and prose sections into Markdown."""
    result_lines = []
    params = {}  # name -> description
    param_types = {}  # name -> type (from :type: or doc.params)
    returns = None
    # Collected examples: (label, code lines, paragraph position)
    example_blocks = []
    current_example = None  # (label, [lines]) or None
    example_counter = 0
    current_paragraph_start = 0
    # HowTo and Notes prose sections
    howto_lines = []
    notes_lines = []
    current_section = None  # None, "example", "howto", "notes"

    # Grab parameter types from the function signature when we have them
    if doc and doc.params:
        for parameter_type, parameter_name in doc.params:
            if parameter_name and parameter_type:
                param_types[parameter_name] = parameter_type

    def _finalize_section():
        """Finalize the current section before switching to a new one."""
        nonlocal current_example, current_section
        if current_section == "example" and current_example is not None:
            example_blocks.append((*current_example, max(0, current_paragraph_start)))
            current_example = None
        current_section = None

    for line in text.split("\n"):
        stripped = line.strip()

        # Strip "funcname:" header lines (redundant with heading)
        if not result_lines and current_section is None and _NAME_COLON_RE.match(stripped):
            continue
        if (
            doc
            and not result_lines
            and current_section is None
            and stripped.rstrip(":") == doc.name
        ):
            continue

        # Track paragraph boundaries
        if not stripped and current_section is None:
            current_paragraph_start = len(result_lines) + 1

        # --- Detect section headers ---

        # HowTo: (standalone or inline)
        is_howto = _HOWTO_RE.match(stripped)
        howto_inline = None
        if not is_howto and current_section != "howto":
            howto_inline = _HOWTO_INLINE_RE.search(stripped)

        # Notes: (standalone or inline)
        is_notes = _NOTES_RE.match(stripped)
        notes_inline = None
        if not is_notes and current_section != "notes":
            notes_inline = _NOTES_INLINE_RE.search(stripped)

        # Example: (standalone or inline)
        is_standalone_example = _EXAMPLE_HEADER_RE.match(stripped)
        if not is_standalone_example and stripped.startswith(".. code-block::"):
            is_standalone_example = True
        inline_example_match = None
        if not is_standalone_example and current_section != "example":
            inline_example_match = _EXAMPLE_INLINE_RE.search(stripped)

        # --- Handle section transitions ---

        if is_howto or howto_inline:
            _finalize_section()
            if howto_inline and not is_howto:
                before = stripped[: howto_inline.start()].rstrip()
                if before:
                    result_lines.append(_convert_inline_rst(before))
            current_section = "howto"
            continue

        if is_notes or notes_inline:
            _finalize_section()
            if notes_inline and not is_notes:
                before = stripped[: notes_inline.start()].rstrip()
                if before:
                    result_lines.append(_convert_inline_rst(before))
            current_section = "notes"
            continue

        if is_standalone_example or inline_example_match:
            _finalize_section()
            example_counter += 1
            label = f"Example {example_counter}" if example_counter > 1 else "Example"
            if inline_example_match and not is_standalone_example:
                before = stripped[: inline_example_match.start()].rstrip()
                if before:
                    result_lines.append(_convert_inline_rst(before))
            current_example = (label, [])
            current_section = "example"
            continue

        # --- Collect lines for current section ---

        if current_section in ("howto", "notes"):
            if _is_rst_field(stripped):
                _finalize_section()
                # Process the field below rather than treating it as prose.
            else:
                section_lines = howto_lines if current_section == "howto" else notes_lines
                section_lines.append(line)
                continue

        if current_section == "example":
            if _is_rst_field(stripped):
                _finalize_section()
            else:
                example_lines = current_example[1]
                has_code = any(line_text.strip() for line_text in example_lines)
                fence_count = sum(
                    1 for example_line in example_lines if example_line.strip().startswith("```")
                )
                in_fence = fence_count % 2 == 1
                if (
                    has_code
                    and not in_fence
                    and stripped
                    and not line.startswith((" ", "\t"))
                    and not stripped.startswith("```")
                ):
                    _finalize_section()
                    current_paragraph_start = len(result_lines)
                    # Re-check for HowTo/Notes/Example on this line
                    next_howto_match = _HOWTO_RE.match(stripped) or _HOWTO_INLINE_RE.search(stripped)
                    next_notes_match = _NOTES_RE.match(stripped) or _NOTES_INLINE_RE.search(stripped)
                    next_example_header = _EXAMPLE_HEADER_RE.match(stripped)
                    next_inline_example = _EXAMPLE_INLINE_RE.search(stripped)
                    if next_howto_match:
                        current_section = "howto"
                        if not _HOWTO_RE.match(stripped):
                            field_match = _HOWTO_INLINE_RE.search(stripped)
                            before = stripped[: field_match.start()].rstrip()
                            if before:
                                result_lines.append(_convert_inline_rst(before))
                        continue
                    elif next_notes_match:
                        current_section = "notes"
                        if not _NOTES_RE.match(stripped):
                            field_match = _NOTES_INLINE_RE.search(stripped)
                            before = stripped[: field_match.start()].rstrip()
                            if before:
                                result_lines.append(_convert_inline_rst(before))
                        continue
                    elif next_example_header or next_inline_example:
                        example_counter += 1
                        label = f"Example {example_counter}" if example_counter > 1 else "Example"
                        if next_inline_example and not next_example_header:
                            field_match = next_inline_example
                            before = stripped[: field_match.start()].rstrip()
                            if before:
                                result_lines.append(_convert_inline_rst(before))
                        current_example = (label, [])
                        current_section = "example"
                        continue
                    # Fall through to normal processing
                else:
                    example_lines.append(line)
                    continue

        # --- Normal line processing ---
        field_match = _RST_PARAM_RE.match(stripped)
        if field_match:
            params[field_match.group(1)] = field_match.group(2)
            continue
        field_match = _RST_TYPE_RE.match(stripped)
        if field_match:
            param_types[field_match.group(1)] = field_match.group(2)
            continue
        field_match = _RST_RETURN_RE.match(stripped)
        if field_match:
            returns = field_match.group(1)
            continue
        if _RST_RTYPE_RE.match(stripped):
            continue

        result_lines.append(_convert_inline_rst(line))

    # Finalize last section
    _finalize_section()

    # Strip trailing empty lines from body
    while result_lines and not result_lines[-1].strip():
        result_lines.pop()

    returns = _infer_return_description(returns, doc)
    _append_parameter_table(result_lines, params, param_types, returns)
    _insert_example_blocks(result_lines, example_blocks)
    _append_prose_sections(result_lines, howto_lines, notes_lines)

    return "\n".join(result_lines)


# -- clang parser --

_KIND_MAP = {}

if CLANG_AVAILABLE:
    _KIND_MAP = {
        CursorKind.FUNCTION_DECL: SymbolKind.FUNCTION,
        CursorKind.VAR_DECL: SymbolKind.VARIABLE,
        CursorKind.TYPEDEF_DECL: SymbolKind.TYPEDEF,
        CursorKind.MACRO_DEFINITION: SymbolKind.MACRO,
        CursorKind.STRUCT_DECL: SymbolKind.STRUCT,
        CursorKind.UNION_DECL: SymbolKind.UNION,
        CursorKind.ENUM_DECL: SymbolKind.ENUM,
        CursorKind.ENUM_CONSTANT_DECL: SymbolKind.ENUM_CONSTANT,
        CursorKind.CLASS_DECL: SymbolKind.CLASS,
        CursorKind.CXX_METHOD: SymbolKind.FUNCTION,
        CursorKind.FIELD_DECL: SymbolKind.FIELD,
    }


def _get_signature(cursor):
    """Build a display signature from a libclang cursor."""
    kind = _KIND_MAP.get(cursor.kind, SymbolKind.GENERIC)
    name = cursor.spelling or cursor.displayname
    if kind == SymbolKind.FUNCTION:
        return_type = cursor.result_type.spelling if cursor.result_type else "void"
        params = []
        for child in cursor.get_children():
            if child.kind == CursorKind.PARM_DECL:
                params.append(f"{child.type.spelling} {child.spelling}".strip())
        return f"{return_type} {name}({', '.join(params)})"
    elif kind == SymbolKind.VARIABLE:
        return f"{cursor.type.spelling} {name}"
    elif kind == SymbolKind.TYPEDEF:
        return f"typedef {cursor.underlying_typedef_type.spelling} {name}"
    elif kind in (SymbolKind.STRUCT, SymbolKind.UNION, SymbolKind.CLASS):
        keyword = {SymbolKind.STRUCT: "struct", SymbolKind.UNION: "union", SymbolKind.CLASS: "class"}[
            kind
        ]
        return f"{keyword} {name}"
    elif kind == SymbolKind.ENUM:
        return f"enum {name}"
    elif kind == SymbolKind.FIELD:
        return f"{cursor.type.spelling} {name}"
    return name


def _get_params(cursor):
    """Collect parameter types and names from a libclang cursor."""
    if not CLANG_AVAILABLE:
        return []
    return [
        (child.type.spelling, child.spelling or "")
        for child in cursor.get_children()
        if child.kind == CursorKind.PARM_DECL
    ]


def _parse_cursor(cursor, filename):
    """Convert a documented libclang cursor into a DocComment tree."""
    raw = cursor.raw_comment
    if not raw:
        return None

    kind = _KIND_MAP.get(cursor.kind, SymbolKind.GENERIC)
    name = cursor.spelling or cursor.displayname or ""

    if kind == SymbolKind.MACRO and cursor.kind == CursorKind.MACRO_DEFINITION:
        tokens = list(cursor.get_tokens())
        if len(tokens) >= 2 and tokens[1].spelling == "(":
            kind = SymbolKind.MACRO_FUNCTION

    doc = DocComment(
        name=name,
        kind=kind,
        comment=clean_comment(raw),
        signature=_get_signature(cursor),
        filename=filename,
        line=cursor.location.line if cursor.location else 0,
        return_type=(
            cursor.result_type.spelling
            if hasattr(cursor, "result_type") and cursor.result_type
            else ""
        ),
        params=_get_params(cursor),
    )

    if kind in (SymbolKind.STRUCT, SymbolKind.UNION, SymbolKind.CLASS, SymbolKind.ENUM):
        for child in cursor.get_children():
            child_doc = _parse_cursor(child, filename)
            if child_doc:
                doc.members.append(child_doc)
    return doc


def parse_file(filepath, clang_args=None):
    """Extract documented symbols using the libclang translation unit."""
    if not CLANG_AVAILABLE:
        raise RuntimeError("clang bindings not available, pip install clang")

    clang_index = Index.create()
    args = list(clang_args or []) + ["-detailed-preprocessing-record"]

    try:
        translation_unit = clang_index.parse(
            filepath, args=args, options=TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD
        )
    except TranslationUnitLoadError as exc:
        raise RuntimeError(f"Failed to parse {filepath}: {exc}") from exc

    docs = []
    filename = os.path.basename(filepath)
    absolute_path = os.path.abspath(filepath)
    for cursor in translation_unit.cursor.get_children():
        if cursor.location and cursor.location.file:
            if os.path.abspath(cursor.location.file.name) != absolute_path:
                continue
        doc = _parse_cursor(cursor, filename)
        if doc:
            docs.append(doc)
    return docs


# -- regex fallback --


def _parse_function_declaration(declaration, name):
    """Extract function name, return type, and parameters using simple C syntax."""
    return_type = ""
    parameters = []
    # Extract return type and name from pre-paren part
    before_parenthesis = declaration.split("(")[0].strip()
    tokens = before_parenthesis.split()
    if tokens:
        name_token = tokens[-1]
        return_type_parts = tokens[:-1]
        # Handle pointer returns: char *func -> name=func, return=char *
        if name_token.startswith("*"):
            name = name_token.lstrip("*")
            stars = "*" * (len(name_token) - len(name))
            return_type = " ".join(return_type_parts) + " " + stars if return_type_parts else stars
        else:
            name = name_token
            return_type = " ".join(return_type_parts) if return_type_parts else ""
        return_type = return_type.strip()
    # Extract params from parenthesized portion
    paren_match = re.search(r"\(([^)]*)\)", declaration)
    if paren_match:
        parameter_text = paren_match.group(1).strip()
        if parameter_text and parameter_text != "void":
            for parameter in parameter_text.split(","):
                parameter = parameter.strip()
                if not parameter:
                    continue
                parameter_tokens = parameter.split()
                if len(parameter_tokens) >= 2:
                    parameter_name = parameter_tokens[-1].lstrip("*")
                    parameter_type = " ".join(parameter_tokens[:-1])
                    if parameter_tokens[-1].startswith("*"):
                        parameter_type += " " + "*" * (len(parameter_tokens[-1]) - len(parameter_name))
                        parameter_type = parameter_type.strip()
                    parameters.append((parameter_type, parameter_name))
                elif parameter_tokens:
                    parameters.append(("", parameter_tokens[0]))
    return name, return_type, parameters


def parse_file_regex(filepath):
    """Extract documented declarations using the lightweight regex fallback."""
    with open(filepath, "r", encoding="utf-8", errors="replace") as source_file:
        source = source_file.read()

    docs = []
    filename = os.path.basename(filepath)
    # Match /** comment */ followed by a C declaration
    pattern = re.compile(r"/\*\*(.+?)\*/\s*\n\s*(.+?)(?:\n|;|\{)", re.DOTALL)

    for declaration_match in pattern.finditer(source):
        comment = clean_comment("/**" + declaration_match.group(1) + "*/")
        declaration = declaration_match.group(2).strip()

        # Skip if "declaration" is actually another comment or empty
        if not declaration or declaration.startswith("/*") or declaration.startswith("//"):
            continue

        kind = SymbolKind.GENERIC
        name = declaration.split("(")[0].split()[-1] if declaration else "unknown"
        return_type = ""
        parameters = []

        if "(" in declaration:
            kind = SymbolKind.FUNCTION
            name, return_type, parameters = _parse_function_declaration(declaration, name)
        elif declaration.startswith("struct "):
            kind = SymbolKind.STRUCT
        elif declaration.startswith("union "):
            kind = SymbolKind.UNION
        elif declaration.startswith("enum "):
            kind = SymbolKind.ENUM
        elif declaration.startswith("typedef "):
            kind = SymbolKind.TYPEDEF
        elif declaration.startswith("#define"):
            kind = SymbolKind.MACRO
            parts = declaration.split()
            name = parts[1].split("(")[0] if len(parts) > 1 else "unknown"

        # Strip leading * from name (pointer returns)
        name = name.lstrip("*")

        # Clean signature for display
        signature = declaration.rstrip("{").rstrip().rstrip(";").strip()

        docs.append(
            DocComment(
                name=name,
                kind=kind,
                comment=comment,
                signature=signature,
                filename=filename,
                return_type=return_type,
                params=parameters,
            )
        )
    return docs


# -- IGT test metadata parsing --


@dataclass
class SubtestMeta:
    """Metadata and extracted steps for an IGT subtest."""
    name: str
    fields: dict = field(default_factory=dict)
    line: int = 0
    steps: list[str] = field(default_factory=list)


@dataclass
class IGTTestMeta:
    """Metadata for an IGT test file and its subtests."""
    name: str
    filename: str
    fields: dict = field(default_factory=dict)
    subtests: list[SubtestMeta] = field(default_factory=list)


_IGT_TEST_BLOCK_RE = re.compile(r"/\*\*(.+?)\*/", re.DOTALL)
_IGT_SUBTEST_CALL_RE = re.compile(
    r'igt_subtest\s*\(\s*"([^"]+)"\s*\)|' r'igt_subtest_f\s*\(\s*"([^"]+)"',
    re.MULTILINE,
)
_IGT_DESCRIBE_RE = re.compile(r'igt_describe\s*\(\s*"([^"]+)"\s*\)')
_IGT_DYNAMIC_RE = re.compile(
    r'igt_subtest_with_dynamic\s*\(\s*"([^"]+)"\s*\)|'
    r'igt_subtest_with_dynamic_f\s*\(\s*"([^"]+)"',
)


def _parse_structured_comment(text):
    lines = text.split("\n")
    cleaned = []
    for line in lines:
        stripped_line = line.lstrip()
        if stripped_line.startswith("* "):
            cleaned.append(stripped_line[2:])
        elif stripped_line.startswith("*"):
            cleaned.append(stripped_line[1:])
        else:
            cleaned.append(stripped_line)
    return "\n".join(cleaned).strip()


def _parse_test_comment(comment_text):
    """Read a main TEST block and its documented subtests."""
    text = _parse_structured_comment(comment_text)
    if "TEST:" not in text:
        return None

    test = IGTTestMeta(name="", filename="")
    current_subtest = None
    current_key = None  # Track which field is being accumulated
    current_target = None  # test.fields or current_subtest.fields

    for line in text.split("\n"):
        stripped = line.strip()

        if stripped.startswith("SUBTEST:"):
            _flush_multiline(current_target, current_key)
            current_key = None
            name = stripped[len("SUBTEST:") :].strip()
            # Skip format-string subtests
            if "%s" in name or "%d" in name or "%u" in name:
                current_subtest = None
                current_target = None
                continue
            current_subtest = SubtestMeta(name=name)
            current_target = current_subtest.fields
            test.subtests.append(current_subtest)
            continue

        if stripped.startswith("TEST:"):
            _flush_multiline(current_target, current_key)
            current_key = None
            test.name = stripped[len("TEST:") :].strip()
            current_subtest = None
            current_target = test.fields
            continue

        if ":" in stripped:
            key, _, field_value = stripped.partition(":")
            raw_key = key.strip()
            normalized_key = raw_key.lower().replace(" ", "_")
            field_value = field_value.strip()
            # Only treat as a field if key looks like a field name:
            # - up to 3 words (e.g. "Mega feature", "Sub category")
            # - no punctuation other than hyphens/underscores
            word_count = len(raw_key.split())
            looks_like_field = normalized_key and word_count <= 3 and re.match(r"^[\w\s-]+$", raw_key)
            if looks_like_field:
                _flush_multiline(current_target, current_key)
                target = current_subtest.fields if current_subtest else test.fields
                current_target = target
                if field_value:
                    target[normalized_key] = field_value
                    current_key = None
                else:
                    # Value on next line(s)
                    target[normalized_key] = ""
                    current_key = normalized_key
                continue

        # Continuation line for multi-line value
        if stripped and current_key and current_target is not None:
            existing = current_target.get(current_key, "")
            if existing:
                current_target[current_key] = existing + " " + stripped
            else:
                current_target[current_key] = stripped
            continue

        # Blank line — stop accumulating
        if not stripped:
            if current_key:
                _flush_multiline(current_target, current_key)
                current_key = None

    _flush_multiline(current_target, current_key)
    return test if test.name else None


def _flush_multiline(target, key):
    """Clean up a multi-line field value."""
    if target and key and key in target:
        target[key] = target[key].strip()


def _extract_brace_body(source, open_pos):
    """Extract the content between { and matching } starting at open_pos."""
    depth = 0
    position = open_pos
    while position < len(source):
        if source[position] == "{":
            depth += 1
        elif source[position] == "}":
            depth -= 1
            if depth == 0:
                return source[open_pos + 1 : position]
        position += 1
    return ""


# Patterns for recognising meaningful steps in subtest bodies
_STEP_COMMENT_RE = re.compile(r"/\*\s*(.+?)\s*\*/", re.DOTALL)
_STEP_LINE_COMMENT_RE = re.compile(r"//\s*(.+)")
_STEP_ASSERT_RE = re.compile(r"igt_assert(?:_eq|_neq|_lt|_lte|_f|_fd)?\s*\((.+)")
_STEP_REQUIRE_RE = re.compile(r"igt_require\s*\((.+)")
_STEP_SKIP_RE = re.compile(r"igt_skip\s*\((.+)")
_STEP_IGT_CALL_RE = re.compile(r"(igt_\w+|gem_\w+|kms_\w+|drmIoctl|drm_\w+|do_ioctl\w*)\s*\(")
_STEP_FUNC_CALL_RE = re.compile(r"(\w+)\s*\(")
_STEP_ASSIGN_RE = re.compile(r"(\w[\w\.\->]*)\s*=\s*(.+)")

# Ignored patterns — boilerplate that should not become steps
_STEP_IGNORE = {
    "close",
    "free",
    "munmap",
    "memset",
    "memcpy",
    "errno",
    "return",
    "break",
    "continue",
}


def _parse_subtest_steps(body):
    """Extract human-readable steps from a subtest body.

    Returns a list of step items.  Each item is either:
      - a string  (normal numbered step)
      - a tuple   ("if", condition_text, [child_step_strings])
    """
    lines = body.split("\n")
    raw_steps = _collect_raw_steps(lines, 0, len(lines))

    # Post-process: deduplicate comment + code step pairs
    deduplicated_steps = []
    step_index = 0
    while step_index < len(raw_steps):
        item = raw_steps[step_index]
        if isinstance(item, str):
            is_comment = (
                not item.startswith("Assert ")
                and not item.startswith("Call ")
                and not item.startswith("Require ")
                and not item.startswith("Set ")
                and not item.startswith("Skip ")
            )
            if is_comment and step_index + 1 < len(raw_steps) and isinstance(raw_steps[step_index + 1], str):
                next_step = raw_steps[step_index + 1]
                if next_step.startswith("Assert ") or next_step.startswith("Call ") or next_step.startswith("Set "):
                    deduplicated_steps.append(item)
                    step_index += 2
                    continue
        deduplicated_steps.append(item)
        step_index += 1

    return deduplicated_steps


# Regex to match if/else if lines and capture the condition
_IF_RE = re.compile(r"^(?:}\s*)?(?:else\s+)?if\s*\((.+?)\)\s*\{?\s*$")
_ELSE_RE = re.compile(r"^}\s*else\s*\{?\s*$")


def _collect_raw_steps(lines, start, end):
    """Recursively collect steps, handling if-blocks."""
    steps = []
    line_index = start
    while line_index < end:
        line = lines[line_index].strip()
        line_index += 1

        if not line or line == "{" or line == "}":
            continue

        # Detect if (...) { block
        if_match = _IF_RE.match(line)
        if if_match:
            condition = if_match.group(1).strip()
            # Find the matching closing brace
            block_end = _find_block_end(lines, line_index, end)
            # Recursively collect steps inside the if-body
            child_steps = _collect_raw_steps(lines, line_index, block_end)
            if child_steps:
                steps.append(("if", condition, child_steps))
            line_index = block_end + 1  # skip past the closing }

            # Check for } else { or } else if on the closing brace line
            closing_line = lines[block_end].strip() if block_end < end else ""
            while True:
                else_if_match = _ELSE_IF_COMBINED_RE.match(closing_line)
                m_ec = _ELSE_COMBINED_RE.match(closing_line)
                if else_if_match:
                    next_condition = else_if_match.group(1).strip()
                    branch_end = _find_block_end(lines, line_index, end)
                    branch_steps = _collect_raw_steps(lines, line_index, branch_end)
                    if branch_steps:
                        steps.append(("if", next_condition, branch_steps))
                    closing_line = lines[branch_end].strip() if branch_end < end else ""
                    line_index = branch_end + 1
                elif m_ec:
                    branch_end = _find_block_end(lines, line_index, end)
                    branch_steps = _collect_raw_steps(lines, line_index, branch_end)
                    if branch_steps:
                        steps.append(("if", "otherwise", branch_steps))
                    line_index = branch_end + 1
                    break
                else:
                    # Also check the next non-empty line for standalone else
                    next_index = line_index
                    while next_index < end and not lines[next_index].strip():
                        next_index += 1
                    if next_index < end:
                        next_line = lines[next_index].strip()
                        next_else_if_match = _IF_RE.match(next_line)
                        next_else_match = _ELSE_RE.match(next_line)
                        if next_else_if_match and "else" in next_line:
                            line_index = next_index
                            # Let the loop re-check
                            closing_line = next_line
                            # Rewrite as combined form to reuse logic
                            if _ELSE_IF_COMBINED_RE.match(closing_line):
                                continue
                        elif next_else_match:
                            line_index = next_index + 1
                            branch_end = _find_block_end(lines, line_index, end)
                            branch_steps = _collect_raw_steps(lines, line_index, branch_end)
                            if branch_steps:
                                steps.append(("if", "otherwise", branch_steps))
                            line_index = branch_end + 1
                    break
            continue

        # Detect else-if or else at top level (without leading })
        m_else = _ELSE_RE.match(line)
        if m_else:
            block_end = _find_block_end(lines, line_index, end)
            child_steps = _collect_raw_steps(lines, line_index, block_end)
            if child_steps:
                steps.append(("if", "otherwise", child_steps))
            line_index = block_end + 1
            continue

        # --- Regular step extraction (same as before) ---

        # Block comments: /* ... */
        block_comment_match = _STEP_COMMENT_RE.search(line)
        if block_comment_match and not line.startswith("/*<") and "language=" not in line:
            comment_text = block_comment_match.group(1).strip()
            comment_text = re.sub(r"\s*\n\s*\*?\s*", " ", comment_text)
            if comment_text and len(comment_text) > 2:
                steps.append(comment_text.rstrip(".") + ".")
            continue

        # Line comments: // ...
        line_comment_match = _STEP_LINE_COMMENT_RE.match(line)
        if line_comment_match:
            comment_text = line_comment_match.group(1).strip()
            if comment_text and len(comment_text) > 2:
                steps.append(comment_text.rstrip(".") + ".")
            continue

        # igt_skip
        skip_match = _STEP_SKIP_RE.search(line)
        if skip_match:
            steps.append("Skip if preconditions not met.")
            continue

        # igt_require
        require_match = _STEP_REQUIRE_RE.search(line)
        if require_match:
            cond = require_match.group(1).rstrip(");").strip()
            steps.append(f"Require `{cond}`.")
            continue

        # igt_assert variants
        assert_match = _STEP_ASSERT_RE.search(line)
        if assert_match:
            cond = assert_match.group(1).rstrip(");").strip()
            if len(cond) > 80:
                cond = cond[:77] + "..."
            steps.append(f"Assert `{cond}`.")
            continue

        # igt_* / gem_* / kms_* / drm* calls
        igt_call_match = _STEP_IGT_CALL_RE.search(line)
        if igt_call_match:
            function_name = igt_call_match.group(1)
            steps.append(f"Call `{function_name}()`.")
            continue

        # Variable assignment with function call
        assignment_match = _STEP_ASSIGN_RE.match(line)
        if assignment_match:
            variable_name = assignment_match.group(1)
            right_hand_side = assignment_match.group(2).strip().rstrip(";")
            assigned_call_match = _STEP_FUNC_CALL_RE.match(right_hand_side)
            if assigned_call_match:
                function_name = assigned_call_match.group(1)
                if function_name not in _STEP_IGNORE:
                    steps.append(f"Set `{variable_name}` from `{function_name}()`.")
                    continue

        # Generic function call
        function_call_match = _STEP_FUNC_CALL_RE.match(line)
        if function_call_match:
            function_name = function_call_match.group(1)
            if function_name not in _STEP_IGNORE and not function_name.startswith("__"):
                steps.append(f"Call `{function_name}()`.")
                continue

    return steps


def _find_block_end(lines, start, end):
    """Find the index of the line containing the closing } for the block.

    Stops at '} else {' or '} else if (...) {' treating them as the
    end of the current block (the else/else-if opens a new block).
    """
    depth = 1
    line_index = start
    while line_index < end:
        line = lines[line_index].strip()
        # Check for } else { or } else if — these close the current block
        if depth == 1 and (_ELSE_COMBINED_RE.match(line) or _ELSE_IF_COMBINED_RE.match(line)):
            return line_index
        depth += line.count("{") - line.count("}")
        if depth <= 0:
            return line_index
        line_index += 1
    return end - 1


# Match } else { or } else if (...) { on the SAME line as closing brace
_ELSE_IF_COMBINED_RE = re.compile(r"}\s*else\s+if\s*\((.+?)\)\s*\{?\s*$")
_ELSE_COMBINED_RE = re.compile(r"}\s*else\s*\{?\s*$")


def _extract_subtest_bodies(source):
    """Find all igt_subtest("name") { ... } blocks and return {name: body}."""
    bodies = {}
    # Match igt_subtest("name"), igt_subtest_f("name"...),
    # and igt_subtest_with_dynamic("name")
    pattern = re.compile(
        r'igt_subtest(?:_f|_with_dynamic(?:_f)?)?\s*\(\s*"([^"]+)"[^)]*\)\s*\{',
    )
    for subtest_match in pattern.finditer(source):
        name = subtest_match.group(1)
        brace_position = subtest_match.end() - 1  # position of the opening {
        body = _extract_brace_body(source, brace_position)
        bodies[name] = body
    return bodies


def _parse_standalone_subtests(source):
    """Read metadata blocks that are separate from the main TEST comment."""
    # Scan all /** ... */ comment blocks for standalone SUBTEST: entries
    # These may contain descriptions and fields not in the main TEST block
    standalone_subtests = {}  # name -> fields dict
    for comment_match in _IGT_TEST_BLOCK_RE.finditer(source):
        block_text = _parse_structured_comment(comment_match.group(1))
        if re.search(r"(?<!\bSUB)TEST:", block_text):
            continue  # Skip the main TEST block, already parsed
        if "SUBTEST:" not in block_text:
            continue
        # Parse this standalone SUBTEST block
        current_name = None
        current_key = None
        current_fields = None
        for block_line in block_text.split("\n"):
            stripped = block_line.strip()
            if stripped.startswith("SUBTEST:"):
                if current_name and current_fields:
                    _flush_multiline(current_fields, current_key)
                    standalone_subtests[current_name] = current_fields
                current_name = stripped[len("SUBTEST:") :].strip()
                if "%s" in current_name or "%d" in current_name or "%u" in current_name:
                    current_name = None
                    current_fields = None
                    current_key = None
                    continue
                current_fields = {}
                current_key = None
                continue
            if current_fields is None:
                continue
            if ":" in stripped:
                key, _, field_value = stripped.partition(":")
                raw_key = key.strip()
                normalized_key = raw_key.lower().replace(" ", "_")
                word_count = len(raw_key.split())
                if normalized_key and word_count <= 3 and re.match(r"^[\w\s-]+$", raw_key):
                    _flush_multiline(current_fields, current_key)
                    field_value = field_value.strip()
                    if field_value:
                        current_fields[normalized_key] = field_value
                        current_key = None
                    else:
                        current_fields[normalized_key] = ""
                        current_key = normalized_key
                    continue
            # Continuation line
            if stripped and current_key and current_fields is not None:
                existing = current_fields.get(current_key, "")
                current_fields[current_key] = (existing + " " + stripped).strip()
                continue
            if not stripped and current_key:
                _flush_multiline(current_fields, current_key)
                current_key = None
        if current_name and current_fields:
            _flush_multiline(current_fields, current_key)
            standalone_subtests[current_name] = current_fields

    return standalone_subtests


def _scan_subtest_calls(source, test, comment_subtests):
    """Discover static and dynamic subtests and their igt_describe text."""
    lines = source.split("\n")
    pending_description = None
    pending_describe_buffer = None  # For multi-line igt_describe
    for line_index, line in enumerate(lines):
        # Handle multi-line igt_describe accumulation
        if pending_describe_buffer is not None:
            pending_describe_buffer += " " + line.strip()
            # Check if the line completes the igt_describe call
            if ")" in line and '"' in pending_describe_buffer:
                # Extract all quoted strings and join them
                parts = re.findall(r'"([^"]*)"', pending_describe_buffer)
                if parts:
                    pending_description = "".join(parts)
                pending_describe_buffer = None
            continue

        describe_match = _IGT_DESCRIBE_RE.search(line)
        if describe_match:
            pending_description = describe_match.group(1)
            continue

        # Detect start of multi-line igt_describe (opening paren + quote but no closing)
        describe_start_match = re.search(r'igt_describe\s*\(\s*"([^"]*)"?\s*$', line)
        if describe_start_match:
            pending_describe_buffer = line.strip()
            continue

        subtest_match = _IGT_SUBTEST_CALL_RE.search(line)
        if subtest_match:
            name = subtest_match.group(1) or subtest_match.group(2)
            # Skip format-string subtests like "%s" or names containing %s
            if "%s" in name or "%d" in name or "%u" in name:
                pending_description = None
                continue
            if name not in comment_subtests:
                sub = SubtestMeta(name=name, line=line_index + 1)
                if pending_description:
                    sub.fields["description"] = pending_description
                test.subtests.append(sub)
                comment_subtests.add(name)
            elif pending_description:
                for existing_subtest in test.subtests:
                    if existing_subtest.name == name and "description" not in existing_subtest.fields:
                        existing_subtest.fields["description"] = pending_description
                        existing_subtest.line = line_index + 1
                        break
            pending_description = None
            continue

        dynamic_match = _IGT_DYNAMIC_RE.search(line)
        if dynamic_match:
            name = dynamic_match.group(1) or dynamic_match.group(2)
            # Skip format-string dynamic subtests
            if "%s" in name or "%d" in name or "%u" in name:
                pending_description = None
                continue
            if name not in comment_subtests:
                sub = SubtestMeta(name=name, line=line_index + 1)
                sub.fields["dynamic"] = "true"
                if pending_description:
                    sub.fields["description"] = pending_description
                test.subtests.append(sub)
                comment_subtests.add(name)
            pending_description = None
            continue

        # Only clear pending_description on lines that are clearly NOT part of
        # the igt_describe -> igt_subtest sequence.
        # Keep it across: blank lines, comments, braces, igt_ calls
        if stripped_line := line.strip():
            if not stripped_line.startswith(
                ("//", "/*", "*", "{", "}")
            ) and not stripped_line.startswith("igt_"):
                pending_description = None


def _merge_standalone_subtests(test, comment_subtests, standalone_subtests):
    """Fill missing metadata and add subtests documented only in comments."""
    # Merge fields from standalone SUBTEST comment blocks
    # These fill in missing fields (especially description) for subtests
    # that were discovered from code or the main TEST block
    if standalone_subtests:
        for sub in test.subtests:
            standalone = standalone_subtests.get(sub.name)
            if not standalone:
                continue
            for key, field_value in standalone.items():
                if key not in sub.fields or not sub.fields[key]:
                    sub.fields[key] = field_value
        # Also create subtests that only exist in standalone comments
        for name, fields in standalone_subtests.items():
            if name not in comment_subtests:
                sub = SubtestMeta(name=name)
                sub.fields.update(fields)
                test.subtests.append(sub)
                comment_subtests.add(name)


def parse_igt_test_file(filepath, extract_steps=True):
    """Combine IGT comment metadata, subtest calls, and optional steps."""
    with open(filepath, "r", encoding="utf-8", errors="replace") as source_file:
        source = source_file.read()

    filename = os.path.basename(filepath)
    test = None

    for comment_match in _IGT_TEST_BLOCK_RE.finditer(source):
        parsed = _parse_test_comment(comment_match.group(1))
        if parsed:
            test = parsed
            test.filename = filename
            break

    if test is None:
        stem = os.path.splitext(filename)[0]
        test = IGTTestMeta(name=stem, filename=filename)

    comment_subtests = {subtest.name for subtest in test.subtests}

    standalone_subtests = _parse_standalone_subtests(source)
    _scan_subtest_calls(source, test, comment_subtests)
    _merge_standalone_subtests(test, comment_subtests, standalone_subtests)

    # Extract subtest bodies and parse steps (only if enabled)
    if extract_steps:
        bodies = _extract_subtest_bodies(source)
        for sub in test.subtests:
            body = bodies.get(sub.name, "")
            if body:
                sub.steps = _parse_subtest_steps(body)

    return test
