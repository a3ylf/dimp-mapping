#!/usr/bin/env python3

import json
import re
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional


ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "schema"

PDFS = {
    "v07": ROOT / "a11-anexo-ii-dimp-v07.pdf-2.pdf",
    "v09": ROOT / "a11-anexo-ii-dimp-v09.pdf",
    "v10": ROOT / "a19-anexo-ii-dimp-v10.pdf",
}

OBJECT_RE = re.compile(rb"(\d+)\s+(\d+)\s+obj(.*?)endobj", re.S)
PAGE_RE = re.compile(rb"/Type\s*/Page\b")
CONTENTS_RE = re.compile(rb"/Contents\s+(\d+)\s+0\s+R")
CONTENTS_ARRAY_RE = re.compile(rb"/Contents\s*\[(.*?)\]", re.S)
RESOURCE_REF_RE = re.compile(rb"/Resources\s+(\d+)\s+0\s+R")
FONT_BLOCK_RE = re.compile(rb"/Font\s*<<(.*?)>>", re.S)
FONT_REF_RE = re.compile(rb"/([A-Za-z0-9]+)\s+(\d+)\s+0\s+R")
TO_UNICODE_RE = re.compile(rb"/ToUnicode\s+(\d+)\s+0\s+R")
TEXT_ARRAY_RE = re.compile(rb"\[(.*?)\]\s*TJ", re.S)
TEXT_SIMPLE_RE = re.compile(rb"(\((?:\\.|[^\\])*?\)|<[^>]+>)\s*Tj", re.S)
TEXT_SIMPLE_LITERAL_RE = re.compile(rb"\((.*?)\)\s*Tj", re.S)
TEXT_SIMPLE_HEX_RE = re.compile(rb"<([^>]+)>\s*Tj", re.S)
FONT_SET_RE = re.compile(rb"/([A-Za-z0-9]+)\s+[-+]?(?:\d+(?:\.\d+)?|\.\d+)\s+Tf")
TEXT_BLOCK_RE = re.compile(rb"BT(.*?)ET", re.S)
SECTION_RE = re.compile(
    r"(REGISTRO(?:\s+TIPO)?\s+(?P<code>\d{4})\s*:?.*?)(?=REGISTRO(?:\s+TIPO)?\s+\d{4}\s*:|$)",
    re.S,
)
ROW_START_RE = re.compile(r"(?<!\d)(\d{2})\s+([A-Z0-9_]+)\s+")


@dataclass
class Field:
    nome_campo: str
    tipo_dado: str


@dataclass
class Record:
    codigo: str
    titulo: str
    nivel: int
    ocorrencia: str
    caminho: str
    campos: List[Field]


def pdf_unescape_bytes(raw: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(raw):
        b = raw[i]
        if b == 0x5C and i + 1 < len(raw):
            i += 1
            c = raw[i]
            mapping = {
                ord("n"): 10,
                ord("r"): 13,
                ord("t"): 9,
                ord("b"): 8,
                ord("f"): 12,
                ord("("): 40,
                ord(")"): 41,
                ord("\\"): 92,
            }
            if c in mapping:
                out.append(mapping[c])
            elif 48 <= c <= 55:
                octal = bytes([c])
                for _ in range(2):
                    if i + 1 < len(raw) and 48 <= raw[i + 1] <= 55:
                        i += 1
                        octal += bytes([raw[i]])
                    else:
                        break
                out.append(int(octal, 8))
            elif c in (10, 13):
                if c == 13 and i + 1 < len(raw) and raw[i + 1] == 10:
                    i += 1
            else:
                out.append(c)
        else:
            out.append(b)
        i += 1
    return bytes(out)


def pdf_unescape(raw: bytes) -> str:
    return pdf_unescape_bytes(raw).decode("latin1", "replace")


def iter_pdf_array_tokens(array_text: str) -> List[str]:
    tokens: List[str] = []
    i = 0
    while i < len(array_text):
        ch = array_text[i]
        if ch == "(":
            depth = 1
            i += 1
            start = i
            buf = []
            while i < len(array_text) and depth > 0:
                cur = array_text[i]
                if cur == "\\" and i + 1 < len(array_text):
                    buf.append(cur)
                    i += 1
                    buf.append(array_text[i])
                elif cur == "(":
                    depth += 1
                    buf.append(cur)
                elif cur == ")":
                    depth -= 1
                    if depth > 0:
                        buf.append(cur)
                else:
                    buf.append(cur)
                i += 1
            tokens.append("".join(buf))
            continue
        if ch == "<":
            j = array_text.find(">", i + 1)
            if j != -1:
                tokens.append(array_text[i : j + 1])
                i = j + 1
                continue
        i += 1
    return tokens


def decode_cmap_target(hex_text: str) -> str:
    if len(hex_text) % 2:
        hex_text += "0"
    raw = bytes.fromhex(hex_text)
    try:
        return raw.decode("utf-16-be")
    except UnicodeDecodeError:
        return raw.decode("latin1", "replace")


def parse_to_unicode_map(stream: bytes) -> Dict[bytes, str]:
    text = stream.decode("latin1", "replace")
    mapping: Dict[bytes, str] = {}

    for block in re.finditer(r"\d+\s+beginbfchar(.*?)endbfchar", text, re.S):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block.group(1)):
            mapping[bytes.fromhex(src)] = decode_cmap_target(dst)

    for block in re.finditer(r"\d+\s+beginbfrange(.*?)endbfrange", text, re.S):
        for line in block.group(1).splitlines():
            line = line.strip()
            if not line:
                continue

            range_match = re.match(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>",
                line,
            )
            if range_match:
                start_hex, end_hex, dst_hex = range_match.groups()
                start = int(start_hex, 16)
                end = int(end_hex, 16)
                src_len = len(start_hex) // 2
                dst_len = len(dst_hex) // 2
                dst_start = int(dst_hex, 16)
                for offset, src_code in enumerate(range(start, end + 1)):
                    src = src_code.to_bytes(src_len, "big")
                    dst = f"{dst_start + offset:0{dst_len * 2}X}"
                    mapping[src] = decode_cmap_target(dst)
                continue

            array_match = re.match(
                r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]",
                line,
            )
            if not array_match:
                continue

            start_hex, end_hex, dst_list = array_match.groups()
            start = int(start_hex, 16)
            end = int(end_hex, 16)
            src_len = len(start_hex) // 2
            values = re.findall(r"<([0-9A-Fa-f]+)>", dst_list)
            for offset, src_code in enumerate(range(start, end + 1)):
                if offset >= len(values):
                    break
                src = src_code.to_bytes(src_len, "big")
                mapping[src] = decode_cmap_target(values[offset])

    return mapping


def decode_text_bytes(raw: bytes, cmap: Optional[Dict[bytes, str]]) -> str:
    if not raw:
        return ""

    if not cmap:
        return raw.decode("latin1", "replace")

    code_lengths = sorted({len(key) for key in cmap}, reverse=True)
    if not code_lengths:
        return raw.decode("latin1", "replace")

    parts: List[str] = []
    i = 0
    while i < len(raw):
        matched = False
        for code_len in code_lengths:
            chunk = raw[i : i + code_len]
            if chunk in cmap:
                parts.append(cmap[chunk])
                i += code_len
                matched = True
                break
        if matched:
            continue

        parts.append(raw[i : i + 1].decode("latin1", "replace"))
        i += 1

    return "".join(parts)


def decode_text_token(token: str, cmap: Optional[Dict[bytes, str]]) -> str:
    if token.startswith("<") and token.endswith(">"):
        hex_text = token[1:-1]
        if not hex_text or any(ch not in "0123456789abcdefABCDEF" for ch in hex_text):
            return ""
        if len(hex_text) % 2:
            hex_text += "0"
        raw = bytes.fromhex(hex_text)
        if cmap:
            return decode_text_bytes(raw, cmap)
        try:
            return raw.decode("utf-16-be")
        except UnicodeDecodeError:
            return raw.decode("latin1", "replace")

    raw = pdf_unescape_bytes(token.encode("latin1", "replace"))
    return decode_text_bytes(raw, cmap)


def decode_array_text(array_text: str, cmap: Optional[Dict[bytes, str]] = None) -> str:
    parts: List[str] = []
    for token in iter_pdf_array_tokens(array_text):
        text = decode_text_token(token, cmap)
        if text:
            parts.append(text)
    return "".join(parts)


def extract_content_ids(header: bytes) -> List[int]:
    match = CONTENTS_ARRAY_RE.search(header)
    if match:
        return [int(value) for value in re.findall(rb"(\d+)\s+0\s+R", match.group(1))]

    match = CONTENTS_RE.search(header)
    if match:
        return [int(match.group(1))]

    return []


def extract_font_maps(
    page_header: bytes,
    objects: Dict[int, Dict[str, bytes]],
    cmap_cache: Dict[int, Dict[bytes, str]],
) -> Dict[str, Dict[bytes, str]]:
    resources = page_header
    match = RESOURCE_REF_RE.search(page_header)
    if match and int(match.group(1)) in objects:
        resources = objects[int(match.group(1))]["header"]

    font_block = FONT_BLOCK_RE.search(resources)
    if not font_block:
        return {}

    font_maps: Dict[str, Dict[bytes, str]] = {}
    for font_name_raw, font_obj_raw in FONT_REF_RE.findall(font_block.group(1)):
        font_obj = int(font_obj_raw)
        if font_obj not in objects:
            continue

        to_unicode = TO_UNICODE_RE.search(objects[font_obj]["header"])
        if not to_unicode:
            continue

        cmap_obj = int(to_unicode.group(1))
        if cmap_obj not in objects:
            continue

        if cmap_obj not in cmap_cache:
            cmap_cache[cmap_obj] = parse_to_unicode_map(objects[cmap_obj]["stream"])

        font_maps[font_name_raw.decode("latin1", "replace")] = cmap_cache[cmap_obj]

    return font_maps


def extract_stream_text(stream: bytes, font_maps: Dict[str, Dict[bytes, str]]) -> str:
    has_hex_text = b"[<" in stream
    if not font_maps or not has_hex_text:
        chunks: List[str] = []

        for match in TEXT_ARRAY_RE.finditer(stream):
            text = decode_array_text(match.group(1).decode("latin1", "replace")).strip()
            if text:
                chunks.append(text)

        for match in TEXT_SIMPLE_LITERAL_RE.finditer(stream):
            text = pdf_unescape(match.group(1)).strip()
            if text:
                chunks.append(text)

        for match in TEXT_SIMPLE_HEX_RE.finditer(stream):
            token = f"<{match.group(1).decode('latin1', 'replace')}>"
            text = decode_text_token(token, None).strip()
            if text:
                chunks.append(text)

        return " ".join(chunks)

    chunks: List[str] = []
    for block_match in TEXT_BLOCK_RE.finditer(stream):
        block = block_match.group(1)
        current_font: Optional[str] = None
        pos = 0

        while pos < len(block):
            matches = [
                ("font", FONT_SET_RE.search(block, pos)),
                ("array", TEXT_ARRAY_RE.search(block, pos)),
                ("simple", TEXT_SIMPLE_RE.search(block, pos)),
            ]
            matches = [(kind, match) for kind, match in matches if match]
            if not matches:
                break

            kind, match = min(matches, key=lambda item: item[1].start())
            pos = match.end()

            if kind == "font":
                current_font = match.group(1).decode("latin1", "replace")
                continue

            cmap = font_maps.get(current_font)
            if kind == "array":
                text = decode_array_text(match.group(1).decode("latin1", "replace"), cmap).strip()
            else:
                text = decode_text_token(match.group(1).decode("latin1", "replace"), cmap).strip()

            if text:
                chunks.append(text)

    return " ".join(chunks)


def parse_pdf_objects(pdf_path: Path) -> Dict[int, Dict[str, bytes]]:
    data = pdf_path.read_bytes()
    objects: Dict[int, Dict[str, bytes]] = {}

    for match in OBJECT_RE.finditer(data):
        num = int(match.group(1))
        body = match.group(3)
        header = body
        stream = b""

        if b"stream" in body:
            header, rest = body.split(b"stream", 1)
            stream = rest.split(b"endstream", 1)[0].lstrip(b"\r\n")
            if b"/FlateDecode" in header:
                try:
                    stream = zlib.decompress(stream)
                except zlib.error:
                    pass

        objects[num] = {"header": header, "stream": stream}

    return objects


def extract_pages(pdf_path: Path) -> List[str]:
    objects = parse_pdf_objects(pdf_path)
    page_contents: List[tuple[bytes, List[int]]] = []
    for _, obj in sorted(objects.items()):
        if PAGE_RE.search(obj["header"]):
            page_contents.append((obj["header"], extract_content_ids(obj["header"])))

    pages: List[str] = []
    cmap_cache: Dict[int, Dict[bytes, str]] = {}
    for page_header, content_ids in page_contents:
        font_maps = extract_font_maps(page_header, objects, cmap_cache)
        page_text_parts: List[str] = []
        for content_id in content_ids:
            if content_id not in objects:
                continue
            stream = objects[content_id]["stream"]
            text = extract_stream_text(stream, font_maps)
            if text:
                page_text_parts.append(text)

        page_text = " ".join(page_text_parts)
        page_text = re.sub(r"\s+", " ", page_text)
        pages.append(page_text)

    return pages


def normalize_text(text: str) -> str:
    replacements = {
        "\u00a0": " ",
        "\u00ad": "",
        "\uf0b1": "-",
        " ± ": " - ",
        "–": "-",
        "—": "-",
        "“": '"',
        "”": '"',
        "³": '"',
        "´": '"',
        "": " ",
        "REG ISTRO": "REGISTRO",
        "REG ISTRO": "REGISTRO",
        "REG ISTRO": "REGISTRO",
        "CA MPO": "CAMPO",
    }
    for src, dst in replacements.items():
        text = text.replace(src, dst)

    text = unicodedata.normalize("NFKC", text)
    text = text.replace("Nº", "NO")
    text = text.replace("N°", "NO")
    text = re.sub(r"\b(\d)\s+(\d)\s+(?=[A-Z])", r"\1\2 ", text)
    text = re.sub(r"Leiaute\s*-\s*Vers[aã]o\s+\d+\s+P[aá]gina\s+\d+\s+de\s+\d+", " ", text)
    text = re.sub(r"Fim do Manual", " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def sanitize_table_name(title: str, code: str) -> str:
    title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    title = title.lower()
    title = re.sub(r"[^a-z0-9]+", "_", title).strip("_")
    return f"reg_{code}_{title[:64].rstrip('_')}"


def infer_data_type(field_name: str, manual_type: str, size: Optional[int], dec: Optional[int]) -> str:
    name = field_name.lower()

    if name.startswith("dt_") and size == 8 and not dec:
        return "date"

    if dec and dec > 0 and size:
        return f"numeric({size},{dec})"

    fixed_string_names = {
        "reg",
        "cnpj",
        "cpf",
        "cep",
        "uf",
        "nsu",
        "cod_aut",
        "id_transac",
        "id_proc",
        "chave_nfse",
        "chave_dce",
        "id_pedido",
        "cod_mun",
        "mes_val",
        "periodo",
        "cnpj_adqui",
        "cnpj_dest",
        "cpf_dest",
        "cnpj_origem",
        "liq_terc",
    }
    if name in fixed_string_names:
        if size:
            return f"varchar({size})"
        return "varchar"

    varchar_prefixes = (
        "cod_",
        "id_",
        "nome",
        "email",
        "fant",
        "end",
        "url",
        "bairro",
        "cidade",
    )
    if manual_type == "X" or name.startswith(varchar_prefixes):
        if size:
            return f"varchar({size})"
        return "varchar"

    integer_prefixes = ("ind_", "tp_", "qtd", "qt_", "nat_", "tipo_")
    if name.startswith(integer_prefixes):
        return "integer"

    if name.startswith("vl_") or "valor" in name:
        if size:
            return f"numeric({size},{dec or 0})"
        return "numeric"

    if manual_type == "N":
        if size and size <= 2 and not dec:
            return "integer"
        if size and size <= 10 and not dec and not name.startswith(("cnpj", "cpf", "cep", "cod_")):
            return "integer"
        if size:
            return f"varchar({size})"
        return "integer"

    if size:
        return f"varchar({size})"
    return "varchar"


def parse_occurrence(section: str) -> str:
    match = re.search(
        r"Ocorr[eê]ncia\s*-\s*(.*?)(?=\s+Campo\s+\d{2}\s*\(|\s+Observações:|\s*$)",
        section,
        re.I | re.S,
    )
    if not match:
        return "1"
    value = match.group(1).strip()
    if "1:N" in value.upper() or "VÁRIOS" in value.upper() or "VARIOS" in value.upper():
        return "N"
    return "1"


def parse_level(section: str, code: str) -> int:
    if code == "0000":
        return 0
    match = re.search(r"N[ií]vel hier[aá]rquico\s*-\s*(\d+)", section, re.I)
    if match:
        return int(match.group(1))
    if code in {"1001", "9001"}:
        return 0
    return 1


def parse_title(section: str, code: str) -> str:
    header = re.sub(rf"^REGISTRO(?:\s+TIPO)?\s+{code}\s*:?\s*", "", section).strip()
    header = re.split(
        r"\b(?:Este registro|Registro obrigatório|Registro facultativo|Registros obrigatórios|NO CAMPO)\b",
        header,
        maxsplit=1,
        flags=re.I,
    )[0]
    header = re.sub(r"\b\d{2,4}\b", "", header)
    header = re.sub(r"\s+", " ", header)
    return header


def parse_fields(section: str) -> List[Field]:
    header_match = re.search(r"\bNO\s+CAMPO\b.*?\bOBR\b", section, re.I | re.S)
    if not header_match:
        return []

    table = section[header_match.end() :]
    table = table.split("Observações:", 1)[0]
    table = re.sub(r"\s+", " ", table).strip()

    starts = list(ROW_START_RE.finditer(table))
    fields: List[Field] = []
    for index, match in enumerate(starts):
        start = match.start()
        end = starts[index + 1].start() if index + 1 < len(starts) else len(table)
        row = table[start:end].strip()

        row_match = re.match(
            r"(?P<ord>\d{2})\s+(?P<name>[A-Z0-9_]+)\s+(?P<body>.*)",
            row,
        )
        if not row_match:
            continue

        field_name = row_match.group("name")
        body = row_match.group("body")
        tail_match = re.search(
            r"\s(?P<manual_type>[NX])\s+(?P<size>[\d ]+|-)\s+(?P<dec>[\d ]+|-)\s+(?P<obr>O|OC|F)\s*$",
            body,
        )
        if tail_match:
            manual_type = tail_match.group("manual_type")
            size_raw = tail_match.group("size").replace(" ", "")
            dec_raw = tail_match.group("dec").replace(" ", "")
            size = int(size_raw) if size_raw.isdigit() else None
            dec = int(dec_raw) if dec_raw.isdigit() else None
        else:
            manual_type = "X"
            size = None
            dec = None

        fields.append(
            Field(
                nome_campo=field_name.lower(),
                tipo_dado=infer_data_type(field_name, manual_type, size, dec),
            )
        )

    return fields


def principal_code_for(record_code: str) -> str:
    code = int(record_code)
    if code < 1000:
        return "0000"
    if code < 9000:
        return "1001"
    return "9001"


def parse_records(text: str) -> List[Record]:
    records: List[Record] = []
    stacks: Dict[str, Dict[int, str]] = {"0000": {}, "1001": {}, "9001": {}}

    for match in SECTION_RE.finditer(text):
        section = match.group(1).strip()
        code = match.group("code")
        principal = principal_code_for(code)
        nivel = parse_level(section, code)
        titulo = parse_title(section, code)
        ocorrencia = parse_occurrence(section)
        campos = parse_fields(section)

        if code == principal:
            caminho = ""
            stacks[principal] = {}
        else:
            stack = stacks[principal]
            if nivel <= 1:
                caminho = code
            else:
                parent_path = [stack[level] for level in range(1, nivel) if level in stack]
                caminho = "/".join(parent_path + [code]) if parent_path else code
            stack[nivel] = code
            for key in list(stack):
                if key > nivel:
                    del stack[key]

        records.append(
            Record(
                codigo=code,
                titulo=titulo,
                nivel=nivel,
                ocorrencia=ocorrencia,
                caminho=caminho,
                campos=campos,
            )
        )

    return records


def merge_records(records: List[Record]) -> List[Record]:
    merged: List[Record] = []
    by_code: Dict[str, Record] = {}

    for record in records:
        current = by_code.get(record.codigo)
        if current is None:
            current = Record(
                codigo=record.codigo,
                titulo=record.titulo,
                nivel=record.nivel,
                ocorrencia=record.ocorrencia,
                caminho=record.caminho,
                campos=list(record.campos),
            )
            by_code[record.codigo] = current
            merged.append(current)
            continue

        if not current.titulo and record.titulo:
            current.titulo = record.titulo

        if record.ocorrencia.upper() == "N":
            current.ocorrencia = "N"

        if record.caminho and record.caminho.count("/") > current.caminho.count("/"):
            current.caminho = record.caminho
            current.nivel = record.nivel

        seen_fields = {field.nome_campo for field in current.campos}
        for field in record.campos:
            if field.nome_campo not in seen_fields:
                current.campos.append(field)
                seen_fields.add(field.nome_campo)

    return merged


def table_name_for(code: str) -> str:
    return f"dimp_{code}"


def primary_key_for(code: str) -> str:
    return f"sq_{code}"


def normalize_field_name(code: str, field_name: str) -> Optional[str]:
    name = field_name.strip().lower()
    if not name or name in {"reg", "2"}:
        return None
    if name == "cnpj_":
        return "cnpj_liq"
    if name == "bandeira":
        return "cod_bandeira"
    if name == "hora":
        return "hora_operacao"
    if name == "geo":
        return "geo"
    return name


def normalize_field_type(field_name: str, field_type: str) -> str:
    if field_name == "cod_fin":
        return "varchar(1)"
    if field_name in {"valor", "vl_orig", "vl_canc"}:
        return "numeric(18,2)"
    if field_name.startswith(("ind_", "tp_")):
        return "integer"
    if field_name in {"nat_oper", "tipo_canc", "cod_bandeira", "hora_operacao"}:
        return "integer"
    if field_name.startswith("dt_"):
        return "date"
    return field_type


def clean_record(record: Record) -> dict:
    campos = []
    for field in record.campos:
        nome = normalize_field_name(record.codigo, field.nome_campo)
        if not nome:
            continue
        campos.append(
            {
                "nome_campo": nome,
                "tipo_dado": normalize_field_type(nome, field.tipo_dado),
            }
        )

    return {
        "codigo": record.codigo,
        "titulo": record.titulo.strip(),
        "caminho": record.caminho,
        "ocorrencia": "n" if record.ocorrencia.upper() == "N" else "1",
        "campos": campos,
    }


def logical_parent_code(record: dict) -> Optional[str]:
    if not record["caminho"]:
        return None
    parts = record["caminho"].split("/")
    if len(parts) > 1:
        return parts[-2]
    principal = principal_code_for(record["codigo"])
    return None if principal == record["codigo"] else principal


def should_preserve_as_table(record: dict) -> bool:
    if logical_parent_code(record) is None:
        return True
    if record["ocorrencia"] == "n":
        return True
    if record["codigo"] == "0001":
        return True
    return False


def owner_code_for(record_code: str, by_code: Dict[str, dict]) -> str:
    current = by_code[record_code]
    while not should_preserve_as_table(current):
        parent = logical_parent_code(current)
        if parent is None or parent not in by_code:
            break
        current = by_code[parent]
    return current["codigo"]


def relative_path(owner_code: str, record: dict, by_code: Dict[str, dict]) -> str:
    if record["codigo"] == owner_code:
        return ""

    parts = []
    current = record
    while current["codigo"] != owner_code:
        parts.append(current["codigo"])
        parent = logical_parent_code(current)
        if parent is None or parent not in by_code:
            break
        current = by_code[parent]
    return "/".join(reversed(parts))


def build_registry(records: List[Record]) -> Dict[str, dict]:
    records = merge_records(records)
    cleaned = [clean_record(record) for record in records]
    by_code = {record["codigo"]: record for record in cleaned}
    owners = {code: owner_code_for(code, by_code) for code in by_code}
    preserved_codes = [code for code, record in by_code.items() if owners[code] == code]
    direct_children: Dict[str, List[str]] = {}

    for code in preserved_codes:
        parent = logical_parent_code(by_code[code])
        while parent and owners.get(parent) != parent:
            parent = logical_parent_code(by_code[parent]) if parent in by_code else None
        if parent:
            direct_children.setdefault(parent, []).append(code)

    registry: Dict[str, dict] = {}
    for code in preserved_codes:
        record = by_code[code]
        table_name = table_name_for(code)
        pk_name = primary_key_for(code)
        grouped_records = [
            item for item in cleaned if owners[item["codigo"]] == code and item["codigo"] != code
        ]
        grouped_records.sort(key=lambda item: item["caminho"])

        parent = logical_parent_code(record)
        while parent and owners.get(parent) != parent:
            parent = logical_parent_code(by_code[parent]) if parent in by_code else None

        registro_items = [
            {
                "caminho": "",
                "ocorrencia": record["ocorrencia"],
                "campos": record["campos"],
            }
        ]
        for item in grouped_records:
            registro_items.append(
                {
                    "caminho": relative_path(code, item, by_code),
                    "ocorrencia": item["ocorrencia"],
                    "campos": item["campos"],
                }
            )

        colunas = [
            {
                "nome_coluna": field["nome_campo"],
                "tipo_dado": field["tipo_dado"],
                "origem": "dimp",
                "registro": {
                    "caminho": "",
                    "nome_campo": field["nome_campo"],
                },
            }
            for field in record["campos"]
        ]

        for item in grouped_records:
            rel_path = relative_path(code, item, by_code)
            suffix = rel_path.replace("/", "_")
            for field in item["campos"]:
                nome_coluna = field["nome_campo"]
                if any(col["nome_coluna"] == nome_coluna for col in colunas):
                    nome_coluna = f"{nome_coluna}_{suffix}"
                colunas.append(
                    {
                        "nome_coluna": nome_coluna,
                        "tipo_dado": field["tipo_dado"],
                        "origem": "dimp",
                        "registro": {
                            "caminho": rel_path,
                            "nome_campo": field["nome_campo"],
                        },
                    }
                )

        colunas.append(
            {
                "nome_coluna": pk_name,
                "tipo_dado": "serial4",
                "origem": "serial",
            }
        )

        if parent and parent in by_code:
            colunas.append(
                {
                    "nome_coluna": primary_key_for(parent),
                    "tipo_dado": "int4",
                    "origem": "registro_pai",
                    "tabela_origem": table_name_for(parent),
                }
            )

        registry[code] = {
            "nome_tabela": table_name,
            "registro_principal": code,
            "is_master": code == "0000",
            "registros": registro_items,
            "colunas": colunas,
            "chave_primaria": [pk_name],
            "filhos": [table_name_for(child) for child in direct_children.get(code, [])],
        }

    return registry


def main() -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)

    for version, pdf_path in PDFS.items():
        pages = extract_pages(pdf_path)
        text = normalize_text(" ".join(pages))
        records = parse_records(text)
        registry = build_registry(records)

        output_path = OUTPUT_DIR / f"dimp_{version}.json"
        output_path.write_text(
            json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"{version}: {output_path}")


if __name__ == "__main__":
    main()
