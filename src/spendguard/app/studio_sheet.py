"""Small, read-only payment tables. Never extract files, follow links or evaluate a workbook."""
from __future__ import annotations

import base64
import binascii
import csv
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED

from .workspace import WorkspaceError

MAX_SIZE = 2 * 1024 * 1024
MAX_ROWS = 500
MAX_COLS = 32
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


@dataclass(frozen=True)
class Table:
    digest: str
    sheets: tuple[str, ...]
    selected: str
    epoch1904: bool
    headers: tuple[str, ...]
    records: tuple[tuple[int, tuple[str, ...]], ...]


def xml(raw):
    # Permit just UTF-8, so the declaration check cannot be bypassed by a second encoding.
    text = raw.decode("utf-8-sig")
    if "\x00" in text or "<!" in text:
        raise WorkspaceError("请移除 XML 声明块或将表格另存为纯值工作簿。")
    return ET.fromstring(text)


def unpack(raw):
    with ZipFile(BytesIO(raw)) as book:
        parts = book.infolist()
        if (len(parts)>120 or sum(p.file_size for p in parts)>8*1024*1024
                or len({p.filename.casefold() for p in parts})!=len(parts)):
            raise WorkspaceError("工作簿过大或包含重复部件，请仅保留付款明细。")
        files = {}
        for part in parts:
            name = part.filename
            if (part.flag_bits & 1 or part.compress_type not in (ZIP_DEFLATED,ZIP_STORED)
                    or part.file_size>4*1024*1024 or "\\" in name or name.startswith("/")
                    or ".." in name.split("/") or re.search(
                        r"\.bin$|xl/(externalLinks|embeddings|activeX|macrosheets|connections|queryTables)",name,re.I)):
                raise WorkspaceError("不支持含宏、嵌入对象、外部连接或加密的工作簿。")
            if name.endswith(".rels") or name in ("[Content_Types].xml","xl/workbook.xml","xl/sharedStrings.xml") or (
                    name.startswith("xl/worksheets/") and name.endswith(".xml")):
                files[name]=book.read(part)
            if name.endswith(".rels") and any(
                    x.get("TargetMode","Internal")!="Internal" or ":" in x.get("Target","")
                    for x in xml(files[name])):
                raise WorkspaceError("请移除外部链接后重新上传。")
        types=xml(files["[Content_Types].xml"])
        if any(re.search("macroEnabled|vbaProject",x.get("ContentType",""),re.I) for x in types):
            raise WorkspaceError("请移除宏后重新上传。")
        return files


def rich_text(elem):
    return "".join(t.text or "" for t in elem.findall(NS+"t")+elem.findall(NS+"r/"+NS+"t"))


def cell_value(cell, shared):
    addr=cell.get("r","")
    kind=cell.get("t","n")
    value=cell.findtext(NS+"v","")
    if kind=="s":
        if not value.isascii() or not value.isdecimal() or int(value)>=len(shared):
            raise WorkspaceError(f"{addr} 的共享文本索引无效。")
        return shared[int(value)]
    if kind=="inlineStr":
        return rich_text(cell.find(NS+"is"))
    if kind=="d":
        return re.sub(r"T00:00:00(?:\.0+)?Z?$","",value)
    if kind=="n" and value and not re.fullmatch(r"-?\d+(\.\d+)?",value):
        raise WorkspaceError(f"{addr} 不是普通十进制数，请将编号和长数字设为文本。")
    if kind not in ("str","n"):
        raise WorkspaceError(f"{addr} 包含错误或不支持的单元格，请转换为纯值。")
    return value


def worksheet(raw, selection):
    files=unpack(raw)
    workbook=xml(files["xl/workbook.xml"])
    props=workbook.find(NS+"workbookPr")
    epoch=props is not None and props.get("date1904") in ("1","true")
    rels={}
    for link in xml(files["xl/_rels/workbook.xml.rels"]):
        if link.get("Type","").endswith("/worksheet"):
            ref=link.attrib["Id"]
            if ref in rels:
                raise WorkspaceError("工作表引用重复。")
            path=link.attrib["Target"]
            rels[ref]=path[1:] if path.startswith("/") else "xl/"+path
    sheets={}
    for sheet in workbook.findall(NS+"sheets/"+NS+"sheet"):
        if sheet.get("state","visible")!="visible":
            continue
        name=sheet.attrib["name"]
        if not name.strip() or name in sheets or len(name)>64:
            raise WorkspaceError("工作表名称无效或重复。")
        sheets[name]=rels[sheet.attrib[REL]]
    if not sheets or len(sheets)>16 or selection and selection not in sheets:
        raise WorkspaceError("请在最多 16 张可见工作表中选择付款明细。")
    if not selection and len(sheets)>1:
        return tuple(sheets),"",epoch,[]
    selected=selection or next(iter(sheets))
    filename=sheets[selected]
    if not re.fullmatch(r"xl/worksheets/[^/]+\.xml",filename):
        raise WorkspaceError("不支持的工作表位置。")
    shared=()
    if "xl/sharedStrings.xml" in files:
        shared=tuple(rich_text(s) for s in xml(files["xl/sharedStrings.xml"]).findall(NS+"si"))
    sheet=xml(files[filename])
    if sheet.tag!=NS+"worksheet" or sheet.find(NS+"mergeCells") is not None:
        raise WorkspaceError("请使用无合并单元格的明细工作表。")
    formula=sheet.find(".//"+NS+"c/"+NS+"f/..")
    if formula is not None:
        addr=formula.get("r","")
        raise WorkspaceError("工作表含公式，请粘贴为值后再查账。"+(addr if re.fullmatch("[A-Z]{1,3}[0-9]{1,7}",addr) else ""))
    if any(c.get("hidden") in ("1","true") for c in sheet.findall(NS+"cols/"+NS+"col")):
        raise WorkspaceError("请先显示隐藏列。")
    records=[]
    last=0
    for row in sheet.find(NS+"sheetData"):
        number=int(row.attrib["r"])
        if row.tag!=NS+"row" or not last<number<=1048576 or row.get("hidden") in ("1","true"):
            raise WorkspaceError("请先清除筛选并检查行号和隐藏行。")
        last=number
        cells=[]
        for cell in row:
            match=re.fullmatch(r"([A-Z]{1,3})([1-9]\d{0,6})",cell.get("r",""))
            if cell.tag!=NS+"c" or not match or int(match[2])!=number:
                raise WorkspaceError("单元格行号无效。")
            col=0
            for letter in match[1]:
                col=col*26+ord(letter)-64
            if not len(cells)<col<=MAX_COLS:
                raise WorkspaceError("列号重复、无序或超过 32 列。")
            cells.extend([""]*(col-1-len(cells)))
            cells.append(cell_value(cell,shared))
        records.append((number,cells))
    return tuple(sheets),selected,epoch,records


def parse_file(kind, content, sheet=""):
    try:
        raw=base64.b64decode(content,validate=True)
        if not raw or len(raw)>MAX_SIZE:
            raise WorkspaceError("请上传不超过 2 MB 的非空表格。")
        if kind=="xlsx":
            names,current,epoch,records=worksheet(raw,sheet)
            if not current:
                return Table(sha256(raw).hexdigest(),names,current,epoch,(),())
        elif kind=="csv" and sheet in ("","CSV"):
            reader=csv.reader(StringIO(raw.decode("utf-8-sig"),newline=""),strict=True)
            names,current,epoch,records=("CSV",),"CSV",False,[]
            for cells in reader:
                if len(cells)>MAX_COLS or reader.line_num>2000:
                    raise WorkspaceError("CSV 最多 32 列，请移除多余行列。")
                records.append((reader.line_num,cells))
        else:
            raise WorkspaceError("仅支持 .xlsx 和 UTF-8 逗号分隔 CSV。")
        lines=[]
        for number,cells in records:
            if any(len(c)>256 or re.search(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]",c) for c in cells):
                raise WorkspaceError(f"第 {number} 行含控制符或单元格超过 256 字符。")
            if any(c.strip() for c in cells):
                lines.append((number,tuple(c.strip() for c in cells)))
        if not 2<=len(lines)<=MAX_ROWS+1:
            raise WorkspaceError("首个非空行须为表头，明细限 1 至 500 行。")
        headers=lines[0][1]
        if any(not name or len(name)>64 or name[0] in "=+-@" for name in headers):
            raise WorkspaceError("请补齐列名，表头不能使用公式或超过 64 字符。")
        if any(len(c)>len(headers) and any(c[len(headers):]) for _,c in lines[1:]):
            raise WorkspaceError("存在没有对应表头的数据列，请检查分隔符。")
        return Table(sha256(raw).hexdigest(),names,current,epoch,headers,tuple(lines[1:]))
    except WorkspaceError:
        raise
    except (UnicodeError,binascii.Error,csv.Error):
        raise WorkspaceError("文件编码或分隔格式错误，请另存为 UTF-8 CSV 或 XLSX。") from None
    except Exception:
        raise WorkspaceError("工作簿结构无效，请用普通 XLSX 或 UTF-8 CSV 重试。") from None
